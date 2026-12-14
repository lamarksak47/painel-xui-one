"""Envio de e-mail transacional via SMTP (fase 4).

Processa a fila `message_log` (channel='email'): confirmação de
conta, compra confirmada, cobrança Pix (QR como imagem inline +
copia e cola), renovação, avisos de vencimento 5/3/1/0/vencido,
redefinição de senha da conta e do administrador. O agendador chama
`process_queue()` a cada verificação; sem SMTP configurado as
mensagens ficam `queued`.

SMTP padrão, configurável no admin (Admin → Integrações → E-mail):
servidor próprio ou serviço de envio (SES, Gmail/Workspace etc.)
só mudando host/porta/segurança/usuário/senha/remetente. A senha
fica criptografada com Fernet e nunca aparece em resposta, log ou
registro de mensagem.

Segurança e idempotência (mesmo padrão do WhatsApp, fase 3):
- a senha do painel NUNCA vai por e-mail;
- tokens de confirmação/redefinição nascem no momento do envio e
  só o hash fica no banco (ver AccountToken) — a fila guarda só o
  id do token, então o link não vaza no log de mensagens;
- cada mensagem é reivindicada com UPDATE condicional
  (status+attempts), então dois workers não enviam a mesma;
- mensagem `sent` nunca reenvia; falha vira `failed` com o erro
  registrado e retry limitado com espera crescente;
- cobrança Pix já paga/cancelada/vencida, aviso de vencimento que
  já mudou e token já usado/revogado viram `skipped`;
- falha de e-mail nunca quebra cadastro, compra ou renovação.
"""
import base64
import html
import json
import re
import secrets
import smtplib
import ssl
import time
from datetime import timedelta
from email.message import EmailMessage
from email.utils import formataddr, parseaddr
from urllib.parse import quote

from sqlalchemy import or_

from . import config, models, services, whatsapp
from .models import Account, AccountToken, AdminToken, AdminUser, \
    AuditLog, MessageLog, Panel, PanelRecoveryCode, Payment, Plan
from .security import hash_password, token_hash
from .tenant_db import utcnow_dt

MAX_ATTEMPTS = 5
BATCH_LIMIT = 20
TIME_BUDGET_SECONDS = 60
STALE_SENDING_MINUTES = 10
SMTP_TIMEOUT = 20
CONFIRM_TOKEN_HOURS = 48
RESET_TOKEN_MINUTES = 60


class EmailError(ValueError):
    """Erro com mensagem clara para o admin (configuração/teste)."""

    def __init__(self, message, status_code=400):
        super().__init__(message)
        self.status_code = status_code


# ---------------- configuração SMTP ----------------
def _parse_from(raw: str):
    """Remetente salvo como 'Nome <email>' (formato antigo) ou só o
    e-mail; devolve (nome, e-mail)."""
    name, addr = parseaddr((raw or "").strip())
    return name.strip(), addr.strip().lower()


def smtp_config() -> dict:
    from_name, from_email = _parse_from(
        services.get_plain_setting("smtp_from"))
    saved_name = services.get_plain_setting("smtp_from_name").strip()
    raw_port = services.get_plain_setting("smtp_port").strip()
    try:
        port = int(raw_port) if raw_port else 587
    except ValueError:
        port = 587
    security = services.get_plain_setting("smtp_security").strip().lower()
    if security not in ("none", "starttls", "ssl"):
        # Sem escolha salva, infere pela porta usual de cada modo.
        security = "ssl" if port == 465 else \
            "starttls" if port == 587 else "none"
    return {
        "host": services.get_plain_setting("smtp_host").strip(),
        "port": max(1, min(65535, port)),
        "security": security,
        "user": services.get_plain_setting("smtp_user").strip(),
        "password": services.get_secret_setting("smtp_password"),
        "from_name": saved_name or from_name or "AlpSync",
        "from_email": from_email,
        "enabled": services.get_plain_setting(
            "email_enabled").strip() != "0",
    }


def smtp_configured(cfg=None) -> bool:
    cfg = cfg or smtp_config()
    if not cfg["host"] or not services.valid_email(cfg["from_email"]):
        return False
    # Usuário sem senha é configuração incompleta (SES/Gmail etc.);
    # servidor próprio sem autenticação usa os dois em branco.
    if cfg["user"] and not cfg["password"]:
        return False
    return True


def _require_config() -> dict:
    cfg = smtp_config()
    if not smtp_configured(cfg):
        raise EmailError(
            "Configure servidor, porta, remetente (e usuário/senha, "
            "se o servidor pedir) em Admin → Integrações → E-mail "
            "antes de testar.")
    return cfg


def _smtp_send(cfg: dict, message: EmailMessage):
    """Entrega uma mensagem já montada. Separado para os testes
    simularem o SMTP sem rede nem credencial real."""
    context = ssl.create_default_context()
    if cfg["security"] == "ssl":
        server = smtplib.SMTP_SSL(cfg["host"], cfg["port"],
                                  timeout=SMTP_TIMEOUT, context=context)
    else:
        server = smtplib.SMTP(cfg["host"], cfg["port"],
                              timeout=SMTP_TIMEOUT)
    try:
        server.ehlo()
        if cfg["security"] == "starttls":
            server.starttls(context=context)
            server.ehlo()
        if cfg["user"]:
            server.login(cfg["user"], cfg["password"])
        server.send_message(message)
    finally:
        try:
            server.quit()
        except Exception:
            pass


def _send(cfg: dict, message: EmailMessage):
    try:
        _smtp_send(cfg, message)
    except EmailError:
        raise
    except smtplib.SMTPAuthenticationError:
        raise EmailError(
            "O servidor SMTP recusou usuário/senha. Confira as "
            "credenciais em Admin → Integrações → E-mail.",
            status_code=502)
    except (smtplib.SMTPException, OSError, ssl.SSLError) as exc:
        # Sem detalhe interno e sem a senha no erro registrado.
        raise EmailError(
            f"Falha ao enviar pelo servidor SMTP "
            f"({cfg['host']}:{cfg['port']}): "
            f"{exc.__class__.__name__}. Confira servidor, porta e "
            "segurança (TLS/SSL).", status_code=502)


def send_test_email(recipient: str) -> dict:
    """Botão 'enviar e-mail de teste' do admin, com a configuração
    já salva."""
    cfg = _require_config()
    recipient = (recipient or "").strip().lower()
    if not services.valid_email(recipient):
        raise EmailError("Informe um e-mail válido para o teste.")
    subject = "Teste de e-mail do AlpSync"
    body = ("Olá!\n\nEste é um e-mail de teste do AlpSync. Se você "
            "recebeu esta mensagem, o envio por SMTP está "
            "funcionando.\n\nEquipe AlpSync")
    message = _build_mime(cfg, recipient, subject, body)
    _send(cfg, message)
    with models.session() as s:
        s.add(AuditLog(actor="admin", action="email.test_message",
                       detail=f"teste enviado para {recipient}"))
        s.commit()
    return {"ok": True,
            "message": f"E-mail de teste enviado para {recipient}. "
                       "Confira a caixa de entrada e o spam."}


def email_status() -> dict:
    """Estado para o admin: configurado e fila (sem a senha)."""
    cfg = smtp_config()
    out = {"ok": True, "configured": smtp_configured(cfg),
           "enabled": cfg["enabled"], "host": cfg["host"],
           "port": cfg["port"], "security": cfg["security"],
           "from_email": cfg["from_email"]}
    with models.session() as s:
        out["queued"] = (s.query(MessageLog)
                         .filter(MessageLog.channel == "email",
                                 MessageLog.status.in_(
                                     ("queued", "failed", "sending")))
                         .count())
    out["message"] = (
        "SMTP configurado." if out["configured"] else
        "SMTP ainda não configurado. Preencha servidor, porta e "
        "remetente e salve.")
    return out


# ---------------- modelos das mensagens ----------------
# Editáveis no admin, com os mesmos marcadores do WhatsApp
# ({nome} {primeiro_nome} {painel} {codigo} {vencimento} {valor}
# {plano} {dias} {link_renovacao} {pix_copia_e_cola}) mais os links
# de ação {link_confirmacao} e {link_redefinicao}. A senha do
# painel NUNCA é marcador.
DEFAULT_TEMPLATES = {
    "account_confirmation": {
        "subject": "Confirme sua conta no AlpSync",
        "body": (
            "Olá, {primeiro_nome}!\n\n"
            "Sua conta no AlpSync foi criada. Para confirmar seu "
            "e-mail, clique no botão abaixo ou abra este link:\n"
            "{link_confirmacao}\n\n"
            "O link vale por 48 horas e só pode ser usado uma vez. "
            "Se não foi você que criou a conta, ignore este e-mail."
        ),
    },
    "password_reset": {
        "subject": "Redefina sua senha do AlpSync",
        "body": (
            "Olá, {primeiro_nome}!\n\n"
            "Recebemos um pedido para redefinir a senha da sua "
            "conta no AlpSync. Clique no botão abaixo ou abra este "
            "link:\n{link_redefinicao}\n\n"
            "O link vale por 1 hora e só pode ser usado uma vez. "
            "Se não foi você que pediu, ignore este e-mail — sua "
            "senha continua a mesma."
        ),
    },
    "admin_password_reset": {
        "subject": "Redefina sua senha de administrador do AlpSync",
        "body": (
            "Olá!\n\n"
            "Recebemos um pedido para redefinir a senha do "
            "administrador do AlpSync. Clique no botão abaixo ou "
            "abra este link:\n{link_redefinicao}\n\n"
            "O link vale por 1 hora e só pode ser usado uma vez. "
            "Se não foi você que pediu, ignore este e-mail — sua "
            "senha continua a mesma."
        ),
    },
    "panel_password_recovery": {
        "subject": "Código para recuperar a senha do seu painel AlpSync",
        "body": (
            "Olá, {primeiro_nome}!\n\n"
            "Recebemos um pedido para recuperar a senha do seu "
            "painel AlpSync ({painel}).\n\n"
            "Seu código de recuperação é: {codigo_recuperacao}\n\n"
            "Digite esse código na tela de login do painel, junto "
            "com a nova senha. O código vale por 20 minutos e só "
            "pode ser usado uma vez. Se não foi você que pediu, "
            "ignore este e-mail — sua senha continua a mesma."
        ),
    },
    "welcome": {
        "subject": "Seu painel AlpSync foi liberado 🎉",
        "body": (
            "Olá, {primeiro_nome}!\n\n"
            "Pagamento confirmado e seu painel AlpSync já está "
            "liberado.\n\n"
            "Endereço do painel: {painel}\n"
            "Plano: {plano}\n"
            "Vencimento: {vencimento}\n\n"
            "Por segurança, a senha do painel não vai por e-mail. "
            "Entre na sua área do cliente ({link_renovacao}), "
            "defina/consulte o acesso do painel e depois faça "
            "login no endereço acima.\n\nBom uso!"
        ),
    },
    "renewed": {
        "subject": "Renovação confirmada — AlpSync ✅",
        "body": (
            "Olá, {primeiro_nome}!\n\n"
            "Sua renovação foi confirmada.\n\n"
            "Painel: {painel}\n"
            "Plano: {plano}\n"
            "Novo vencimento: {vencimento}\n\n"
            "Obrigado por continuar com o AlpSync."
        ),
    },
    "referral_discount": {
        "subject": "Você ganhou desconto de indicação no AlpSync 🎉",
        "body": (
            "Olá, {primeiro_nome}!\n\n"
            "Um cliente indicado por você comprou o AlpSync.\n\n"
            "Você ganhou {percentual}% de desconto na sua próxima "
            "renovação. O desconto entra sozinho no valor quando "
            "você renovar pela área do cliente:\n"
            "{link_renovacao}\n\n"
            "Continue indicando pelo seu link na área do cliente!"
        ),
    },
    "pix_charge": {
        "subject": "Seu Pix AlpSync — plano {plano}",
        "body": (
            "Olá, {primeiro_nome}!\n\n"
            "Aqui está a cobrança Pix do plano {plano}, no valor "
            "de {valor}.\n\n"
            "Escaneie o QR Code abaixo ou use o Pix copia e cola:\n"
            "{pix_copia_e_cola}\n\n"
            "Assim que o pagamento for confirmado, a liberação é "
            "automática. Você também pode pagar pela sua área do "
            "cliente: {link_renovacao}"
        ),
    },
    "warn_5": {
        "subject": "Seu painel AlpSync vence em 5 dias",
        "body": (
            "Olá, {primeiro_nome}!\n\n"
            "Seu painel AlpSync vence em {dias} dias "
            "({vencimento}).\n\nPainel: {painel}\n\n"
            "Para renovar, entre na sua área do cliente "
            "({link_renovacao}), escolha o painel e pague o Pix — "
            "a liberação é automática."
        ),
    },
    "warn_3": {
        "subject": "Seu painel AlpSync vence em 3 dias",
        "body": (
            "Olá, {primeiro_nome}!\n\n"
            "Seu painel AlpSync vence em {dias} dias "
            "({vencimento}).\n\nPainel: {painel}\n\n"
            "Para renovar, entre na sua área do cliente "
            "({link_renovacao}), escolha o painel e pague o Pix — "
            "a liberação é automática."
        ),
    },
    "warn_1": {
        "subject": "Seu painel AlpSync vence amanhã",
        "body": (
            "Olá, {primeiro_nome}!\n\n"
            "Seu painel AlpSync vence em {dias} dia "
            "({vencimento}).\n\nPainel: {painel}\n\n"
            "Para renovar, entre na sua área do cliente "
            "({link_renovacao}), escolha o painel e pague o Pix — "
            "a liberação é automática."
        ),
    },
    "warn_0": {
        "subject": "Seu painel AlpSync vence HOJE",
        "body": (
            "Olá, {primeiro_nome}!\n\n"
            "Seu painel AlpSync vence HOJE ({vencimento}).\n\n"
            "Painel: {painel}\n\n"
            "Para renovar, entre na sua área do cliente "
            "({link_renovacao}), escolha o painel e pague o Pix — "
            "a liberação é automática."
        ),
    },
    "expired": {
        "subject": "Seu painel AlpSync venceu",
        "body": (
            "Olá, {primeiro_nome}!\n\n"
            "Seu painel AlpSync venceu em {vencimento} e está "
            "bloqueado, mas suas configurações estão guardadas.\n\n"
            "Painel: {painel}\n\n"
            "Para reativar, entre na sua área do cliente "
            "({link_renovacao}), escolha o painel e pague o Pix — "
            "a liberação é automática."
        ),
    },
}
TEMPLATE_LABELS = {
    "account_confirmation": "Confirmação de conta",
    "password_reset": "Redefinição de senha da conta",
    "admin_password_reset": "Redefinição de senha do administrador",
    "panel_password_recovery": "Código de recuperação da senha do painel",
    "welcome": "Compra confirmada / boas-vindas",
    "pix_charge": "Cobrança Pix (QR + copia e cola)",
    "renewed": "Renovação confirmada",
    "referral_discount": "Desconto de indicação ganho",
    "warn_5": "Aviso — 5 dias antes",
    "warn_3": "Aviso — 3 dias antes",
    "warn_1": "Aviso — 1 dia antes",
    "warn_0": "Aviso — no dia do vencimento",
    "expired": "Aviso — painel vencido",
}
TEMPLATE_PLACEHOLDERS = whatsapp.TEMPLATE_PLACEHOLDERS + [
    "link_confirmacao", "link_redefinicao", "codigo_recuperacao"]


def get_templates() -> dict:
    """Modelos salvos no admin sobre os padrões (vazio = padrão)."""
    templates = {marco: dict(t) for marco, t in
                 DEFAULT_TEMPLATES.items()}
    raw = services.get_plain_setting("email_templates")
    try:
        saved = json.loads(raw) if raw else {}
    except Exception:
        saved = {}
    if isinstance(saved, dict):
        for marco, value in saved.items():
            if marco not in templates or not isinstance(value, dict):
                continue
            subject = value.get("subject")
            body = value.get("body")
            if isinstance(subject, str) and subject.strip():
                templates[marco]["subject"] = subject.strip()[:200]
            if isinstance(body, str) and body.strip():
                templates[marco]["body"] = body.strip()[:5000]
    return templates


def _render(text: str, context: dict) -> str:
    return re.sub(r"\{(\w+)\}",
                  lambda m: str(context.get(m.group(1), m.group(0))),
                  text or "")


def render_template(marco: str, context: dict):
    template = get_templates().get(marco) or \
        DEFAULT_TEMPLATES.get(marco, {"subject": "", "body": ""})
    return (_render(template["subject"], context),
            _render(template["body"], context))


# ---------------- montagem da mensagem (HTML + texto) ----------------
def _html_body(subject: str, body: str, action_url: str = "",
               action_label: str = "", pix_qr_code: str = "",
               has_qr_image: bool = False) -> str:
    paragraphs = []
    for block in re.split(r"\n\s*\n", body.strip()):
        lines = "<br>".join(html.escape(line)
                             for line in block.splitlines())
        paragraphs.append(
            f'<p style="margin:0 0 16px;line-height:1.55">{lines}</p>')
    button = ""
    if action_url:
        button = (
            f'<p style="margin:24px 0"><a href="{html.escape(action_url, quote=True)}" '
            'style="display:inline-block;background:#14b8a6;'
            'color:#04211c;text-decoration:none;font-weight:800;'
            'padding:12px 22px;border-radius:10px">'
            f'{html.escape(action_label or "Abrir")}</a></p>')
    qr = ""
    if has_qr_image:
        qr = ('<p style="margin:20px 0;text-align:center">'
              '<img src="cid:pixqr@alpsync" alt="QR Code Pix" '
              'width="240" height="240" style="background:#ffffff;'
              'padding:8px;border-radius:12px"></p>')
    pix = ""
    if pix_qr_code:
        pix = (
            '<p style="margin:20px 0 8px;font-weight:800">'
            'Pix copia e cola</p>'
            '<div style="background:#0d131d;border:1px solid #213044;'
            'border-radius:10px;padding:12px;word-break:break-all;'
            'font-family:Consolas,monospace;font-size:13px">'
            f'{html.escape(pix_qr_code)}</div>')
    return f"""<!DOCTYPE html>
<html lang="pt-BR"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>{html.escape(subject)}</title></head>
<body style="margin:0;background:#0a0e13;color:#e8eef6;
font-family:Manrope,Arial,Helvetica,sans-serif">
<div style="max-width:600px;margin:0 auto;padding:28px 18px">
  <div style="margin-bottom:18px">
    <img src="{config.PUBLIC_BASE_URL}/static/logo-alpsync.png"
     alt="AlpSync" height="44"
     style="height:44px;width:auto;display:block;border:0">
  </div>
  <div style="background:#111823;border:1px solid #213044;
  border-radius:16px;padding:26px">
    <h1 style="font-size:22px;line-height:1.25;margin:0 0 18px">
      {html.escape(subject)}</h1>
    {''.join(paragraphs)}
    {qr}
    {pix}
    {button}
  </div>
  <p style="color:#94a7bd;font-size:13px;line-height:1.5;
  margin:18px 4px 0">Mensagem automática do AlpSync sobre a sua
  conta/painel. Se não reconhece este e-mail, ignore-o.</p>
</div></body></html>"""


def _qr_image_bytes(qr_base64: str):
    raw = (qr_base64 or "").strip()
    if raw.startswith("data:") and "," in raw:
        raw = raw.split(",", 1)[1]
    if not raw:
        return None
    try:
        return base64.b64decode(raw, validate=True)
    except Exception:
        return None


def _build_mime(cfg, recipient, subject, body, action_url="",
                action_label="", pix_qr_code="", pix_qr_base64=""):
    message = EmailMessage()
    message["From"] = formataddr((cfg["from_name"], cfg["from_email"]))
    message["To"] = recipient
    message["Subject"] = subject
    message.set_content(body)
    image = _qr_image_bytes(pix_qr_base64)
    message.add_alternative(
        _html_body(subject, body, action_url, action_label,
                   pix_qr_code, has_qr_image=bool(image)),
        subtype="html")
    if image:
        html_part = message.get_payload()[-1]
        html_part.add_related(image, maintype="image", subtype="png",
                              cid="<pixqr@alpsync>",
                              filename="pix-alpsync.png")
    return message


# ---------------- montagem por marco da fila ----------------
class _Skip(Exception):
    """Mensagem que não deve mais ser enviada (vira skipped)."""


def _payload(msg: MessageLog) -> dict:
    try:
        data = json.loads(msg.payload or "{}")
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _issue_token_link(s, msg: MessageLog, purpose: str) -> str:
    """Gera o token agora (só o hash vai ao banco) e devolve o link.
    Repetição de envio gera um token novo e invalida o anterior."""
    payload = _payload(msg)
    token = s.get(AccountToken, payload.get("token_id")) \
        if payload.get("token_id") else None
    if not token or token.purpose != purpose \
            or token.account_id != msg.account_id:
        raise ValueError("Token do e-mail não encontrado.")
    if token.used_at is not None or token.revoked_at is not None:
        raise _Skip("link já utilizado ou substituído; e-mail não "
                    "enviado")
    raw = secrets.token_urlsafe(32)
    token.token_hash = token_hash(raw)
    token.expires_at = utcnow_dt() + (
        timedelta(hours=CONFIRM_TOKEN_HOURS)
        if purpose == "confirm_email"
        else timedelta(minutes=RESET_TOKEN_MINUTES))
    s.commit()
    param = "confirm_token" if purpose == "confirm_email" \
        else "reset_token"
    return f"{config.PUBLIC_BASE_URL}/?{param}={quote(raw)}"


def _issue_admin_token_link(s, msg: MessageLog) -> str:
    """Token de recuperação do administrador: nasce no envio (só o
    hash vai ao banco) e o link aponta para o endereço do admin."""
    payload = _payload(msg)
    token = s.get(AdminToken, payload.get("admin_token_id")) \
        if payload.get("admin_token_id") else None
    if not token or token.purpose != "reset_password":
        raise ValueError("Token do e-mail não encontrado.")
    adm = s.get(AdminUser, token.admin_id)
    if not adm or not adm.email or \
            adm.email != (msg.destination or "").strip().lower():
        raise _Skip("e-mail do administrador mudou; recuperação "
                    "não enviada")
    if token.used_at is not None or token.revoked_at is not None:
        raise _Skip("link já utilizado ou substituído; e-mail não "
                    "enviado")
    raw = secrets.token_urlsafe(32)
    token.token_hash = token_hash(raw)
    token.expires_at = utcnow_dt() + timedelta(
        minutes=RESET_TOKEN_MINUTES)
    s.commit()
    return f"https://admin.{config.DOMAIN}/?reset_token={quote(raw)}"


def _issue_panel_recovery_code(s, msg: MessageLog) -> str:
    """Código de 6 dígitos da recuperação da senha do painel: nasce
    no envio (só o hash PBKDF2 vai ao banco, amarrado ao painel) e
    vale por poucos minutos. Repetição de envio gera um código
    novo e zera as tentativas — vale o e-mail mais recente."""
    payload = _payload(msg)
    row = s.get(PanelRecoveryCode, payload.get("panel_recovery_id")) \
        if payload.get("panel_recovery_id") else None
    if not row or row.panel_id != msg.panel_id \
            or row.account_id != msg.account_id:
        raise ValueError("Código de recuperação não encontrado.")
    if row.used_at is not None or row.revoked_at is not None:
        raise _Skip("código já utilizado ou substituído; e-mail "
                    "não enviado")
    code = f"{secrets.randbelow(1000000):06d}"
    row.code_hash = hash_password(f"{row.panel_id}:{code}")
    row.attempts = 0
    row.expires_at = utcnow_dt() + timedelta(
        minutes=services.PANEL_RECOVERY_CODE_MINUTES)
    s.commit()
    return code


def _payment_and_plan(s, msg: MessageLog):
    payment = s.get(Payment, msg.payment_id) if msg.payment_id else None
    plan = s.get(Plan, payment.plan_id) if payment else None
    return payment, plan


def _build_email(s, cfg, msg: MessageLog, recipient: str) -> EmailMessage:
    account = s.get(Account, msg.account_id) if msg.account_id else None
    panel = s.get(Panel, msg.panel_id) if msg.panel_id else None
    marco = msg.marco
    action_url = ""
    action_label = ""
    pix_qr_code = ""
    pix_qr_base64 = ""
    extra_text = ""

    if marco in ("account_confirmation", "password_reset"):
        if not account:
            raise ValueError("Conta do e-mail não encontrada.")
        if marco == "account_confirmation" and account.email_confirmed:
            raise _Skip("conta já confirmada; e-mail não enviado")
        purpose = "confirm_email" if marco == "account_confirmation" \
            else "reset_password"
        action_url = _issue_token_link(s, msg, purpose)
        action_label = "Confirmar minha conta" \
            if marco == "account_confirmation" else "Redefinir senha"
        context = whatsapp._context(account, panel)
        context["link_confirmacao"] = action_url \
            if marco == "account_confirmation" else ""
        context["link_redefinicao"] = action_url \
            if marco == "password_reset" else ""
    elif marco == "admin_password_reset":
        action_url = _issue_admin_token_link(s, msg)
        action_label = "Redefinir senha do administrador"
        context = whatsapp._context(None, None)
        context["nome"] = "administrador"
        context["primeiro_nome"] = "administrador"
        context["link_confirmacao"] = ""
        context["link_redefinicao"] = action_url
    elif marco == "panel_password_recovery":
        if not account or not panel:
            raise ValueError("Conta/painel do e-mail não encontrado.")
        if panel.account_id != account.id or \
                account.email != (msg.destination or "").strip().lower():
            raise _Skip("dono do painel mudou; código não enviado")
        code = _issue_panel_recovery_code(s, msg)
        context = whatsapp._context(account, panel)
        context["codigo_recuperacao"] = code
        if "{codigo_recuperacao}" not in \
                get_templates()[marco]["body"]:
            extra_text = (f"\n\nSeu código de recuperação é: "
                          f"{code}")
        action_url = services.panel_url(panel.code)
        action_label = "Abrir meu painel"
    elif marco == "welcome":
        if not panel:
            raise ValueError("Painel do e-mail não encontrado.")
        if panel.status == "blocked" or panel.expires_at <= utcnow_dt():
            raise _Skip("painel vencido/bloqueado; boas-vindas não "
                        "enviadas")
        payment, plan = _payment_and_plan(s, msg)
        context = whatsapp._context(account, panel, payment=payment,
                                    plan=plan)
        action_url = services.panel_url(panel.code)
        action_label = "Abrir meu painel"
    elif marco == "renewed":
        if not panel:
            raise ValueError("Painel do e-mail não encontrado.")
        payment, plan = _payment_and_plan(s, msg)
        context = whatsapp._context(account, panel, payment=payment,
                                    plan=plan)
        action_url = services.panel_url(panel.code)
        action_label = "Abrir meu painel"
    elif marco == "referral_discount":
        if not account:
            raise ValueError("Conta do e-mail não encontrada.")
        context = whatsapp._context(account, None,
                                    payload=_payload(msg))
        action_url = config.PUBLIC_BASE_URL
        action_label = "Ver minha indicação"
    elif marco == "pix_charge":
        payment, plan, payload, expires_at = _current_pix_charge(s, msg)
        pix_qr_code = payload.get("pix_qr_code") or ""
        pix_qr_base64 = payload.get("pix_qr_base64") or ""
        if not pix_qr_code and not pix_qr_base64:
            raise ValueError("Cobrança Pix sem QR Code/copia e cola.")
        context = whatsapp._context(account, panel, payment=payment,
                                    plan=plan, payload=payload)
        if expires_at:
            extra_text = (f"\n\nEsta cobrança é válida até "
                          f"{whatsapp._fmt_datetime(expires_at)}.")
        action_url = config.PUBLIC_BASE_URL
        action_label = "Pagar na área do cliente"
    elif marco in ("warn_5", "warn_3", "warn_1", "warn_0", "expired"):
        if not panel:
            raise ValueError("Painel do e-mail não encontrado.")
        if msg.expires_on and \
                msg.expires_on != panel.expires_at.date().isoformat():
            raise _Skip("vencimento mudou (painel renovado); "
                        "aviso não enviado")
        dias = {"warn_5": 5, "warn_3": 3, "warn_1": 1}.get(marco, 0)
        # Cobrança de renovação já gerada e válida vai junto
        # (QR inline + copia e cola), como no WhatsApp.
        charge = whatsapp._pending_renewal_charge(s, panel)
        plan = s.get(Plan, charge.plan_id) if charge else None
        context = whatsapp._context(account, panel, payment=charge,
                                    plan=plan, dias=dias)
        if charge:
            pix_qr_code = charge.pix_qr_code or ""
            pix_qr_base64 = charge.pix_qr_base64 or ""
            if pix_qr_code and "{pix_copia_e_cola}" not in \
                    get_templates()[marco]["body"]:
                extra_text = (
                    f"\n\nPix copia e cola para renovar "
                    f"({whatsapp._fmt_money(charge.amount_cents)}"
                    f"{' — ' + plan.name if plan else ''}):\n"
                    f"{pix_qr_code}")
        action_url = config.PUBLIC_BASE_URL
        action_label = "Renovar na área do cliente"
    else:
        raise _Skip(f"marco desconhecido '{marco}'; e-mail não enviado")

    context.setdefault("link_confirmacao", "")
    context.setdefault("link_redefinicao", "")
    context.setdefault("codigo_recuperacao", "")
    subject, body = render_template(marco, context)
    body = (body + extra_text).strip()
    if action_url and action_url not in body:
        body += f"\n\n{action_label}: {action_url}"
    return _build_mime(cfg, recipient, subject, body,
                       action_url=action_url,
                       action_label=action_label,
                       pix_qr_code=pix_qr_code
                       if marco == "pix_charge" or pix_qr_code else "",
                       pix_qr_base64=pix_qr_base64)


def _current_pix_charge(s, msg: MessageLog):
    """Cobrança Pix atual do pedido (payload pode estar velho se a
    cobrança foi regenerada depois do enfileiramento)."""
    payload = _payload(msg)
    payment, plan = _payment_and_plan(s, msg)
    if payment is not None:
        if payment.status == "paid":
            raise _Skip("pedido já pago; cobrança não enviada")
        if payment.status == "cancelled":
            raise _Skip("pedido cancelado; cobrança não enviada")
        if payment.pix_qr_code or payment.pix_qr_base64:
            payload = {**payload,
                       "pix_qr_code": payment.pix_qr_code,
                       "pix_qr_base64": payment.pix_qr_base64,
                       "amount_cents": payment.amount_cents,
                       "pix_expires_at": payment.pix_expires_at
                       .isoformat(timespec="seconds")
                       if payment.pix_expires_at else None}
            if plan:
                payload["plan_name"] = plan.name
    expires_at = None
    if payload.get("pix_expires_at"):
        try:
            from datetime import datetime, timezone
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
    return payment, plan, payload, expires_at


# ---------------- processador da fila ----------------
def _retry_wait(attempts: int) -> timedelta:
    """Espera antes de repetir uma falha: 2, 4, 8, 16... min (teto 1 h)."""
    return timedelta(minutes=min(60, 2 ** max(1, attempts)))


def _candidates(s, now, limit):
    stale = now - timedelta(minutes=STALE_SENDING_MINUTES)
    rows = (s.query(MessageLog)
            .filter(MessageLog.channel == "email",
                    or_(MessageLog.status == "queued",
                        MessageLog.status == "failed",
                        MessageLog.status == "sending"))
            .order_by(MessageLog.id).all())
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
        if status == "skipped":
            row.detail = ((row.detail or "") +
                          f" [{error}]").strip()[:500] if error \
                else row.detail
        s.commit()


def _send_one(cfg, msg_id) -> str:
    """Envia uma mensagem já reivindicada. Devolve o status final."""
    with models.session() as s:
        msg = s.get(MessageLog, msg_id)
        if not msg:
            return "skipped"
        account = s.get(Account, msg.account_id) if msg.account_id \
            else None
        recipient = (msg.destination or
                     (account.email if account else "")).strip().lower()
        if not services.valid_email(recipient):
            _finish(msg_id, "failed",
                    "E-mail do destinatário inválido.")
            return "failed"
        try:
            message = _build_email(s, cfg, msg, recipient)
        except _Skip as exc:
            _finish(msg_id, "skipped", str(exc))
            return "skipped"
        except ValueError as exc:
            _finish(msg_id, "failed", str(exc))
            return "failed"
    try:
        _send(cfg, message)
    except EmailError as exc:
        _finish(msg_id, "failed", str(exc))
        return "failed"
    except Exception:
        # Nunca vaza detalhe interno (nem a senha SMTP) no registro.
        _finish(msg_id, "failed", "Erro inesperado ao enviar o e-mail.")
        return "failed"
    _finish(msg_id, "sent")
    return "sent"


def process_queue(limit: int = BATCH_LIMIT) -> dict:
    """Envia os e-mails pendentes (mais antigos primeiro).

    Sem SMTP configurado (ou envio pausado no admin), não faz nada:
    tudo fica `queued` sem consumir tentativa. Nunca levanta exceção
    para o agendador — falha de e-mail não quebra cadastro, compra
    ou renovação."""
    result = {"configured": False, "sent": 0, "failed": 0,
              "skipped": 0}
    try:
        cfg = smtp_config()
        if not smtp_configured(cfg) or not cfg["enabled"]:
            return result
        result["configured"] = True
        now = utcnow_dt()
        with models.session() as s:
            candidates = [(row.id, row.status, row.attempts or 0)
                          for row in _candidates(s, now, limit)]
        deadline = time.monotonic() + TIME_BUDGET_SECONDS
        for msg_id, old_status, old_attempts in candidates:
            if time.monotonic() > deadline:
                break  # resto fica para a próxima verificação
            try:
                if not _claim(msg_id, old_status, old_attempts, now):
                    continue  # outro worker pegou / já foi enviado
                status = _send_one(cfg, msg_id)
                if status in result:
                    result[status] += 1
            except Exception:
                continue
    except Exception:
        pass
    return result
