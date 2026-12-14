"""Login do administrador por e-mail + recuperação de senha.

Cobre: login por e-mail (usuário antigo continua aceito na
transição), recuperação completa pelo e-mail (link na fila, token
só como hash, uso único, sessões derrubadas), token vencido,
e-mail desconhecido com resposta genérica e nenhum e-mail
enfileirado, administrador antigo sem e-mail cadastrando o e-mail,
bloqueio após tentativas erradas, limite de pedidos de
recuperação, modelo editável e criação do admin já pelo e-mail
(create_admin/ensure_admin). SMTP simulado, sem credencial real.
"""
import re
from datetime import timedelta

import pytest
from fastapi.testclient import TestClient

from app import config, create_admin, email_delivery, models, saas_api, \
    services
from app.main import app
from app.security import hash_password
from app.tenant_db import utcnow_dt

ADMIN = {"X-Alpsync-Host": "admin.alpsync.xyz"}
ROOT = {"X-Alpsync-Host": "alpsync.xyz"}
FAKE_PASS = "smtp-senha-falsa-9876"
FAKE_HOST = "smtp.teste.exemplo"
GENERIC = ("Se houver um administrador com esse e-mail, enviamos um "
           "link para redefinir a senha. Confira sua caixa de "
           "entrada e o spam.")


class FakeSMTP:
    def __init__(self):
        self.messages = []

    def send(self, cfg, message):
        assert cfg["host"] == FAKE_HOST
        assert cfg["password"] == FAKE_PASS
        self.messages.append(message)

    def to(self, recipient):
        return [m for m in self.messages
                if str(m["To"]).lower() == recipient.lower()]


def text_part(message):
    part = message.get_body(preferencelist=("plain",))
    return part.get_content() if part else ""


def clear_email_settings():
    with models.session() as s:
        (s.query(models.SystemSetting)
         .filter(models.SystemSetting.key.like("smtp_%") |
                 models.SystemSetting.key.like("email_%"))
         .delete(synchronize_session=False))
        s.commit()


@pytest.fixture(scope="module")
def ctx():
    models.init_db()
    services.ensure_admin()
    clear_email_settings()
    with models.session() as s:
        (s.query(models.MessageLog)
         .filter(models.MessageLog.channel == "email",
                 models.MessageLog.status.in_(
                     ("queued", "failed", "sending")))
         .update({"status": "skipped"}, synchronize_session=False))
        s.commit()
    return {"seed": 0}


@pytest.fixture()
def smtp(ctx, monkeypatch):
    fake = FakeSMTP()
    monkeypatch.setattr(email_delivery, "_smtp_send", fake.send)
    services.save_system_settings({
        "email_enabled": "1", "smtp_host": FAKE_HOST,
        "smtp_port": "587", "smtp_security": "starttls",
        "smtp_user": "usuario-smtp-teste", "smtp_password": FAKE_PASS,
        "smtp_from_name": "AlpSync",
        "smtp_from": "nao-responda@alpsync.xyz"})
    yield fake
    clear_email_settings()


def make_admin(ctx, email=None, password="senha-admin-longa-1"):
    ctx["seed"] += 1
    username = f"admteste{ctx['seed']}"
    with models.session() as s:
        adm = models.AdminUser(
            username=username, email=email,
            password_hash=hash_password(password))
        s.add(adm)
        s.commit()
        s.refresh(adm)
        return adm.id, username


def login(identifier, password):
    client = TestClient(app)
    r = client.post("/api/admin/login", headers=ADMIN,
                    json={"email": identifier, "password": password})
    return client, r


def request_and_send_reset(smtp, email):
    """Pede a recuperação, processa a fila e devolve o token do link."""
    r = TestClient(app).post("/api/admin/forgot-password",
                             headers=ADMIN, json={"email": email})
    assert r.status_code == 200, r.text
    assert r.json()["message"] == GENERIC
    result = email_delivery.process_queue()
    assert result["configured"] is True
    sent = smtp.to(email)
    assert len(sent) == 1, [str(m["Subject"]) for m in smtp.messages]
    body = text_part(sent[0])
    match = re.search(r"reset_token=([A-Za-z0-9_\-]+)", body)
    assert match, body
    return sent[0], match.group(1)


def test_login_admin_por_email_e_usuario_antigo(ctx):
    email = "chefe1@teste.com"
    _id, username = make_admin(ctx, email=email)

    client, r = login(email, "senha-admin-longa-1")
    assert r.status_code == 200, r.text
    assert r.json()["email"] == email
    me = client.get("/api/admin/me", headers=ADMIN)
    assert me.status_code == 200
    assert me.json() == {"id": _id, "username": username,
                         "email": email}

    # Usuário antigo continua aceito durante a transição.
    _c, r = login(username, "senha-admin-longa-1")
    assert r.status_code == 200, r.text

    # Senha errada e e-mail desconhecido: mesma resposta genérica.
    _c, r1 = login(email, "senha-errada-123")
    _c, r2 = login("ninguem@teste.com", "senha-errada-123")
    assert r1.status_code == r2.status_code == 401
    assert r1.json()["detail"] == r2.json()["detail"] == \
        "E-mail ou senha inválidos."

    # A API do admin não responde na raiz.
    r = TestClient(app).post(
        "/api/admin/login", headers=ROOT,
        json={"email": email, "password": "senha-admin-longa-1"})
    assert r.status_code == 404


def test_recuperacao_completa_derruba_sessoes(ctx, smtp):
    email = "chefe2@teste.com"
    admin_id, _username = make_admin(ctx, email=email)
    client, r = login(email, "senha-admin-longa-1")
    assert r.status_code == 200

    message, raw_token = request_and_send_reset(smtp, email)
    assert "administrador" in str(message["Subject"]).lower()
    assert f"https://admin.alpsync.xyz/?reset_token={raw_token}" \
        in text_part(message)

    # Só o hash fica no banco; o token bruto não vaza na fila nem
    # na auditoria.
    with models.session() as s:
        token = (s.query(models.AdminToken)
                 .filter_by(admin_id=admin_id).one())
        assert token.token_hash and token.token_hash != raw_token
        assert token.expires_at > utcnow_dt()
        queued = [r for r in s.query(models.MessageLog)
                  .filter_by(channel="email",
                             marco="admin_password_reset").all()
                  if r.destination == email]
        assert len(queued) == 1 and queued[0].status == "sent"
        assert raw_token not in (queued[0].payload or "")
        assert raw_token not in (queued[0].detail or "")
        for row in s.query(models.AuditLog).all():
            assert raw_token not in (row.detail or "")
            assert "senha-admin-longa-1" not in (row.detail or "")

    r = TestClient(app).post(
        "/api/admin/reset-password", headers=ADMIN,
        json={"token": raw_token, "password": "nova-senha-admin-2"})
    assert r.status_code == 200, r.text

    # Sessão antiga derrubada; senha antiga não entra; nova entra.
    assert client.get("/api/admin/me",
                      headers=ADMIN).status_code == 401
    _c, r = login(email, "senha-admin-longa-1")
    assert r.status_code == 401
    _c, r = login(email, "nova-senha-admin-2")
    assert r.status_code == 200, r.text

    # Uso único: o mesmo link não redefine de novo.
    r = TestClient(app).post(
        "/api/admin/reset-password", headers=ADMIN,
        json={"token": raw_token, "password": "outra-senha-admin-3"})
    assert r.status_code == 400
    assert "já utilizado" in r.json()["detail"]


def test_token_vencido_recusado(ctx, smtp):
    email = "chefe3@teste.com"
    admin_id, _username = make_admin(ctx, email=email)
    _message, raw_token = request_and_send_reset(smtp, email)
    with models.session() as s:
        token = (s.query(models.AdminToken)
                 .filter_by(admin_id=admin_id).one())
        token.expires_at = utcnow_dt() - timedelta(minutes=1)
        s.commit()
    r = TestClient(app).post(
        "/api/admin/reset-password", headers=ADMIN,
        json={"token": raw_token, "password": "nova-senha-admin-2"})
    assert r.status_code == 400
    assert "vencido" in r.json()["detail"]
    # Senha continua a antiga.
    _c, r = login(email, "senha-admin-longa-1")
    assert r.status_code == 200


def test_email_desconhecido_resposta_generica(ctx, smtp):
    with models.session() as s:
        tokens_before = s.query(models.AdminToken).count()
    for email in ("desconhecido@teste.com", "não-é-email", ""):
        r = TestClient(app).post("/api/admin/forgot-password",
                                 headers=ADMIN, json={"email": email})
        assert r.status_code == 200, r.text
        assert r.json() == {"ok": True, "message": GENERIC}
    result = email_delivery.process_queue()
    assert smtp.messages == []
    with models.session() as s:
        assert s.query(models.AdminToken).count() == tokens_before
        assert not [r for r in s.query(models.MessageLog)
                    .filter_by(channel="email",
                               marco="admin_password_reset").all()
                    if r.destination == "desconhecido@teste.com"]


def test_admin_antigo_sem_email_cadastra_e_entra_por_ele(ctx, smtp):
    admin_id, username = make_admin(ctx, email=None)
    client, r = login(username, "senha-admin-longa-1")
    assert r.status_code == 200, r.text
    assert r.json()["email"] == ""

    email = "chefe4@teste.com"
    # Senha atual errada não cadastra.
    r = client.post("/api/admin/me/email", headers=ADMIN,
                    json={"email": email, "password": "errada-12345"})
    assert r.status_code == 400
    # E-mail inválido não cadastra.
    r = client.post("/api/admin/me/email", headers=ADMIN,
                    json={"email": "invalido",
                          "password": "senha-admin-longa-1"})
    assert r.status_code == 400
    # Com a senha atual, cadastra e passa a entrar pelo e-mail.
    r = client.post("/api/admin/me/email", headers=ADMIN,
                    json={"email": email.upper(),
                          "password": "senha-admin-longa-1"})
    assert r.status_code == 200, r.text
    assert r.json()["admin"]["email"] == email
    _c, r = login(email, "senha-admin-longa-1")
    assert r.status_code == 200, r.text

    # Outro administrador não pode pegar o mesmo e-mail.
    _id2, username2 = make_admin(ctx, email=None)
    client2, r = login(username2, "senha-admin-longa-1")
    assert r.status_code == 200
    r = client2.post("/api/admin/me/email", headers=ADMIN,
                     json={"email": email,
                           "password": "senha-admin-longa-1"})
    assert r.status_code == 400

    # E a recuperação passa a funcionar para ele.
    _message, raw_token = request_and_send_reset(smtp, email)
    assert raw_token


def test_bloqueio_apos_tentativas_erradas(ctx):
    email = "chefe5@teste.com"
    make_admin(ctx, email=email)
    try:
        for _ in range(5):
            _c, r = login(email, "senha-errada-123")
            assert r.status_code == 401
        # Mesmo com a senha certa, bloqueado temporariamente.
        _c, r = login(email, "senha-admin-longa-1")
        assert r.status_code == 429
    finally:
        with saas_api._ADMIN_LOGIN_LOCK:
            saas_api._ADMIN_LOGIN_FAILS.pop(email, None)
    _c, r = login(email, "senha-admin-longa-1")
    assert r.status_code == 200


def test_limite_de_pedidos_de_recuperacao(ctx, smtp):
    email = "chefe6@teste.com"
    admin_id, _username = make_admin(ctx, email=email)
    for _ in range(3):
        r = TestClient(app).post("/api/admin/forgot-password",
                                 headers=ADMIN, json={"email": email})
        assert r.status_code == 200
        assert r.json()["message"] == GENERIC
    with models.session() as s:
        tokens = (s.query(models.AdminToken)
                  .filter_by(admin_id=admin_id).all())
        assert len(tokens) == 1  # um pedido por minuto
        queued = len([r for r in s.query(models.MessageLog)
                      .filter_by(channel="email",
                                 marco="admin_password_reset",
                                 status="queued").all()
                      if r.destination == email])
        assert queued == 1
    email_delivery.process_queue()
    assert len(smtp.to(email)) == 1


def test_modelo_editavel_do_email_do_admin(ctx, smtp):
    email = "chefe7@teste.com"
    make_admin(ctx, email=email)
    client, r = login(email, "senha-admin-longa-1")
    assert r.status_code == 200
    r = client.get("/api/admin/settings", headers=ADMIN)
    assert r.status_code == 200, r.text
    settings = r.json()["settings"]
    assert settings["email_template_labels"][
        "admin_password_reset"] == \
        "Redefinição de senha do administrador"
    assert "{link_redefinicao}" in settings["email_templates"][
        "admin_password_reset"]["body"]
    r = client.put("/api/admin/settings", headers=ADMIN, json={
        "settings": {"email_templates": {"admin_password_reset": {
            "subject": "Recuperação do admin AlpSync",
            "body": "Abra o link: {link_redefinicao}"}}}})
    assert r.status_code == 200, r.text
    try:
        message, raw_token = request_and_send_reset(smtp, email)
        assert str(message["Subject"]) == "Recuperação do admin AlpSync"
        assert raw_token in text_part(message)
    finally:
        services.save_system_settings({"email_templates": "{}"})


def test_criacao_do_admin_pelo_email(ctx, monkeypatch):
    # create_admin com e-mail como argumento.
    monkeypatch.setenv("ALPSYNC_ADMIN_PASSWORD", "senha-criada-1234")
    monkeypatch.setattr("sys.argv",
                        ["create_admin", "chefe8@teste.com"])
    assert create_admin.main() == 0
    _c, r = login("chefe8@teste.com", "senha-criada-1234")
    assert r.status_code == 200, r.text
    assert r.json()["email"] == "chefe8@teste.com"

    # ensure_admin só com e-mail+senha cria já com e-mail.
    monkeypatch.setattr(config, "ADMIN_EMAIL", "chefe9@teste.com")
    monkeypatch.setattr(config, "ADMIN_USER", "")
    monkeypatch.setattr(config, "ADMIN_PASSWORD", "senha-criada-5678")
    services.ensure_admin()
    _c, r = login("chefe9@teste.com", "senha-criada-5678")
    assert r.status_code == 200, r.text

    # ensure_admin completa o e-mail de um admin antigo (pelo
    # usuário) sem redefinir a senha dele.
    _id, username = make_admin(ctx, email=None,
                               password="senha-antiga-1234")
    monkeypatch.setattr(config, "ADMIN_EMAIL", "chefe10@teste.com")
    monkeypatch.setattr(config, "ADMIN_USER", username)
    monkeypatch.setattr(config, "ADMIN_PASSWORD", "senha-qualquer-99")
    services.ensure_admin()
    _c, r = login("chefe10@teste.com", "senha-antiga-1234")
    assert r.status_code == 200, r.text
