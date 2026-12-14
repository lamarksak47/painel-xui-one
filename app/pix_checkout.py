"""Checkout Pix do Mercado Pago (fase 2).

Fluxo: compra/renovação na área do cliente cria o pedido com o valor
do plano (sempre do servidor), pede a cobrança Pix ao Mercado Pago e
guarda QR Code + copia e cola. A liberação acontece só com o
pagamento confirmado na API — pelo webhook (assinatura validada
quando há segredo configurado) ou pela conferência de reserva
(tela de pagamento / "já paguei") — sempre chamando
services.confirm_payment, que é idempotente.

Sem access token configurado no admin, a compra cai no fluxo da
fase 1 (pedido pendente, confirmação manual) para o sistema seguir
operando antes de o Alan colar o token dele.
"""
import json
from datetime import timedelta

from . import config, mercadopago, models, services
from .models import Account, AuditLog, MessageLog, Panel, Payment, Plan
from .tenant_db import utcnow_dt

WEBHOOK_PATH = "/webhooks/mercadopago"
# Limites do Mercado Pago para validade do Pix: 30 min a 30 dias.
PIX_MIN_MINUTES = 30
PIX_MAX_MINUTES = 30 * 24 * 60
PIX_DEFAULT_MINUTES = 30


class CheckoutError(ValueError):
    """Erro do checkout com mensagem clara para o cliente."""

    def __init__(self, message, status_code=400):
        super().__init__(message)
        self.status_code = status_code


def access_token() -> str:
    return services.get_secret_setting("mercadopago_access_token")


def pix_configured() -> bool:
    return bool(access_token())


def force_pix_only() -> bool:
    """Preferência do admin (padrão ligada): checkout somente Pix."""
    raw = services.get_plain_setting("mercadopago_force_pix_only")
    return str(raw).strip().lower() not in ("0", "false", "off", "no")


def pix_expiration_minutes() -> int:
    raw = services.get_plain_setting("mercadopago_pix_expiration_minutes")
    try:
        minutes = int(raw)
    except (TypeError, ValueError):
        minutes = PIX_DEFAULT_MINUTES
    return max(PIX_MIN_MINUTES, min(PIX_MAX_MINUTES, minutes))


def _audit(actor, action, detail):
    with models.session() as s:
        s.add(AuditLog(actor=actor, action=action, detail=detail))
        s.commit()


def _queue_pix_message(s, account, pay, plan):
    """Deixa QR + copia e cola na fila de mensagens: WhatsApp
    (fase 3) e e-mail (fase 4). Regenerar a cobrança atualiza as
    mesmas mensagens nos dois canais."""
    payload = {
        "payment_id": pay.id, "kind": pay.kind,
        "plan_name": plan.name if plan else "",
        "amount_cents": pay.amount_cents,
        "pix_qr_code": pay.pix_qr_code,
        "pix_qr_base64": pay.pix_qr_base64,
        "pix_ticket_url": pay.pix_ticket_url,
        "pix_expires_at": pay.pix_expires_at.isoformat(timespec="seconds")
        if pay.pix_expires_at else None,
    }
    detail = (f"Cobrança Pix do plano {payload['plan_name']} "
              f"(pedido {pay.id}).")
    for channel, destination in (("whatsapp", account.whatsapp),
                                 ("email", account.email)):
        row = (s.query(MessageLog)
               .filter_by(payment_id=pay.id, marco="pix_charge",
                          channel=channel).first())
        if row is None:
            row = MessageLog(account_id=account.id, panel_id=pay.panel_id,
                             payment_id=pay.id, channel=channel,
                             marco="pix_charge",
                             # dedupe da fila: um marco por pedido/canal
                             expires_on=str(pay.id)[:10],
                             destination=destination, detail=detail,
                             payload=json.dumps(payload,
                                                ensure_ascii=False))
            s.add(row)
        else:
            row.panel_id = pay.panel_id
            row.destination = destination
            row.detail = detail
            row.payload = json.dumps(payload, ensure_ascii=False)
            # Cobrança nova (regenerada): volta para a fila mesmo se
            # a anterior já tinha sido enviada — é um QR novo.
            row.status = "queued"
            row.attempts = 0
            row.last_attempt_at = None
            row.last_error = ""
            row.sent_at = None


def _create_charge(s, pay, account, plan, token, idempotency_key):
    """Chama o Mercado Pago e grava a cobrança no pedido (sem commit;
    quem chama decide). Levanta CheckoutError com mensagem clara."""
    expires_at = utcnow_dt() + timedelta(minutes=pix_expiration_minutes())
    kind_label = "painel novo" if pay.kind == "purchase" else "renovação"
    # Regra explícita do checkout: com "Forçar somente Pix" ligado,
    # o único método oferecido/criado é Pix. Desligar a preferência
    # não libera outro método por si só — hoje o fluxo implementado
    # continua sendo a cobrança Pix abaixo.
    payment_method_id = "pix" if force_pix_only() else "pix"
    payload = {
        # Valor SEMPRE do plano guardado no servidor — nada do navegador.
        "transaction_amount": round(pay.amount_cents / 100, 2),
        "description": f"AlpSync {plan.name} ({kind_label})",
        "payment_method_id": payment_method_id,
        "payer": {
            "email": account.email,
            "first_name": account.name.split(" ")[0],
            "identification": {"type": "CPF", "number": account.cpf},
        },
        "external_reference": str(pay.id),
        "notification_url": config.PUBLIC_BASE_URL + WEBHOOK_PATH,
        "date_of_expiration": mercadopago.format_mp_datetime(expires_at),
        "metadata": {"payment_id": pay.id, "account_id": account.id,
                     "kind": pay.kind, "panel_id": pay.panel_id},
    }
    try:
        data = mercadopago.create_pix_payment(token, payload,
                                              idempotency_key)
        charge = mercadopago.parse_pix_charge(data)
    except mercadopago.MercadoPagoError as exc:
        raise CheckoutError(str(exc), status_code=502)
    pay.provider = "mercadopago"
    pay.provider_payment_id = charge["provider_payment_id"]
    pay.provider_status = charge["provider_status"]
    pay.pix_qr_code = charge["pix_qr_code"]
    pay.pix_qr_base64 = charge["pix_qr_base64"]
    pay.pix_ticket_url = charge["pix_ticket_url"]
    pay.pix_expires_at = charge["pix_expires_at"] or expires_at
    pay.status = "pending"
    _queue_pix_message(s, account, pay, plan)


def start_checkout(account_id, plan_id, kind, panel_id=None) -> dict:
    """Compra ou renovação. Com Pix configurado, devolve a cobrança
    (QR + copia e cola); sem token, pedido manual da fase 1."""
    if kind == "purchase":
        pay = services.create_purchase(account_id, plan_id)
    else:
        pay = services.create_renewal(account_id, panel_id, plan_id)
    token = access_token()
    if not token:
        with models.session() as s:
            return {"ok": True, "pix": False,
                    "payment": services.payment_dict(s, s.get(Payment,
                                                              pay.id)),
                    "message": "Pedido registrado. Assim que o pagamento "
                               "for confirmado, seu painel é liberado "
                               "automaticamente."}
    with models.session() as s:
        row = s.get(Payment, pay.id)
        account = s.get(Account, account_id)
        plan = s.get(Plan, row.plan_id)
        try:
            _create_charge(s, row, account, plan, token,
                           f"alpsync-payment-{row.id}-initial")
        except CheckoutError:
            row.provider = "mercadopago"
            row.status = "failed"
            services._release_discount(
                s, row, "falha ao criar a cobrança Pix")
            s.add(AuditLog(actor="system", action="pix.create_failed",
                           detail=f"pedido {row.id} ({row.kind})"))
            s.commit()
            raise
        s.add(AuditLog(actor="system", action="pix.created",
                       detail=f"pedido {row.id} ({row.kind}) cobrança "
                              f"{row.provider_payment_id}"))
        s.commit()
        return {"ok": True, "pix": True,
                "payment": services.payment_dict(s, row),
                "message": "Pague com o QR Code ou o Pix copia e cola. "
                           "A liberação é automática após a confirmação."}


def regenerate_pix(account_id, payment_id) -> dict:
    """Cobrança vencida: gera um novo Pix para o MESMO pedido, sem
    duplicar pedido nem painel."""
    token = access_token()
    if not token:
        raise CheckoutError(
            "Pagamento Pix ainda não está configurado. Fale com o suporte.")
    with models.session() as s:
        pay = s.get(Payment, payment_id)
        if not pay or pay.account_id != account_id:
            raise CheckoutError("Pedido não encontrado.", status_code=404)
        if pay.status == "paid":
            return {"ok": True, "payment": services.payment_dict(s, pay),
                    "message": "Este pedido já foi pago."}
        if pay.status == "cancelled":
            raise CheckoutError("Este pedido foi cancelado. "
                                "Faça uma nova compra.")
        still_valid = (pay.status == "pending" and pay.pix_qr_code
                       and pay.pix_expires_at
                       and pay.pix_expires_at > utcnow_dt())
        if still_valid:
            return {"ok": True, "payment": services.payment_dict(s, pay),
                    "message": "A cobrança atual ainda está válida."}
        account = s.get(Account, account_id)
        plan = s.get(Plan, pay.plan_id)
        # Desconto devolvido no vencimento é reservado de novo para
        # este mesmo pedido (ou o valor volta ao preço cheio).
        services.ensure_discount_for_regenerated_pix(s, pay)
        old_provider_id = pay.provider_payment_id or "none"
        # Libera o id antigo antes de gravar o novo (coluna única).
        pay.provider_payment_id = None
        s.flush()
        try:
            _create_charge(s, pay, account, plan, token,
                           f"alpsync-payment-{pay.id}-after-"
                           f"{old_provider_id}")
        except CheckoutError:
            pay.status = "failed"
            services._release_discount(
                s, pay, "falha ao gerar novo Pix")
            s.add(AuditLog(actor="system", action="pix.regenerate_failed",
                           detail=f"pedido {pay.id}"))
            s.commit()
            raise
        s.add(AuditLog(actor="system", action="pix.regenerated",
                       detail=f"pedido {pay.id} nova cobrança "
                              f"{pay.provider_payment_id}"))
        s.commit()
        return {"ok": True, "pix": True,
                "payment": services.payment_dict(s, pay),
                "message": "Novo Pix gerado para o mesmo pedido."}


def _apply_provider_status(pay_id, data, actor) -> dict:
    """Aplica o status vindo da API (GET) ao pedido local. Aprovado
    libera/renova pela função idempotente da fase 1."""
    status = str(data.get("status") or "")
    with models.session() as s:
        pay = s.get(Payment, pay_id)
        if not pay:
            raise CheckoutError("Pedido não encontrado.", status_code=404)
        pay.provider_status = status or pay.provider_status
        if pay.status == "paid":
            s.commit()
            return {"ok": True, "already_paid": True,
                    "payment": services.payment_dict(s, pay)}
        if status == "approved":
            # Confere valor e referência antes de liberar qualquer coisa.
            amount = data.get("transaction_amount")
            amount_ok = amount is not None and \
                round(float(amount) * 100) == pay.amount_cents
            ref_ok = str(data.get("external_reference") or "") == str(pay.id)
            if not (amount_ok and ref_ok):
                s.add(AuditLog(
                    actor=actor, action="pix.amount_mismatch",
                    detail=f"pedido {pay.id} valor/referência divergentes; "
                           "nada liberado"))
                s.commit()
                raise CheckoutError(
                    "O pagamento confirmado não confere com este pedido. "
                    "Fale com o suporte.", status_code=502)
            if pay.status in ("expired", "failed"):
                pay.status = "pending"  # pago no limite: volta a valer
            s.commit()
            result = services.confirm_payment(pay.id, actor=actor)
            return {"ok": True, **result}
        if status in ("cancelled", "rejected"):
            if pay.status == "pending":
                pay.status = "expired" if status == "cancelled" \
                    else "failed"
            services._release_discount(
                s, pay, f"cobrança {status} no Mercado Pago")
            s.add(AuditLog(actor=actor, action=f"pix.{status}",
                           detail=f"pedido {pay.id}"))
        elif pay.status == "pending" and pay.pix_expires_at \
                and pay.pix_expires_at <= utcnow_dt():
            pay.status = "expired"
            services._release_discount(s, pay, "cobrança vencida")
            s.add(AuditLog(actor=actor, action="pix.expired",
                           detail=f"pedido {pay.id} cobrança vencida"))
        s.commit()
        return {"ok": True, "payment": services.payment_dict(s, pay)}


def check_payment(account_id, payment_id) -> dict:
    """Conferência de reserva: consulta a API e ativa do mesmo jeito
    que o webhook faria (tela de pagamento e botão 'já paguei')."""
    with models.session() as s:
        pay = s.get(Payment, payment_id)
        if not pay or pay.account_id != account_id:
            raise CheckoutError("Pedido não encontrado.", status_code=404)
        if pay.status == "paid" or not pay.provider_payment_id:
            return {"ok": True, "payment": services.payment_dict(s, pay)}
        provider_id = pay.provider_payment_id
    token = access_token()
    if not token:
        raise CheckoutError(
            "Pagamento Pix ainda não está configurado. Fale com o suporte.")
    try:
        data = mercadopago.get_payment(token, provider_id)
    except mercadopago.MercadoPagoError as exc:
        raise CheckoutError(str(exc), status_code=502)
    return _apply_provider_status(payment_id, data, actor="mercadopago")


def get_own_payment(account_id, payment_id) -> dict:
    with models.session() as s:
        pay = s.get(Payment, payment_id)
        if not pay or pay.account_id != account_id:
            raise CheckoutError("Pedido não encontrado.", status_code=404)
        return services.payment_dict(s, pay)


def process_webhook(headers, query, body) -> dict:
    """Webhook do Mercado Pago: GET de confirmação sempre; a
    assinatura x-signature é validada quando há segredo salvo.
    Sem segredo (campo opcional), a notificação é aceita apenas
    como aviso e nada é liberado sem confirmar o pagamento na API.
    Duplicado não duplica painel nem prazo."""
    secret = services.get_secret_setting("mercadopago_webhook_secret")
    data_id = (query.get("data.id") or query.get("id")
               or ((body or {}).get("data") or {}).get("id"))
    signature_validation = "validada"
    if secret:
        valid = mercadopago.validate_signature(
            secret, headers.get("x-signature"),
            headers.get("x-request-id"), data_id)
        if not valid:
            _audit("mercadopago", "pix.webhook_invalid_signature",
                   "assinatura inválida; nada ativado")
            raise CheckoutError("Assinatura inválida.", status_code=401)
    else:
        signature_validation = "desligada (segredo não configurado)"
        _audit("mercadopago", "pix.webhook_signature_disabled",
               "validação de assinatura desligada: segredo do webhook "
               "não configurado; confirmação obrigatória via "
               "GET /v1/payments antes de ativar/renovar")
    topic = (query.get("type") or query.get("topic")
             or (body or {}).get("type") or "")
    if topic and topic != "payment":
        _audit("mercadopago", "pix.webhook_ignored",
               f"tipo {topic} ignorado")
        return {"ok": True, "ignored": topic}
    token = access_token()
    if not token:
        _audit("mercadopago", "pix.webhook_no_token",
               "webhook recebido sem access token configurado")
        raise CheckoutError("Integração não configurada.", status_code=503)
    try:
        data = mercadopago.get_payment(token, str(data_id))
    except mercadopago.MercadoPagoError as exc:
        _audit("mercadopago", "pix.webhook_lookup_failed",
               f"cobrança {data_id}: consulta falhou")
        raise CheckoutError(str(exc), status_code=502)
    # Localiza o pedido pelo id da cobrança ou pela referência externa.
    with models.session() as s:
        pay = (s.query(Payment)
               .filter_by(provider_payment_id=str(data.get("id") or data_id))
               .first())
        if pay is None:
            ref = str(data.get("external_reference") or "")
            pay = s.get(Payment, int(ref)) if ref.isdigit() else None
        pay_id = pay.id if pay else None
    if pay_id is None:
        _audit("mercadopago", "pix.webhook_unknown_payment",
               f"cobrança {data_id} sem pedido correspondente")
        return {"ok": True, "unknown": True}
    result = _apply_provider_status(pay_id, data, actor="mercadopago")
    _audit("mercadopago", "pix.webhook_processed",
           f"pedido {pay_id} status {data.get('status')}; "
           f"assinatura {signature_validation}; status confirmado "
           "via GET /v1/payments")
    return result


def test_mercadopago_connection() -> dict:
    token = access_token()
    if not token:
        raise CheckoutError(
            "Configure o access token do Mercado Pago antes de testar.")
    try:
        data = mercadopago.test_connection(token)
    except mercadopago.MercadoPagoError as exc:
        raise CheckoutError(str(exc), status_code=502)
    _audit("admin", "pix.test_connection", "conexão testada com sucesso")
    return {"ok": True,
            "account": {"id": data.get("id"),
                        "nickname": data.get("nickname"),
                        "email": data.get("email")},
            "message": "Conexão com o Mercado Pago funcionando."}
