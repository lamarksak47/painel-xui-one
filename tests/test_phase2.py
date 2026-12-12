"""Fase 2 — Pix Mercado Pago com API simulada (mock, sem token real).

Cobre: cobrança de compra e renovação (QR/copia-e-cola), webhook com
assinatura válida aprovado uma única vez (duplicado não duplica),
assinatura inválida recusada, renovação estende sem perder dias,
cobrança vencida gera novo Pix no mesmo pedido, valor adulterado do
navegador ignorado, erro da API com mensagem clara e sem painel,
conferência de reserva ("já paguei"), fila de mensagens com o Pix e
configuração do admin (mascarado, branco mantém, testar conexão).
"""
import hashlib
import hmac
import json
from datetime import datetime, timedelta

import pytest
from fastapi.testclient import TestClient

from app import mercadopago, models, pix_checkout, services
from app.main import app
from app.tenant_db import utcnow_dt

ROOT = {"X-Alpsync-Host": "alpsync.xyz"}
ADMIN = {"X-Alpsync-Host": "admin.alpsync.xyz"}
FAKE_TOKEN = "TEST-token-falso-1234"
FAKE_SECRET = "segredo-webhook-teste"
FAKE_PUBLIC_KEY = "APP_USR-public-key-teste-4321"


class FakeMercadoPago:
    """Mock HTTP da API: guarda as cobranças criadas e o status delas."""

    _counter = 900000  # ids únicos entre testes (coluna é unique)

    def __init__(self):
        self.charges = {}       # provider_id -> dict da cobrança
        self.created = []       # payloads recebidos no POST
        self.fetched = []       # ids consultados via GET
        self.fail_create = False

    def create(self, token, payload, idempotency_key):
        assert token == FAKE_TOKEN
        if self.fail_create:
            raise mercadopago.MercadoPagoError(
                "O Mercado Pago recusou a operação: conta sem chave Pix.")
        FakeMercadoPago._counter += 1
        provider_id = str(FakeMercadoPago._counter)
        charge = {
            "id": int(provider_id), "status": "pending",
            "transaction_amount": payload["transaction_amount"],
            "external_reference": payload["external_reference"],
            "date_of_expiration": payload["date_of_expiration"],
            "point_of_interaction": {"transaction_data": {
                "qr_code": f"000201pix-copia-e-cola-{provider_id}",
                "qr_code_base64": "aGVsbG8tcXItY29kZQ==",
                "ticket_url": f"https://mp.exemplo/{provider_id}",
            }},
        }
        self.charges[provider_id] = charge
        self.created.append({"payload": payload,
                             "idempotency_key": idempotency_key})
        return charge

    def get(self, token, provider_payment_id):
        assert token == FAKE_TOKEN
        self.fetched.append(str(provider_payment_id))
        return self.charges[str(provider_payment_id)]

    def approve(self, provider_id):
        self.charges[str(provider_id)]["status"] = "approved"

    def test_connection(self, token):
        assert token == FAKE_TOKEN
        return {"id": 123, "nickname": "ALPSYNC-TESTE",
                "email": "vendedor@teste.com"}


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
                   json={"name": "Pix Mensal", "price": 59.90,
                         "period_days": 30, "active": True})
    assert r.status_code == 200, r.text
    return {"admin": admin, "plan": r.json()["plan"]}


@pytest.fixture()
def mp(ctx, monkeypatch):
    # Mesmo mock entre os testes: a cobrança criada num teste é
    # aprovada/consultada no seguinte (webhook, renovação).
    fake = ctx.setdefault("fake_mp", FakeMercadoPago())
    fake.fail_create = False
    monkeypatch.setattr(mercadopago, "create_pix_payment", fake.create)
    monkeypatch.setattr(mercadopago, "get_payment", fake.get)
    monkeypatch.setattr(mercadopago, "test_connection",
                        fake.test_connection)
    # Token/segredo falsos só neste teste, via tela do admin.
    r = ctx["admin"].put("/api/admin/settings", headers=ADMIN, json={
        "settings": {"mercadopago_access_token": FAKE_TOKEN,
                     "mercadopago_webhook_secret": FAKE_SECRET,
                     "mercadopago_pix_expiration_minutes": "30"}})
    assert r.status_code == 200, r.text
    yield fake
    # Limpa para não afetar a fase 1 (compra manual sem token).
    with models.session() as s:
        (s.query(models.SystemSetting)
         .filter(models.SystemSetting.key.like("mercadopago_%"))
         .delete(synchronize_session=False))
        s.commit()


def make_account(email, cpf):
    client = TestClient(app)
    r = client.post("/api/account/register", headers=ROOT, json={
        "name": "Cliente Pix", "email": email, "cpf": cpf,
        "whatsapp": "(11) 98888-0000", "password": "senha-cliente-1"})
    assert r.status_code == 200, r.text
    r = client.post("/api/account/login", headers=ROOT,
                    json={"email": email, "password": "senha-cliente-1"})
    assert r.status_code == 200, r.text
    return client


def buy(ctx, client, **extra):
    r = client.post("/api/account/purchases", headers=ROOT,
                    json={"plan_id": ctx["plan"]["id"], **extra})
    assert r.status_code == 200, r.text
    return r.json()


def webhook(provider_id, secret=FAKE_SECRET, request_id="req-teste-1"):
    ts = "1735689600"
    manifest = f"id:{provider_id};request-id:{request_id};ts:{ts};"
    v1 = hmac.new(secret.encode(), manifest.encode(),
                  hashlib.sha256).hexdigest()
    anon = TestClient(app)
    return anon.post(
        f"/webhooks/mercadopago?data.id={provider_id}&type=payment",
        headers={**ROOT, "x-signature": f"ts={ts},v1={v1}",
                 "x-request-id": request_id},
        json={"type": "payment", "data": {"id": provider_id}})


def webhook_sem_assinatura(provider_id):
    anon = TestClient(app)
    return anon.post(
        f"/webhooks/mercadopago?data.id={provider_id}&type=payment",
        headers=ROOT,
        # Mesmo alegando aprovado no corpo, quem decide é o GET.
        json={"type": "payment", "status": "approved",
              "data": {"id": provider_id}})


def apagar_setting(key):
    with models.session() as s:
        row = s.get(models.SystemSetting, key)
        if row:
            s.delete(row)
            s.commit()


def test_compra_gera_cobranca_pix_com_qr(ctx, mp):
    client = make_account("pix1@teste.com", "935.411.347-80")
    out = buy(ctx, client)
    pay = out["payment"]
    assert out["pix"] is True
    assert pay["status"] == "pending" and pay["provider"] == "mercadopago"
    assert pay["pix_qr_code"].startswith("000201pix-copia-e-cola-")
    assert pay["pix_qr_base64"]
    assert pay["pix_expires_at"] and not pay["pix_expired"]
    # payload enviado ao Mercado Pago
    sent = mp.created[-1]["payload"]
    assert sent["payment_method_id"] == "pix"
    assert sent["transaction_amount"] == 59.90
    assert sent["external_reference"] == str(pay["id"])
    assert sent["notification_url"].endswith("/webhooks/mercadopago")
    assert sent["payer"]["email"] == "pix1@teste.com"
    assert sent["payer"]["identification"] == {
        "type": "CPF", "number": "93541134780"}
    assert sent["date_of_expiration"]
    # QR exibível de novo pela área do cliente
    r = client.get(f"/api/account/payments/{pay['id']}", headers=ROOT)
    assert r.json()["payment"]["pix_qr_code"] == pay["pix_qr_code"]
    # Pix na fila de mensagens para as fases 3 (WhatsApp) e 4 (e-mail)
    with models.session() as s:
        msgs = (s.query(models.MessageLog)
                .filter_by(payment_id=pay["id"], marco="pix_charge")
                .all())
        assert sorted(m.channel for m in msgs) == ["email", "whatsapp"]
        for msg in msgs:
            payload = json.loads(msg.payload)
            assert payload["pix_qr_code"] == pay["pix_qr_code"]
            assert payload["pix_qr_base64"] == pay["pix_qr_base64"]
            assert msg.status == "queued"
    ctx["client_pix"] = client
    ctx["pay_pix"] = pay


def test_valor_adulterado_do_navegador_e_ignorado(ctx, mp):
    client = make_account("pix2@teste.com", "145.382.610-68")
    out = buy(ctx, client, amount_cents=1, amount=0.01, price=0.01,
              transaction_amount=0.01)
    assert out["payment"]["amount_cents"] == 5990
    assert mp.created[-1]["payload"]["transaction_amount"] == 59.90


def test_webhook_valido_aprova_uma_vez_so(ctx, mp):
    pay = ctx["pay_pix"]
    mp.approve(pay["provider_payment_id"])
    r = webhook(pay["provider_payment_id"])
    assert r.status_code == 200, r.text
    assert r.json()["status"] == "paid"
    me = ctx["client_pix"].get("/api/account/me", headers=ROOT).json()
    assert len(me["panels"]) == 1
    panel = me["panels"][0]
    assert panel["status"] == "active"
    expires = panel["expires_at"]
    # webhook duplicado: não cria outro painel nem estende de novo
    r = webhook(pay["provider_payment_id"])
    assert r.status_code == 200 and r.json()["status"] == "paid"
    me = ctx["client_pix"].get("/api/account/me", headers=ROOT).json()
    assert len(me["panels"]) == 1
    assert me["panels"][0]["expires_at"] == expires
    # boas-vindas enfileirada uma única vez
    with models.session() as s:
        welcomes = (s.query(models.MessageLog)
                    .filter_by(panel_id=panel["id"], marco="welcome",
                               channel="whatsapp").count())
        assert welcomes == 1
    ctx["panel_pix"] = panel


def test_webhook_assinatura_invalida_recusa(ctx, mp):
    client = make_account("pix3@teste.com", "286.255.878-87")
    pay = buy(ctx, client)["payment"]
    mp.approve(pay["provider_payment_id"])
    r = webhook(pay["provider_payment_id"], secret="segredo-errado")
    assert r.status_code == 401
    me = client.get("/api/account/me", headers=ROOT).json()
    assert me["panels"] == []
    assert me["payments"][0]["status"] == "pending"
    # webhook fora da raiz nem responde
    anon = TestClient(app)
    r = anon.post("/webhooks/mercadopago", headers=ADMIN, json={})
    assert r.status_code == 404


def test_ja_paguei_conferencia_de_reserva(ctx, mp):
    client = make_account("pix4@teste.com", "716.566.300-28")
    pay = buy(ctx, client)["payment"]
    # ainda pendente no MP: verificar não libera
    r = client.post(f"/api/account/payments/{pay['id']}/check",
                    headers=ROOT)
    assert r.json()["payment"]["status"] == "pending"
    assert client.get("/api/account/me", headers=ROOT).json()["panels"] == []
    # pagou (webhook não chegou): verificar libera
    mp.approve(pay["provider_payment_id"])
    r = client.post(f"/api/account/payments/{pay['id']}/check",
                    headers=ROOT)
    assert r.status_code == 200, r.text
    assert r.json()["payment"]["status"] == "paid"
    assert r.json()["panel"]["code"]
    me = client.get("/api/account/me", headers=ROOT).json()
    assert len(me["panels"]) == 1


def test_renovacao_pix_estende_sem_perder_dias(ctx, mp):
    panel = ctx["panel_pix"]
    with models.session() as s:
        row = s.get(models.Panel, panel["id"])
        row.expires_at = utcnow_dt() + timedelta(days=10)
        s.commit()
        before = row.expires_at
    r = ctx["client_pix"].post(
        f"/api/account/panels/{panel['id']}/renew", headers=ROOT,
        json={"plan_id": ctx["plan"]["id"]})
    assert r.status_code == 200, r.text
    pay = r.json()["payment"]
    assert pay["kind"] == "renewal" and pay["panel_id"] == panel["id"]
    assert pay["pix_qr_code"] and pay["pix_qr_base64"]
    mp.approve(pay["provider_payment_id"])
    assert webhook(pay["provider_payment_id"]).status_code == 200
    with models.session() as s:
        after = s.get(models.Panel, panel["id"]).expires_at
    assert after - before == timedelta(days=30)


def test_cobranca_vencida_gera_novo_pix_mesmo_pedido(ctx, mp):
    client = make_account("pix5@teste.com", "123.456.789-09")
    pay = buy(ctx, client)["payment"]
    old_provider = pay["provider_payment_id"]
    with models.session() as s:  # simula o vencimento da cobrança
        row = s.get(models.Payment, pay["id"])
        row.pix_expires_at = utcnow_dt() - timedelta(minutes=1)
        s.commit()
    r = client.post(f"/api/account/payments/{pay['id']}/check",
                    headers=ROOT)
    assert r.json()["payment"]["status"] == "expired"
    r = client.post(f"/api/account/payments/{pay['id']}/regenerate-pix",
                    headers=ROOT)
    assert r.status_code == 200, r.text
    new_pay = r.json()["payment"]
    assert new_pay["id"] == pay["id"]  # mesmo pedido
    assert new_pay["status"] == "pending"
    assert new_pay["provider_payment_id"] != old_provider
    assert new_pay["pix_qr_code"] != pay["pix_qr_code"]
    assert not new_pay["pix_expired"]
    me = client.get("/api/account/me", headers=ROOT).json()
    assert len(me["payments"]) == 1 and me["panels"] == []
    # mensagens da fila atualizadas com o novo Pix, sem duplicar
    # (uma por canal: WhatsApp e e-mail)
    with models.session() as s:
        msgs = (s.query(models.MessageLog)
                .filter_by(payment_id=pay["id"], marco="pix_charge").all())
        assert sorted(m.channel for m in msgs) == ["email", "whatsapp"]
        for msg in msgs:
            assert json.loads(msg.payload)["pix_qr_code"] == \
                new_pay["pix_qr_code"]
    # e o novo Pix paga e libera um painel só
    mp.approve(new_pay["provider_payment_id"])
    assert webhook(new_pay["provider_payment_id"]).status_code == 200
    me = client.get("/api/account/me", headers=ROOT).json()
    assert len(me["panels"]) == 1


def test_erro_da_api_mensagem_clara_sem_painel(ctx, mp):
    client = make_account("pix6@teste.com", "987.654.321-00")
    mp.fail_create = True
    r = client.post("/api/account/purchases", headers=ROOT,
                    json={"plan_id": ctx["plan"]["id"]})
    assert r.status_code == 502
    assert "Mercado Pago" in r.json()["detail"]
    me = client.get("/api/account/me", headers=ROOT).json()
    assert me["panels"] == []
    assert me["payments"][0]["status"] == "failed"


def test_admin_configuracao_mascarada_e_testar_conexao(ctx, mp):
    settings = ctx["admin"].get("/api/admin/settings",
                                headers=ADMIN).json()["settings"]
    token = settings["mercadopago_access_token"]
    assert token["configured"] is True
    assert token["masked"].endswith("1234") and FAKE_TOKEN not in str(token)
    secret = settings["mercadopago_webhook_secret"]
    assert secret["configured"] is True and FAKE_SECRET not in str(secret)
    # em branco mantém o salvo
    ctx["admin"].put("/api/admin/settings", headers=ADMIN, json={
        "settings": {"mercadopago_access_token": "",
                     "mercadopago_webhook_secret": ""}})
    assert services.get_secret_setting("mercadopago_access_token") == \
        FAKE_TOKEN
    # testar conexão com token salvo (mock)
    r = ctx["admin"].post("/api/admin/integrations/mercadopago/test",
                          headers=ADMIN)
    assert r.status_code == 200, r.text
    assert r.json()["account"]["nickname"] == "ALPSYNC-TESTE"


def test_sem_token_compra_manual_e_teste_recusa(ctx):
    # sem o fixture mp: nenhum token configurado
    r = ctx["admin"].post("/api/admin/integrations/mercadopago/test",
                          headers=ADMIN)
    assert r.status_code == 400
    assert "access token" in r.json()["detail"]
    client = make_account("pix7@teste.com", "111.222.333-96")
    out = buy(ctx, client)
    assert out["pix"] is False
    assert out["payment"]["status"] == "pending"
    assert not out["payment"]["pix_qr_code"]


def test_admin_public_key_forcar_pix_e_segredo_opcional(ctx, mp):
    apagar_setting("mercadopago_webhook_secret")
    apagar_setting("mercadopago_public_key")
    apagar_setting("mercadopago_force_pix_only")
    settings = ctx["admin"].get("/api/admin/settings",
                                headers=ADMIN).json()["settings"]
    assert settings["mercadopago_force_pix_only"] == "1"
    assert settings["mercadopago_public_key"] == {
        "configured": False, "masked": ""}
    assert settings["mercadopago_webhook_secret"]["configured"] is False

    # Salvar só Access Token + Public Key, sem segredo, não bloqueia.
    r = ctx["admin"].put("/api/admin/settings", headers=ADMIN, json={
        "settings": {"mercadopago_access_token": FAKE_TOKEN,
                     "mercadopago_public_key": FAKE_PUBLIC_KEY,
                     "mercadopago_force_pix_only": "0",
                     "mercadopago_webhook_secret": ""}})
    assert r.status_code == 200, r.text
    settings = ctx["admin"].get("/api/admin/settings",
                                headers=ADMIN).json()["settings"]
    public = settings["mercadopago_public_key"]
    assert public["configured"] is True
    assert public["masked"].endswith("4321")
    assert FAKE_PUBLIC_KEY not in str(public)
    assert settings["mercadopago_force_pix_only"] == "0"
    assert pix_checkout.force_pix_only() is False

    # Em branco mantém Public Key salva; testar usa só Access Token.
    ctx["admin"].put("/api/admin/settings", headers=ADMIN, json={
        "settings": {"mercadopago_public_key": "",
                     "mercadopago_force_pix_only": True}})
    assert services.get_secret_setting("mercadopago_public_key") == \
        FAKE_PUBLIC_KEY
    assert pix_checkout.force_pix_only() is True
    r = ctx["admin"].post("/api/admin/integrations/mercadopago/test",
                          headers=ADMIN)
    assert r.status_code == 200, r.text


def test_webhook_sem_segredo_confirma_via_get(ctx, mp):
    apagar_setting("mercadopago_webhook_secret")
    client = make_account("pix8@teste.com", "222.555.888-46")
    pay = buy(ctx, client)["payment"]
    fetched_before = len(mp.fetched)

    # Corpo alega aprovado, mas o GET ainda diz pendente: não libera.
    r = webhook_sem_assinatura(pay["provider_payment_id"])
    assert r.status_code == 200, r.text
    assert r.json()["status"] == "pending"
    assert mp.fetched[fetched_before:] == [pay["provider_payment_id"]]
    assert client.get("/api/account/me", headers=ROOT).json()["panels"] == []

    # GET aprovado libera; auditoria registra assinatura desligada.
    mp.approve(pay["provider_payment_id"])
    r = webhook_sem_assinatura(pay["provider_payment_id"])
    assert r.status_code == 200, r.text
    assert r.json()["status"] == "paid"
    assert len(client.get("/api/account/me",
                          headers=ROOT).json()["panels"]) == 1
    with models.session() as s:
        actions = [row.action for row in s.query(models.AuditLog)
                   .filter(models.AuditLog.action.like(
                       "pix.webhook_signature_disabled")).all()]
        processed = [row.detail for row in s.query(models.AuditLog)
                     .filter_by(action="pix.webhook_processed").all()]
    assert actions
    assert any("assinatura desligada" in detail for detail in processed)


def test_forcar_somente_pix_ligado_e_desligado(ctx, mp):
    for enabled, email, cpf in (
            ("0", "pix9@teste.com", "333.666.999-57"),
            ("1", "pix10@teste.com", "444.777.111-07")):
        r = ctx["admin"].put("/api/admin/settings", headers=ADMIN, json={
            "settings": {"mercadopago_force_pix_only": enabled}})
        assert r.status_code == 200, r.text
        assert pix_checkout.force_pix_only() is (enabled == "1")
        client = make_account(email, cpf)
        out = buy(ctx, client)
        assert out["pix"] is True
        assert mp.created[-1]["payload"]["payment_method_id"] == "pix"
