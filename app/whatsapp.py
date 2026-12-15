"""Envio de WhatsApp via Evolution API (fase 3).

Processa a fila `message_log` (channel='whatsapp'): boas-vindas,
renovação, cobrança Pix (QR como imagem + copia e cola em texto) e
avisos de vencimento 5/3/1/0/vencido. O agendador chama
`process_queue()` a cada verificação; sem Evolution configurada as
mensagens simplesmente ficam `queued` (sem erro nem spam).

Segurança e idempotência:
- a senha temporária do painel não vai na mensagem de boas-vindas —
  ela leva o endereço e orienta definir/consultar o acesso na área
  do cliente. Única exceção: painel avulso criado pelo admin com
  WhatsApp informado por ele, cujo texto fica criptografado na fila
  e é apagado após o envio;
- cada mensagem é reivindicada com UPDATE condicional
  (status+attempts), então dois workers não enviam a mesma mensagem;
- mensagem `sent` nunca é reenviada; falha vira `failed` com o erro
  registrado e retry limitado com espera crescente;
- cobrança Pix já paga/cancelada/vencida e aviso de um vencimento que
  já mudou viram `skipped` (não faz sentido enviar);
- falha de envio nunca quebra sincronias/Jogos/avisos do agendador.
"""
import json
import re
import time
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from sqlalchemy import or_

from . import config, evolution, models, services
from .models import Account, AuditLog, MessageLog, Panel, Payment, Plan
from .security import decrypt_secret
from .tenant_db import utcnow_dt

TZ = ZoneInfo("America/Sao_Paulo")
MAX_ATTEMPTS = 5
BATCH_LIMIT = 20
# Teto de tempo por verificação do agendador: se a Evolution estiver
# lenta, o resto da fila espera a próxima verificação em vez de
# atrasar sincronias/Jogos automáticos.
TIME_BUDGET_SECONDS = 60
# Mensagem reivindicada (sending) há mais que isso é considerada
# abandonada (worker morreu no meio) e pode ser reivindicada de novo.
STALE_SENDING_MINUTES = 10


class WhatsAppError(ValueError):
    """Erro com mensagem clara para o admin (testar conexão/envio)."""

    def __init__(self, message, status_code=400):
        super().__init__(message)
        self.status_code = status_code


# ---------------- configuração ----------------
def _setting_number(key, default, minimum, maximum):
    raw = services.get_plain_setting(key).strip()
    try:
        value = float(raw.replace(",", ".")) if raw else default
    except ValueError:
        value = default
    return max(minimum, min(maximum, value))


def evolution_config() -> dict:
    return {
        "url": services.get_plain_setting("evolution_url").strip(),
        "instance": services.get_plain_setting(
            "evolution_instance").strip(),
        "api_key": services.get_secret_setting("evolution_api_key"),
        # Envio ligado por padrão quando configurado; o admin pode
        # pausar sem apagar a configuração.
        "enabled": services.get_plain_setting(
            "whatsapp_enabled").strip() != "0",
        # Anti-bloqueio: intervalo entre envios e teto diário
        # (0 = sem teto), configuráveis no admin.
        "delay_seconds": _setting_number(
            "evolution_send_delay_seconds", 2, 0, 60),
        "daily_limit": int(_setting_number(
            "evolution_daily_limit", 200, 0, 10000)),
    }


def evolution_configured(cfg=None) -> bool:
    cfg = cfg or evolution_config()
    return bool(cfg["url"] and cfg["instance"] and cfg["api_key"])


def _require_config() -> dict:
    cfg = evolution_config()
    if not evolution_configured(cfg):
        raise WhatsAppError(
            "Configure URL, instância e API key da Evolution API em "
            "Admin → Integrações → WhatsApp antes de testar.")
    return cfg


_STATE_LABELS = {
    "open": "conectado (open) — pronto para enviar",
    "connecting": "conectando (connecting) — aguarde ou leia o QR "
                  "Code na Evolution API",
    "close": "desconectado (close) — conecte o WhatsApp lendo o QR "
             "Code na Evolution API",
}


def test_evolution_connection() -> dict:
    """Botão 'testar conexão' do admin: estado da instância."""
    cfg = _require_config()
    try:
        state = evolution.connection_state(
            cfg["url"], cfg["instance"], cfg["api_key"])
    except evolution.EvolutionError as exc:
        raise WhatsAppError(str(exc), status_code=502)
    label = _STATE_LABELS.get(state["state"],
                              f"estado '{state['state'] or 'desconhecido'}'")
    with models.session() as s:
        s.add(AuditLog(actor="admin", action="whatsapp.test_connection",
                       detail=f"instância {cfg['instance']} "
                              f"estado {state['state']}"))
        s.commit()
    return {"ok": True, "instance": state["instance"],
            "state": state["state"],
            "message": f"Evolution API respondeu. WhatsApp {label}."}


def send_test_message(number: str) -> dict:
    """Mensagem de teste para o número informado pelo admin."""
    cfg = _require_config()
    destination = services.normalize_whatsapp(number or "")
    if not services.valid_whatsapp(destination):
        raise WhatsAppError(
            "Número inválido. Use DDD + número (ex.: (11) 99999-9999).")
    try:
        evolution.send_text(
            cfg["url"], cfg["instance"], cfg["api_key"], destination,
            "✅ Teste do AlpSync: o envio de WhatsApp pela Evolution "
            "API está funcionando.")
    except evolution.EvolutionError as exc:
        raise WhatsAppError(str(exc), status_code=502)
    with models.session() as s:
        s.add(AuditLog(actor="admin", action="whatsapp.test_message",
                       detail=f"teste enviado para {destination}"))
        s.commit()
    return {"ok": True,
            "message": f"Mensagem de teste enviada para {destination}. "
                       "Confira o WhatsApp desse número."}


def _sent_today_count() -> int:
    """Enviadas hoje (dia de Brasília) para o teto diário anti-bloqueio."""
    start_local = datetime.now(TZ).replace(hour=0, minute=0, second=0,
                                           microsecond=0)
    start_utc = start_local.astimezone(timezone.utc).replace(tzinfo=None)
    with models.session() as s:
        return (s.query(MessageLog)
                .filter(MessageLog.channel == "whatsapp",
                        MessageLog.status == "sent",
                        MessageLog.sent_at >= start_utc).count())


def evolution_status() -> dict:
    """Estado para o admin: configurado, conexão, fila e teto do dia.
    Nunca devolve a API key."""
    cfg = evolution_config()
    out = {"ok": True, "configured": evolution_configured(cfg),
           "enabled": cfg["enabled"], "instance": cfg["instance"],
           "state": "", "delay_seconds": cfg["delay_seconds"],
           "daily_limit": cfg["daily_limit"],
           "sent_today": _sent_today_count()}
    with models.session() as s:
        out["queued"] = (s.query(MessageLog)
                         .filter(MessageLog.channel == "whatsapp",
                                 MessageLog.status.in_(
                                     ("queued", "failed", "sending")))
                         .count())
    if not out["configured"]:
        out["message"] = ("Evolution API ainda não configurada. "
                          "Preencha URL, instância e API key e salve.")
        return out
    try:
        state = evolution.connection_state(
            cfg["url"], cfg["instance"], cfg["api_key"])
        out["state"] = state["state"]
        label = _STATE_LABELS.get(
            state["state"],
            f"estado '{state['state'] or 'desconhecido'}'")
        out["message"] = f"WhatsApp {label}."
    except evolution.EvolutionError as exc:
        out["state"] = "erro"
        out["message"] = str(exc)
    return out


def pairing_qrcode() -> dict:
    """QR Code de pareamento para o Alan escanear com o número
    dedicado. Cria a instância se ainda não existir; se já estiver
    conectada, devolve o estado sem QR."""
    cfg = _require_config()
    state = ""
    try:
        state = evolution.connection_state(
            cfg["url"], cfg["instance"], cfg["api_key"])["state"]
    except evolution.EvolutionError as exc:
        if exc.status_code != 404:
            raise WhatsAppError(str(exc), status_code=502)
        state = "not_found"
    if state == "open":
        return {"ok": True, "instance": cfg["instance"], "state": "open",
                "qrcode_base64": "", "pairing_code": "",
                "message": "WhatsApp já conectado (open). "
                           "Nenhum QR Code necessário."}
    try:
        if state == "not_found":
            try:
                result = evolution.create_instance(
                    cfg["url"], cfg["instance"], cfg["api_key"])
            except evolution.EvolutionError as exc:
                if exc.status_code not in (403, 409):
                    raise
                result = evolution.connect_instance(
                    cfg["url"], cfg["instance"], cfg["api_key"])
        else:
            try:
                result = evolution.connect_instance(
                    cfg["url"], cfg["instance"], cfg["api_key"])
            except evolution.EvolutionError as exc:
                if exc.status_code != 404:
                    raise
                result = evolution.create_instance(
                    cfg["url"], cfg["instance"], cfg["api_key"])
    except evolution.EvolutionError as exc:
        raise WhatsAppError(str(exc), status_code=502)
    with models.session() as s:
        s.add(AuditLog(actor="admin", action="whatsapp.pairing_qrcode",
                       detail=f"instância {cfg['instance']}"))
        s.commit()
    if result.get("qrcode_base64"):
        message = ("Escaneie o QR Code com o WhatsApp do número "
                   "dedicado (Aparelhos conectados → Conectar um "
                   "aparelho). Ele expira em poucos segundos; se "
                   "vencer, clique de novo para gerar outro.")
    else:
        message = ("A Evolution API não devolveu QR Code agora. "
                   "Confira o estado da conexão e tente de novo.")
    return {"ok": True, "instance": cfg["instance"],
            "state": result.get("state") or state,
            "qrcode_base64": result.get("qrcode_base64") or "",
            "pairing_code": result.get("pairing_code") or "",
            "message": message}


# ---------------- formatação pt-BR ----------------
def _fmt_date(dt) -> str:
    """datetime UTC ingênuo (banco) -> dd/mm/aaaa em Brasília."""
    if not dt:
        return ""
    local = dt.replace(tzinfo=timezone.utc).astimezone(TZ)
    return local.strftime("%d/%m/%Y")


def _fmt_datetime(dt) -> str:
    if not dt:
        return ""
    local = dt.replace(tzinfo=timezone.utc).astimezone(TZ)
    return local.strftime("%d/%m/%Y às %H:%M")


def _fmt_iso_date(value: str) -> str:
    try:
        return datetime.strptime(value, "%Y-%m-%d").strftime("%d/%m/%Y")
    except (TypeError, ValueError):
        return value or ""


def _fmt_money(cents) -> str:
    value = (cents or 0) / 100
    return "R$ " + f"{value:,.2f}".replace(",", "X").replace(".", ",") \
        .replace("X", ".")


def _first_name(account) -> str:
    return (account.name or "").strip().split(" ")[0] if account else ""


def _client_area_url() -> str:
    return config.PUBLIC_BASE_URL


# ---------------- textos das mensagens ----------------
# Modelos editáveis no admin (Admin → Integrações → WhatsApp).
# Marcadores: {nome} {primeiro_nome} {painel} {codigo} {vencimento}
# {valor} {plano} {dias} {link_renovacao} {pix_copia_e_cola}
# A senha do painel NUNCA é marcador — não existe como colocá-la aqui.
DEFAULT_TEMPLATES = {
    "welcome": (
        "Olá, {primeiro_nome}! 🎉 Seu painel AlpSync foi liberado!\n\n"
        "Endereço do painel: {painel}\n"
        "Vencimento: {vencimento}\n\n"
        "Por segurança, a senha do painel não vai por aqui. Entre na "
        "sua área do cliente ({link_renovacao}), defina/consulte o "
        "acesso do painel e depois faça login no endereço acima. "
        "Bom uso!"),
    "renewed": (
        "Olá, {primeiro_nome}! ✅ Renovação confirmada!\n\n"
        "Painel: {painel}\n"
        "Novo vencimento: {vencimento}\n\n"
        "Obrigado por continuar com o AlpSync."),
    "pix_charge": (
        "Olá, {primeiro_nome}! 💳 Pix AlpSync — plano {plano}\n"
        "Valor: {valor}\n\n"
        "Escaneie o QR Code ou use o Pix copia e cola da próxima "
        "mensagem. Assim que o pagamento for confirmado, a liberação "
        "é automática."),
    "referral_discount": (
        "Olá, {primeiro_nome}! 🎉 Um cliente indicado por você "
        "comprou o AlpSync!\n\n"
        "Você ganhou {percentual}% de desconto na sua próxima "
        "renovação. O desconto entra sozinho no valor quando você "
        "renovar pela área do cliente ({link_renovacao}).\n\n"
        "Continue indicando pelo seu link na área do cliente!"),
    "warn_5": (
        "Olá, {primeiro_nome}! ⏰ Seu painel AlpSync vence em {dias} "
        "dias ({vencimento}).\n\nPainel: {painel}\n\n"
        "Para renovar, entre na sua área do cliente "
        "({link_renovacao}), escolha o painel e pague o Pix — a "
        "liberação é automática."),
    "warn_3": (
        "Olá, {primeiro_nome}! ⏰ Seu painel AlpSync vence em {dias} "
        "dias ({vencimento}).\n\nPainel: {painel}\n\n"
        "Para renovar, entre na sua área do cliente "
        "({link_renovacao}), escolha o painel e pague o Pix — a "
        "liberação é automática."),
    "warn_1": (
        "Olá, {primeiro_nome}! ⏰ Seu painel AlpSync vence em {dias} "
        "dia ({vencimento}).\n\nPainel: {painel}\n\n"
        "Para renovar, entre na sua área do cliente "
        "({link_renovacao}), escolha o painel e pague o Pix — a "
        "liberação é automática."),
    "warn_0": (
        "Olá, {primeiro_nome}! ⏰ Seu painel AlpSync vence HOJE "
        "({vencimento}).\n\nPainel: {painel}\n\n"
        "Para renovar, entre na sua área do cliente "
        "({link_renovacao}), escolha o painel e pague o Pix — a "
        "liberação é automática."),
    "expired": (
        "Olá, {primeiro_nome}! ⚠️ Seu painel AlpSync venceu em "
        "{vencimento} e está bloqueado, mas suas configurações estão "
        "guardadas.\n\nPainel: {painel}\n\n"
        "Para reativar, entre na sua área do cliente "
        "({link_renovacao}), escolha o painel e pague o Pix — a "
        "liberação é automática."),
}
TEMPLATE_LABELS = {
    "welcome": "Compra confirmada / boas-vindas",
    "pix_charge": "Cobrança Pix (legenda do QR Code)",
    "renewed": "Renovação confirmada",
    "referral_discount": "Desconto de indicação ganho",
    "warn_5": "Aviso — 5 dias antes",
    "warn_3": "Aviso — 3 dias antes",
    "warn_1": "Aviso — 1 dia antes",
    "warn_0": "Aviso — no dia do vencimento",
    "expired": "Aviso — painel vencido",
}
TEMPLATE_PLACEHOLDERS = ["nome", "primeiro_nome", "painel", "codigo",
                         "vencimento", "valor", "plano", "dias",
                         "percentual",
                         "link_renovacao", "pix_copia_e_cola"]


def get_templates() -> dict:
    """Modelos salvos no admin sobre os padrões (vazio = padrão)."""
    templates = dict(DEFAULT_TEMPLATES)
    raw = services.get_plain_setting("whatsapp_templates")
    try:
        saved = json.loads(raw) if raw else {}
    except Exception:
        saved = {}
    if isinstance(saved, dict):
        for marco, text in saved.items():
            if marco in templates and isinstance(text, str) \
                    and text.strip():
                templates[marco] = text.strip()[:2000]
    return templates


def render_template(marco: str, context: dict) -> str:
    text = get_templates().get(marco) or DEFAULT_TEMPLATES.get(marco, "")
    return re.sub(r"\{(\w+)\}",
                  lambda m: str(context.get(m.group(1), m.group(0))),
                  text)


def _context(account, panel, payment=None, plan=None, payload=None,
             dias="") -> dict:
    payload = payload or {}
    amount_cents = (payment.amount_cents if payment
                    else payload.get("amount_cents"))
    return {
        "nome": (account.name or "") if account else "",
        "primeiro_nome": _first_name(account) or "cliente",
        "painel": services.panel_url(panel.code) if panel else "",
        "codigo": panel.code if panel else "",
        "vencimento": _fmt_date(panel.expires_at) if panel else "",
        "valor": _fmt_money(amount_cents) if amount_cents else "",
        "plano": (plan.name if plan else payload.get("plan_name") or ""),
        "dias": str(dias),
        "percentual": str(payload.get("percent") or ""),
        "link_renovacao": _client_area_url(),
        "pix_copia_e_cola": (payment.pix_qr_code if payment
                             and payment.pix_qr_code
                             else payload.get("pix_qr_code") or ""),
    }


class _Skip(Exception):
    """Mensagem que não deve mais ser enviada (vira skipped)."""


def _build_messages(s, msg: MessageLog) -> list:
    """Monta a lista de envios [(tipo, conteúdo)] da mensagem.

    tipo 'text' -> texto; tipo 'image' -> (base64, legenda).
    Levanta _Skip quando enviar não faz mais sentido e ValueError
    quando falta dado essencial (falha permanente)."""
    account = s.get(Account, msg.account_id) if msg.account_id else None
    panel = s.get(Panel, msg.panel_id) if msg.panel_id else None
    marco = msg.marco

    if marco == "welcome":
        if not panel:
            raise ValueError("Painel da mensagem não encontrado.")
        if panel.status == "blocked" or panel.expires_at <= utcnow_dt():
            raise _Skip("painel vencido/bloqueado; boas-vindas não "
                        "enviadas")
        return [("text", render_template(
            marco, _context(account, panel)))]

    if marco == "renewed":
        if not panel:
            raise ValueError("Painel da mensagem não encontrado.")
        return [("text", render_template(
            marco, _context(account, panel)))]

    if marco == "standalone_panel_created":
        try:
            payload = json.loads(msg.payload or "{}")
            text = decrypt_secret(config.DATA_DIR,
                                  payload.get("text_enc") or "")
        except Exception:
            raise ValueError(
                "Dados de criação do painel avulso indisponíveis.")
        if not text.strip():
            raise _Skip("dados de criação já enviados/removidos")
        return [("text", text)]

    if marco in ("channel_alert", "channel_recovered", "channel_swap",
              "channel_all_offline", "channel_source_back",
              "server_alert", "server_recovered"):
        # Alerta do monitoramento: texto pronto no payload,
        # para o WhatsApp do dono do painel.
        try:
            payload = json.loads(msg.payload or "{}")
        except Exception:
            payload = {}
        text = (payload.get("text") or "").strip()
        if not text:
            raise _Skip("alerta do monitor sem texto; não enviado")
        return [("text", text)]

    if marco == "referral_discount":
        if not account:
            raise ValueError("Conta da mensagem não encontrada.")
        try:
            payload = json.loads(msg.payload or "{}")
        except Exception:
            payload = {}
        return [("text", render_template(
            marco, _context(account, None, payload=payload)))]

    if marco == "pix_charge":
        return _build_pix_messages(s, msg, account, panel)

    if marco in ("warn_5", "warn_3", "warn_1", "warn_0", "expired"):
        if not panel:
            raise ValueError("Painel da mensagem não encontrado.")
        # Se o vencimento já mudou (renovou), o aviso ficou velho.
        if msg.expires_on and \
                msg.expires_on != panel.expires_at.date().isoformat():
            raise _Skip("vencimento mudou (painel renovado); "
                        "aviso não enviado")
        dias = {"warn_5": 5, "warn_3": 3, "warn_1": 1}.get(marco, 0)
        # Cobrança de renovação já gerada e ainda válida vai junto
        # (QR como imagem + copia e cola); sem cobrança, só o texto
        # com o caminho para renovar na área do cliente.
        charge = _pending_renewal_charge(s, panel)
        plan = s.get(Plan, charge.plan_id) if charge else None
        text = render_template(
            marco, _context(account, panel, payment=charge, plan=plan,
                            dias=dias))
        if charge and charge.pix_qr_base64:
            messages = [("image", (charge.pix_qr_base64, text))]
            if charge.pix_qr_code:
                messages.append(("text", _pix_copy_text(
                    charge.pix_qr_code, charge.amount_cents,
                    plan.name if plan else "")))
            return messages
        if charge and charge.pix_qr_code:
            text += "\n\n" + _pix_copy_text(
                charge.pix_qr_code, charge.amount_cents,
                plan.name if plan else "")
        return [("text", text)]

    raise _Skip(f"marco desconhecido '{marco}'; mensagem não enviada")


def _pix_copy_text(qr_code, amount_cents, plan_name) -> str:
    label = _fmt_money(amount_cents)
    if plan_name:
        label += f" — {plan_name}"
    return (f"Pix copia e cola ({label}):\n\n{qr_code}\n\n"
            f"Após pagar, aguarde a confirmação automática. "
            f"Você também pode acompanhar na área do cliente: "
            f"{_client_area_url()}")


def _pending_renewal_charge(s, panel):
    """Cobrança Pix de renovação já gerada, pendente e ainda válida
    para este painel (para anexar o QR ao aviso de vencimento)."""
    rows = (s.query(Payment)
            .filter_by(panel_id=panel.id, kind="renewal",
                       status="pending")
            .order_by(Payment.id.desc()).all())
    for row in rows:
        if row.pix_qr_code and row.pix_expires_at \
                and row.pix_expires_at > utcnow_dt():
            return row
    return None


def _build_pix_messages(s, msg: MessageLog, account, panel) -> list:
    try:
        payload = json.loads(msg.payload or "{}")
    except Exception:
        payload = {}
    payment = s.get(Payment, msg.payment_id) if msg.payment_id else None
    if payment is not None:
        if payment.status == "paid":
            raise _Skip("pedido já pago; cobrança não enviada")
        if payment.status == "cancelled":
            raise _Skip("pedido cancelado; cobrança não enviada")
        # Payload pode estar velho se a cobrança foi regenerada depois
        # do enfileiramento: vale sempre a cobrança atual do pedido.
        if payment.pix_qr_code:
            payload = {**payload,
                       "pix_qr_code": payment.pix_qr_code,
                       "pix_qr_base64": payment.pix_qr_base64,
                       "amount_cents": payment.amount_cents,
                       "pix_expires_at": payment.pix_expires_at
                       .isoformat(timespec="seconds")
                       if payment.pix_expires_at else None}
            plan = s.get(Plan, payment.plan_id)
            if plan:
                payload["plan_name"] = plan.name
            payload["kind"] = payment.kind
    expires_at = None
    if payload.get("pix_expires_at"):
        try:
            expires_at = datetime.fromisoformat(
                str(payload["pix_expires_at"]).replace("Z", "+00:00"))
            if expires_at.tzinfo is not None:
                expires_at = expires_at.astimezone(
                    timezone.utc).replace(tzinfo=None)
        except ValueError:
            expires_at = None
    if expires_at and expires_at <= utcnow_dt():
        raise _Skip("cobrança Pix vencida; QR não enviado "
                    "(gere um novo Pix na área do cliente)")
    qr_code = payload.get("pix_qr_code") or ""
    qr_base64 = payload.get("pix_qr_base64") or ""
    if not qr_code and not qr_base64:
        raise ValueError("Cobrança Pix sem QR Code/copia e cola.")
    plan = s.get(Plan, payment.plan_id) if payment else None
    summary = render_template(
        "pix_charge",
        _context(account, panel, payment=payment, plan=plan,
                 payload=payload))
    if expires_at:
        summary += f"\nVálido até {_fmt_datetime(expires_at)}."
    messages = []
    if qr_base64:
        messages.append(("image", (qr_base64, summary)))
    if qr_code:
        text = _pix_copy_text(qr_code, payload.get("amount_cents"),
                              payload.get("plan_name") or "")
        if not qr_base64:
            text = summary + "\n\n" + text
        messages.append(("text", text))
    return messages


# ---------------- processador da fila ----------------
def _retry_wait(attempts: int) -> timedelta:
    """Espera antes de repetir uma falha: 2, 4, 8, 16... min (teto 1 h)."""
    return timedelta(minutes=min(60, 2 ** max(1, attempts)))


def _candidates(s, now, limit, message_id=None):
    stale = now - timedelta(minutes=STALE_SENDING_MINUTES)
    query = (s.query(MessageLog)
             .filter(MessageLog.channel == "whatsapp",
                     or_(MessageLog.status == "queued",
                         MessageLog.status == "failed",
                         MessageLog.status == "sending")))
    if message_id is not None:
        query = query.filter(MessageLog.id == message_id)
    rows = query.order_by(MessageLog.id).limit(limit * 4).all()
    out = []
    for row in rows:
        attempts = row.attempts or 0
        if row.status == "queued":
            out.append(row)
        elif row.status == "sending":
            if row.last_attempt_at and row.last_attempt_at <= stale \
                    and attempts < MAX_ATTEMPTS:
                out.append(row)
        elif row.status == "failed":
            if attempts >= MAX_ATTEMPTS:
                continue
            last = row.last_attempt_at
            if last is None or last + _retry_wait(attempts) <= now:
                out.append(row)
        if len(out) >= limit:
            break
    return out


def _claim(msg_id, old_status, old_attempts, now) -> bool:
    """Reivindica a mensagem com UPDATE condicional: só um worker
    ganha (status+attempts precisam continuar os mesmos)."""
    with models.session() as s:
        updated = (s.query(MessageLog)
                   .filter(MessageLog.id == msg_id,
                           MessageLog.status == old_status,
                           or_(MessageLog.attempts == old_attempts,
                               MessageLog.attempts.is_(None)
                               if old_attempts == 0 else
                               MessageLog.attempts == -1))
                   .update({"status": "sending",
                            "attempts": old_attempts + 1,
                            "last_attempt_at": now},
                           synchronize_session=False))
        s.commit()
        return updated == 1


def _finish(msg_id, status, error=""):
    with models.session() as s:
        row = s.get(MessageLog, msg_id)
        if not row:
            return
        row.status = status
        row.last_error = (error or "")[:500]
        if status == "sent":
            row.sent_at = utcnow_dt()
            if row.marco == "standalone_panel_created":
                # Não reter a senha temporária depois da entrega.
                row.payload = ""
        if status == "skipped":
            row.detail = ((row.detail or "") +
                          f" [{error}]").strip()[:500] if error \
                else row.detail
        s.commit()


def _send_one(cfg, msg_id, sleep=time.sleep) -> str:
    """Envia uma mensagem já reivindicada. Devolve o status final."""
    with models.session() as s:
        msg = s.get(MessageLog, msg_id)
        if not msg:
            return "skipped"
        account = s.get(Account, msg.account_id) if msg.account_id \
            else None
        destination = services.normalize_whatsapp(
            msg.destination or (account.whatsapp if account else ""))
        try:
            sends = _build_messages(s, msg)
        except _Skip as exc:
            _finish(msg_id, "skipped", str(exc))
            return "skipped"
        except ValueError as exc:
            _finish(msg_id, "failed", str(exc))
            return "failed"
    if not services.valid_whatsapp(destination):
        _finish(msg_id, "failed",
                "Número de WhatsApp do destinatário inválido.")
        return "failed"
    try:
        for index, (kind, content) in enumerate(sends):
            if index and cfg.get("delay_seconds"):
                sleep(cfg["delay_seconds"])  # intervalo anti-bloqueio
            if kind == "image":
                image_base64, caption = content
                evolution.send_image(cfg["url"], cfg["instance"],
                                     cfg["api_key"], destination,
                                     image_base64, caption=caption,
                                     file_name="pix-alpsync.png")
            else:
                evolution.send_text(cfg["url"], cfg["instance"],
                                    cfg["api_key"], destination, content)
    except evolution.EvolutionError as exc:
        _finish(msg_id, "failed", str(exc))
        return "failed"
    except Exception:
        # Nunca vaza detalhe interno (nem a API key) para o registro.
        _finish(msg_id, "failed",
                "Erro inesperado ao enviar pela Evolution API.")
        return "failed"
    _finish(msg_id, "sent")
    return "sent"


def process_queue(limit: int = BATCH_LIMIT, sleep=time.sleep,
                  message_id=None) -> dict:
    """Envia as mensagens WhatsApp pendentes (mais antigas primeiro).

    Sem Evolution configurada (ou envio pausado no admin), não faz
    nada: tudo fica `queued`. Respeita o intervalo entre envios e o
    teto diário configurados. Nunca levanta exceção para o
    agendador — falha de WhatsApp não quebra compra/renovação."""
    result = {"configured": False, "sent": 0, "failed": 0,
              "skipped": 0}
    try:
        cfg = evolution_config()
        if not evolution_configured(cfg) or not cfg["enabled"]:
            return result
        result["configured"] = True
        if cfg["daily_limit"]:
            remaining = cfg["daily_limit"] - _sent_today_count()
            if remaining <= 0:
                result["daily_limit_reached"] = True
                return result
            limit = min(limit, remaining)
        now = utcnow_dt()
        with models.session() as s:
            candidates = [(row.id, row.status, row.attempts or 0)
                          for row in _candidates(
                              s, now, limit, message_id=message_id)]
        deadline = time.monotonic() + TIME_BUDGET_SECONDS
        sent_any = False
        for msg_id, old_status, old_attempts in candidates:
            if time.monotonic() > deadline:
                break  # resto fica para a próxima verificação
            try:
                if not _claim(msg_id, old_status, old_attempts, now):
                    continue  # outro worker pegou / já foi enviada
                if sent_any and cfg["delay_seconds"]:
                    sleep(cfg["delay_seconds"])
                status = _send_one(cfg, msg_id, sleep=sleep)
                sent_any = True
                if status in result:
                    result[status] += 1
            except Exception:
                continue
    except Exception:
        pass
    return result
