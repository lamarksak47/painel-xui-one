"""Indicação entre clientes: link pessoal, desconto na renovação,
porcentagem configurável e financeiro no admin."""
import re
from datetime import timedelta

import pytest
from fastapi.testclient import TestClient

from app import mercadopago, models, services
from app.main import app
from app.tenant_db import utcnow_dt

ROOT = {"X-Alpsync-Host": "alpsync.xyz"}
ADMIN = {"X-Alpsync-Host": "admin.alpsync.xyz"}


def cpf(seed):
    digits = [int(d) for d in f"{seed:09d}"]
    for size in (9, 10):
        total = sum(digits[i] * (size + 1 - i) for i in range(size))
        check = (total * 10) % 11
        digits.append(0 if check == 10 else check)
    return "".join(str(d) for d in digits)


@pytest.fixture(scope="module")
def ctx():
    models.init_db()
    services.ensure_admin()
    admin = TestClient(app)
    r = admin.post("/api/admin/login", headers=ADMIN,
                   json={"username": "admin",
                         "password": "senha-admin-teste"})
    assert r.status_code == 200, r.text
    r = admin.post("/api/admin/plans", headers=ADMIN,
                   json={"name": "Indicação Mensal", "price": 100.00,
                         "period_days": 30, "active": True})
    assert r.status_code == 200, r.text
    return {"admin": admin, "plan": r.json()["plan"]}


def make_client(email, seed, referral_code=None):
    client = TestClient(app)
    body = {"name": f"Cliente {seed} Silva", "email": email,
            "cpf": cpf(seed), "whatsapp": "11988887777",
            "password": "senha-teste-123"}
    if referral_code:
        body["referral_code"] = referral_code
    r = client.post("/api/account/register", headers=ROOT, json=body)
    assert r.status_code == 200, r.text
    r = client.post("/api/account/login", headers=ROOT,
                    json={"email": email, "password": "senha-teste-123"})
    assert r.status_code == 200, r.text
    return client


def account_id(email):
    with models.session() as s:
        return s.query(models.Account).filter_by(email_bidx=services.blind_index(email, "email")).one().id


def buy_and_confirm(ctx, client):
    r = client.post("/api/account/purchases", headers=ROOT,
                    json={"plan_id": ctx["plan"]["id"]})
    assert r.status_code == 200, r.text
    pay = r.json()["payment"]
    # Sem token do Mercado Pago neste teste: confirmação manual.
    r = ctx["admin"].post(
        f"/api/admin/payments/{pay['id']}/confirm", headers=ADMIN)
    assert r.status_code == 200, r.text
    return pay, r.json()["panel"]


def test_indicacao_completa_e_desconto_na_renovacao(ctx):
    referrer = make_client("indicador@teste.com", 100000001)
    r = referrer.get("/api/account/referrals", headers=ROOT)
    assert r.status_code == 200, r.text
    summary = r.json()
    code = summary["code"]
    assert code and summary["link"].endswith(f"/?ref={code}")
    assert summary["percent"] == 10
    assert summary["discounts_available"] == 0

    # Indicador compra o painel dele (sem desconto: compra nova).
    _, panel = buy_and_confirm(ctx, referrer)

    # Indicado cadastra pelo link e compra: gera 10% para o indicador.
    referred = make_client("indicado@teste.com", 100000002, code)
    with models.session() as s:
        acc = s.query(models.Account).filter_by(email_bidx=services.blind_index("indicado@teste.com", "email")).one()
        assert acc.referred_by_account_id == account_id(
            "indicador@teste.com")
        assert acc.referral_code and acc.referral_code != code
    buy_and_confirm(ctx, referred)

    r = referrer.get("/api/account/referrals", headers=ROOT)
    summary = r.json()
    assert summary["registered"] == 1 and summary["purchased"] == 1
    assert summary["discounts_available"] == 1
    assert summary["next_discount_percent"] == 10
    assert summary["history"][0]["purchased"] is True
    # Aviso enfileirado nos dois canais para o indicador.
    with models.session() as s:
        rows = (s.query(models.MessageLog)
                .filter_by(marco="referral_discount",
                           account_id=account_id("indicador@teste.com"))
                .all())
        assert {row.channel for row in rows} == {"whatsapp", "email"}

    # Segunda compra do indicado não gera outro desconto.
    buy_and_confirm(ctx, referred)
    summary = referrer.get("/api/account/referrals",
                           headers=ROOT).json()
    assert summary["discounts_available"] == 1

    # Renovação do indicador já nasce com 10% off (R$ 100 -> R$ 90),
    # desconto reservado e só consumido ao confirmar o pagamento.
    r = referrer.post(f"/api/account/panels/{panel['id']}/renew",
                      headers=ROOT,
                      json={"plan_id": ctx["plan"]["id"]})
    assert r.status_code == 200, r.text
    pay = r.json()["payment"]
    assert pay["amount_cents"] == 9000
    assert pay["discount_cents"] == 1000
    assert pay["original_amount_cents"] == 10000
    summary = referrer.get("/api/account/referrals",
                           headers=ROOT).json()
    assert summary["discounts_available"] == 0
    assert summary["discounts_reserved"] == 1

    r = ctx["admin"].post(
        f"/api/admin/payments/{pay['id']}/confirm", headers=ADMIN)
    assert r.status_code == 200, r.text
    summary = referrer.get("/api/account/referrals",
                           headers=ROOT).json()
    assert summary["discounts_used"] == 1
    assert summary["discounts_reserved"] == 0

    # Financeiro do admin separa indicação de venda normal.
    r = ctx["admin"].get("/api/admin/referrals", headers=ADMIN)
    assert r.status_code == 200, r.text
    fin = r.json()
    assert fin["referral_sales_count"] >= 1
    assert fin["referral_revenue_cents"] >= 10000
    assert fin["discounts_used"] >= 1
    assert fin["discount_cents_used"] >= 1000
    assert any(row["referred_email"] == "indicado@teste.com"
               and row["purchased"] for row in fin["rows"])


def test_autoindicacao_e_codigo_invalido_nao_vinculam(ctx):
    referrer = make_client("auto@teste.com", 100000003)
    code = referrer.get("/api/account/referrals",
                        headers=ROOT).json()["code"]
    # Mesmo CPF/e-mail do indicador: cadastro recusado como duplicado
    # e nenhum desconto nasce.
    client = TestClient(app)
    r = client.post("/api/account/register", headers=ROOT, json={
        "name": "Auto Indicação", "email": "auto@teste.com",
        "cpf": cpf(100000003), "whatsapp": "11988887777",
        "password": "senha-teste-123", "referral_code": code})
    assert r.status_code == 400
    # Código inexistente não trava o cadastro, só não vincula.
    other = make_client("semvinculo@teste.com", 100000004, "naoexiste")
    with models.session() as s:
        acc = s.query(models.Account).filter_by(email_bidx=services.blind_index("semvinculo@teste.com", "email")).one()
        assert acc.referred_by_account_id is None
    assert other.get("/api/account/referrals",
                     headers=ROOT).status_code == 200


def test_cobranca_vencida_devolve_desconto_e_pix_com_desconto(ctx,
                                                              monkeypatch):
    referrer = make_client("vencida@teste.com", 100000005)
    code = referrer.get("/api/account/referrals",
                        headers=ROOT).json()["code"]
    _, panel = buy_and_confirm(ctx, referrer)
    referred = make_client("vencida-indicado@teste.com", 100000006, code)
    buy_and_confirm(ctx, referred)
    assert referrer.get("/api/account/referrals",
                        headers=ROOT).json()["discounts_available"] == 1

    # Pix simulado: valor cobrado já vem com desconto do servidor.
    charges = {}

    def fake_create(token, payload, idempotency_key):
        provider_id = str(700000 + len(charges))
        charge = {
            "id": int(provider_id), "status": "pending",
            "transaction_amount": payload["transaction_amount"],
            "external_reference": payload["external_reference"],
            "date_of_expiration": payload["date_of_expiration"],
            "point_of_interaction": {"transaction_data": {
                "qr_code": "pix-teste", "qr_code_base64": "aGVsbG8=",
                "ticket_url": "https://mp.exemplo/x"}}}
        charges[provider_id] = charge
        return charge

    monkeypatch.setattr(mercadopago, "create_pix_payment", fake_create)
    monkeypatch.setattr(mercadopago, "get_payment",
                        lambda token, pid: charges[str(pid)])
    services.save_system_settings(
        {"mercadopago_access_token": "token-teste-indicacao"})
    try:
        r = referrer.post(f"/api/account/panels/{panel['id']}/renew",
                          headers=ROOT,
                          json={"plan_id": ctx["plan"]["id"]})
        assert r.status_code == 200, r.text
        pay = r.json()["payment"]
        assert pay["amount_cents"] == 9000
        charge = next(iter(charges.values()))
        assert charge["transaction_amount"] == 90.00

        # Cobrança vence sem pagar: desconto volta a ficar disponível.
        with models.session() as s:
            row = s.get(models.Payment, pay["id"])
            row.pix_expires_at = utcnow_dt() - timedelta(minutes=1)
            s.commit()
        r = referrer.post(
            f"/api/account/payments/{pay['id']}/check", headers=ROOT)
        assert r.status_code == 200, r.text
        assert r.json()["payment"]["status"] == "expired"
        summary = referrer.get("/api/account/referrals",
                               headers=ROOT).json()
        assert summary["discounts_available"] == 1
        assert summary["discounts_reserved"] == 0

        # Gerar novo Pix do mesmo pedido reserva o desconto de novo.
        r = referrer.post(
            f"/api/account/payments/{pay['id']}/regenerate-pix",
            headers=ROOT)
        assert r.status_code == 200, r.text
        assert r.json()["payment"]["amount_cents"] == 9000
        summary = referrer.get("/api/account/referrals",
                               headers=ROOT).json()
        assert summary["discounts_reserved"] == 1
    finally:
        with models.session() as s:
            (s.query(models.SystemSetting)
             .filter(models.SystemSetting.key.like("mercadopago_%"))
             .delete(synchronize_session=False))
            s.commit()


def test_porcentagem_configuravel_vale_so_para_novos(ctx):
    r = ctx["admin"].put("/api/admin/referrals/settings",
                         headers=ADMIN, json={"percent": 25})
    assert r.status_code == 200, r.text
    try:
        referrer = make_client("promo@teste.com", 100000007)
        summary = referrer.get("/api/account/referrals",
                               headers=ROOT).json()
        assert summary["percent"] == 25
        _, panel = buy_and_confirm(ctx, referrer)
        referred = make_client("promo-indicado@teste.com",
                               100000008, summary["code"])
        buy_and_confirm(ctx, referred)
        summary = referrer.get("/api/account/referrals",
                               headers=ROOT).json()
        assert summary["next_discount_percent"] == 25

        # Voltar para 10% não muda o desconto já ganho de 25%.
        r = ctx["admin"].put("/api/admin/referrals/settings",
                             headers=ADMIN, json={"percent": 10})
        assert r.status_code == 200, r.text
        r = referrer.post(f"/api/account/panels/{panel['id']}/renew",
                          headers=ROOT,
                          json={"plan_id": ctx["plan"]["id"]})
        pay = r.json()["payment"]
        assert pay["amount_cents"] == 7500
        assert pay["discount_cents"] == 2500
        # Cancelar no admin devolve o desconto.
        r = ctx["admin"].post(
            f"/api/admin/payments/{pay['id']}/cancel", headers=ADMIN)
        assert r.status_code == 200, r.text
        summary = referrer.get("/api/account/referrals",
                               headers=ROOT).json()
        assert summary["discounts_available"] == 1
        assert summary["percent"] == 10
    finally:
        ctx["admin"].put("/api/admin/referrals/settings",
                         headers=ADMIN, json={"percent": 10})
    r = ctx["admin"].put("/api/admin/referrals/settings",
                         headers=ADMIN, json={"percent": 0})
    assert r.status_code == 400
    r = ctx["admin"].put("/api/admin/referrals/settings",
                         headers=ADMIN, json={"percent": 95})
    assert r.status_code == 400


def test_endpoints_sem_login_401(ctx):
    client = TestClient(app)
    assert client.get("/api/account/referrals",
                      headers=ROOT).status_code == 401
    assert client.get("/api/admin/referrals",
                      headers=ADMIN).status_code == 401
