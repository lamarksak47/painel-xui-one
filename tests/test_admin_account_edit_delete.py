"""Admin → Clientes → Editar e Excluir cliente."""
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


def _valid_cpf(seed):
    digits = [int(c) for c in f"{seed:09d}"[:9]]
    for size in (9, 10):
        total = sum(digits[i] * (size + 1 - i) for i in range(size))
        check = (total * 10) % 11
        digits.append(0 if check == 10 else check)
    return "".join(str(d) for d in digits)


def make_account(name, email=None):
    suffix = _suffix()
    with models.session() as s:
        acc = models.Account(
            name=name, email=email or f"{suffix}@teste.com",
            cpf=_valid_cpf(int(suffix, 16) % 10**9),
            whatsapp="5511999990000", password_hash="x",
            email_confirmed=True)
        s.add(acc)
        s.commit()
        s.refresh(acc)
        return acc.id, acc.cpf


def get_account(account_id):
    with models.session() as s:
        acc = s.get(models.Account, account_id)
        if not acc:
            return None
        return {"name": acc.name, "email": acc.email, "cpf": acc.cpf,
                "whatsapp": acc.whatsapp,
                "email_confirmed": bool(acc.email_confirmed),
                "password_hash": acc.password_hash}


def test_editar_cliente_valido_com_auditoria(admin):
    account_id, _ = make_account("Cliente Editar")
    novo_cpf = _valid_cpf(123456789)
    r = admin.put(f"/api/admin/accounts/{account_id}", headers=ADMIN,
                  json={"name": "Cliente Editado",
                        "email": f"editado-{_suffix()}@teste.com",
                        "cpf": novo_cpf, "whatsapp": "(21) 98888-7777"})
    assert r.status_code == 200, r.text
    acc = r.json()["account"]
    assert acc["name"] == "Cliente Editado"
    assert acc["cpf"] == novo_cpf
    assert acc["whatsapp"] == "5521988887777"
    salvo = get_account(account_id)
    assert salvo["name"] == "Cliente Editado"
    # E-mail trocado volta a não confirmado; senha intocada.
    assert salvo["email_confirmed"] is False
    assert salvo["password_hash"] == "x"
    with models.session() as s:
        audit = (s.query(models.AuditLog)
                 .filter_by(action="account.update")
                 .order_by(models.AuditLog.id.desc()).first())
    assert audit is not None
    assert "nome alterado" in audit.detail
    assert "Cliente Editar" not in audit.detail
    assert novo_cpf not in audit.detail  # CPF mascarado na auditoria


def test_editar_recusa_email_duplicado_e_cpf_invalido(admin):
    dono_id, _ = make_account("Cliente Dono Email")
    outro_id, outro_cpf = make_account("Cliente Outro")
    email_dono = get_account(dono_id)["email"]
    r = admin.put(f"/api/admin/accounts/{outro_id}", headers=ADMIN,
                  json={"name": "Cliente Outro", "email": email_dono,
                        "cpf": outro_cpf, "whatsapp": "5511999990000"})
    assert r.status_code == 400, r.text
    assert "e-mail" in r.json()["detail"]
    r = admin.put(f"/api/admin/accounts/{outro_id}", headers=ADMIN,
                  json={"name": "Cliente Outro",
                        "email": get_account(outro_id)["email"],
                        "cpf": "11111111111",
                        "whatsapp": "5511999990000"})
    assert r.status_code == 400, r.text
    assert "CPF inválido" in r.json()["detail"]
    assert get_account(outro_id)["cpf"] == outro_cpf


def test_excluir_sem_painel(admin):
    account_id, _ = make_account("Cliente Sem Painel")
    # Sem confirmação explícita, não exclui.
    r = admin.request("DELETE", f"/api/admin/accounts/{account_id}",
                      headers=ADMIN, json={})
    assert r.status_code == 400, r.text
    assert get_account(account_id) is not None
    r = admin.request("DELETE", f"/api/admin/accounts/{account_id}",
                      headers=ADMIN, json={"confirm": True})
    assert r.status_code == 200, r.text
    assert r.json()["panels_unlinked"] == 0
    assert get_account(account_id) is None
    with models.session() as s:
        audit = (s.query(models.AuditLog)
                 .filter_by(action="account.delete")
                 .order_by(models.AuditLog.id.desc()).first())
    assert "Cliente Sem Painel" not in audit.detail


def test_excluir_com_painel_desvincula_e_mantem(admin):
    account_id, _ = make_account("Cliente Com Painel")
    codigo = f"mantido-{_suffix()}"
    with models.session() as s:
        plan = models.Plan(name=f"Plano {_suffix()}", price_cents=6990,
                           period_days=30, active=True, sort_order=99)
        s.add(plan)
        s.flush()
        panel = models.Panel(
            code=codigo, account_id=account_id, plan_id=plan.id,
            status="active",
            expires_at=utcnow_dt() + timedelta(days=365))
        s.add(panel)
        s.flush()
        payment = models.Payment(
            account_id=account_id, panel_id=panel.id, plan_id=plan.id,
            kind="purchase", amount_cents=6990, status="paid")
        s.add(payment)
        s.commit()
        panel_id, payment_id = panel.id, payment.id

    r = admin.request("DELETE", f"/api/admin/accounts/{account_id}",
                      headers=ADMIN, json={"confirm": True})
    assert r.status_code == 200, r.text
    assert r.json()["panels_unlinked"] == 1
    assert r.json()["panel_codes"] == [codigo]
    assert get_account(account_id) is None
    with models.session() as s:
        panel = s.get(models.Panel, panel_id)
        assert panel is not None  # painel não some junto
        assert panel.account_id is None
        assert panel.status == "active"
        payment = s.get(models.Payment, payment_id)
        assert payment is not None  # histórico preservado
        assert payment.account_id is None
        assert payment.amount_cents == 6990
        audit = (s.query(models.AuditLog)
                 .filter_by(action="account.delete")
                 .order_by(models.AuditLog.id.desc()).first())
    assert codigo in audit.detail


def test_excluir_conta_do_admin_recusado(admin):
    with models.session() as s:
        adm = s.query(models.AdminUser).first()
        if not adm.email:
            adm.email = f"admin-{_suffix()}@teste.com"
            s.commit()
        admin_email = adm.email
    account_id, _ = make_account("Conta do Admin", email=admin_email)
    r = admin.request("DELETE", f"/api/admin/accounts/{account_id}",
                      headers=ADMIN, json={"confirm": True})
    assert r.status_code == 400, r.text
    assert "administrador" in r.json()["detail"]
    assert get_account(account_id) is not None
