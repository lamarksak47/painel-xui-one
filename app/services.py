"""Regras comerciais do SaaS: contas, planos, compra/renovação,
ativação de painel, vencimento/bloqueio, configurações e mensagens.

Fase 1: o pagamento é registrado e confirmado manualmente no admin
(provider='manual'). A confirmação é idempotente — confirmar duas
vezes não cria dois painéis nem estende o prazo duas vezes — porque
na fase 2 o webhook do Mercado Pago vai chamar a mesma função.
"""
import json
import re
import secrets
from datetime import timedelta

from sqlalchemy.exc import IntegrityError

from . import config, models
from .models import (Account, AccountSession, AccountToken, AdminSession,
                     AdminToken, AdminUser, AuditLog, MessageLog, Panel,
                     PanelRecoveryCode, PanelSession, PanelUser, Payment,
                     Plan, ReferralDiscount, SystemSetting)
from .security import (blind_index, check_password, decrypt_secret,
                       encrypt_secret, hash_password, token_hash)
from .tenant_db import TenantDB, utcnow_dt

_CODE_ALPHABET = "abcdefghjkmnpqrstuvwxyz23456789"  # sem caracteres confusos


class ServiceError(ValueError):
    pass


# ---------------- validação ----------------
def valid_email(email: str) -> bool:
    return bool(re.match(r"^[^@\s]+@[^@\s]+\.[^@\s]+$", email or ""))


def valid_cpf(cpf: str) -> bool:
    digits = re.sub(r"\D", "", cpf or "")
    if len(digits) != 11 or digits == digits[0] * 11:
        return False
    for size in (9, 10):
        total = sum(int(digits[i]) * (size + 1 - i) for i in range(size))
        check = (total * 10) % 11
        if check == 10:
            check = 0
        if check != int(digits[size]):
            return False
    return True


def normalize_whatsapp(value: str) -> str:
    digits = re.sub(r"\D", "", value or "")
    if len(digits) in (10, 11):  # DDD + número, sem código do país
        digits = "55" + digits
    return digits


def valid_whatsapp(value: str) -> bool:
    return 12 <= len(normalize_whatsapp(value)) <= 13


def valid_br_whatsapp(value: str) -> bool:
    """DDD brasileiro + número (celular de 9 dígitos ou fixo de 8)."""
    digits = normalize_whatsapp(value)
    if len(digits) not in (12, 13) or not digits.startswith("55"):
        return False
    ddd, subscriber = digits[2:4], digits[4:]
    if not (11 <= int(ddd) <= 99 and ddd[1] != "0"):
        return False
    if len(subscriber) == 9:
        return subscriber.startswith("9")
    return subscriber[0] in "2345"


def format_whatsapp(value: str) -> str:
    digits = normalize_whatsapp(value)
    if len(digits) == 13:
        return f"+55 ({digits[2:4]}) {digits[4:9]}-{digits[9:]}"
    if len(digits) == 12:
        return f"+55 ({digits[2:4]}) {digits[4:8]}-{digits[8:]}"
    return digits


# ---------------- indicação entre clientes ----------------
# Regra: cada cliente tem um link pessoal; quem se cadastra por ele
# fica vinculado ao indicador e, na primeira compra paga, gera 1
# desconto (porcentagem configurável no admin, padrão 10%) para a
# próxima renovação do indicador. A porcentagem é fotografada no
# desconto quando ele é gerado: mudar a configuração depois não
# altera desconto já ganho.
REFERRAL_DEFAULT_PERCENT = 10


def referral_percent() -> int:
    raw = get_plain_setting("referral_percent")
    try:
        percent = int(float(raw))
    except (TypeError, ValueError):
        return REFERRAL_DEFAULT_PERCENT
    return percent if 1 <= percent <= 90 else REFERRAL_DEFAULT_PERCENT


def set_referral_percent(actor, percent) -> dict:
    try:
        percent = int(percent)
    except (TypeError, ValueError):
        raise ServiceError("Informe a porcentagem do desconto.")
    if not 1 <= percent <= 90:
        raise ServiceError(
            "A porcentagem precisa ficar entre 1% e 90%.")
    save_system_settings({"referral_percent": str(percent)})
    with models.session() as s:
        s.add(AuditLog(
            actor=actor, action="referral.percent_set",
            detail=f"desconto de indicação definido para {percent}% "
                   "(vale para descontos gerados a partir de agora)"))
        s.commit()
    return {"ok": True, "percent": percent,
            "message": f"Desconto de indicação de {percent}% salvo. "
                       "Vale para os descontos gerados a partir de "
                       "agora; os já ganhos mantêm a porcentagem "
                       "original."}


def _generate_referral_code(s) -> str:
    for _ in range(100):
        code = "".join(secrets.choice(_CODE_ALPHABET) for _ in range(8))
        if not s.query(Account).filter_by(referral_code=code).first():
            return code
    raise ServiceError("Não foi possível gerar o código de indicação.")


def ensure_referral_code(s, account: Account) -> str:
    """Código pessoal de indicação; contas antigas ganham na
    primeira vez que a área do cliente pede. Quem chama faz commit."""
    if not account.referral_code:
        account.referral_code = _generate_referral_code(s)
        s.flush()
    return account.referral_code


def referral_link(code: str) -> str:
    return f"{config.PUBLIC_BASE_URL}/?ref={code}"


def _referrer_for_code(s, code, email, cpf_digits):
    """Quem indicou, pelo código do link. Código inválido é ignorado
    (não trava o cadastro) e autoindicação não vale: mesmo e-mail
    ou CPF do indicador não gera vínculo nem desconto."""
    code = (code or "").strip().lower()
    if not code:
        return None
    referrer = s.query(Account).filter_by(referral_code=code).first()
    if not referrer or referrer.status == "blocked":
        return None
    if referrer.email == email or referrer.cpf == cpf_digits:
        return None
    return referrer


# ---------------- contas ----------------
def create_account(name, email, cpf, whatsapp, password,
                   referral_code=None) -> Account:
    name = (name or "").strip()
    email = (email or "").strip().lower()
    cpf_digits = re.sub(r"\D", "", cpf or "")
    if len(name) < 3:
        raise ServiceError("Informe o nome completo.")
    if not valid_email(email):
        raise ServiceError("E-mail inválido.")
    if not valid_cpf(cpf_digits):
        raise ServiceError("CPF inválido.")
    if not valid_whatsapp(whatsapp):
        raise ServiceError("WhatsApp inválido. Use DDD + número.")
    if len(password or "") < 8:
        raise ServiceError("A senha precisa ter pelo menos 8 caracteres.")
    with models.session() as s:
        if s.query(Account).filter_by(email_bidx=blind_index(email, 'email')).first():
            raise ServiceError("Já existe uma conta com esse e-mail.")
        if s.query(Account).filter_by(cpf_bidx=blind_index(cpf_digits, 'cpf')).first():
            raise ServiceError("Já existe uma conta com esse CPF.")
        referrer = _referrer_for_code(s, referral_code, email,
                                      cpf_digits)
        acc = Account(name=name, email=email, cpf=cpf_digits,
                      whatsapp=normalize_whatsapp(whatsapp),
                      password_hash=hash_password(password),
                      referral_code=_generate_referral_code(s),
                      referred_by_account_id=referrer.id
                      if referrer else None)
        s.add(acc)
        s.flush()
        if referrer:
            s.add(AuditLog(
                actor="account", action="referral.registered",
                detail=f"conta {acc.id} cadastrada pelo link de "
                       f"indicação da conta {referrer.id}"))
        # Confirmação por e-mail enfileirada na mesma transação. Não
        # bloqueia login/compra: só marca a conta ao clicar no link
        # (a especificação pede a confirmação, sem travar o acesso).
        queue_account_token_email(s, acc, "confirm_email")
        s.commit()
        s.refresh(acc)
        return acc


def _mask_cpf(cpf: str) -> str:
    digits = re.sub(r"\D", "", cpf or "")
    return f"***.***.***-{digits[-2:]}" if len(digits) == 11 else "***"


def update_account_admin(actor, account_id, name, email, cpf,
                         whatsapp) -> dict:
    """Edita cliente pelo admin (nome, e-mail, CPF, WhatsApp).

    Mesmas validações do cadastro; e-mail e CPF únicos entre as
    outras contas. Senha nunca é mostrada nem trocada por aqui.
    Trocar o e-mail desmarca a confirmação (o novo endereço ainda
    não foi confirmado). Auditoria registra o que mudou, com o
    CPF mascarado."""
    name = (name or "").strip()
    email = (email or "").strip().lower()
    cpf_digits = re.sub(r"\D", "", cpf or "")
    if len(name) < 3:
        raise ServiceError("Informe o nome completo.")
    if not valid_email(email):
        raise ServiceError("E-mail inválido.")
    if not valid_cpf(cpf_digits):
        raise ServiceError("CPF inválido.")
    if not valid_whatsapp(whatsapp):
        raise ServiceError("WhatsApp inválido. Use DDD + número.")
    whatsapp = normalize_whatsapp(whatsapp)
    with models.session() as s:
        acc = s.get(Account, account_id)
        if not acc:
            raise ServiceError("Cliente não encontrado.")
        if (s.query(Account)
                .filter(Account.email_bidx == blind_index(email, 'email'), Account.id != acc.id)
                .first()):
            raise ServiceError("Já existe uma conta com esse e-mail.")
        if (s.query(Account)
                .filter(Account.cpf_bidx == blind_index(cpf_digits, 'cpf'), Account.id != acc.id)
                .first()):
            raise ServiceError("Já existe uma conta com esse CPF.")
        changes = []
        if acc.name != name:
            changes.append("nome alterado")
            acc.name = name
        if acc.email != email:
            changes.append("e-mail alterado")
            acc.email = email
            acc.email_confirmed = False
        if acc.cpf != cpf_digits:
            changes.append(
                f"CPF {_mask_cpf(acc.cpf)}→{_mask_cpf(cpf_digits)}")
            acc.cpf = cpf_digits
        if acc.whatsapp != whatsapp:
            changes.append("WhatsApp alterado")
            acc.whatsapp = whatsapp
        if changes:
            s.add(AuditLog(
                actor=actor, action="account.update",
                detail=f"cliente #{acc.id}: "
                       + "; ".join(changes)))
        s.commit()
        s.refresh(acc)
        return {"id": acc.id, "name": acc.name, "email": acc.email,
                "cpf": acc.cpf, "whatsapp": acc.whatsapp,
                "email_confirmed": bool(acc.email_confirmed),
                "created_at": acc.created_at.isoformat(
                    timespec="seconds"),
                "changed": bool(changes)}


def delete_account_admin(actor, account_id) -> dict:
    """Exclui cliente pelo admin, sem apagar painel junto.

    Comportamento seguro: os painéis vinculados são DESVINCULADOS
    e continuam no sistema como avulsos (mesmo endereço, mesmas
    configurações e vencimento) — painel ativo nunca some junto
    com a conta. Pagamentos e mensagens ficam como histórico,
    desvinculados da conta; mensagens ainda na fila são marcadas
    como não enviadas. Sessões, tokens e códigos de recuperação
    da conta são apagados. A conta com o e-mail do administrador
    é protegida e não pode ser excluída por aqui."""
    with models.session() as s:
        acc = s.get(Account, account_id)
        if not acc:
            raise ServiceError("Cliente não encontrado.")
        admin_emails = {
            (row.email or "").strip().lower()
            for row in s.query(AdminUser).all() if row.email}
        if config.ADMIN_EMAIL:
            admin_emails.add(config.ADMIN_EMAIL.strip().lower())
        if acc.email.strip().lower() in admin_emails:
            raise ServiceError(
                "Esta é a conta do administrador e não pode ser "
                "excluída por aqui.")
        panels = (s.query(Panel).filter_by(account_id=acc.id)
                  .order_by(Panel.id).all())
        panel_codes = [p.code for p in panels]
        for panel in panels:
            panel.account_id = None
        payments = s.query(Payment).filter_by(account_id=acc.id).all()
        for payment in payments:
            payment.account_id = None
        messages = (s.query(MessageLog)
                    .filter_by(account_id=acc.id).all())
        for message in messages:
            if message.status == "queued":
                message.status = "skipped"
                message.detail = (message.detail or "") + (
                    " Conta excluída pelo admin; envio cancelado.")
            message.account_id = None
        # Indicações: quem foi indicado por ele perde o vínculo;
        # descontos dele somem (liberando cobranças reservadas) e
        # desconto gerado por ele como indicado fica como histórico
        # desvinculado, sem quebrar a conta do indicador.
        (s.query(Account)
         .filter_by(referred_by_account_id=acc.id)
         .update({"referred_by_account_id": None},
                 synchronize_session=False))
        for discount in (s.query(ReferralDiscount)
                         .filter_by(referrer_account_id=acc.id).all()):
            if discount.status == "reserved":
                # Cobrança já emitida com desconto: o desconto fica
                # desvinculado para não mudar o valor do Pix aberto.
                discount.referrer_account_id = None
            else:
                s.delete(discount)
        (s.query(ReferralDiscount)
         .filter_by(referred_account_id=acc.id)
         .update({"referred_account_id": None},
                 synchronize_session=False))
        s.query(PanelRecoveryCode).filter_by(
            account_id=acc.id).delete()
        s.query(AccountToken).filter_by(account_id=acc.id).delete()
        s.query(AccountSession).filter_by(account_id=acc.id).delete()
        detail = (f"cliente #{acc.id} "
                  f"excluído; {len(panel_codes)} painel(is) "
                  f"desvinculado(s) e mantido(s) no sistema"
                  + (f": {', '.join(panel_codes)}" if panel_codes
                     else "")
                  + f"; {len(payments)} pagamento(s) mantido(s) "
                    "como histórico")
        s.add(AuditLog(actor=actor, action="account.delete",
                       detail=detail))
        s.delete(acc)
        s.commit()
        return {"ok": True, "panels_unlinked": len(panel_codes),
                "panel_codes": panel_codes,
                "payments_kept": len(payments)}


# ---------------- tokens de conta (e-mail) ----------------
_TOKEN_MARCOS = {"confirm_email": "account_confirmation",
                 "reset_password": "password_reset"}
_TOKEN_DETAILS = {
    "confirm_email": "Confirmação de conta por e-mail.",
    "reset_password": "Redefinição de senha da conta por e-mail.",
}


def queue_account_token_email(s, account: Account, purpose: str):
    """Cria o token (ainda sem hash — ele nasce no envio) e enfileira
    o e-mail. Pedidos anteriores do mesmo tipo são revogados, então
    só o link mais recente vale. Quem chama faz o commit."""
    marco = _TOKEN_MARCOS[purpose]
    now = utcnow_dt()
    (s.query(AccountToken)
     .filter_by(account_id=account.id, purpose=purpose)
     .filter(AccountToken.used_at.is_(None),
             AccountToken.revoked_at.is_(None))
     .update({"revoked_at": now}, synchronize_session=False))
    # E-mails antigos ainda na fila do mesmo tipo não devem sair com
    # um link já revogado.
    (s.query(MessageLog)
     .filter_by(account_id=account.id, channel="email", marco=marco)
     .filter(MessageLog.status.in_(("queued", "failed")))
     .update({"status": "skipped",
              "detail": "Substituído por um pedido mais recente."},
             synchronize_session=False))
    token = AccountToken(account_id=account.id, purpose=purpose)
    s.add(token)
    s.flush()
    s.add(MessageLog(
        account_id=account.id, panel_id=None, channel="email",
        marco=marco, expires_on=f"t{token.id}"[:10],
        destination=account.email, detail=_TOKEN_DETAILS[purpose],
        payload=json.dumps({"token_id": token.id})))
    return token


def _recent_token_request(s, account_id: int, purpose: str) -> bool:
    """Anti-spam simples: um pedido por minuto por conta/tipo."""
    last = (s.query(AccountToken)
            .filter_by(account_id=account_id, purpose=purpose)
            .order_by(AccountToken.id.desc()).first())
    return bool(last and last.created_at
                and last.created_at > utcnow_dt() - timedelta(seconds=60)
                and last.used_at is None and last.revoked_at is None)


def resend_account_confirmation(account_id: int) -> dict:
    with models.session() as s:
        account = s.get(Account, account_id)
        if not account:
            raise ServiceError("Conta não encontrada.")
        if account.email_confirmed:
            return {"ok": True, "already_confirmed": True,
                    "message": "Seu e-mail já está confirmado."}
        if _recent_token_request(s, account.id, "confirm_email"):
            return {"ok": True, "already_confirmed": False,
                    "message": "O e-mail de confirmação já foi enviado "
                               "há pouco. Confira sua caixa de entrada "
                               "e o spam."}
        queue_account_token_email(s, account, "confirm_email")
        s.commit()
        return {"ok": True, "already_confirmed": False,
                "message": "E-mail de confirmação enviado. Confira sua "
                           "caixa de entrada e o spam."}


def request_password_reset(email: str) -> dict:
    """'Esqueci minha senha': resposta sempre genérica, exista a conta
    ou não, para não revelar quais e-mails têm cadastro."""
    email = (email or "").strip().lower()
    with models.session() as s:
        account = s.query(Account).filter_by(email_bidx=blind_index(email, 'email')).first() \
            if valid_email(email) else None
        if account and account.status != "blocked" \
                and not _recent_token_request(s, account.id,
                                              "reset_password"):
            queue_account_token_email(s, account, "reset_password")
            s.commit()
    return {"ok": True,
            "message": "Se houver uma conta com esse e-mail, enviamos "
                       "um link para redefinir a senha. Confira sua "
                       "caixa de entrada e o spam."}


def _consume_account_token(s, raw_token: str, purpose: str) -> AccountToken:
    token = (s.query(AccountToken)
             .filter_by(token_hash=token_hash((raw_token or "").strip()),
                        purpose=purpose).first())
    if not token or token.used_at is not None \
            or token.revoked_at is not None:
        raise ServiceError(
            "Link inválido ou já utilizado. Peça um novo link.")
    if not token.expires_at or token.expires_at <= utcnow_dt():
        raise ServiceError(
            "Link vencido. Peça um novo link para continuar.")
    token.used_at = utcnow_dt()
    return token


def confirm_account_email(raw_token: str) -> dict:
    with models.session() as s:
        token = _consume_account_token(s, raw_token, "confirm_email")
        account = s.get(Account, token.account_id)
        if not account:
            raise ServiceError("Conta não encontrada.")
        account.email_confirmed = True
        s.add(AuditLog(actor="account", action="account.email_confirmed",
                       detail=f"conta {account.id}"))
        s.commit()
        return {"ok": True, "email_confirmed": True,
                "message": "E-mail confirmado. Obrigado!"}


def reset_account_password(raw_token: str, password: str) -> dict:
    if len(password or "") < 8:
        raise ServiceError("A senha precisa ter pelo menos 8 caracteres.")
    with models.session() as s:
        token = _consume_account_token(s, raw_token, "reset_password")
        account = s.get(Account, token.account_id)
        if not account:
            raise ServiceError("Conta não encontrada.")
        account.password_hash = hash_password(password)
        # Trocar a senha derruba as sessões abertas da conta e revoga
        # qualquer outro link de redefinição pendente.
        (s.query(AccountSession)
         .filter_by(account_id=account.id)
         .delete(synchronize_session=False))
        (s.query(AccountToken)
         .filter_by(account_id=account.id, purpose="reset_password")
         .filter(AccountToken.used_at.is_(None),
                 AccountToken.revoked_at.is_(None))
         .update({"revoked_at": utcnow_dt()},
                 synchronize_session=False))
        s.add(AuditLog(actor="account", action="account.password_reset",
                       detail=f"conta {account.id}"))
        s.commit()
        return {"ok": True,
                "message": "Senha redefinida. Entre com a nova senha."}


# ---------------- recuperação da senha do painel ----------------
# Cliente esqueceu a senha do sincronizador: pede na tela de login
# do painel, recebe um código de 6 dígitos no e-mail da conta dona
# do painel e digita o código + a senha nova na mesma tela. O
# código nasce no envio do e-mail (fila guarda só o id da linha,
# igual aos tokens) e fica gravado só como hash PBKDF2.
PANEL_RECOVERY_CODE_MINUTES = 20
PANEL_RECOVERY_MAX_ATTEMPTS = 5
PANEL_RECOVERY_REQUEST_INTERVAL_SECONDS = 60
PANEL_RECOVERY_GENERIC_MESSAGE = (
    "Se o e-mail for o do dono deste painel, enviamos um código "
    "de 6 dígitos para ele. Confira sua caixa de entrada e o spam.")


def request_panel_password_recovery(panel_id: int, email: str) -> dict:
    """Pedido de código: resposta sempre genérica. Só envia se o
    e-mail digitado for o da conta dona do painel; painel sem dono
    (ex.: painel do dono do sistema) não envia nada."""
    email = (email or "").strip().lower()
    with models.session() as s:
        panel = s.get(Panel, panel_id) if panel_id else None
        account = s.get(Account, panel.account_id) \
            if panel and panel.account_id else None
        if panel and account and account.status != "blocked" \
                and valid_email(email) and email == account.email:
            last = (s.query(PanelRecoveryCode)
                    .filter_by(panel_id=panel.id)
                    .order_by(PanelRecoveryCode.id.desc()).first())
            recent = bool(
                last and last.created_at
                and last.created_at > utcnow_dt() - timedelta(
                    seconds=PANEL_RECOVERY_REQUEST_INTERVAL_SECONDS))
            if not recent:
                now = utcnow_dt()
                # Pedido novo invalida o código anterior e os
                # e-mails dele ainda na fila.
                (s.query(PanelRecoveryCode)
                 .filter_by(panel_id=panel.id)
                 .filter(PanelRecoveryCode.used_at.is_(None),
                         PanelRecoveryCode.revoked_at.is_(None))
                 .update({"revoked_at": now},
                         synchronize_session=False))
                (s.query(MessageLog)
                 .filter_by(panel_id=panel.id, channel="email",
                            marco="panel_password_recovery")
                 .filter(MessageLog.status.in_(("queued", "failed")))
                 .update({"status": "skipped",
                          "detail": "Substituído por um pedido mais "
                                    "recente."},
                         synchronize_session=False))
                row = PanelRecoveryCode(panel_id=panel.id,
                                        account_id=account.id)
                s.add(row)
                s.flush()
                s.add(MessageLog(
                    account_id=account.id, panel_id=panel.id,
                    channel="email", marco="panel_password_recovery",
                    expires_on=f"r{row.id}"[:10],
                    destination=account.email,
                    detail="Código de recuperação da senha do painel.",
                    payload=json.dumps({"panel_recovery_id": row.id})))
                s.add(AuditLog(
                    actor="panel",
                    action="panel.password_recovery_requested",
                    detail=f"painel {panel.code}"))
                s.commit()
    return {"ok": True, "message": PANEL_RECOVERY_GENERIC_MESSAGE}


def reset_panel_password_with_code(panel_id: int, code: str,
                                   password: str,
                                   password_confirm: str = "") -> dict:
    """Confere o código e troca a senha do painel, derrubando as
    sessões abertas dele. Erros em pt-BR, sem trocar nada."""
    if len(password or "") < 8:
        raise ServiceError(
            "A senha precisa ter pelo menos 8 caracteres.")
    if password_confirm and password != password_confirm:
        raise ServiceError("A confirmação da senha não confere.")
    digits = re.sub(r"\D", "", code or "")
    if len(digits) != 6:
        raise ServiceError(
            "Digite o código de 6 dígitos recebido por e-mail.")
    with models.session() as s:
        panel = s.get(Panel, panel_id) if panel_id else None
        if not panel:
            raise ServiceError("Painel não encontrado.")
        row = (s.query(PanelRecoveryCode)
               .filter_by(panel_id=panel.id)
               .filter(PanelRecoveryCode.used_at.is_(None),
                       PanelRecoveryCode.revoked_at.is_(None))
               .order_by(PanelRecoveryCode.id.desc()).first())
        if not row:
            raise ServiceError(
                "Código inválido ou já utilizado. Peça um novo "
                "código.")
        if not row.code_hash or not row.expires_at:
            raise ServiceError(
                "O código ainda não foi enviado. Confira seu "
                "e-mail em alguns instantes ou peça um novo código.")
        if row.expires_at <= utcnow_dt():
            raise ServiceError(
                "Código vencido. Peça um novo código para "
                "continuar.")
        if (row.attempts or 0) >= PANEL_RECOVERY_MAX_ATTEMPTS:
            row.revoked_at = utcnow_dt()
            s.commit()
            raise ServiceError(
                "Muitas tentativas com código errado. Peça um "
                "novo código.")
        if not check_password(f"{panel.id}:{digits}", row.code_hash):
            row.attempts = (row.attempts or 0) + 1
            exhausted = row.attempts >= PANEL_RECOVERY_MAX_ATTEMPTS
            if exhausted:
                row.revoked_at = utcnow_dt()
            s.add(AuditLog(
                actor="panel",
                action="panel.password_recovery_failed",
                detail=f"painel {panel.code}"))
            s.commit()
            raise ServiceError(
                "Muitas tentativas com código errado. Peça um "
                "novo código." if exhausted else
                "Código incorreto. Confira o e-mail e tente de "
                "novo.")
        now = utcnow_dt()
        row.used_at = now
        # Troca a senha do usuário do painel (o "admin"; em painel
        # importado sem esse usuário, o usuário existente mais
        # antigo). Sem nenhum usuário, cria o "admin".
        users = (s.query(PanelUser).filter_by(panel_id=panel.id)
                 .order_by(PanelUser.id).all())
        target = next((u for u in users if u.username == "admin"),
                      users[0] if users else None)
        if target is None:
            target = PanelUser(panel_id=panel.id, username="admin",
                               password_hash=hash_password(password))
            s.add(target)
        else:
            target.password_hash = hash_password(password)
        # Derruba as sessões abertas do painel e invalida qualquer
        # outro código pendente.
        (s.query(PanelSession).filter_by(panel_id=panel.id)
         .delete(synchronize_session=False))
        (s.query(PanelRecoveryCode)
         .filter_by(panel_id=panel.id)
         .filter(PanelRecoveryCode.id != row.id,
                 PanelRecoveryCode.used_at.is_(None),
                 PanelRecoveryCode.revoked_at.is_(None))
         .update({"revoked_at": now}, synchronize_session=False))
        s.add(AuditLog(actor="panel",
                       action="panel.password_recovery_reset",
                       detail=f"painel {panel.code}"))
        s.commit()
    return {"ok": True,
            "message": "Senha do painel trocada. Entre com a nova "
                       "senha."}


# ---------------- planos ----------------
def plan_dict(p: Plan) -> dict:
    return {"id": p.id, "name": p.name, "price_cents": p.price_cents,
            "price": p.price_cents / 100, "period_days": p.period_days,
            "active": bool(p.active), "sort_order": p.sort_order}


def active_plans():
    with models.session() as s:
        rows = (s.query(Plan).filter_by(active=True)
                .order_by(Plan.sort_order, Plan.price_cents).all())
        return [plan_dict(p) for p in rows]


# ---------------- painéis ----------------
def panel_effective_status(panel: Panel) -> str:
    if panel.status == "blocked":
        return "blocked"
    now = utcnow_dt()
    if panel.expires_at <= now:
        return "expired"
    if panel.expires_at - now <= timedelta(days=5):
        return "expiring"
    return "active"


def panel_is_usable(panel: Panel) -> bool:
    return panel.status != "blocked" and panel.expires_at > utcnow_dt()


def panel_url(code: str) -> str:
    return f"https://{code}.{config.DOMAIN}"


def panel_dict(s, panel: Panel) -> dict:
    plan = s.get(Plan, panel.plan_id) if panel.plan_id else None
    account = s.get(Account, panel.account_id) if panel.account_id else None
    return {"id": panel.id, "code": panel.code, "url": panel_url(panel.code),
            "account_id": panel.account_id,
            "account_name": account.name if account else "",
            "account_email": account.email if account else "",
            "plan_id": panel.plan_id,
            "plan_name": plan.name if plan else "",
            "status": panel_effective_status(panel),
            "expires_at": panel.expires_at.isoformat(timespec="seconds"),
            "created_at": panel.created_at.isoformat(timespec="seconds"),
            "reset_count": int(panel.reset_count or 0),
            "reset_limit": int(panel.reset_limit or 5)}


def generate_panel_code(s) -> str:
    for _ in range(100):
        code = "".join(secrets.choice(_CODE_ALPHABET) for _ in range(10))
        if code in config.RESERVED_CODES:
            continue
        if not s.query(Panel).filter_by(code=code).first():
            return code
    raise ServiceError("Não foi possível gerar o código do painel.")


_PANEL_CODE_RE = re.compile(r"^[a-z0-9](?:[a-z0-9-]{1,30}[a-z0-9])$")


def create_standalone_panel(actor, account_id, code, expires_at,
                            whatsapp=None) -> dict:
    """Cria um painel avulso/promocional pelo admin.

    Não cria plano, venda nem pagamento: o acerto comercial é feito
    por fora. O painel nasce ativo, com vencimento definido, usuário
    'admin' e senha temporária devolvida somente nesta resposta.
    Com WhatsApp informado, os mesmos dados mostrados na tela são
    enfileirados para o cliente; falha de envio não desfaz o painel.
    """
    whatsapp_number = ""
    if whatsapp is not None and str(whatsapp).strip():
        if not valid_br_whatsapp(str(whatsapp)):
            raise ServiceError(
                "Telefone/WhatsApp inválido. Use DDD + número "
                "(ex.: (73) 99999-9999) ou deixe o campo em branco.")
        whatsapp_number = normalize_whatsapp(str(whatsapp))
    if not expires_at or expires_at <= utcnow_dt():
        raise ServiceError("Informe um vencimento no futuro.")
    code = (code or "").strip().lower()
    if code:
        if not _PANEL_CODE_RE.fullmatch(code):
            raise ServiceError(
                "Endereço inválido. Use de 3 a 32 caracteres, só "
                "letras minúsculas, números e hífen, sem começar ou "
                "terminar com hífen.")
        if code in config.RESERVED_CODES:
            raise ServiceError(
                "Este endereço é reservado do sistema e não pode ser "
                "usado por um painel.")
    with models.session() as s:
        account = s.get(Account, account_id) if account_id else None
        if account_id and not account:
            raise ServiceError("Cliente não encontrado.")
        if code and s.query(Panel).filter_by(code=code).first():
            raise ServiceError(
                "Este endereço já está em uso por outro painel.")
        panel = Panel(code=code or generate_panel_code(s),
                      account_id=account_id, plan_id=None,
                      status="active", expires_at=expires_at)
        s.add(panel)
        s.flush()
        temp_password = secrets.token_urlsafe(12)
        s.add(PanelUser(panel_id=panel.id, username="admin",
                        password_hash=hash_password(temp_password)))
        client_label = (f"{account.name} (#{account.id})" if account
                        else "sem cliente")
        audit_detail = (f"painel avulso {panel.code}; cliente "
                        f"{client_label}; vencimento "
                        f"{expires_at.date().isoformat()}")
        if whatsapp_number:
            audit_detail += ("; WhatsApp informado "
                             f"(final {whatsapp_number[-4:]})")
        s.add(AuditLog(actor=actor, action="panel.create_standalone",
                       detail=audit_detail))
        try:
            s.commit()
        except IntegrityError:
            s.rollback()
            raise ServiceError(
                "Este endereço já está em uso por outro painel.")
        panel_data = panel_dict(s, panel)
        panel_id = panel.id

    whatsapp_result = {"requested": bool(whatsapp_number),
                       "queued": False, "status": "not_requested",
                       "destination": (format_whatsapp(whatsapp_number)
                                       if whatsapp_number else ""),
                       "message_id": None, "message": ""}
    if whatsapp_number:
        text = (f"Painel AlpSync: {panel_data['url']}\n"
                "Usuário: admin\n"
                f"Senha temporária: {temp_password}\n"
                f"Vencimento: {expires_at.strftime('%d/%m/%Y')}")
        try:
            with models.session() as s:
                row = MessageLog(
                    account_id=account_id, panel_id=panel_id,
                    channel="whatsapp",
                    marco="standalone_panel_created",
                    expires_on=f"s{panel_id}"[:10],
                    destination=whatsapp_number,
                    detail=("Dados de criação do painel avulso para o "
                            "WhatsApp informado pelo admin."),
                    # O texto leva a senha temporária: só criptografado.
                    payload=json.dumps(
                        {"text_enc": encrypt_secret(
                            config.DATA_DIR, text)},
                        ensure_ascii=False))
                s.add(row)
                s.commit()
                whatsapp_result.update(
                    queued=True, status="queued", message_id=row.id,
                    message=("Mensagem enfileirada para o WhatsApp "
                             f"{whatsapp_result['destination']}."))
        except Exception:
            # Painel já criado: falha ao enfileirar nunca o desfaz.
            whatsapp_result.update(
                status="failed",
                message=("Painel criado, mas a mensagem não foi "
                         "enfileirada para o WhatsApp "
                         f"{whatsapp_result['destination']}. "
                         "Use os dados abaixo para enviar manualmente."))
    return {"ok": True, "panel": panel_data,
            "panel_username": "admin",
            "panel_temp_password": temp_password,
            "whatsapp": whatsapp_result}


# ---------------- compra / renovação ----------------
def create_purchase(account_id: int, plan_id: int) -> Payment:
    with models.session() as s:
        plan = s.get(Plan, plan_id)
        if not plan or not plan.active:
            raise ServiceError("Plano não encontrado ou inativo.")
        pay = Payment(account_id=account_id, plan_id=plan.id,
                      kind="purchase", amount_cents=plan.price_cents)
        s.add(pay)
        s.commit()
        s.refresh(pay)
        return pay


def _release_discount(s, payment: Payment, reason: str):
    """Devolve o desconto reservado numa cobrança que não foi paga
    (vencida, cancelada ou falhou). Quem chama faz o commit."""
    if not payment.referral_discount_id:
        return
    discount = s.get(ReferralDiscount, payment.referral_discount_id)
    if discount and discount.status == "reserved" \
            and discount.reserved_payment_id == payment.id:
        discount.status = "available"
        discount.reserved_payment_id = None
        s.add(AuditLog(
            actor="system", action="referral.discount_released",
            detail=f"desconto {discount.id} devolvido ({reason}); "
                   f"pedido {payment.id}"))


def release_referral_discount(payment_id: int, reason: str):
    with models.session() as s:
        pay = s.get(Payment, payment_id)
        if pay:
            _release_discount(s, pay, reason)
            s.commit()


def _expire_stale_renewals(s, account_id: int):
    """Cobranças de renovação vencidas e ainda pendentes viram
    expiradas e devolvem o desconto reservado, para ele poder ser
    usado na renovação nova."""
    now = utcnow_dt()
    rows = (s.query(Payment)
            .filter_by(account_id=account_id, kind="renewal",
                       status="pending")
            .filter(Payment.pix_expires_at.isnot(None),
                    Payment.pix_expires_at <= now).all())
    for row in rows:
        row.status = "expired"
        _release_discount(s, row, "cobrança vencida")


def create_renewal(account_id: int, panel_id: int, plan_id: int) -> Payment:
    """Renovação com desconto de indicação automático: havendo
    desconto disponível, o mais antigo é reservado nesta cobrança
    (um por renovação) e o valor já nasce com o desconto — calculado
    aqui no servidor, nunca pelo navegador. O desconto só é
    consumido quando o pagamento confirma; cobrança vencida,
    cancelada ou falha devolve o desconto."""
    with models.session() as s:
        panel = s.get(Panel, panel_id)
        if not panel or panel.account_id != account_id:
            raise ServiceError("Painel não encontrado.")
        plan = s.get(Plan, plan_id)
        if not plan or not plan.active:
            raise ServiceError("Plano não encontrado ou inativo.")
        _expire_stale_renewals(s, account_id)
        discount = (s.query(ReferralDiscount)
                    .filter_by(referrer_account_id=account_id,
                               status="available")
                    .order_by(ReferralDiscount.id).first())
        discount_cents = 0
        if discount:
            discount_cents = round(
                plan.price_cents * (discount.percent or 0) / 100)
            discount_cents = max(0, min(discount_cents,
                                        plan.price_cents - 1))
        pay = Payment(account_id=account_id, panel_id=panel.id,
                      plan_id=plan.id, kind="renewal",
                      amount_cents=plan.price_cents - discount_cents,
                      discount_cents=discount_cents,
                      referral_discount_id=discount.id
                      if discount and discount_cents else None)
        s.add(pay)
        s.flush()
        if discount and discount_cents:
            discount.status = "reserved"
            discount.reserved_payment_id = pay.id
            s.add(AuditLog(
                actor="account", action="referral.discount_reserved",
                detail=f"desconto {discount.id} ({discount.percent}%) "
                       f"reservado no pedido {pay.id}"))
        s.commit()
        s.refresh(pay)
        return pay


def ensure_discount_for_regenerated_pix(s, pay: Payment):
    """Ao gerar um Pix novo para o mesmo pedido de renovação: se o
    desconto tinha sido devolvido no vencimento, tenta reservar o
    mesmo desconto de novo; se ele já foi usado em outra renovação,
    o pedido volta ao preço cheio do plano. Quem chama faz commit."""
    if pay.kind != "renewal" or not pay.referral_discount_id \
            or not pay.discount_cents:
        return
    discount = s.get(ReferralDiscount, pay.referral_discount_id)
    if discount and discount.status == "reserved" \
            and discount.reserved_payment_id == pay.id:
        return
    if discount and discount.status == "available" \
            and discount.referrer_account_id == pay.account_id:
        discount.status = "reserved"
        discount.reserved_payment_id = pay.id
        return
    plan = s.get(Plan, pay.plan_id)
    pay.amount_cents += pay.discount_cents or 0
    if plan:
        pay.amount_cents = plan.price_cents
    pay.discount_cents = 0
    pay.referral_discount_id = None


def payment_dict(s, pay: Payment) -> dict:
    plan = s.get(Plan, pay.plan_id)
    panel = s.get(Panel, pay.panel_id) if pay.panel_id else None
    account = s.get(Account, pay.account_id)
    pix_expired = bool(pay.status == "pending" and pay.pix_expires_at
                       and pay.pix_expires_at <= utcnow_dt())
    return {"id": pay.id, "kind": pay.kind, "status": pay.status,
            "amount_cents": pay.amount_cents, "amount": pay.amount_cents / 100,
            "discount_cents": pay.discount_cents or 0,
            "original_amount_cents": pay.amount_cents
            + (pay.discount_cents or 0),
            "provider": pay.provider, "plan_id": pay.plan_id,
            "plan_name": plan.name if plan else "",
            "period_days": plan.period_days if plan else None,
            "panel_id": pay.panel_id,
            "panel_code": panel.code if panel else None,
            "panel_url": panel_url(panel.code) if panel else None,
            "account_id": pay.account_id,
            "account_name": account.name if account else "",
            "account_email": account.email if account else "",
            "provider_payment_id": pay.provider_payment_id,
            "provider_status": pay.provider_status,
            "pix_qr_code": pay.pix_qr_code,
            "pix_qr_base64": pay.pix_qr_base64,
            "pix_ticket_url": pay.pix_ticket_url,
            "pix_expires_at": pay.pix_expires_at.isoformat(timespec="seconds")
            if pay.pix_expires_at else None,
            "pix_expired": pix_expired,
            "created_at": pay.created_at.isoformat(timespec="seconds"),
            "paid_at": pay.paid_at.isoformat(timespec="seconds")
            if pay.paid_at else None}


def _queue_message(s, account, panel, channel, marco, detail="",
                   payment_id=None, expires_on=None, payload=None):
    destination = (account.whatsapp if channel == "whatsapp"
                   else account.email) if account else ""
    # expires_on entra na chave única da fila: para eventos de compra/
    # renovação o dedupe é por pagamento (renovar o mesmo painel de
    # novo gera mensagem nova, sem colidir com a anterior).
    s.add(MessageLog(account_id=account.id if account else None,
                     panel_id=panel.id if panel else None,
                     payment_id=payment_id,
                     channel=channel, marco=marco,
                     expires_on=expires_on if expires_on is not None
                     else (f"p{payment_id}"[:10] if payment_id else ""),
                     destination=destination, detail=detail,
                     payload=json.dumps(payload, ensure_ascii=False)
                     if payload else ""))


def confirm_payment(payment_id: int, actor: str = "admin") -> dict:
    """Confirma um pagamento e libera/renova o painel. Idempotente:
    pagamento já pago devolve o estado atual sem aplicar de novo.
    Na compra, cria o painel com código aleatório e usuário 'admin'
    com senha temporária (devolvida uma única vez nesta resposta)."""
    with models.session() as s:
        pay = s.get(Payment, payment_id)
        if not pay:
            raise ServiceError("Pagamento não encontrado.")
        if pay.status == "paid":
            panel = s.get(Panel, pay.panel_id) if pay.panel_id else None
            return {"already_paid": True, "payment": payment_dict(s, pay),
                    "panel": panel_dict(s, panel) if panel else None}
        if pay.status != "pending":
            raise ServiceError(f"Pagamento {pay.status} não pode ser confirmado.")
        plan = s.get(Plan, pay.plan_id)
        account = s.get(Account, pay.account_id)
        now = utcnow_dt()
        temp_password = None
        if pay.kind == "purchase":
            panel = Panel(code=generate_panel_code(s),
                          account_id=pay.account_id, plan_id=plan.id,
                          status="active",
                          expires_at=now + timedelta(days=plan.period_days))
            s.add(panel)
            s.flush()
            pay.panel_id = panel.id
            temp_password = secrets.token_urlsafe(9)
            s.add(PanelUser(panel_id=panel.id, username="admin",
                            password_hash=hash_password(temp_password)))
            _queue_message(s, account, panel, "whatsapp", "welcome",
                           f"Painel {panel_url(panel.code)} liberado.",
                           payment_id=pay.id)
            _queue_message(s, account, panel, "email", "welcome",
                           f"Painel {panel_url(panel.code)} liberado.",
                           payment_id=pay.id)
        else:  # renewal: soma ao vencimento atual, sem perder dias pagos
            panel = s.get(Panel, pay.panel_id)
            if not panel:
                raise ServiceError("Painel da renovação não encontrado.")
            base = max(panel.expires_at, now)
            panel.expires_at = base + timedelta(days=plan.period_days)
            panel.plan_id = plan.id
            if panel.status == "blocked":
                panel.status = "active"
            _queue_message(s, account, panel, "whatsapp", "renewed",
                           f"Renovação confirmada. Novo vencimento: "
                           f"{panel.expires_at.date().isoformat()}.",
                           payment_id=pay.id)
            _queue_message(s, account, panel, "email", "renewed",
                           f"Renovação confirmada. Novo vencimento: "
                           f"{panel.expires_at.date().isoformat()}.",
                           payment_id=pay.id)
        # Primeira compra paga de quem veio por indicação gera o
        # desconto do indicador (um por indicado, porcentagem
        # vigente fotografada agora).
        first_paid = not (s.query(Payment)
                          .filter_by(account_id=pay.account_id,
                                     status="paid")
                          .filter(Payment.id != pay.id).first())
        pay.status = "paid"
        pay.paid_at = now
        if pay.referral_discount_id:
            discount = s.get(ReferralDiscount,
                             pay.referral_discount_id)
            if discount and discount.status == "reserved" \
                    and discount.reserved_payment_id == pay.id:
                discount.status = "used"
                discount.used_payment_id = pay.id
                discount.reserved_payment_id = None
                discount.used_at = now
                s.add(AuditLog(
                    actor=actor, action="referral.discount_used",
                    detail=f"desconto {discount.id} "
                           f"({discount.percent}%) usado no pedido "
                           f"{pay.id}"))
        if first_paid and account and account.referred_by_account_id:
            referrer = s.get(Account, account.referred_by_account_id)
            existing = (s.query(ReferralDiscount)
                        .filter_by(referred_account_id=account.id)
                        .first())
            if referrer and referrer.id != account.id \
                    and referrer.email != account.email \
                    and referrer.cpf != account.cpf \
                    and not existing:
                discount = ReferralDiscount(
                    referrer_account_id=referrer.id,
                    referred_account_id=account.id,
                    source_payment_id=pay.id,
                    percent=referral_percent(), status="available")
                s.add(discount)
                s.flush()
                s.add(AuditLog(
                    actor=actor, action="referral.discount_earned",
                    detail=f"conta {referrer.id} ganhou desconto de "
                           f"{discount.percent}% pela primeira compra "
                           f"da conta indicada {account.id} "
                           f"(pedido {pay.id})"))
                for channel in ("whatsapp", "email"):
                    _queue_message(
                        s, referrer, None, channel,
                        "referral_discount",
                        f"Você ganhou {discount.percent}% de desconto "
                        "na próxima renovação por indicação.",
                        payment_id=pay.id,
                        expires_on=f"d{discount.id}"[:10],
                        payload={"discount_id": discount.id,
                                 "percent": discount.percent})
        s.add(AuditLog(actor=actor, action="payment.confirm",
                       detail=f"pagamento {pay.id} ({pay.kind}) painel "
                              f"{panel.code}"))
        s.commit()
        out = {"already_paid": False, "payment": payment_dict(s, pay),
               "panel": panel_dict(s, panel)}
        if temp_password:
            out["panel_username"] = "admin"
            out["panel_temp_password"] = temp_password
        return out


def referral_summary(account_id: int) -> dict:
    """Área do cliente: link pessoal, números e histórico."""
    with models.session() as s:
        account = s.get(Account, account_id)
        if not account:
            raise ServiceError("Conta não encontrada.")
        code = ensure_referral_code(s, account)
        referred = (s.query(Account)
                    .filter_by(referred_by_account_id=account.id)
                    .order_by(Account.created_at.desc()).all())
        discounts = (s.query(ReferralDiscount)
                     .filter_by(referrer_account_id=account.id)
                     .order_by(ReferralDiscount.id).all())
        by_referred = {d.referred_account_id: d for d in discounts}
        history = []
        purchased = 0
        for person in referred:
            discount = by_referred.get(person.id)
            bought = discount is not None
            purchased += 1 if bought else 0
            history.append({
                "name": (person.name or "").strip().split(" ")[0],
                "registered_at": person.created_at.isoformat(
                    timespec="seconds"),
                "purchased": bought,
                "discount_percent": discount.percent if discount
                else None,
                "discount_status": discount.status if discount
                else None,
            })
        available = [d for d in discounts if d.status == "available"]
        s.commit()
        return {
            "code": code, "link": referral_link(code),
            "percent": referral_percent(),
            "registered": len(referred), "purchased": purchased,
            "discounts_available": len(available),
            "discounts_reserved": sum(
                1 for d in discounts if d.status == "reserved"),
            "discounts_used": sum(
                1 for d in discounts if d.status == "used"),
            "next_discount_percent": available[0].percent
            if available else None,
            "history": history,
        }


def admin_referrals() -> dict:
    """Financeiro de indicações para o admin: o que veio de
    indicação x vendas normais, descontos e quem indicou quem."""
    with models.session() as s:
        discounts = (s.query(ReferralDiscount)
                     .order_by(ReferralDiscount.id.desc()).all())
        source_ids = {d.source_payment_id for d in discounts
                       if d.source_payment_id}
        paid = s.query(Payment).filter_by(status="paid").all()
        referral_sales = [p for p in paid if p.id in source_ids]
        discounted_renewals = [
            p for p in paid if (p.discount_cents or 0) > 0]
        referral_payment_ids = ({p.id for p in referral_sales}
                                | {p.id for p in discounted_renewals})
        normal_sales = [p for p in paid
                        if p.id not in referral_payment_ids]
        rows = []
        referred_rows = (s.query(Account)
                         .filter(Account.referred_by_account_id
                                 .isnot(None))
                         .order_by(Account.created_at.desc()).all())
        by_referred = {d.referred_account_id: d for d in discounts}
        for person in referred_rows:
            referrer = s.get(Account, person.referred_by_account_id)
            discount = by_referred.get(person.id)
            source = s.get(Payment, discount.source_payment_id) \
                if discount and discount.source_payment_id else None
            rows.append({
                "referrer_name": referrer.name if referrer else "—",
                "referrer_email": referrer.email if referrer else "",
                "referred_name": person.name,
                "referred_email": person.email,
                "registered_at": person.created_at.isoformat(
                    timespec="seconds"),
                "purchased": discount is not None,
                "purchase_amount_cents": source.amount_cents
                if source else None,
                "purchase_paid_at": source.paid_at.isoformat(
                    timespec="seconds") if source and source.paid_at
                else None,
                "discount_percent": discount.percent if discount
                else None,
                "discount_status": discount.status if discount
                else None,
            })
        return {
            "percent": referral_percent(),
            "registered": len(referred_rows),
            "purchased": sum(1 for r in rows if r["purchased"]),
            "discounts_generated": len(discounts),
            "discounts_available": sum(
                1 for d in discounts if d.status == "available"),
            "discounts_reserved": sum(
                1 for d in discounts if d.status == "reserved"),
            "discounts_used": sum(
                1 for d in discounts if d.status == "used"),
            "discounts_pending": sum(
                1 for d in discounts
                if d.status in ("available", "reserved")),
            "discount_cents_used": sum(
                p.discount_cents or 0 for p in discounted_renewals),
            "referral_sales_count": len(referral_sales),
            "referral_revenue_cents": sum(
                p.amount_cents for p in referral_sales),
            "discounted_renewals_count": len(discounted_renewals),
            "discounted_renewals_revenue_cents": sum(
                p.amount_cents for p in discounted_renewals),
            "normal_sales_count": len(normal_sales),
            "normal_revenue_cents": sum(
                p.amount_cents for p in normal_sales),
            "total_paid_count": len(paid),
            "total_revenue_cents": sum(p.amount_cents for p in paid),
            "rows": rows,
        }


# ---------------- configurações do sistema ----------------
SECRET_SETTINGS = {"mercadopago_access_token", "mercadopago_public_key",
                   "mercadopago_webhook_secret",
                   "evolution_api_key", "smtp_password",
                   "fut_api_token",
                   # Bot central do Telegram (avisos de sincronia):
                   # token do bot e segredo do webhook, sempre
                   # criptografados e mascarados na tela.
                   "telegram_central_token",
                   "telegram_central_webhook_secret"}
PLAIN_SETTINGS = {"mercadopago_force_pix_only",
                  "mercadopago_pix_expiration_minutes",
                  "evolution_url", "evolution_instance",
                  "evolution_send_delay_seconds", "evolution_daily_limit",
                  "whatsapp_enabled", "whatsapp_templates",
                  "email_enabled", "email_templates",
                  "smtp_host", "smtp_port", "smtp_security",
                  "smtp_user", "smtp_from", "smtp_from_name",
                  "warning_schedule",
                  "support_whatsapp", "support_email",
                  "referral_percent",
                  "premiere_epg_enabled", "fut_api_base_url",
                  "telegram_central_username",
                  "telegram_central_name"}
DEFAULT_PLAIN_SETTINGS = {"mercadopago_force_pix_only": "1",
                          "referral_percent": "10",
                          "premiere_epg_enabled": "1",
                          "fut_api_base_url":
                              "https://apifut.vr766.com/api/v1"}
# Cada card da tela de integrações salva somente a sua seção. O
# backend usa este mapa para recusar qualquer chave de outro card,
# mesmo se o navegador enviar um payload misturado por engano.
SETTINGS_SECTIONS = {
    "mercadopago": {
        "mercadopago_access_token", "mercadopago_public_key",
        "mercadopago_force_pix_only", "mercadopago_webhook_secret",
        "mercadopago_pix_expiration_minutes",
    },
    "evolution": {
        "evolution_url", "evolution_instance", "evolution_api_key",
        "whatsapp_enabled", "evolution_send_delay_seconds",
        "evolution_daily_limit",
    },
    "whatsapp_messages": {"whatsapp_templates", "warning_schedule"},
    "email": {
        "email_enabled", "smtp_host", "smtp_port", "smtp_security",
        "smtp_user", "smtp_password", "smtp_from_name", "smtp_from",
    },
    "email_templates": {"email_templates"},
    "support": {"support_whatsapp", "support_email"},
    "premiere_epg": {"premiere_epg_enabled"},
    "fut_api": {"fut_api_token", "fut_api_base_url"},
}


def get_system_settings() -> dict:
    """Valores em claro + segredos só mascarados (últimos 4 caracteres),
    nunca o valor inteiro."""
    out = {}
    with models.session() as s:
        for row in s.query(SystemSetting).all():
            if row.key in SECRET_SETTINGS:
                masked = ""
                plain = ""
                if row.value_enc:
                    try:
                        plain = decrypt_secret(config.DATA_DIR, row.value_enc)
                    except Exception:
                        plain = ""
                elif row.value:
                    # Compatibilidade: a Public Key já foi guardada
                    # em claro; continua reconhecida (só mascarada na
                    # tela) e passa a criptografada ao salvar de novo.
                    plain = row.value
                if plain:
                    masked = "••••" + plain[-4:] if len(plain) > 4 \
                        else "••••"
                elif row.value_enc:
                    masked = "••••"
                out[row.key] = {
                    "configured": bool(row.value_enc or row.value),
                    "masked": masked}
            else:
                out[row.key] = row.value or ""
    for key in PLAIN_SETTINGS:
        out.setdefault(key, DEFAULT_PLAIN_SETTINGS.get(key, ""))
    for key in SECRET_SETTINGS:
        out.setdefault(key, {"configured": False, "masked": ""})
    return out


def save_system_settings(values: dict):
    with models.session() as s:
        for key, value in (values or {}).items():
            if key in SECRET_SETTINGS:
                if not value:  # em branco mantém o segredo guardado
                    continue
                row = s.get(SystemSetting, key) or SystemSetting(key=key)
                row.value_enc = encrypt_secret(config.DATA_DIR, str(value))
                row.value = None
                s.add(row)
            elif key in PLAIN_SETTINGS:
                row = s.get(SystemSetting, key) or SystemSetting(key=key)
                if isinstance(value, bool):
                    value = "1" if value else "0"
                row.value = str(value)
                s.add(row)
        s.commit()


def get_secret_setting(key: str) -> str:
    with models.session() as s:
        row = s.get(SystemSetting, key)
        if row and row.value_enc:
            return decrypt_secret(config.DATA_DIR, row.value_enc)
        if row and row.value:
            # Valor legado em claro (Public Key): aceito até o
            # próximo salvamento, quando passa a criptografado.
            return row.value
    return ""


def get_plain_setting(key: str) -> str:
    with models.session() as s:
        row = s.get(SystemSetting, key)
        return (row.value or "") if row else ""


def delete_system_settings(keys):
    """Apaga configurações do sistema (ex.: remover o token do bot
    central do Telegram). Chave inexistente é ignorada."""
    with models.session() as s:
        for key in keys or []:
            row = s.get(SystemSetting, key)
            if row:
                s.delete(row)
        s.commit()


# ---------------- administrador do sistema ----------------
def admin_dict(adm: AdminUser) -> dict:
    return {"id": adm.id, "username": adm.username,
            "email": adm.email or ""}


def find_admin_for_login(s, identifier: str):
    """Login do admin: o caminho principal é o e-mail; o usuário
    antigo continua aceito durante a transição (administrador
    criado antes de existir e-mail cadastrado)."""
    identifier = (identifier or "").strip()
    if "@" in identifier:
        return s.query(AdminUser).filter_by(
            email=identifier.lower()).first()
    if identifier:
        return s.query(AdminUser).filter_by(username=identifier).first()
    return None


def set_admin_email(admin_id: int, email: str,
                    current_password: str) -> dict:
    """Cadastra/troca o e-mail do administrador logado, confirmando
    a senha atual. É o caminho do administrador antigo (sem e-mail)
    passar a entrar pelo e-mail e poder recuperar a senha."""
    email = (email or "").strip().lower()
    if not valid_email(email):
        raise ServiceError("E-mail inválido.")
    with models.session() as s:
        adm = s.get(AdminUser, admin_id)
        if not adm:
            raise ServiceError("Administrador não encontrado.")
        if not check_password(current_password or "", adm.password_hash):
            raise ServiceError("Senha atual incorreta.")
        other = (s.query(AdminUser).filter_by(email=email)
                 .filter(AdminUser.id != adm.id).first())
        if other:
            raise ServiceError(
                "Já existe um administrador com esse e-mail.")
        adm.email = email
        # Links de recuperação pendentes foram para o endereço
        # antigo: revoga todos ao trocar o e-mail.
        (s.query(AdminToken)
         .filter_by(admin_id=adm.id, purpose="reset_password")
         .filter(AdminToken.used_at.is_(None),
                 AdminToken.revoked_at.is_(None))
         .update({"revoked_at": utcnow_dt()},
                 synchronize_session=False))
        s.add(AuditLog(actor=adm.username, action="admin.email_set",
                       detail=f"admin {adm.id}"))
        s.commit()
        return {"ok": True, "admin": admin_dict(adm),
                "message": "E-mail do administrador salvo. A partir de "
                           "agora você entra com ele e pode recuperar "
                           "a senha por e-mail."}


def queue_admin_token_email(s, admin: AdminUser):
    """Cria o token de recuperação (ainda sem hash — ele nasce no
    envio) e enfileira o e-mail. Pedidos anteriores são revogados,
    então só o link mais recente vale. Quem chama faz o commit."""
    now = utcnow_dt()
    (s.query(AdminToken)
     .filter_by(admin_id=admin.id, purpose="reset_password")
     .filter(AdminToken.used_at.is_(None),
             AdminToken.revoked_at.is_(None))
     .update({"revoked_at": now}, synchronize_session=False))
    (s.query(MessageLog)
     .filter_by(channel="email", marco="admin_password_reset",
                destination=admin.email)
     .filter(MessageLog.status.in_(("queued", "failed")))
     .update({"status": "skipped",
              "detail": "Substituído por um pedido mais recente."},
             synchronize_session=False))
    token = AdminToken(admin_id=admin.id, purpose="reset_password")
    s.add(token)
    s.flush()
    s.add(MessageLog(
        account_id=None, panel_id=None, channel="email",
        marco="admin_password_reset", expires_on=f"a{token.id}"[:10],
        destination=admin.email,
        detail="Redefinição de senha do administrador por e-mail.",
        payload=json.dumps({"admin_token_id": token.id})))
    return token


def _recent_admin_token_request(s, admin_id: int) -> bool:
    """Anti-spam simples: um pedido por minuto por administrador."""
    last = (s.query(AdminToken)
            .filter_by(admin_id=admin_id, purpose="reset_password")
            .order_by(AdminToken.id.desc()).first())
    return bool(last and last.created_at
                and last.created_at > utcnow_dt() - timedelta(seconds=60)
                and last.used_at is None and last.revoked_at is None)


def request_admin_password_reset(email: str) -> dict:
    """'Esqueci minha senha' do admin: resposta sempre genérica,
    exista o e-mail ou não, para não revelar o endereço do
    administrador. O e-mail só é enfileirado se houver um
    administrador com esse e-mail (e no máximo um pedido/minuto)."""
    email = (email or "").strip().lower()
    with models.session() as s:
        adm = s.query(AdminUser).filter_by(email=email).first() \
            if valid_email(email) else None
        if adm and not _recent_admin_token_request(s, adm.id):
            queue_admin_token_email(s, adm)
            s.add(AuditLog(actor="admin",
                           action="admin.password_reset_requested",
                           detail=f"admin {adm.id}"))
            s.commit()
    return {"ok": True,
            "message": "Se houver um administrador com esse e-mail, "
                       "enviamos um link para redefinir a senha. "
                       "Confira sua caixa de entrada e o spam."}


def reset_admin_password(raw_token: str, password: str) -> dict:
    if len(password or "") < 10:
        raise ServiceError(
            "A senha precisa ter pelo menos 10 caracteres.")
    with models.session() as s:
        token = (s.query(AdminToken)
                 .filter_by(
                     token_hash=token_hash((raw_token or "").strip()),
                     purpose="reset_password").first())
        if not token or token.used_at is not None \
                or token.revoked_at is not None:
            raise ServiceError(
                "Link inválido ou já utilizado. Peça um novo link.")
        if not token.expires_at or token.expires_at <= utcnow_dt():
            raise ServiceError(
                "Link vencido. Peça um novo link para continuar.")
        adm = s.get(AdminUser, token.admin_id)
        if not adm:
            raise ServiceError("Administrador não encontrado.")
        token.used_at = utcnow_dt()
        adm.password_hash = hash_password(password)
        # Trocar a senha derruba as sessões abertas do admin e
        # revoga qualquer outro link de recuperação pendente.
        (s.query(AdminSession)
         .filter_by(admin_id=adm.id)
         .delete(synchronize_session=False))
        (s.query(AdminToken)
         .filter_by(admin_id=adm.id, purpose="reset_password")
         .filter(AdminToken.used_at.is_(None),
                 AdminToken.revoked_at.is_(None))
         .update({"revoked_at": utcnow_dt()},
                 synchronize_session=False))
        s.add(AuditLog(actor=adm.username,
                       action="admin.password_reset",
                       detail=f"admin {adm.id}"))
        s.commit()
        return {"ok": True,
                "message": "Senha redefinida. Entre com o seu e-mail "
                           "e a nova senha."}


def _admin_username_for_email(s, email: str) -> str:
    """Usuário interno derivado do e-mail (só para administradores
    criados já pelo e-mail); o login continua sendo o e-mail."""
    base = re.sub(r"[^a-z0-9._-]", "", email.split("@")[0].lower()) \
        or "admin"
    candidate, n = base[:70], 1
    while s.query(AdminUser).filter_by(username=candidate).first():
        n += 1
        candidate = f"{base[:70]}-{n}"
    return candidate


def ensure_admin():
    """Cria o administrador na primeira subida a partir do ambiente
    (ALPSYNC_ADMIN_EMAIL e/ou ALPSYNC_ADMIN_USER + senha). Se ele já
    existe pelo usuário e ainda não tem e-mail, cadastra o e-mail
    informado — nunca redefine a senha de um admin existente."""
    if not config.ADMIN_PASSWORD:
        return
    email = config.ADMIN_EMAIL if valid_email(config.ADMIN_EMAIL) else ""
    if not email and not config.ADMIN_USER:
        return
    with models.session() as s:
        adm = None
        if email:
            adm = s.query(AdminUser).filter_by(email=email).first()
        if adm is None and config.ADMIN_USER:
            adm = s.query(AdminUser).filter_by(
                username=config.ADMIN_USER).first()
        if adm is None:
            s.add(AdminUser(
                username=config.ADMIN_USER
                or _admin_username_for_email(s, email),
                email=email or None,
                password_hash=hash_password(config.ADMIN_PASSWORD)))
            s.commit()
        elif email and not adm.email:
            other = (s.query(AdminUser).filter_by(email=email)
                     .filter(AdminUser.id != adm.id).first())
            if not other:
                adm.email = email
                s.commit()
