"""Bot central do Telegram (avisos de sincronia de todos os painéis).

Um único bot do AlpSync, configurado pelo administrador na
seção Bot Telegram do admin. O cliente não cria bot nem cola token: no painel dele
clica em "Conectar Telegram", recebe um código de pareamento de uso
único e usa no Telegram — /start <código> no privado ou
/vincular <código> no grupo/canal (com o bot como administrador).

Isolamento absoluto (requisito do Alan): o código nasce ligado a um
panel_id, o destino (chat) fica gravado nesse painel e só vira ativo
depois que o dono confirma no painel. O aviso de uma sincronia
procura destinos SOMENTE pelo panel_id daquele job — o aviso do João
nunca vai para o canal do Marcos. Bot adicionado a um canal sem
código não recebe nada.

Painel sem destino central conectado simplesmente não recebe aviso
(a sincronia roda normal). A configuração antiga de bot próprio,
se existir guardada, não é usada nem apagada. O backup pelo
Telegram é separado e não passa por aqui.

O token central e o segredo do webhook ficam criptografados
(Fernet) nas configurações do sistema, mascarados na tela e nunca
vão para log. Falha de envio nunca quebra a sincronia.
"""
import hashlib
import io
import re
import secrets
import time
from datetime import timedelta

import requests

from . import config, models, services
from .models import TelegramDestination, TelegramLinkCode
from .panel import telegram as legacy_tg
from .tenant_db import utcnow_dt

API_BASE = "https://api.telegram.org"
TIMEOUT = 15
WEBHOOK_PATH = "/webhooks/telegram"
LINK_CODE_TTL_MINUTES = 15

TOKEN_KEY = "telegram_central_token"
WEBHOOK_SECRET_KEY = "telegram_central_webhook_secret"
USERNAME_KEY = "telegram_central_username"
NAME_KEY = "telegram_central_name"

CONNECTED_TEXT = ("✅ Bot conectado ao AlpSync! As atualizações do "
                  "seu painel serão enviadas aqui.")
TEST_TEXT = ("✅ Bot conectado! Este é um teste do AlpSync: as "
             "atualizações do seu painel chegarão aqui.")
PENDING_TEXT = ("Quase lá! Volte ao seu painel AlpSync e confirme "
                "este destino na área do Telegram para começar a "
                "receber as atualizações.")
INVALID_CODE_TEXT = ("Código inválido ou expirado. Gere um código "
                     "novo no seu painel AlpSync, em Notificação "
                     "no Telegram, e tente de novo.")
ALREADY_TEXT = ("Este destino já está conectado ao seu painel "
                "AlpSync. ✅")
START_HELP_TEXT = ("Olá! Eu sou o bot de avisos do AlpSync. Para "
                   "conectar, abra o seu painel, clique em "
                   "\"Conectar Telegram\" e use o link ou o código "
                   "que ele mostrar.")

CHAT_TYPE_LABEL = {"private": "privado", "group": "grupo",
                   "supergroup": "grupo", "channel": "canal"}


class TelegramBotError(Exception):
    """Erro claro para a tela (sem token na mensagem)."""

    def __init__(self, message, retry_after=None):
        super().__init__(message)
        self.retry_after = retry_after


# ---------------- API do Telegram ----------------
def _api(token, method, **kwargs):
    """Chamada à Bot API. Erro vira TelegramBotError com a descrição
    do Telegram (sem o token); 429 carrega o retry_after."""
    url = f"{API_BASE}/bot{token}/{method}"
    try:
        resp = requests.post(url, timeout=TIMEOUT, **kwargs)
    except Exception as exc:
        raise TelegramBotError(
            f"não foi possível falar com o Telegram: "
            f"{type(exc).__name__}")
    try:
        payload = resp.json()
    except Exception:
        payload = {}
    if not resp.ok or not payload.get("ok"):
        desc = (payload.get("description")
                or f"HTTP {resp.status_code}").strip()
        retry_after = ((payload.get("parameters") or {})
                       .get("retry_after"))
        raise TelegramBotError(f"Telegram recusou: {desc}",
                               retry_after=retry_after)
    return payload.get("result")


def _api_with_retry(token, method, **kwargs):
    """Respeita o rate limit do Telegram de forma simples: em 429,
    espera o retry_after (com teto) e tenta mais uma vez."""
    try:
        return _api(token, method, **kwargs)
    except TelegramBotError as exc:
        if not exc.retry_after:
            raise
        time.sleep(min(float(exc.retry_after), 60))
        return _api(token, method, **kwargs)


def send_message(token, chat_id, text):
    return _api_with_retry(token, "sendMessage",
                           json={"chat_id": chat_id, "text": text})


def send_document(token, chat_id, filename, content, caption=""):
    files = {"document": (filename, io.BytesIO(content.encode("utf-8")))}
    data = {"chat_id": str(chat_id), "caption": caption[:1024]}
    return _api_with_retry(token, "sendDocument", data=data, files=files)


# ---------------- configuração central (admin) ----------------
def central_token() -> str:
    try:
        return services.get_secret_setting(TOKEN_KEY) or ""
    except Exception:
        return ""


def bot_username() -> str:
    return (services.get_plain_setting(USERNAME_KEY) or "").strip()


def status() -> dict:
    """O que as telas mostram: configurado ou não e o @username.
    Nunca o token."""
    token = central_token()
    username = bot_username()
    return {"configured": bool(token and username),
            "username": username,
            "name": (services.get_plain_setting(NAME_KEY) or "").strip(),
            "webhook_url": config.PUBLIC_BASE_URL + WEBHOOK_PATH}


def configure(token: str) -> dict:
    """Valida o token com getMe, registra o webhook (com segredo) e
    só então grava tudo criptografado. Token inválido não altera a
    configuração atual."""
    token = (token or "").strip()
    if not token:
        raise TelegramBotError(
            "Cole o token do bot criado no @BotFather.")
    me = _api(token, "getMe")
    if not me or not me.get("is_bot") or not me.get("username"):
        raise TelegramBotError(
            "Esse token não é de um bot válido do Telegram.")
    username = me["username"]
    name = (me.get("first_name") or "").strip()
    secret = secrets.token_urlsafe(32)
    _api(token, "setWebhook", json={
        "url": config.PUBLIC_BASE_URL + WEBHOOK_PATH,
        "secret_token": secret,
        "allowed_updates": ["message", "channel_post"],
        "drop_pending_updates": True,
    })
    old_token = central_token()
    services.save_system_settings({
        TOKEN_KEY: token,
        WEBHOOK_SECRET_KEY: secret,
        USERNAME_KEY: username,
        NAME_KEY: name,
    })
    if old_token and old_token != token:
        # Bot antigo não recebe mais nada: o webhook dele é removido
        # (e, mesmo se falhar, o segredo novo recusa o antigo).
        try:
            _api(old_token, "deleteWebhook")
        except Exception:
            pass
    return status()


def remove() -> dict:
    """Remove o token central e desativa o webhook. Os vínculos dos
    painéis ficam guardados: se o mesmo bot for cadastrado de novo,
    voltam a funcionar."""
    token = central_token()
    if token:
        try:
            _api(token, "deleteWebhook")
        except Exception:
            pass
    services.delete_system_settings(
        [TOKEN_KEY, WEBHOOK_SECRET_KEY, USERNAME_KEY, NAME_KEY])
    return status()


def test_connection() -> dict:
    """Botão do admin: confirma getMe + webhook registrado."""
    token = central_token()
    if not token:
        raise TelegramBotError(
            "Bot do Telegram ainda não configurado. Crie o bot no "
            "@BotFather e cole o token aqui.")
    me = _api(token, "getMe")
    info = _api(token, "getWebhookInfo") or {}
    expected = config.PUBLIC_BASE_URL + WEBHOOK_PATH
    webhook_ok = (info.get("url") or "") == expected
    username = (me or {}).get("username") or bot_username()
    return {"ok": True, "username": username,
            "webhook_ok": webhook_ok,
            "message": (f"Bot @{username} conectado"
                        + (" e webhook ativo." if webhook_ok else
                           ", mas o webhook não está apontando "
                           "para o AlpSync — salve o token de novo "
                           "para registrar."))}


def webhook_secret_ok(header_value) -> bool:
    """O Telegram manda o segredo no header
    X-Telegram-Bot-Api-Secret-Token. Sem segredo configurado ou com
    segredo diferente, o webhook é recusado."""
    try:
        secret = services.get_secret_setting(WEBHOOK_SECRET_KEY) or ""
    except Exception:
        secret = ""
    if not secret or not header_value:
        return False
    return secrets.compare_digest(str(header_value), secret)


# ---------------- vínculo painel <-> destino ----------------
def _code_hash(code: str) -> str:
    return hashlib.sha256((code or "").strip().encode()).hexdigest()


def create_link_code(panel_id: int) -> dict:
    """Gera o código de pareamento deste painel (uso único, ~15
    min, só o hash gravado). Gerar um novo invalida os anteriores
    ainda não usados deste painel."""
    st = status()
    if not st["configured"]:
        raise TelegramBotError(
            "O bot do Telegram do AlpSync ainda não foi configurado "
            "pelo administrador. Assim que ele estiver ativo, o "
            "botão de conectar libera aqui.")
    code = secrets.token_urlsafe(24)
    now = utcnow_dt()
    with models.session() as s:
        (s.query(TelegramLinkCode)
         .filter_by(panel_id=panel_id, used_at=None)
         .update({"used_at": now}, synchronize_session=False))
        s.add(TelegramLinkCode(
            panel_id=panel_id, code_hash=_code_hash(code),
            expires_at=now + timedelta(minutes=LINK_CODE_TTL_MINUTES)))
        s.commit()
    username = st["username"]
    return {"code": code, "username": username,
            "link": f"https://t.me/{username}?start={code}",
            "expires_in_minutes": LINK_CODE_TTL_MINUTES}


def _destination_dict(row) -> dict:
    return {"id": row.id, "chat_id": row.chat_id,
            "chat_type": row.chat_type,
            "chat_type_label": CHAT_TYPE_LABEL.get(row.chat_type,
                                                   row.chat_type),
            "title": row.title or "",
            "username": row.username or "",
            "status": row.status,
            "created_at": (row.created_at.isoformat(timespec="seconds")
                           if row.created_at else None)}


def destinations(panel_id: int) -> dict:
    """Destinos DESTE painel, separados em ativos e pendentes."""
    with models.session() as s:
        rows = (s.query(TelegramDestination)
                .filter_by(panel_id=panel_id)
                .order_by(TelegramDestination.id).all())
        active = [_destination_dict(r) for r in rows
                  if r.status == "active"]
        pending = [_destination_dict(r) for r in rows
                   if r.status == "pending"]
    return {"active": active, "pending": pending}


def _active_destinations(panel_id: int):
    with models.session() as s:
        rows = (s.query(TelegramDestination)
                .filter_by(panel_id=panel_id, status="active")
                .order_by(TelegramDestination.id).all())
        return [_destination_dict(r) for r in rows]


def confirm_destination(panel_id: int, destination_id: int) -> dict:
    """Confirmação no painel: só o dono daquele painel confirma o
    destino pendente dele. Ao ativar, o bot avisa no destino."""
    with models.session() as s:
        row = (s.query(TelegramDestination)
               .filter_by(id=destination_id, panel_id=panel_id)
               .first())
        if not row:
            raise TelegramBotError("Destino não encontrado neste painel.")
        was_pending = row.status != "active"
        row.status = "active"
        row.confirmed_at = utcnow_dt()
        s.commit()
        result = _destination_dict(row)
    warning = ""
    if was_pending:
        token = central_token()
        if token:
            try:
                send_message(token, result["chat_id"], CONNECTED_TEXT)
            except Exception as exc:
                warning = (f"Destino confirmado, mas o aviso de "
                           f"conexão não foi entregue: {exc}")
    return {"destination": result, "warning": warning}


def remove_destination(panel_id: int, destination_id: int) -> dict:
    """Desvincula (ativo) ou recusa (pendente) um destino DESTE
    painel. Destino de outro painel não é encontrado."""
    with models.session() as s:
        row = (s.query(TelegramDestination)
               .filter_by(id=destination_id, panel_id=panel_id)
               .first())
        if not row:
            raise TelegramBotError("Destino não encontrado neste painel.")
        result = _destination_dict(row)
        s.delete(row)
        s.commit()
    return {"destination": result}


# ---------------- webhook (updates do Telegram) ----------------
_COMMAND_RE = re.compile(
    r"^/(start|vincular)(?:@([A-Za-z0-9_]+))?(?:\s+(\S+))?\s*$")


def _chat_title(chat: dict) -> str:
    title = (chat.get("title") or "").strip()
    if title:
        return title
    name = " ".join(x for x in [(chat.get("first_name") or "").strip(),
                                (chat.get("last_name") or "").strip()]
                    if x)
    if name:
        return name
    username = (chat.get("username") or "").strip()
    return f"@{username}" if username else "Telegram"


def _reply(chat_id, text):
    token = central_token()
    if not token:
        return
    try:
        send_message(token, chat_id, text)
    except Exception:
        pass  # resposta do webhook nunca pode derrubar o endpoint


def handle_update(update: dict) -> dict:
    """Processa um update do webhook. Só age em /start <código> e
    /vincular <código>; qualquer outra coisa (inclusive o bot ser
    adicionado a um canal) não cria vínculo nem recebe aviso."""
    if not isinstance(update, dict):
        return {"ok": True, "ignored": True}
    message = update.get("message") or update.get("channel_post") or {}
    if not isinstance(message, dict):
        return {"ok": True, "ignored": True}
    chat = message.get("chat") or {}
    chat_id = chat.get("id")
    text = (message.get("text") or "").strip()
    if chat_id is None or not text.startswith("/"):
        return {"ok": True, "ignored": True}
    match = _COMMAND_RE.match(text)
    if not match:
        return {"ok": True, "ignored": True}
    _command, mentioned, code = match.groups()
    username = bot_username()
    if mentioned and username and \
            mentioned.lower() != username.lower():
        return {"ok": True, "ignored": True}  # comando p/ outro bot
    if not code:
        if (chat.get("type") or "") == "private":
            _reply(chat_id, START_HELP_TEXT)
        return {"ok": True, "ignored": True}

    now = utcnow_dt()
    with models.session() as s:
        # Consumo atômico do código: só quem grava used_at primeiro
        # usa; código inválido/expirado/já usado não casa com nada.
        updated = (s.query(TelegramLinkCode)
                   .filter(TelegramLinkCode.code_hash == _code_hash(code),
                           TelegramLinkCode.used_at.is_(None),
                           TelegramLinkCode.expires_at > now)
                   .update({"used_at": now},
                           synchronize_session=False))
        if not updated:
            s.rollback()
            _reply(chat_id, INVALID_CODE_TEXT)
            return {"ok": True, "linked": False}
        link = (s.query(TelegramLinkCode)
                .filter_by(code_hash=_code_hash(code)).first())
        panel_id = link.panel_id
        row = (s.query(TelegramDestination)
               .filter_by(panel_id=panel_id, chat_id=str(chat_id))
               .first())
        already_active = bool(row and row.status == "active")
        if row is None:
            row = TelegramDestination(panel_id=panel_id,
                                      chat_id=str(chat_id))
            s.add(row)
        row.chat_type = (chat.get("type") or "private").strip()
        row.title = _chat_title(chat)
        row.username = (chat.get("username") or "").strip() or None
        if not already_active:
            row.status = "pending"
            row.confirmed_at = None
        s.commit()
    _reply(chat_id, ALREADY_TEXT if already_active else PENDING_TEXT)
    return {"ok": True, "linked": True, "already_active": already_active}


# ---------------- teste e envio dos avisos ----------------
def send_test(panel_id: int) -> dict:
    """Botão "Testar bot": envia para cada destino ativo DESTE
    painel e devolve o resultado por destino."""
    token = central_token()
    if not token or not bot_username():
        raise TelegramBotError(
            "O bot do Telegram do AlpSync ainda não foi configurado "
            "pelo administrador.")
    dests = _active_destinations(panel_id)
    if not dests:
        raise TelegramBotError(
            "Nenhum destino conectado ainda. Clique em \"Conectar "
            "Telegram\", use o código no Telegram e confirme o "
            "destino aqui no painel antes de testar.")
    results = []
    for dest in dests:
        try:
            send_message(token, dest["chat_id"], TEST_TEXT)
            results.append({"destination": dest, "ok": True,
                            "message": "enviado"})
        except Exception as exc:
            results.append({"destination": dest, "ok": False,
                            "message": str(exc)})
    sent = sum(1 for r in results if r["ok"])
    return {"ok": sent > 0, "results": results,
            "message": (f"Teste enviado para {sent} de "
                        f"{len(results)} destino(s) conectado(s) — "
                        f"confira no Telegram."
                        if sent else
                        "Não foi possível enviar o teste para "
                        "nenhum destino. Veja o erro em cada um.")}


def notify_panel(panel_id, db, data_dir, summary) -> bool:
    """Aviso de fim de sincronia deste painel.

    - Respeita o liga/desliga por tipo e a regra vigente (só envia
      com item novo; erro/aborto avisam) via build_messages.
    - Envia somente pelo bot central, para os destinos deste
      panel_id. Sem destino conectado (ou sem bot central
      configurado), não envia nada e a sincronia segue normal.
    Nunca levanta exceção: falha vira log no painel."""
    kind = (summary or {}).get("kind") or ""
    try:
        cfg = legacy_tg.load_config(db, data_dir)
        if not cfg["enabled"].get(kind):
            return False
        actions = legacy_tg.build_messages(kind, summary)
        if not actions:
            return False
        token = central_token()
        dests = _active_destinations(panel_id) if panel_id else []
        if not token or not dests:
            return False
        sent_any = False
        for dest in dests:
            try:
                for action in actions:
                    if action[0] == "msg":
                        send_message(token, dest["chat_id"], action[1])
                    else:
                        _, caption, fname, content = action
                        send_document(token, dest["chat_id"], fname,
                                      content, caption)
                sent_any = True
            except Exception as exc:
                db.log(f"Telegram: falha ao enviar o resultado da "
                       f"sincronia ({kind}) para "
                       f"{dest['title'] or dest['chat_id']}: {exc}",
                       level="warning",
                       job_id=(summary or {}).get("job_id"))
        if sent_any:
            db.log(f"Telegram: resultado da sincronia ({kind}) "
                   f"enviado pelo bot central para "
                   f"{len(dests)} destino(s).",
                   job_id=(summary or {}).get("job_id"))
        return sent_any
    except Exception:
        return False


# ---------------- admin: quem está usando o bot ----------------
def admin_overview() -> dict:
    """Contadores e lista de destinos para a seção Bot Telegram do
    admin: quantos clientes/painéis, canais e privados conectados,
    e cada vínculo (painel, cliente, destino, desde quando)."""
    with models.session() as s:
        rows = (s.query(TelegramDestination, models.Panel,
                        models.Account)
                .join(models.Panel,
                      models.Panel.id == TelegramDestination.panel_id)
                .outerjoin(models.Account,
                           models.Account.id == models.Panel.account_id)
                .order_by(TelegramDestination.id).all())
        items = []
        for dest, panel, account in rows:
            item = _destination_dict(dest)
            item.update({
                "panel_id": panel.id,
                "panel_code": panel.code,
                "client_name": account.name if account else "",
                "client_email": account.email if account else "",
                "confirmed_at": (dest.confirmed_at.isoformat(
                    timespec="seconds") if dest.confirmed_at else None),
            })
            items.append(item)
    active = [i for i in items if i["status"] == "active"]
    counts = {
        "panels": len({i["panel_id"] for i in active}),
        "clients": len({i["client_email"] for i in active
                        if i["client_email"]}),
        "channels": sum(1 for i in active
                        if i["chat_type"] == "channel"),
        "privates": sum(1 for i in active
                        if i["chat_type"] == "private"),
        "groups": sum(1 for i in active
                      if i["chat_type"] in ("group", "supergroup")),
        "destinations": len(active),
        "pending": len(items) - len(active),
    }
    return {"bot": status(), "counts": counts, "destinations": items}


def admin_disconnect(destination_id: int) -> dict:
    """Desconecta um destino pelo admin: corta só aquele vínculo
    (aquele painel naquele chat), sem afetar os outros."""
    with models.session() as s:
        row = (s.query(TelegramDestination)
               .filter_by(id=destination_id).first())
        if not row:
            raise TelegramBotError("Destino não encontrado.")
        panel = s.query(models.Panel).filter_by(
            id=row.panel_id).first()
        result = _destination_dict(row)
        result["panel_code"] = panel.code if panel else ""
        s.delete(row)
        s.commit()
    return {"destination": result}
