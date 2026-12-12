"""Recuperação da senha do painel do cliente por código no e-mail.

Cobre: pedido com o e-mail do dono enfileira e envia o código de
6 dígitos (só hash PBKDF2 no banco, nada na fila/auditoria),
e-mail errado e painel sem dono respondem igual sem enviar nada,
código certo troca a senha e derruba as sessões, código
errado/vencido/reutilizado é recusado, limite de tentativas e de
pedidos, modelo editável no admin e sem SMTP fica na fila.
SMTP simulado, sem rede nem credencial real.
"""
import re
import uuid
from datetime import timedelta

import pytest
from fastapi.testclient import TestClient

from app import email_delivery, models, services
from app.main import app
from app.security import hash_password
from app.tenant_db import utcnow_dt

GENERIC = services.PANEL_RECOVERY_GENERIC_MESSAGE


def valid_cpf(seed: int) -> str:
    digits = [int(c) for c in f"{seed:09d}"]
    for size in (9, 10):
        total = sum(digits[i] * (size + 1 - i) for i in range(size))
        check = (total * 10) % 11
        digits.append(0 if check == 10 else check)
    return "".join(str(d) for d in digits)


@pytest.fixture(scope="module", autouse=True)
def _db():
    models.init_db()
    services.ensure_admin()


def clear_smtp():
    with models.session() as s:
        (s.query(models.SystemSetting)
         .filter(models.SystemSetting.key.like("smtp_%")
                 | (models.SystemSetting.key == "email_enabled"))
         .delete(synchronize_session=False))
        s.commit()


@pytest.fixture()
def smtp(monkeypatch):
    sent = []
    monkeypatch.setattr(
        email_delivery, "_smtp_send",
        lambda cfg, message: sent.append(message))
    with models.session() as s:
        for key, value in {
                "email_enabled": "1",
                "smtp_host": "smtp.teste.exemplo",
                "smtp_port": "587", "smtp_security": "starttls",
                "smtp_from_name": "AlpSync",
                "smtp_from": "nao-responda@alpsync.xyz"}.items():
            row = s.get(models.SystemSetting, key)
            if row is None:
                s.add(models.SystemSetting(key=key, value=value))
            else:
                row.value = value
        s.commit()
    yield sent
    clear_smtp()


def make_panel(with_owner=True, password="senha-antiga-1"):
    tag = uuid.uuid4().hex[:10]
    account = None
    if with_owner:
        seed = int(tag[:8], 16) % 900000000 + 100000000
        account = services.create_account(
            "Cliente Recuperação", f"recupera-{tag}@teste.com",
            valid_cpf(seed), "5511999998888", "senha-conta-1")
    code = f"rec{tag[:8]}"
    with models.session() as s:
        panel = models.Panel(
            code=code,
            account_id=account.id if account else None,
            plan_id=None, status="active",
            expires_at=utcnow_dt() + timedelta(days=30))
        s.add(panel)
        s.flush()
        s.add(models.PanelUser(
            panel_id=panel.id, username="admin",
            password_hash=hash_password(password)))
        s.commit()
        panel_id = panel.id
    return {"id": panel_id, "code": code, "account": account,
            "headers": {"X-Alpsync-Host": f"{code}.alpsync.xyz"}}


def recovery_rows(panel_id):
    with models.session() as s:
        rows = (s.query(models.PanelRecoveryCode)
                .filter_by(panel_id=panel_id)
                .order_by(models.PanelRecoveryCode.id).all())
        for row in rows:
            s.expunge(row)
        return rows


def recovery_messages(panel_id):
    with models.session() as s:
        rows = (s.query(models.MessageLog)
                .filter_by(panel_id=panel_id, channel="email",
                           marco="panel_password_recovery")
                .order_by(models.MessageLog.id).all())
        for row in rows:
            s.expunge(row)
        return rows


def request_code(client, panel, email):
    return client.post("/api/auth/forgot-password",
                       headers=panel["headers"],
                       json={"email": email})


def send_and_extract_code(smtp, panel):
    email_delivery.process_queue(limit=500)
    mine = [m for m in smtp
            if str(m["To"]).lower()
            == panel["account"].email.lower()
            and "recuperar a senha" in str(m["Subject"]).lower()]
    assert mine, [str(m["Subject"]) for m in smtp]
    body = mine[-1].get_body(preferencelist=("plain",)).get_content()
    match = re.search(r"código de recuperação é: (\d{6})", body)
    assert match, body
    return match.group(1)


def wrong_code(code):
    return "000000" if code != "000000" else "111111"


def test_fluxo_completo_troca_senha_e_derruba_sessoes(smtp):
    panel = make_panel()
    client = TestClient(app)
    # Sessão aberta antes da troca (deve cair depois).
    r = client.post("/api/auth/login", headers=panel["headers"],
                    json={"username": "admin",
                          "password": "senha-antiga-1"})
    assert r.status_code == 200, r.text
    assert client.get("/api/auth/me",
                      headers=panel["headers"]).status_code == 200

    r = request_code(client, panel, panel["account"].email.upper())
    assert r.status_code == 200, r.text
    assert r.json()["message"] == GENERIC
    rows = recovery_rows(panel["id"])
    assert len(rows) == 1 and rows[0].code_hash is None
    msgs = recovery_messages(panel["id"])
    assert len(msgs) == 1 and msgs[0].status == "queued"

    code = send_and_extract_code(smtp, panel)
    row = recovery_rows(panel["id"])[0]
    # Só hash PBKDF2 no banco; código não vaza na fila/auditoria.
    assert row.code_hash.startswith("pbkdf2$")
    assert code not in row.code_hash
    assert row.expires_at > utcnow_dt()
    msg = recovery_messages(panel["id"])[0]
    assert msg.status == "sent"
    assert code not in (msg.payload or "") + (msg.detail or "")
    with models.session() as s:
        audits = (s.query(models.AuditLog)
                  .filter(models.AuditLog.action.like(
                      "panel.password_recovery%"))
                  .filter(models.AuditLog.detail.contains(
                      panel["code"])).all())
        assert audits
        assert all(code not in (a.detail or "") for a in audits)

    # Código errado não troca nada.
    r = client.post("/api/auth/reset-password",
                    headers=panel["headers"],
                    json={"code": wrong_code(code),
                          "password": "senha-nova-123",
                          "password_confirm": "senha-nova-123"})
    assert r.status_code == 400, r.text
    assert "incorreto" in r.json()["detail"].lower()

    # Código certo troca a senha.
    r = client.post("/api/auth/reset-password",
                    headers=panel["headers"],
                    json={"code": code,
                          "password": "senha-nova-123",
                          "password_confirm": "senha-nova-123"})
    assert r.status_code == 200, r.text

    # Sessão antiga caiu; senha antiga não entra; a nova entra.
    assert client.get("/api/auth/me",
                      headers=panel["headers"]).status_code == 401
    r = client.post("/api/auth/login", headers=panel["headers"],
                    json={"username": "admin",
                          "password": "senha-antiga-1"})
    assert r.status_code == 401
    r = client.post("/api/auth/login", headers=panel["headers"],
                    json={"username": "admin",
                          "password": "senha-nova-123"})
    assert r.status_code == 200, r.text

    # Código é de uso único.
    r = client.post("/api/auth/reset-password",
                    headers=panel["headers"],
                    json={"code": code,
                          "password": "outra-senha-123",
                          "password_confirm": "outra-senha-123"})
    assert r.status_code == 400, r.text


def test_email_errado_e_painel_sem_dono_nao_enviam(smtp):
    panel = make_panel()
    client = TestClient(app)
    r = request_code(client, panel, "outra-pessoa@teste.com")
    assert r.status_code == 200, r.text
    assert r.json()["message"] == GENERIC
    assert recovery_rows(panel["id"]) == []
    assert recovery_messages(panel["id"]) == []

    orphan = make_panel(with_owner=False)
    r = request_code(client, orphan, panel["account"].email)
    assert r.status_code == 200, r.text
    assert r.json()["message"] == GENERIC
    assert recovery_rows(orphan["id"]) == []
    assert recovery_messages(orphan["id"]) == []


def test_limite_de_pedidos_e_pedido_novo_invalida_anterior(smtp):
    panel = make_panel()
    client = TestClient(app)
    assert request_code(client, panel,
                        panel["account"].email).status_code == 200
    # Segundo pedido dentro de 1 minuto: mesma resposta, nada novo.
    r = request_code(client, panel, panel["account"].email)
    assert r.json()["message"] == GENERIC
    assert len(recovery_rows(panel["id"])) == 1
    assert len(recovery_messages(panel["id"])) == 1

    # Passado o minuto, pedido novo revoga o código anterior.
    with models.session() as s:
        row = (s.query(models.PanelRecoveryCode)
               .filter_by(panel_id=panel["id"]).first())
        row.created_at = utcnow_dt() - timedelta(seconds=61)
        s.commit()
    assert request_code(client, panel,
                        panel["account"].email).status_code == 200
    rows = recovery_rows(panel["id"])
    assert len(rows) == 2
    assert rows[0].revoked_at is not None
    assert rows[1].revoked_at is None
    msgs = recovery_messages(panel["id"])
    assert msgs[0].status == "skipped"
    assert msgs[1].status == "queued"


def test_limite_de_tentativas(smtp):
    panel = make_panel()
    client = TestClient(app)
    request_code(client, panel, panel["account"].email)
    code = send_and_extract_code(smtp, panel)
    for _ in range(services.PANEL_RECOVERY_MAX_ATTEMPTS):
        r = client.post("/api/auth/reset-password",
                        headers=panel["headers"],
                        json={"code": wrong_code(code),
                              "password": "senha-nova-123",
                              "password_confirm": "senha-nova-123"})
        assert r.status_code == 400, r.text
    assert "muitas tentativas" in r.json()["detail"].lower()
    # Nem o código certo vale mais.
    r = client.post("/api/auth/reset-password",
                    headers=panel["headers"],
                    json={"code": code,
                          "password": "senha-nova-123",
                          "password_confirm": "senha-nova-123"})
    assert r.status_code == 400, r.text
    row = recovery_rows(panel["id"])[0]
    assert row.attempts == services.PANEL_RECOVERY_MAX_ATTEMPTS
    assert row.revoked_at is not None


def test_codigo_vencido_e_senha_invalida_nao_consome(smtp):
    panel = make_panel()
    client = TestClient(app)
    request_code(client, panel, panel["account"].email)
    code = send_and_extract_code(smtp, panel)
    # Senha curta / confirmação divergente: não consome o código.
    for payload in ({"code": code, "password": "curta",
                     "password_confirm": "curta"},
                    {"code": code, "password": "senha-nova-123",
                     "password_confirm": "diferente-123"}):
        r = client.post("/api/auth/reset-password",
                        headers=panel["headers"], json=payload)
        assert r.status_code == 400, r.text
    assert recovery_rows(panel["id"])[0].used_at is None

    with models.session() as s:
        row = (s.query(models.PanelRecoveryCode)
               .filter_by(panel_id=panel["id"]).first())
        row.expires_at = utcnow_dt() - timedelta(minutes=1)
        s.commit()
    r = client.post("/api/auth/reset-password",
                    headers=panel["headers"],
                    json={"code": code,
                          "password": "senha-nova-123",
                          "password_confirm": "senha-nova-123"})
    assert r.status_code == 400, r.text
    assert "vencido" in r.json()["detail"].lower()
    # Senha continua a antiga.
    r = client.post("/api/auth/login", headers=panel["headers"],
                    json={"username": "admin",
                          "password": "senha-antiga-1"})
    assert r.status_code == 200, r.text


def test_sem_smtp_fica_na_fila_sem_quebrar():
    clear_smtp()
    panel = make_panel()
    client = TestClient(app)
    r = request_code(client, panel, panel["account"].email)
    assert r.status_code == 200, r.text
    email_delivery.process_queue(limit=500)
    msg = recovery_messages(panel["id"])[0]
    assert msg.status == "queued"
    assert recovery_rows(panel["id"])[0].code_hash is None
    r = client.post("/api/auth/reset-password",
                    headers=panel["headers"],
                    json={"code": "123456",
                          "password": "senha-nova-123",
                          "password_confirm": "senha-nova-123"})
    assert r.status_code == 400, r.text


def test_modelo_editavel_no_admin():
    templates = email_delivery.get_templates()
    assert "panel_password_recovery" in templates
    assert "{codigo_recuperacao}" in \
        templates["panel_password_recovery"]["body"]
    assert email_delivery.TEMPLATE_LABELS[
        "panel_password_recovery"] == \
        "Código de recuperação da senha do painel"
    assert "codigo_recuperacao" in \
        email_delivery.TEMPLATE_PLACEHOLDERS
