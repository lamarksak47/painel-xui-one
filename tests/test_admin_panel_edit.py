"""Admin → Painéis → Editar: endereço, cliente dono e plano."""
import uuid
from datetime import timedelta

import pytest
from fastapi.testclient import TestClient

from app import models, services
from app.main import app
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


def make_plan(name):
    with models.session() as s:
        plan = models.Plan(name=name, price_cents=6990, period_days=30,
                           active=True, sort_order=99)
        s.add(plan)
        s.commit()
        s.refresh(plan)
        return plan.id


def make_panel(code, account_id=None, plan_id=None):
    with models.session() as s:
        panel = models.Panel(
            code=code, account_id=account_id, plan_id=plan_id,
            status="active", expires_at=utcnow_dt() + timedelta(days=365))
        s.add(panel)
        s.commit()
        s.refresh(panel)
        return panel.id


def get_panel(panel_id):
    with models.session() as s:
        panel = s.get(models.Panel, panel_id)
        return {"code": panel.code, "account_id": panel.account_id,
                "plan_id": panel.plan_id, "status": panel.status,
                "expires_at": panel.expires_at}


def test_editar_endereco_transferir_cliente_e_trocar_plano(admin):
    dono_antigo = make_account("Cliente Antigo")
    dono_novo = make_account("Cliente Novo")
    plano_antigo = make_plan("Plano Antigo Editar")
    plano_novo = make_plan("Plano Novo Editar")
    codigo_antigo = f"painel-{_suffix()}"
    codigo_novo = f"transferido-{_suffix()}"
    panel_id = make_panel(codigo_antigo, dono_antigo, plano_antigo)
    antes = get_panel(panel_id)

    r = admin.put(f"/api/admin/panels/{panel_id}", headers=ADMIN, json={
        "code": codigo_novo, "account_id": dono_novo,
        "plan_id": plano_novo})
    assert r.status_code == 200, r.text
    panel = r.json()["panel"]
    assert panel["code"] == codigo_novo
    assert panel["url"] == f"https://{codigo_novo}.alpsync.xyz"
    assert panel["account_id"] == dono_novo
    assert panel["account_name"] == "Cliente Novo"
    assert panel["plan_id"] == plano_novo
    assert panel["plan_name"] == "Plano Novo Editar"

    depois = get_panel(panel_id)
    # Vencimento e status não são tocados pela edição.
    assert depois["expires_at"] == antes["expires_at"]
    assert depois["status"] == antes["status"]

    with models.session() as s:
        audit = (s.query(models.AuditLog)
                 .filter_by(action="panel.update")
                 .order_by(models.AuditLog.id.desc()).first())
    assert audit is not None
    assert f"endereço {codigo_antigo}→{codigo_novo}" in audit.detail
    assert f"Cliente Antigo (#{dono_antigo})" in audit.detail
    assert f"Cliente Novo (#{dono_novo})" in audit.detail
    assert f"Plano Antigo Editar (#{plano_antigo})" in audit.detail
    assert f"Plano Novo Editar (#{plano_novo})" in audit.detail


def test_desvincular_cliente_e_plano(admin):
    dono = make_account("Cliente Desvincular")
    plano = make_plan("Plano Desvincular")
    panel_id = make_panel(f"desvincular-{_suffix()}", dono, plano)

    r = admin.put(f"/api/admin/panels/{panel_id}", headers=ADMIN,
                  json={"account_id": None, "plan_id": None})
    assert r.status_code == 200, r.text
    panel = r.json()["panel"]
    assert panel["account_id"] is None
    assert panel["plan_id"] is None
    assert panel["account_name"] == ""
    assert panel["plan_name"] == ""
    salvo = get_panel(panel_id)
    assert salvo["account_id"] is None and salvo["plan_id"] is None

    with models.session() as s:
        audit = (s.query(models.AuditLog)
                 .filter_by(action="panel.update")
                 .order_by(models.AuditLog.id.desc()).first())
    assert "→sem cliente" in audit.detail
    assert "→sem plano" in audit.detail


def test_recusa_endereco_duplicado(admin):
    codigo = f"ocupado-{_suffix()}"
    make_panel(codigo)
    panel_id = make_panel(f"outro-{_suffix()}")
    r = admin.put(f"/api/admin/panels/{panel_id}", headers=ADMIN,
                  json={"code": codigo})
    assert r.status_code == 400, r.text
    assert "já está em uso" in r.json()["detail"]
    assert get_panel(panel_id)["code"] != codigo


@pytest.mark.parametrize("codigo", ["admin", "www", "api", "mail"])
def test_recusa_endereco_reservado(admin, codigo):
    panel_id = make_panel(f"reservado-{_suffix()}")
    r = admin.put(f"/api/admin/panels/{panel_id}", headers=ADMIN,
                  json={"code": codigo})
    assert r.status_code == 400, r.text
    assert "reservado" in r.json()["detail"]


@pytest.mark.parametrize("codigo", [
    "ab", "-abc", "abc-", "a_b", "a b", "painel.cliente", "çodigo",
    "a" * 33, "",
])
def test_recusa_endereco_invalido(admin, codigo):
    original = f"valido-{_suffix()}"
    panel_id = make_panel(original)
    r = admin.put(f"/api/admin/panels/{panel_id}", headers=ADMIN,
                  json={"code": codigo})
    assert r.status_code == 400, r.text
    assert "Endereço inválido" in r.json()["detail"]
    assert get_panel(panel_id)["code"] == original


def test_recusa_cliente_ou_plano_inexistente(admin):
    panel_id = make_panel(f"inexistente-{_suffix()}")
    r = admin.put(f"/api/admin/panels/{panel_id}", headers=ADMIN,
                  json={"account_id": 999999999})
    assert r.status_code == 400, r.text
    assert "Cliente não encontrado" in r.json()["detail"]
    r = admin.put(f"/api/admin/panels/{panel_id}", headers=ADMIN,
                  json={"plan_id": 999999999})
    assert r.status_code == 400, r.text
    assert "Plano não encontrado" in r.json()["detail"]


def test_painel_inexistente(admin):
    r = admin.put("/api/admin/panels/999999999", headers=ADMIN,
                  json={"code": "qualquer-um"})
    assert r.status_code == 404, r.text
