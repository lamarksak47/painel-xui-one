"""Fase 4 — e-mail transacional via SMTP, tudo simulado (sem rede,
sem credencial real).

Cobre: transporte SMTP (SSL/STARTTLS/sem criptografia, login, erro
sem vazar a senha), configuração mascarada no admin + e-mail de
teste, confirmação de conta e redefinição de senha com token de uso
único/com validade (só o hash no banco), todos os tipos de e-mail
(compra, Pix com QR inline + copia e cola, renovação, régua
5/3/1/0/vencido), modelos editáveis, fila com retry limitado, sem
configuração mantém queued, e-mail fora não quebra cadastro/compra/
renovação e o agendador enfileirando e-mail junto do WhatsApp.
"""
import base64
import hashlib
import json
import re
from datetime import timedelta

import pytest
from fastapi.testclient import TestClient

from app import email_delivery, models, pix_checkout, scheduler, services
from app.main import app
from app.tenant_db import utcnow_dt

ROOT = {"X-Alpsync-Host": "alpsync.xyz"}
ADMIN = {"X-Alpsync-Host": "admin.alpsync.xyz"}
FAKE_PASS = "smtp-senha-falsa-4321"
FAKE_HOST = "smtp.teste.exemplo"


def valid_cpf(seed: int) -> str:
    digits = [int(c) for c in f"{seed:09d}"]
    for size in (9, 10):
        total = sum(digits[i] * (size + 1 - i) for i in range(size))
        check = (total * 10) % 11
        digits.append(0 if check == 10 else check)
    return "".join(str(d) for d in digits)


class FakeSMTP:
    """Mock do envio SMTP: registra as mensagens montadas."""

    def __init__(self):
        self.messages = []       # EmailMessage
        self.fail_recipients = set()

    def send(self, cfg, message):
        assert cfg["host"] == FAKE_HOST
        assert cfg["password"] == FAKE_PASS
        if str(message["To"]).lower() in self.fail_recipients:
            raise OSError("conexao recusada (simulado)")
        self.messages.append(message)

    def to(self, recipient):
        return [m for m in self.messages
                if str(m["To"]).lower() == recipient.lower()]

    def subjects_to(self, recipient):
        return [str(m["Subject"]) for m in self.to(recipient)]


def text_part(message):
    part = message.get_body(preferencelist=("plain",))
    return part.get_content() if part else ""


def html_part(message):
    part = message.get_body(preferencelist=("html",))
    return part.get_content() if part else ""


def inline_images(message):
    return [part for part in message.walk()
            if part.get_content_type() == "image/png"]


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
    # Fila de e-mail das fases anteriores não interfere nesta suíte.
    with models.session() as s:
        (s.query(models.MessageLog)
         .filter(models.MessageLog.channel == "email",
                 models.MessageLog.status.in_(
                     ("queued", "failed", "sending")))
         .update({"status": "skipped"}, synchronize_session=False))
        s.commit()
    admin = TestClient(app)
    r = admin.post("/api/admin/login", headers=ADMIN,
                   json={"username": "admin",
                         "password": "senha-admin-teste"})
    assert r.status_code == 200, r.text
    r = admin.post("/api/admin/plans", headers=ADMIN,
                   json={"name": "Email Mensal", "price": 49.90,
                         "period_days": 30, "active": True})
    assert r.status_code == 200, r.text
    return {"admin": admin, "plan": r.json()["plan"], "seed": 800000000}


def configure_smtp(ctx):
    r = ctx["admin"].put("/api/admin/settings", headers=ADMIN, json={
        "settings": {"email_enabled": "1",
                     "smtp_host": FAKE_HOST, "smtp_port": "587",
                     "smtp_security": "starttls",
                     "smtp_user": "usuario-smtp-teste",
                     "smtp_password": FAKE_PASS,
                     "smtp_from_name": "AlpSync",
                     "smtp_from": "nao-responda@alpsync.xyz"}})
    assert r.status_code == 200, r.text


@pytest.fixture()
def smtp(ctx, monkeypatch):
    fake = FakeSMTP()
    monkeypatch.setattr(email_delivery, "_smtp_send", fake.send)
    configure_smtp(ctx)
    yield fake
    clear_email_settings()


def make_account(ctx, password="senha-cliente-1"):
    ctx["seed"] += 149
    seed = ctx["seed"]
    email = f"email{seed}@teste.com"
    acc = services.create_account(
        "Cliente Email", email, valid_cpf(seed),
        f"5511988{seed % 100000:05d}"[:13], password)
    return acc, email


def buy_and_confirm(ctx, acc):
    pay = services.create_purchase(acc.id, ctx["plan"]["id"])
    return services.confirm_payment(pay.id, actor="teste")


def process():
    return email_delivery.process_queue(limit=500)


def queue_email(acc, panel_id, marco, expires_on="", payload=None,
                payment_id=None):
    with models.session() as s:
        row = models.MessageLog(
            account_id=acc.id, panel_id=panel_id, payment_id=payment_id,
            channel="email", marco=marco, expires_on=expires_on,
            destination=acc.email, detail="teste",
            payload=json.dumps(payload) if payload else "")
        s.add(row)
        s.commit()
        return row.id


def get_message(msg_id):
    with models.session() as s:
        row = s.get(models.MessageLog, msg_id)
        s.expunge(row)
        return row


def extract_token(message, param):
    match = re.search(param + r"=([A-Za-z0-9_\-]+)", text_part(message))
    assert match, text_part(message)
    return match.group(1)


# ---------------- transporte SMTP ----------------
def test_transporte_smtp_seguranca_e_login(monkeypatch):
    calls = []

    class FakeServer:
        def __init__(self, kind, host, port, timeout=None, context=None):
            calls.append(("connect", kind, host, port, bool(context)))

        def ehlo(self):
            calls.append(("ehlo",))

        def starttls(self, context=None):
            calls.append(("starttls", bool(context)))

        def login(self, user, password):
            calls.append(("login", user, password))

        def send_message(self, message):
            calls.append(("send", str(message["Subject"])))

        def quit(self):
            calls.append(("quit",))

    monkeypatch.setattr(email_delivery.smtplib, "SMTP",
                        lambda *a, **k: FakeServer("plain", *a, **k))
    monkeypatch.setattr(email_delivery.smtplib, "SMTP_SSL",
                        lambda *a, **k: FakeServer("ssl", *a, **k))
    base = {"host": FAKE_HOST, "user": "u-teste",
            "password": FAKE_PASS, "from_name": "AlpSync",
            "from_email": "nao-responda@alpsync.xyz", "enabled": True}
    message = email_delivery._build_mime(
        base, "destino@teste.com", "Assunto", "Corpo")

    email_delivery._smtp_send({**base, "port": 465, "security": "ssl"},
                              message)
    assert calls[0] == ("connect", "ssl", FAKE_HOST, 465, True)
    assert ("starttls", True) not in calls
    assert ("login", "u-teste", FAKE_PASS) in calls

    calls.clear()
    email_delivery._smtp_send(
        {**base, "port": 587, "security": "starttls"}, message)
    assert calls[0][:4] == ("connect", "plain", FAKE_HOST, 587)
    assert ("starttls", True) in calls

    calls.clear()
    email_delivery._smtp_send(
        {**base, "port": 25, "security": "none", "user": "",
         "password": ""}, message)
    assert ("starttls", True) not in calls
    assert not any(c[0] == "login" for c in calls)
    assert ("send", "Assunto") in calls


def test_erro_smtp_sem_vazar_senha(ctx, smtp):
    smtp.fail_recipients.add("falha@teste.com")
    with pytest.raises(email_delivery.EmailError) as exc:
        email_delivery.send_test_email("falha@teste.com")
    assert FAKE_PASS not in str(exc.value)
    assert FAKE_HOST in str(exc.value)


# ---------------- admin: configuração mascarada e teste ----------------
def test_admin_configuracao_mascarada_e_teste(ctx, smtp):
    settings = ctx["admin"].get(
        "/api/admin/settings", headers=ADMIN).json()["settings"]
    assert settings["smtp_password"]["configured"] is True
    assert settings["smtp_password"]["masked"].endswith("4321")
    assert FAKE_PASS not in json.dumps(settings)
    assert settings["smtp_host"] == FAKE_HOST
    assert settings["smtp_security"] == "starttls"
    assert settings["email_templates"]["welcome"]["subject"]
    assert settings["email_template_labels"]["password_reset"]
    assert "link_redefinicao" in settings["email_placeholders"]

    # Em branco mantém a senha salva; validação recusa valores ruins.
    r = ctx["admin"].put("/api/admin/settings", headers=ADMIN, json={
        "settings": {"smtp_password": ""}})
    assert r.status_code == 200, r.text
    assert email_delivery.smtp_config()["password"] == FAKE_PASS
    for bad in ({"smtp_security": "talvez"}, {"smtp_port": "99999"},
                {"smtp_from": "nao-e-email"}, {"smtp_host": "com espaco"},
                {"email_templates": {"spam": {"subject": "x",
                                              "body": "y"}}}):
        r = ctx["admin"].put("/api/admin/settings", headers=ADMIN,
                             json={"settings": bad})
        assert r.status_code == 400, bad

    r = ctx["admin"].post("/api/admin/integrations/email/test",
                          headers=ADMIN,
                          json={"email": "teste-admin@teste.com"})
    assert r.status_code == 200, r.text
    sent = smtp.to("teste-admin@teste.com")
    assert len(sent) == 1
    assert "Teste de e-mail" in str(sent[0]["Subject"])
    assert "SMTP está funcionando" in text_part(sent[0])
    assert "AlpSync" in html_part(sent[0])
    assert str(sent[0]["From"]) == "AlpSync <nao-responda@alpsync.xyz>"

    r = ctx["admin"].get("/api/admin/integrations/email/status",
                         headers=ADMIN)
    assert r.status_code == 200 and r.json()["configured"] is True
    assert FAKE_PASS not in r.text

    anon = TestClient(app)
    assert anon.get("/api/admin/integrations/email/status",
                    headers=ADMIN).status_code == 401
    assert anon.post("/api/admin/integrations/email/test",
                     headers=ADMIN,
                     json={"email": "x@teste.com"}).status_code == 401


# ---------------- confirmação de conta ----------------
def test_confirmacao_de_conta_fluxo_completo(ctx, smtp):
    client = TestClient(app)
    ctx["seed"] += 149
    seed = ctx["seed"]
    email = f"confirma{seed}@teste.com"
    r = client.post("/api/account/register", headers=ROOT, json={
        "name": "Cliente Confirma", "email": email,
        "cpf": valid_cpf(seed), "whatsapp": "11977776666",
        "password": "senha-cliente-1"})
    assert r.status_code == 200, r.text
    assert r.json()["account"]["email_confirmed"] is False
    # Login e compra NÃO são bloqueados antes de confirmar.
    r = client.post("/api/account/login", headers=ROOT,
                    json={"email": email, "password": "senha-cliente-1"})
    assert r.status_code == 200, r.text
    r = client.post("/api/account/purchases", headers=ROOT,
                    json={"plan_id": ctx["plan"]["id"]})
    assert r.status_code == 200, r.text

    process()
    sent = [m for m in smtp.to(email)
            if "Confirme sua conta" in str(m["Subject"])]
    assert len(sent) == 1
    assert "confirmar seu e-mail" in text_part(sent[0])
    assert "Confirmar minha conta" in html_part(sent[0])
    raw = extract_token(sent[0], "confirm_token")
    # Só o hash fica no banco; o token bruto não está na fila.
    with models.session() as s:
        token = (s.query(models.AccountToken)
                 .filter_by(purpose="confirm_email")
                 .order_by(models.AccountToken.id.desc()).first())
        assert token.token_hash == hashlib.sha256(
            raw.encode()).hexdigest()
        assert token.token_hash != raw
        queued = [r for r in s.query(models.MessageLog)
                  .filter_by(channel="email",
                             marco="account_confirmation").all()
                  if r.destination == email][0]
        assert raw not in (queued.payload or "")
        assert raw not in (queued.detail or "")

    r = client.post("/api/account/confirm-email", headers=ROOT,
                    json={"token": raw})
    assert r.status_code == 200, r.text
    me = client.get("/api/account/me", headers=ROOT).json()
    assert me["account"]["email_confirmed"] is True
    # Uso único: o mesmo link não confirma de novo.
    r = client.post("/api/account/confirm-email", headers=ROOT,
                    json={"token": raw})
    assert r.status_code == 400
    # Reenviar depois de confirmado só informa.
    r = client.post("/api/account/resend-confirmation", headers=ROOT)
    assert r.json()["already_confirmed"] is True


def test_confirmacao_token_vencido_e_reenvio(ctx, smtp):
    acc, email = make_account(ctx)
    process()
    sent = [m for m in smtp.to(email)
            if "Confirme sua conta" in str(m["Subject"])]
    raw = extract_token(sent[-1], "confirm_token")
    with models.session() as s:
        token = (s.query(models.AccountToken)
                 .filter_by(account_id=acc.id, purpose="confirm_email")
                 .one())
        token.expires_at = utcnow_dt() - timedelta(minutes=1)
        # Libera o anti-spam para poder reenviar no teste.
        token.created_at = utcnow_dt() - timedelta(minutes=2)
        s.commit()
    client = TestClient(app)
    r = client.post("/api/account/confirm-email", headers=ROOT,
                    json={"token": raw})
    assert r.status_code == 400 and "vencido" in r.json()["detail"]
    # Reenvio gera link novo e o antigo continua inválido.
    client.post("/api/account/login", headers=ROOT,
                json={"email": email, "password": "senha-cliente-1"})
    r = client.post("/api/account/resend-confirmation", headers=ROOT)
    assert r.status_code == 200, r.text
    process()
    sent = [m for m in smtp.to(email)
            if "Confirme sua conta" in str(m["Subject"])]
    assert len(sent) == 2
    new_raw = extract_token(sent[-1], "confirm_token")
    assert new_raw != raw
    assert client.post("/api/account/confirm-email", headers=ROOT,
                       json={"token": raw}).status_code == 400
    assert client.post("/api/account/confirm-email", headers=ROOT,
                       json={"token": new_raw}).status_code == 200


# ---------------- redefinição de senha ----------------
def test_redefinicao_de_senha_fluxo_completo(ctx, smtp):
    acc, email = make_account(ctx)
    client = TestClient(app)
    client.post("/api/account/login", headers=ROOT,
                json={"email": email, "password": "senha-cliente-1"})
    assert client.get("/api/account/me",
                      headers=ROOT).status_code == 200
    # Resposta genérica para e-mail sem conta (sem enfileirar nada).
    r = client.post("/api/account/forgot-password", headers=ROOT,
                    json={"email": "ninguem@teste.com"})
    assert r.status_code == 200
    assert "Se houver uma conta" in r.json()["message"]
    with models.session() as s:
        assert not [r for r in s.query(models.MessageLog)
                    .filter_by(channel="email",
                               marco="password_reset").all()
                    if r.destination == "ninguem@teste.com"]

    r = client.post("/api/account/forgot-password", headers=ROOT,
                    json={"email": email})
    assert r.status_code == 200
    process()
    sent = [m for m in smtp.to(email)
            if "Redefina sua senha" in str(m["Subject"])]
    assert len(sent) == 1
    assert "vale por 1 hora" in text_part(sent[0])
    raw = extract_token(sent[0], "reset_token")
    with models.session() as s:
        token = (s.query(models.AccountToken)
                 .filter_by(account_id=acc.id,
                            purpose="reset_password").one())
        assert token.token_hash == hashlib.sha256(
            raw.encode()).hexdigest()

    r = client.post("/api/account/reset-password", headers=ROOT,
                    json={"token": raw, "password": "nova-senha-123"})
    assert r.status_code == 200, r.text
    # Sessões abertas caem e a senha antiga não entra mais.
    assert client.get("/api/account/me",
                      headers=ROOT).status_code == 401
    assert client.post("/api/account/login", headers=ROOT, json={
        "email": email, "password": "senha-cliente-1"}
    ).status_code == 401
    assert client.post("/api/account/login", headers=ROOT, json={
        "email": email, "password": "nova-senha-123"}
    ).status_code == 200
    # Uso único.
    r = client.post("/api/account/reset-password", headers=ROOT,
                    json={"token": raw, "password": "outra-senha-123"})
    assert r.status_code == 400


def test_redefinicao_token_vencido(ctx, smtp):
    acc, email = make_account(ctx)
    services.request_password_reset(email)
    process()
    sent = [m for m in smtp.to(email)
            if "Redefina sua senha" in str(m["Subject"])]
    raw = extract_token(sent[-1], "reset_token")
    with models.session() as s:
        token = (s.query(models.AccountToken)
                 .filter_by(account_id=acc.id,
                            purpose="reset_password").one())
        token.expires_at = utcnow_dt() - timedelta(minutes=1)
        s.commit()
    client = TestClient(app)
    r = client.post("/api/account/reset-password", headers=ROOT,
                    json={"token": raw, "password": "nova-senha-123"})
    assert r.status_code == 400 and "vencido" in r.json()["detail"]


# ---------------- compra, Pix, renovação e régua ----------------
def test_compra_e_renovacao_por_email(ctx, smtp):
    acc, email = make_account(ctx)
    out = buy_and_confirm(ctx, acc)
    panel = out["panel"]
    process()
    welcome = [m for m in smtp.to(email)
               if "liberado" in str(m["Subject"])]
    assert len(welcome) == 1
    body = text_part(welcome[0])
    assert panel["url"] in body
    assert ctx["plan"]["name"] in body
    assert "Vencimento:" in body
    assert out["panel_temp_password"] not in body
    assert out["panel_temp_password"] not in html_part(welcome[0])
    assert "Abrir meu painel" in html_part(welcome[0])

    pay = services.create_renewal(acc.id, panel["id"],
                                  ctx["plan"]["id"])
    services.confirm_payment(pay.id, actor="teste")
    process()
    renewed = [m for m in smtp.to(email)
               if "Renovação confirmada" in str(m["Subject"])]
    assert len(renewed) == 1
    assert panel["url"] in text_part(renewed[0])
    assert "Novo vencimento:" in text_part(renewed[0])


def test_pix_por_email_com_qr_inline(ctx, smtp):
    acc, email = make_account(ctx)
    qr_bytes = b"\x89PNG\r\n\x1a\nqr-pix-teste"
    with models.session() as s:
        pay = models.Payment(
            account_id=acc.id, plan_id=ctx["plan"]["id"],
            kind="purchase", amount_cents=4990, status="pending",
            provider="mercadopago",
            pix_qr_code="000201pix-email-teste",
            pix_qr_base64=base64.b64encode(qr_bytes).decode(),
            pix_expires_at=utcnow_dt() + timedelta(minutes=30))
        s.add(pay)
        s.flush()
        plan = s.get(models.Plan, ctx["plan"]["id"])
        pix_checkout._queue_pix_message(s, acc, pay, plan)
        s.commit()
        pay_id = pay.id
    with models.session() as s:
        rows = (s.query(models.MessageLog)
                .filter_by(payment_id=pay_id, marco="pix_charge").all())
        assert sorted(r.channel for r in rows) == ["email", "whatsapp"]
    process()
    sent = [m for m in smtp.to(email)
            if "Seu Pix AlpSync" in str(m["Subject"])]
    assert len(sent) == 1
    body = text_part(sent[0])
    assert "000201pix-email-teste" in body
    assert "R$ 49,90" in body
    assert ctx["plan"]["name"] in str(sent[0]["Subject"])
    assert "cid:pixqr@alpsync" in html_part(sent[0])
    images = inline_images(sent[0])
    assert len(images) == 1
    assert images[0].get_payload(decode=True) == qr_bytes
    assert images[0]["Content-ID"] == "<pixqr@alpsync>"


def test_regua_de_vencimento_por_email(ctx, smtp):
    acc, email = make_account(ctx)
    panel = buy_and_confirm(ctx, acc)["panel"]
    with models.session() as s:
        row = s.get(models.Panel, panel["id"])
        expires_on = row.expires_at.date().isoformat()
    for marco in ("warn_5", "warn_3", "warn_1", "warn_0", "expired"):
        queue_email(acc, panel["id"], marco, expires_on=expires_on)
    process()
    subjects = smtp.subjects_to(email)
    for trecho in ("vence em 5 dias", "vence em 3 dias",
                   "vence amanhã", "vence HOJE", "venceu"):
        assert any(trecho in s for s in subjects), trecho
    bodies = "\n".join(text_part(m) for m in smtp.to(email))
    assert panel["url"] in bodies
    assert "vence em 5 dias" in bodies
    assert "vence em 1 dia" in bodies


def test_modelo_editavel_renderizado(ctx, smtp):
    r = ctx["admin"].put("/api/admin/settings", headers=ADMIN, json={
        "settings": {"email_templates": {"welcome": {
            "subject": "Bem-vindo, {primeiro_nome} — {codigo}",
            "body": "Olá {nome}, painel {painel} até {vencimento}."}}}})
    assert r.status_code == 200, r.text
    acc, email = make_account(ctx)
    panel = buy_and_confirm(ctx, acc)["panel"]
    process()
    sent = [m for m in smtp.to(email)
            if str(m["Subject"]).startswith("Bem-vindo, Cliente")]
    assert len(sent) == 1
    assert panel["code"] in str(sent[0]["Subject"])
    assert panel["url"] in text_part(sent[0])
    assert "{painel}" not in text_part(sent[0])


# ---------------- fila: retry, sem configuração, fora do ar ----------------
def test_sem_smtp_mantem_na_fila_e_depois_envia(ctx, monkeypatch):
    clear_email_settings()
    fake = FakeSMTP()
    monkeypatch.setattr(email_delivery, "_smtp_send", fake.send)
    acc, email = make_account(ctx)
    out = buy_and_confirm(ctx, acc)  # compra funciona sem SMTP
    assert out["panel"]["status"] in ("active", "expiring")
    result = process()
    assert result["configured"] is False and result["sent"] == 0
    with models.session() as s:
        rows = [r for r in s.query(models.MessageLog)
                .filter_by(channel="email").all()
                if r.destination == email]
        assert rows and all(r.status == "queued" for r in rows)
        assert all((r.attempts or 0) == 0 for r in rows)
    configure_smtp(ctx)
    try:
        process()
        assert any("Confirme sua conta" in s
                   for s in fake.subjects_to(email))
        assert any("liberado" in s for s in fake.subjects_to(email))
    finally:
        clear_email_settings()


def test_falha_retry_limitado_e_email_fora_nao_quebra(ctx, smtp):
    acc, email = make_account(ctx)
    smtp.fail_recipients.add(email)
    out = buy_and_confirm(ctx, acc)  # ativação não depende do e-mail
    panel = out["panel"]
    pay = services.create_renewal(acc.id, panel["id"],
                                  ctx["plan"]["id"])
    renewed = services.confirm_payment(pay.id, actor="teste")
    assert renewed["panel"]["expires_at"] > panel["expires_at"]
    process()
    with models.session() as s:
        rows = [r for r in s.query(models.MessageLog)
                .filter_by(channel="email").all()
                if r.destination == email]
        assert rows and all(r.status == "failed" for r in rows)
        assert all(FAKE_PASS not in (r.last_error or "") for r in rows)
        welcome_id = [r.id for r in rows if r.marco == "welcome"][0]
        row = s.get(models.Panel, panel["id"])
        assert services.panel_is_usable(row)
    # Retry com espera: sem mexer no relógio, não tenta de novo já.
    attempts = get_message(welcome_id).attempts
    process()
    assert get_message(welcome_id).attempts == attempts
    # Vencida a espera, repete até o limite de 5 tentativas.
    for _ in range(6):
        with models.session() as s:
            row = s.get(models.MessageLog, welcome_id)
            row.last_attempt_at = utcnow_dt() - timedelta(hours=2)
            s.commit()
        process()
    row = get_message(welcome_id)
    assert row.status == "failed"
    assert row.attempts == email_delivery.MAX_ATTEMPTS
    assert row.last_error


def test_agendador_enfileira_email_junto_do_whatsapp(ctx, smtp):
    acc, email = make_account(ctx)
    panel = buy_and_confirm(ctx, acc)["panel"]
    process()  # limpa confirmação/boas-vindas deste cliente
    # Isola o teste: outros painéis bloqueados e filas pendentes fora.
    with models.session() as s:
        (s.query(models.Panel)
         .filter(models.Panel.id != panel["id"])
         .update({"status": "blocked"}, synchronize_session=False))
        (s.query(models.MessageLog)
         .filter(models.MessageLog.status.in_(
             ("queued", "failed", "sending")))
         .update({"status": "skipped"}, synchronize_session=False))
        row = s.get(models.Panel, panel["id"])
        row.status = "active"
        from datetime import datetime
        now_sp = datetime.now(scheduler.TZ)
        row.expires_at = (now_sp + timedelta(days=5)).replace(
            hour=12, minute=0, second=0, microsecond=0, tzinfo=None)
        s.commit()
    scheduler.tick()
    scheduler.tick()  # segunda vez não duplica nem reenvia
    with models.session() as s:
        rows = (s.query(models.MessageLog)
                .filter_by(panel_id=panel["id"], marco="warn_5").all())
        by_channel = {r.channel: r.status for r in rows}
        assert by_channel == {"whatsapp": "queued", "email": "sent"}
    sent = [m for m in smtp.to(email)
            if "vence em 5 dias" in str(m["Subject"])]
    assert len(sent) == 1
