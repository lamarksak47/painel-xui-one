"""Bot central do Telegram: vínculo por painel com isolamento
absoluto (aviso do João nunca vai para o Marcos), código de uso
único com confirmação no painel, webhook com segredo, botão
"Testar bot", sem opção de bot próprio e a regra de só
enviar com item novo."""
import uuid
from datetime import timedelta

import pytest
from fastapi.testclient import TestClient

from app import config, models, services, telegram_bot
from app.main import app
from app.panel import telegram as legacy_tg
from app.tenant_db import TenantDB, utcnow_dt

FAKE_TOKEN = "123456:token-fake-do-bot-central"


@pytest.fixture(autouse=True)
def clean_telegram():
    models.init_db()
    with models.session() as s:
        s.query(models.TelegramDestination).delete()
        s.query(models.TelegramLinkCode).delete()
        s.commit()
    services.delete_system_settings(
        [telegram_bot.TOKEN_KEY, telegram_bot.WEBHOOK_SECRET_KEY,
         telegram_bot.USERNAME_KEY, telegram_bot.NAME_KEY])
    yield
    with models.session() as s:
        s.query(models.TelegramDestination).delete()
        s.query(models.TelegramLinkCode).delete()
        s.commit()
    services.delete_system_settings(
        [telegram_bot.TOKEN_KEY, telegram_bot.WEBHOOK_SECRET_KEY,
         telegram_bot.USERNAME_KEY, telegram_bot.NAME_KEY])


def make_panel():
    code = "tg" + uuid.uuid4().hex[:10]
    with models.session() as s:
        panel = models.Panel(
            code=code, status="active",
            expires_at=utcnow_dt() + timedelta(days=30))
        s.add(panel)
        s.commit()
        return panel.id, code


def fake_api_factory(calls):
    def fake_api(token, method, **kwargs):
        calls.append((method, kwargs))
        if method == "getMe":
            return {"id": 42, "is_bot": True, "first_name": "AlpSync",
                    "username": "AlpSyncBot"}
        if method == "getWebhookInfo":
            return {"url": config.PUBLIC_BASE_URL
                    + telegram_bot.WEBHOOK_PATH}
        return True
    return fake_api


def configure_central(monkeypatch):
    calls = []
    monkeypatch.setattr(telegram_bot, "_api", fake_api_factory(calls))
    st = telegram_bot.configure(FAKE_TOKEN)
    assert st["configured"] and st["username"] == "AlpSyncBot"
    return calls


def add_destination(panel_id, chat_id, title="Destino",
                    chat_type="private", status="active"):
    with models.session() as s:
        row = models.TelegramDestination(
            panel_id=panel_id, chat_id=str(chat_id),
            chat_type=chat_type, title=title, status=status)
        s.add(row)
        s.commit()
        return row.id


def enable_avisos(panel_id, kind="movie"):
    legacy_tg.save_config(TenantDB(panel_id), config.DATA_DIR,
                          enabled={kind: True})


def summary(**kw):
    base = {"kind": "movie", "status": "done", "inserted": 1,
            "updated": 0, "skipped": 0, "finished_date": "13/12/2026",
            "added_by_cat": {"Ação": ["Filme Novo"]},
            "added_counts": {"Ação": 1}}
    base.update(kw)
    return base


def capture_sends(monkeypatch):
    sent = []
    monkeypatch.setattr(
        telegram_bot, "send_message",
        lambda token, chat_id, text: sent.append((str(chat_id), text)))
    return sent


# ---------------- configuração no admin ----------------
def test_configurar_bot_valida_registra_webhook_e_criptografa(monkeypatch):
    calls = configure_central(monkeypatch)
    methods = [m for m, _ in calls]
    assert methods == ["getMe", "setWebhook"]
    webhook = dict(calls[1][1]["json"])
    assert webhook["url"] == "https://alpsync.xyz/webhooks/telegram"
    assert webhook["secret_token"]
    assert webhook["allowed_updates"] == ["message", "channel_post"]
    # Token guardado criptografado, nunca em claro nem na tela.
    with models.session() as s:
        row = s.get(models.SystemSetting, telegram_bot.TOKEN_KEY)
        assert row.value_enc and FAKE_TOKEN not in row.value_enc
        assert not row.value
    settings = services.get_system_settings()
    assert settings[telegram_bot.TOKEN_KEY]["configured"] is True
    assert FAKE_TOKEN not in str(settings)
    assert telegram_bot.status()["username"] == "AlpSyncBot"
    # Remover desativa o webhook e limpa a configuração.
    telegram_bot.remove()
    assert "deleteWebhook" in [m for m, _ in calls]
    assert telegram_bot.status()["configured"] is False
    assert telegram_bot.central_token() == ""


def test_token_invalido_nao_salva_nada(monkeypatch):
    def bad_api(token, method, **kwargs):
        raise telegram_bot.TelegramBotError(
            "Telegram recusou: Unauthorized")
    monkeypatch.setattr(telegram_bot, "_api", bad_api)
    with pytest.raises(telegram_bot.TelegramBotError):
        telegram_bot.configure("token-errado")
    assert telegram_bot.status()["configured"] is False


# ---------------- pareamento e confirmação ----------------
def test_codigo_cria_pendente_e_so_ativa_apos_confirmar(monkeypatch):
    configure_central(monkeypatch)
    sent = capture_sends(monkeypatch)
    panel_a, _ = make_panel()
    panel_b, _ = make_panel()
    enable_avisos(panel_a)
    link = telegram_bot.create_link_code(panel_a)
    assert link["link"].startswith(
        "https://t.me/AlpSyncBot?start=")
    result = telegram_bot.handle_update({"message": {
        "text": f"/start {link['code']}",
        "chat": {"id": 111, "type": "private",
                 "first_name": "João"}}})
    assert result["linked"] is True
    dests_a = telegram_bot.destinations(panel_a)
    assert len(dests_a["pending"]) == 1
    assert dests_a["pending"][0]["title"] == "João"
    assert dests_a["active"] == []
    # Nada vaza para o outro painel.
    assert telegram_bot.destinations(panel_b) == {
        "active": [], "pending": []}
    # Pendente ainda não recebe aviso de sincronia.
    sent.clear()
    assert telegram_bot.notify_panel(
        panel_a, TenantDB(panel_a), config.DATA_DIR, summary()) is False
    assert sent == []
    # Outro painel não confirma o destino do João.
    dest_id = dests_a["pending"][0]["id"]
    with pytest.raises(telegram_bot.TelegramBotError):
        telegram_bot.confirm_destination(panel_b, dest_id)
    # Dono confirma: ativa e o bot avisa "conectado" naquele chat.
    telegram_bot.confirm_destination(panel_a, dest_id)
    assert len(telegram_bot.destinations(panel_a)["active"]) == 1
    assert sent and sent[-1][0] == "111"
    assert "Bot conectado ao AlpSync" in sent[-1][1]
    # Código é de uso único: reusar não cria outro vínculo.
    result = telegram_bot.handle_update({"message": {
        "text": f"/start {link['code']}",
        "chat": {"id": 222, "type": "private",
                 "first_name": "Marcos"}}})
    assert result["linked"] is False
    assert telegram_bot.destinations(panel_b)["pending"] == []


def test_codigo_invalido_expirado_e_canal(monkeypatch):
    configure_central(monkeypatch)
    sent = capture_sends(monkeypatch)
    panel_a, _ = make_panel()
    # Código inválido: recusa sem criar vínculo.
    result = telegram_bot.handle_update({"message": {
        "text": "/start codigo-que-nao-existe",
        "chat": {"id": 111, "type": "private", "first_name": "João"}}})
    assert result["linked"] is False
    assert telegram_bot.destinations(panel_a)["pending"] == []
    assert "inválido ou expirado" in sent[-1][1]
    # Código expirado: idem.
    link = telegram_bot.create_link_code(panel_a)
    with models.session() as s:
        row = s.query(models.TelegramLinkCode).first()
        row.expires_at = utcnow_dt() - timedelta(minutes=1)
        s.commit()
    result = telegram_bot.handle_update({"message": {
        "text": f"/start {link['code']}",
        "chat": {"id": 111, "type": "private", "first_name": "João"}}})
    assert result["linked"] is False
    # Canal: /vincular dentro do canal (channel_post).
    link = telegram_bot.create_link_code(panel_a)
    result = telegram_bot.handle_update({"channel_post": {
        "text": f"/vincular {link['code']}",
        "chat": {"id": -100999, "type": "channel",
                 "title": "Canal do João"}}})
    assert result["linked"] is True
    pending = telegram_bot.destinations(panel_a)["pending"]
    assert len(pending) == 1
    assert pending[0]["chat_type_label"] == "canal"
    assert pending[0]["title"] == "Canal do João"
    # Mensagem comum / bot adicionado sem código: nada acontece.
    assert telegram_bot.handle_update({"message": {
        "text": "oi", "chat": {"id": 5, "type": "private"}}}
    )["ignored"] is True
    assert telegram_bot.handle_update({"my_chat_member": {
        "chat": {"id": -1001, "type": "channel", "title": "X"}}}
    )["ignored"] is True


def test_webhook_sem_segredo_e_recusado(monkeypatch):
    configure_central(monkeypatch)
    capture_sends(monkeypatch)
    panel_a, _ = make_panel()
    link = telegram_bot.create_link_code(panel_a)
    client = TestClient(app)
    update = {"message": {"text": f"/start {link['code']}",
                          "chat": {"id": 111, "type": "private",
                                   "first_name": "João"}}}
    host = {"X-Alpsync-Host": "alpsync.xyz"}
    r = client.post("/webhooks/telegram", headers=host, json=update)
    assert r.status_code == 403
    r = client.post("/webhooks/telegram", json=update, headers={
        **host, "X-Telegram-Bot-Api-Secret-Token": "segredo-errado"})
    assert r.status_code == 403
    assert telegram_bot.destinations(panel_a)["pending"] == []
    secret = services.get_secret_setting(
        telegram_bot.WEBHOOK_SECRET_KEY)
    r = client.post("/webhooks/telegram", json=update, headers={
        **host, "X-Telegram-Bot-Api-Secret-Token": secret})
    assert r.status_code == 200
    assert len(telegram_bot.destinations(panel_a)["pending"]) == 1


# ---------------- isolamento no envio ----------------
def test_aviso_so_vai_para_destinos_do_proprio_painel(monkeypatch):
    configure_central(monkeypatch)
    sent = capture_sends(monkeypatch)
    panel_a, _ = make_panel()   # João
    panel_b, _ = make_panel()   # Marcos
    add_destination(panel_a, 111, "João")
    add_destination(panel_a, -100999, "Canal do João", "channel")
    add_destination(panel_b, 222, "Marcos")
    enable_avisos(panel_a)
    enable_avisos(panel_b)
    assert telegram_bot.notify_panel(
        panel_a, TenantDB(panel_a), config.DATA_DIR, summary()) is True
    assert {chat for chat, _ in sent} == {"111", "-100999"}
    sent.clear()
    assert telegram_bot.notify_panel(
        panel_b, TenantDB(panel_b), config.DATA_DIR, summary()) is True
    assert {chat for chat, _ in sent} == {"222"}


def test_zero_inseridos_nao_envia_e_erro_avisa(monkeypatch):
    configure_central(monkeypatch)
    sent = capture_sends(monkeypatch)
    panel_a, _ = make_panel()
    add_destination(panel_a, 111, "João")
    enable_avisos(panel_a)
    assert telegram_bot.notify_panel(
        panel_a, TenantDB(panel_a), config.DATA_DIR,
        summary(inserted=0)) is False
    assert sent == []
    assert telegram_bot.notify_panel(
        panel_a, TenantDB(panel_a), config.DATA_DIR,
        summary(status="error", inserted=0)) is True
    assert sent and sent[0][0] == "111"


def test_toggle_desligado_nao_envia(monkeypatch):
    configure_central(monkeypatch)
    sent = capture_sends(monkeypatch)
    panel_a, _ = make_panel()
    add_destination(panel_a, 111, "João")
    # Sem ligar o aviso de filmes neste painel.
    assert telegram_bot.notify_panel(
        panel_a, TenantDB(panel_a), config.DATA_DIR, summary()) is False
    assert sent == []


# ---------------- botão Testar bot ----------------
def test_testar_bot_so_destinos_do_proprio_painel(monkeypatch):
    configure_central(monkeypatch)
    sent = capture_sends(monkeypatch)
    panel_a, _ = make_panel()
    panel_b, _ = make_panel()
    add_destination(panel_a, 111, "João")
    add_destination(panel_a, -100999, "Canal do João", "channel")
    add_destination(panel_b, 222, "Marcos")
    result = telegram_bot.send_test(panel_a)
    assert result["ok"] is True
    assert {chat for chat, _ in sent} == {"111", "-100999"}
    assert all("teste do AlpSync" in text for _, text in sent)
    # Painel sem destino: erro claro pedindo para conectar.
    panel_c, _ = make_panel()
    with pytest.raises(telegram_bot.TelegramBotError,
                       match="Conectar Telegram"):
        telegram_bot.send_test(panel_c)


def test_sem_bot_central_configurado(monkeypatch):
    panel_a, _ = make_panel()
    with pytest.raises(telegram_bot.TelegramBotError,
                       match="ainda não foi configurado"):
        telegram_bot.create_link_code(panel_a)
    with pytest.raises(telegram_bot.TelegramBotError,
                       match="ainda não foi configurado"):
        telegram_bot.send_test(panel_a)


# ---------------- sem bot próprio: só o central ----------------
def test_sem_destino_central_nao_envia_e_com_destino_usa_central(monkeypatch):
    configure_central(monkeypatch)
    sent_central = capture_sends(monkeypatch)
    sent_legacy = []
    monkeypatch.setattr(
        legacy_tg, "send_message",
        lambda token, chat_id, text: sent_legacy.append(
            (token, str(chat_id), text)))
    panel_a, _ = make_panel()
    legacy_tg.save_config(TenantDB(panel_a), config.DATA_DIR,
                          token="token-proprio", chat_id="555",
                          enabled={"movie": True})
    # Sem destino central: não envia nada, nem pelo bot próprio
    # antigo guardado, e não quebra.
    assert telegram_bot.notify_panel(
        panel_a, TenantDB(panel_a), config.DATA_DIR, summary()) is False
    assert sent_legacy == []
    assert sent_central == []
    # Com destino central ativo: usa só o central.
    add_destination(panel_a, 111, "João")
    sent_legacy.clear()
    assert telegram_bot.notify_panel(
        panel_a, TenantDB(panel_a), config.DATA_DIR, summary()) is True
    assert [c for c, _ in sent_central] == ["111"]
    assert sent_legacy == []


# ---------------- fluxo completo pelos endpoints do painel ----------------
def test_fluxo_painel_conectar_confirmar_testar(monkeypatch):
    configure_central(monkeypatch)
    sent = capture_sends(monkeypatch)
    code = "tgfluxo" + uuid.uuid4().hex[:6]
    data = services.create_standalone_panel(
        "admin", None, code, utcnow_dt() + timedelta(days=30))
    host = {"X-Alpsync-Host": f"{code}.alpsync.xyz"}
    client = TestClient(app)
    r = client.post("/api/auth/login", headers=host, json={
        "username": "admin",
        "password": data["panel_temp_password"]})
    assert r.status_code == 200, r.text
    r = client.get("/api/telegram", headers=host)
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["central"]["configured"] is True
    assert body["central"]["username"] == "AlpSyncBot"
    assert body["destinations"] == {"active": [], "pending": []}
    assert "configured" not in body and "chat_id" not in body
    assert "token_tail" not in body
    # Testar sem destino conectado: erro claro.
    r = client.post("/api/telegram/test-bot", headers=host)
    assert r.status_code == 400
    assert "Conectar Telegram" in r.json()["detail"]
    # Conectar -> código; webhook -> pendente; confirmar -> ativo.
    r = client.post("/api/telegram/connect", headers=host)
    assert r.status_code == 200, r.text
    link_code = r.json()["code"]
    telegram_bot.handle_update({"message": {
        "text": f"/start {link_code}",
        "chat": {"id": 777, "type": "private",
                 "first_name": "Cliente"}}})
    r = client.get("/api/telegram", headers=host)
    pending = r.json()["destinations"]["pending"]
    assert len(pending) == 1 and pending[0]["title"] == "Cliente"
    r = client.post(
        f"/api/telegram/destinations/{pending[0]['id']}/confirm",
        headers=host)
    assert r.status_code == 200, r.text
    assert len(r.json()["status"]["destinations"]["active"]) == 1
    # Testar bot agora envia para o destino confirmado.
    sent.clear()
    r = client.post("/api/telegram/test-bot", headers=host)
    assert r.status_code == 200, r.text
    assert r.json()["ok"] is True
    assert [c for c, _ in sent] == ["777"]
    # Desvincular pelo painel.
    dest_id = pending[0]["id"]
    r = client.delete(f"/api/telegram/destinations/{dest_id}",
                      headers=host)
    assert r.status_code == 200, r.text
    assert r.json()["status"]["destinations"]["active"] == []


# ---------------- admin: contadores e desconectar ----------------
def test_admin_overview_contadores_e_desconectar_isolado(monkeypatch):
    configure_central(monkeypatch)
    sent = capture_sends(monkeypatch)
    panel_a, code_a = make_panel()
    panel_b, code_b = make_panel()
    dest_canal = add_destination(panel_a, -1001, "Canal do João",
                                 chat_type="channel")
    add_destination(panel_a, 111, "João", chat_type="private")
    dest_b = add_destination(panel_b, 222, "Marcos",
                             chat_type="private")
    add_destination(panel_b, 333, "Pendente", status="pending")
    ov = telegram_bot.admin_overview()
    assert ov["counts"]["panels"] == 2
    assert ov["counts"]["channels"] == 1
    assert ov["counts"]["privates"] == 2
    assert ov["counts"]["pending"] == 1
    by_code = {d["panel_code"] for d in ov["destinations"]}
    assert by_code == {code_a, code_b}
    # Desconectar o canal do João não afeta os outros destinos.
    result = telegram_bot.admin_disconnect(dest_canal)
    assert result["destination"]["panel_code"] == code_a
    ov = telegram_bot.admin_overview()
    assert ov["counts"]["channels"] == 0
    assert ov["counts"]["privates"] == 2
    # Aviso do painel B continua indo só para o destino dele.
    enable_avisos(panel_b)
    assert telegram_bot.notify_panel(
        panel_b, TenantDB(panel_b), config.DATA_DIR,
        summary()) is True
    assert [c for c, _ in sent] == ["222"]
    # Desconectar de novo: erro claro, nada quebra.
    with pytest.raises(telegram_bot.TelegramBotError):
        telegram_bot.admin_disconnect(dest_canal)
    assert dest_b  # destino do outro painel intacto
