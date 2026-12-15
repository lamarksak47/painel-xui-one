"""Admin → Painéis → Criar painel avulso/promocional."""
import re
import uuid
from datetime import timedelta

import pytest
from fastapi.testclient import TestClient

from app import evolution, models, services, whatsapp
from app.main import app
from app.security import check_password
from app.tenant_db import utcnow_dt

ADMIN = {"X-Alpsync-Host": "admin.alpsync.xyz"}


@pytest.fixture(scope="module")
def admin():
    models.init_db()
    services.ensure_admin()
    client = TestClient(app)
    r = client.post("/api/admin/login", headers=ADMIN,
                    json={"username": "admin",
                          "password": "senha-admin-teste"})
    assert r.status_code == 200, r.text
    return client


def _suffix():
    return uuid.uuid4().hex[:8]


def make_account(name):
    suffix = _suffix()
    with models.session() as s:
        acc = models.Account(
            name=name, email=f"{suffix}@teste.com",
            cpf=f"{int(suffix, 16) % 10**11:011d}",
            whatsapp="5511999990000", password_hash="x")
        s.add(acc)
        s.commit()
        s.refresh(acc)
        return acc.id


def future_date(days=90):
    return (utcnow_dt() + timedelta(days=days)).date().isoformat()


def test_criar_avulso_com_cliente_codigo_e_vencimento(admin):
    account_id = make_account("Cliente Pacote Promocional")
    code = f"promo-{_suffix()}"
    expires = future_date(180)
    with models.session() as s:
        payments_before = s.query(models.Payment).count()

    r = admin.post("/api/admin/panels", headers=ADMIN, json={
        "account_id": account_id, "code": code, "expires_at": expires})
    assert r.status_code == 200, r.text
    data = r.json()
    panel = data["panel"]
    assert panel["code"] == code
    assert panel["url"] == f"https://{code}.alpsync.xyz"
    assert panel["account_id"] == account_id
    assert panel["account_name"] == "Cliente Pacote Promocional"
    assert panel["plan_id"] is None
    assert panel["plan_name"] == ""
    assert panel["status"] in ("active", "expiring")
    assert panel["expires_at"].startswith(expires)
    assert data["panel_username"] == "admin"
    assert data["panel_temp_password"]

    with models.session() as s:
        row = s.get(models.Panel, panel["id"])
        assert row.account_id == account_id
        assert row.plan_id is None
        assert row.status == "active"
        assert row.expires_at.date().isoformat() == expires
        user = (s.query(models.PanelUser)
                .filter_by(panel_id=row.id, username="admin").one())
        assert check_password(data["panel_temp_password"],
                              user.password_hash)
        # Acerto por fora: nenhuma venda/pagamento é criado.
        assert s.query(models.Payment).count() == payments_before
        audit = (s.query(models.AuditLog)
                 .filter_by(action="panel.create_standalone")
                 .order_by(models.AuditLog.id.desc()).first())
    assert audit is not None
    assert f"painel avulso {code}" in audit.detail
    assert f"Cliente Pacote Promocional (#{account_id})" in audit.detail
    assert f"vencimento {expires}" in audit.detail

    # A senha temporária só aparece na resposta da criação.
    r = admin.get("/api/admin/panels", headers=ADMIN)
    assert r.status_code == 200, r.text
    listed = next(p for p in r.json()["panels"] if p["id"] == panel["id"])
    assert listed["plan_id"] is None
    assert "panel_temp_password" not in listed
    assert data["panel_temp_password"] not in r.text


def test_criar_avulso_sem_cliente_com_codigo_automatico(admin):
    r = admin.post("/api/admin/panels", headers=ADMIN, json={
        "account_id": None, "code": "", "expires_at": future_date(30)})
    assert r.status_code == 200, r.text
    panel = r.json()["panel"]
    assert panel["account_id"] is None
    assert panel["plan_id"] is None
    assert re.fullmatch(r"[a-z0-9]{10}", panel["code"])
    assert r.json()["panel_temp_password"]


def test_recusa_codigo_duplicado(admin):
    code = f"ocupado-{_suffix()}"
    r = admin.post("/api/admin/panels", headers=ADMIN, json={
        "code": code, "expires_at": future_date()})
    assert r.status_code == 200, r.text
    r = admin.post("/api/admin/panels", headers=ADMIN, json={
        "code": code, "expires_at": future_date()})
    assert r.status_code == 400, r.text
    assert "já está em uso" in r.json()["detail"]


@pytest.mark.parametrize("code", ["admin", "www", "api", "mail"])
def test_recusa_codigo_reservado(admin, code):
    r = admin.post("/api/admin/panels", headers=ADMIN, json={
        "code": code, "expires_at": future_date()})
    assert r.status_code == 400, r.text
    assert "reservado" in r.json()["detail"]


@pytest.mark.parametrize("code", [
    "ab", "-abc", "abc-", "a_b", "a b", "painel.cliente", "çodigo",
    "a" * 33,
])
def test_recusa_codigo_invalido(admin, code):
    r = admin.post("/api/admin/panels", headers=ADMIN, json={
        "code": code, "expires_at": future_date()})
    assert r.status_code == 400, r.text
    assert "Endereço inválido" in r.json()["detail"]


@pytest.mark.parametrize("expires_at", [
    None, "", "ontem", "2026-99-99",
])
def test_recusa_vencimento_ausente_ou_invalido(admin, expires_at):
    body = {"code": f"sem-vencimento-{_suffix()}"}
    if expires_at is not None:
        body["expires_at"] = expires_at
    r = admin.post("/api/admin/panels", headers=ADMIN, json=body)
    assert r.status_code == 400, r.text
    assert "vencimento" in r.json()["detail"].lower()


def test_recusa_vencimento_passado(admin):
    yesterday = (utcnow_dt() - timedelta(days=1)).date().isoformat()
    r = admin.post("/api/admin/panels", headers=ADMIN, json={
        "code": f"vencido-{_suffix()}", "expires_at": yesterday})
    assert r.status_code == 400, r.text
    assert "futuro" in r.json()["detail"]


def test_recusa_cliente_inexistente(admin):
    r = admin.post("/api/admin/panels", headers=ADMIN, json={
        "account_id": 999999999, "expires_at": future_date()})
    assert r.status_code == 400, r.text
    assert "Cliente não encontrado" in r.json()["detail"]


def test_criar_avulso_exige_login_admin():
    client = TestClient(app)
    r = client.post("/api/admin/panels", headers=ADMIN, json={
        "expires_at": future_date()})
    assert r.status_code == 401, r.text


def _standalone_messages(panel_id):
    with models.session() as s:
        return (s.query(models.MessageLog)
                .filter_by(panel_id=panel_id, channel="whatsapp",
                           marco="standalone_panel_created").all())


def test_criar_avulso_com_whatsapp_enfileira_e_envia(admin, monkeypatch):
    sent = []
    monkeypatch.setattr(
        whatsapp, "evolution_config",
        lambda: {"url": "http://evolution.teste", "instance": "teste",
                 "api_key": "chave-teste", "enabled": True,
                 "delay_seconds": 0, "daily_limit": 0})
    monkeypatch.setattr(
        evolution, "send_text",
        lambda url, instance, key, number, text:
            sent.append((number, text)))
    code = f"whats-{_suffix()}"
    expires = future_date(30)
    r = admin.post("/api/admin/panels", headers=ADMIN, json={
        "code": code, "expires_at": expires,
        "whatsapp": "(73) 99999-1234"})
    assert r.status_code == 200, r.text
    data = r.json()
    assert data["whatsapp"]["requested"] is True
    assert data["whatsapp"]["status"] == "sent"
    assert "+55 (73) 99999-1234" in data["whatsapp"]["message"]
    assert len(sent) == 1
    number, text = sent[0]
    assert number == "5573999991234"
    assert data["panel"]["url"] in text
    assert "Usuário: admin" in text
    assert data["panel_temp_password"] in text
    assert expires[8:10] + "/" + expires[5:7] + "/" + expires[:4] in text

    rows = _standalone_messages(data["panel"]["id"])
    assert len(rows) == 1
    assert rows[0].status == "sent"
    assert rows[0].destination == "5573999991234"
    # Senha só criptografada na fila e apagada depois do envio.
    assert data["panel_temp_password"] not in (rows[0].payload or "")
    assert rows[0].payload == ""
    with models.session() as s:
        audit = (s.query(models.AuditLog)
                 .filter_by(action="panel.create_standalone")
                 .order_by(models.AuditLog.id.desc()).first())
    assert "final 1234" in audit.detail
    assert "5573999991234" not in audit.detail
    assert "99999-1234" not in audit.detail


def test_criar_avulso_sem_whatsapp_nao_enfileira(admin):
    r = admin.post("/api/admin/panels", headers=ADMIN, json={
        "code": f"sem-whats-{_suffix()}",
        "expires_at": future_date(30), "whatsapp": ""})
    assert r.status_code == 200, r.text
    data = r.json()
    assert data["whatsapp"]["requested"] is False
    assert data["whatsapp"]["status"] == "not_requested"
    assert _standalone_messages(data["panel"]["id"]) == []


@pytest.mark.parametrize("phone", ["99999-9999", "(00) 99999-9999",
                                   "(73) 89999-9999", "123"])
def test_criar_avulso_recusa_whatsapp_invalido_antes_de_criar(admin, phone):
    code = f"whats-invalido-{_suffix()}"
    r = admin.post("/api/admin/panels", headers=ADMIN, json={
        "code": code, "expires_at": future_date(30),
        "whatsapp": phone})
    assert r.status_code == 400, r.text
    assert "Telefone/WhatsApp inválido" in r.json()["detail"]
    with models.session() as s:
        assert s.query(models.Panel).filter_by(code=code).first() is None


def test_falha_whatsapp_nao_desfaz_painel_avulso(admin, monkeypatch):
    monkeypatch.setattr(
        whatsapp, "evolution_config",
        lambda: {"url": "http://evolution.teste", "instance": "teste",
                 "api_key": "chave-teste", "enabled": True,
                 "delay_seconds": 0, "daily_limit": 0})

    def fail(*args):
        raise evolution.EvolutionError("Evolution fora do ar (teste).")

    monkeypatch.setattr(evolution, "send_text", fail)
    code = f"whats-falha-{_suffix()}"
    r = admin.post("/api/admin/panels", headers=ADMIN, json={
        "code": code, "expires_at": future_date(30),
        "whatsapp": "73999991234"})
    assert r.status_code == 200, r.text
    data = r.json()
    assert data["panel"]["code"] == code
    assert data["whatsapp"]["status"] == "failed"
    assert "não saiu agora" in data["whatsapp"]["message"]
    assert data["panel_temp_password"]
    with models.session() as s:
        assert s.query(models.Panel).filter_by(code=code).one()
    rows = _standalone_messages(data["panel"]["id"])
    assert len(rows) == 1 and rows[0].status == "failed"
    assert data["panel_temp_password"] not in (rows[0].payload or "")
