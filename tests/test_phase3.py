"""Fase 3 — WhatsApp via Evolution API, tudo mockado (sem rede,
sem número real, sem API key real).

Cobre: cliente Evolution (endpoints/payloads/header apikey, erro sem
vazar a chave), fila message_log (welcome sem senha, renewed, aviso
de vencimento, pix_charge com imagem + copia e cola), sem
configuração mantém queued, erro da API marca failed com retry
limitado/com espera, sent nunca reenvia, Pix já pago/vencido não
envia, scheduler processa a fila e admin (testar conexão, mensagem
de teste, chave mascarada, exige login).
"""
import json
from datetime import timedelta

import pytest
from fastapi.testclient import TestClient

from app import evolution, models, scheduler, services, whatsapp
from app.main import app
from app.tenant_db import utcnow_dt

ADMIN = {"X-Alpsync-Host": "admin.alpsync.xyz"}
FAKE_KEY = "evo-chave-falsa-9876"
FAKE_URL = "http://evolution.teste:8080"
FAKE_INSTANCE = "alpsync-teste"


def valid_cpf(seed: int) -> str:
    digits = [int(c) for c in f"{seed:09d}"]
    for size in (9, 10):
        total = sum(digits[i] * (size + 1 - i) for i in range(size))
        check = (total * 10) % 11
        digits.append(0 if check == 10 else check)
    return "".join(str(d) for d in digits)


class FakeEvolution:
    """Mock da Evolution API: registra envios, pode falhar por número."""

    def __init__(self):
        self.texts = []    # (number, text)
        self.images = []   # (number, base64, caption)
        self.fail_numbers = set()
        self.state = "open"
        self.create_calls = 0
        self.connect_calls = 0

    def _check(self, url, instance, api_key, number):
        assert url == FAKE_URL and instance == FAKE_INSTANCE
        assert api_key == FAKE_KEY
        if number in self.fail_numbers:
            raise evolution.EvolutionError(
                "A Evolution API recusou a operação: número sem "
                "WhatsApp. Verifique se o WhatsApp está conectado.")

    def send_text(self, url, instance, api_key, number, text):
        self._check(url, instance, api_key, number)
        self.texts.append((number, text))
        return {"key": {"id": "fake"}}

    def send_image(self, url, instance, api_key, number, image_base64,
                   caption="", file_name="imagem.png"):
        self._check(url, instance, api_key, number)
        self.images.append((number, image_base64, caption))
        return {"key": {"id": "fake"}}

    def connection_state(self, url, instance, api_key):
        assert url == FAKE_URL and instance == FAKE_INSTANCE
        assert api_key == FAKE_KEY
        if self.state == "not_found":
            raise evolution.EvolutionError(
                "Instância não encontrada na Evolution API.",
                status_code=404)
        return {"instance": instance, "state": self.state}

    def create_instance(self, url, instance, api_key):
        assert url == FAKE_URL and instance == FAKE_INSTANCE
        assert api_key == FAKE_KEY
        self.create_calls += 1
        self.state = "connecting"
        return {"instance": instance, "state": "connecting",
                "qrcode_base64": "data:image/png;base64,UVItcGFyZWFtZW50bw==",
                "pairing_code": ""}

    def connect_instance(self, url, instance, api_key):
        assert url == FAKE_URL and instance == FAKE_INSTANCE
        assert api_key == FAKE_KEY
        self.connect_calls += 1
        return {"instance": instance, "state": "connecting",
                "qrcode_base64": "data:image/png;base64,UVItcGFyZWFtZW50bw==",
                "pairing_code": ""}

    def texts_to(self, number):
        return [t for n, t in self.texts if n == number]

    def images_to(self, number):
        return [(b, c) for n, b, c in self.images if n == number]


@pytest.fixture(scope="module")
def ctx():
    models.init_db()
    services.ensure_admin()
    # Garante que nenhum teste anterior deixou Evolution configurada.
    with models.session() as s:
        (s.query(models.SystemSetting)
         .filter(models.SystemSetting.key.like("evolution_%"))
         .delete(synchronize_session=False))
        s.commit()
    admin = TestClient(app)
    r = admin.post("/api/admin/login", headers=ADMIN,
                   json={"username": "admin",
                         "password": "senha-admin-teste"})
    assert r.status_code == 200, r.text
    r = admin.post("/api/admin/plans", headers=ADMIN,
                   json={"name": "Whats Mensal", "price": 49.90,
                         "period_days": 30, "active": True})
    assert r.status_code == 200, r.text
    return {"admin": admin, "plan": r.json()["plan"], "seed": 700000000}


@pytest.fixture()
def evo(ctx, monkeypatch):
    fake = FakeEvolution()
    monkeypatch.setattr(evolution, "send_text", fake.send_text)
    monkeypatch.setattr(evolution, "send_image", fake.send_image)
    monkeypatch.setattr(evolution, "connection_state",
                        fake.connection_state)
    monkeypatch.setattr(evolution, "create_instance",
                        fake.create_instance)
    monkeypatch.setattr(evolution, "connect_instance",
                        fake.connect_instance)
    r = ctx["admin"].put("/api/admin/settings", headers=ADMIN, json={
        "settings": {"evolution_url": FAKE_URL,
                     "evolution_instance": FAKE_INSTANCE,
                     "evolution_api_key": FAKE_KEY,
                     "whatsapp_enabled": "1",
                     "evolution_send_delay_seconds": "0",
                     "evolution_daily_limit": "0"}})
    assert r.status_code == 200, r.text
    yield fake
    with models.session() as s:
        (s.query(models.SystemSetting)
         .filter(models.SystemSetting.key.like("evolution_%") |
                 models.SystemSetting.key.like("whatsapp_%"))
         .delete(synchronize_session=False))
        s.commit()


def make_account(ctx):
    """Conta com WhatsApp único do teste (filtrar envios do mock)."""
    ctx["seed"] += 137
    seed = ctx["seed"]
    number = f"5511977{seed % 100000:05d}"[:13]
    acc = services.create_account(
        "Cliente Whats", f"whats{seed}@teste.com", valid_cpf(seed),
        number, "senha-cliente-1")
    return acc, number


def buy_and_confirm(ctx, acc):
    pay = services.create_purchase(acc.id, ctx["plan"]["id"])
    return services.confirm_payment(pay.id, actor="teste")


def queue_message(acc, panel_id, marco, expires_on="", payload=None,
                  payment_id=None):
    with models.session() as s:
        row = models.MessageLog(
            account_id=acc.id, panel_id=panel_id, payment_id=payment_id,
            channel="whatsapp", marco=marco, expires_on=expires_on,
            destination=acc.whatsapp, detail="teste",
            payload=json.dumps(payload) if payload else "")
        s.add(row)
        s.commit()
        return row.id


def get_message(msg_id):
    with models.session() as s:
        row = s.get(models.MessageLog, msg_id)
        s.expunge(row)
        return row


def process():
    # Limite alto: a fila compartilhada pode ter mensagens das fases
    # anteriores; os asserts filtram pelo número único de cada teste.
    return whatsapp.process_queue(limit=500)


# ---------------- cliente Evolution ----------------
def test_cliente_evolution_endpoints_e_header(monkeypatch):
    calls = []

    class Resp:
        status_code = 201

        def __init__(self, data):
            self._data = data

        def json(self):
            return self._data

    def fake_request(method, url, json=None, headers=None, timeout=None):
        calls.append({"method": method, "url": url, "json": json,
                      "headers": headers, "timeout": timeout})
        if "connectionState" in url:
            return Resp({"instance": {"instanceName": "minha instancia",
                                      "state": "open"}})
        return Resp({"key": {"id": "abc"}})

    monkeypatch.setattr(evolution.requests, "request", fake_request)
    evolution.send_text("http://localhost:8080/", "minha instancia",
                        FAKE_KEY, "5511999999999", "Olá!")
    assert calls[-1]["method"] == "POST"
    assert calls[-1]["url"] == ("http://localhost:8080/message/sendText/"
                                "minha%20instancia")
    assert calls[-1]["json"] == {"number": "5511999999999", "text": "Olá!",
                                 "delay": evolution.SEND_DELAY_MS}
    assert calls[-1]["headers"]["apikey"] == FAKE_KEY
    assert calls[-1]["timeout"] == evolution.TIMEOUT

    evolution.send_image("http://localhost:8080", "inst", FAKE_KEY,
                         "5511999999999", "data:image/png;base64,QUJD",
                         caption="QR", file_name="pix.png")
    assert calls[-1]["url"].endswith("/message/sendMedia/inst")
    assert calls[-1]["json"] == {
        "number": "5511999999999", "mediatype": "image",
        "mimetype": "image/png", "caption": "QR", "media": "QUJD",
        "fileName": "pix.png", "delay": evolution.SEND_DELAY_MS}

    state = evolution.connection_state("http://localhost:8080",
                                       "minha instancia", FAKE_KEY)
    assert state == {"instance": "minha instancia", "state": "open"}
    assert calls[-1]["method"] == "GET"
    assert "/instance/connectionState/" in calls[-1]["url"]


def test_cliente_evolution_erro_sem_vazar_chave(monkeypatch):
    class Resp:
        status_code = 401

        def json(self):
            return {"message": f"chave {FAKE_KEY} inválida"}

    monkeypatch.setattr(evolution.requests, "request",
                        lambda *a, **k: Resp())
    with pytest.raises(evolution.EvolutionError) as exc:
        evolution.send_text(FAKE_URL, FAKE_INSTANCE, FAKE_KEY,
                            "5511999999999", "oi")
    assert FAKE_KEY not in str(exc.value)
    assert "API key" in str(exc.value)

    def boom(*a, **k):
        raise evolution.requests.ConnectionError("sem rede")

    monkeypatch.setattr(evolution.requests, "request", boom)
    with pytest.raises(evolution.EvolutionError) as exc:
        evolution.connection_state(FAKE_URL, FAKE_INSTANCE, FAKE_KEY)
    assert FAKE_KEY not in str(exc.value)

    with pytest.raises(evolution.EvolutionError):
        evolution.send_text("nao-e-url", FAKE_INSTANCE, FAKE_KEY,
                            "5511999999999", "oi")


# ---------------- fila ----------------
def test_sem_configuracao_mantem_queued(ctx):
    acc, number = make_account(ctx)
    out = buy_and_confirm(ctx, acc)
    with models.session() as s:
        msg = (s.query(models.MessageLog)
               .filter_by(panel_id=out["panel"]["id"], marco="welcome",
                          channel="whatsapp").one())
        msg_id = msg.id
    result = process()
    assert result["configured"] is False
    row = get_message(msg_id)
    assert row.status == "queued" and (row.attempts or 0) == 0
    # Admin também recusa testar sem configuração.
    r = ctx["admin"].post("/api/admin/integrations/evolution/test",
                          headers=ADMIN)
    assert r.status_code == 400
    assert "Evolution API" in r.json()["detail"]


def test_welcome_sem_senha_e_aviso_de_vencimento(ctx, evo):
    acc, number = make_account(ctx)
    out = buy_and_confirm(ctx, acc)
    panel = out["panel"]
    temp_password = out["panel_temp_password"]
    with models.session() as s:
        panel_row = s.get(models.Panel, panel["id"])
        expires_on = panel_row.expires_at.date().isoformat()
    warn_id = queue_message(acc, panel["id"], "warn_5",
                            expires_on=expires_on)
    process()
    texts = evo.texts_to(number)
    welcome = [t for t in texts if "foi liberado" in t]
    assert len(welcome) == 1
    assert panel["url"] in welcome[0]
    assert "área do cliente" in welcome[0]
    # A senha temporária NUNCA vai por WhatsApp.
    assert temp_password not in "\n".join(texts)
    warn = [t for t in texts if "vence em 5 dias" in t]
    assert len(warn) == 1 and panel["url"] in warn[0]
    row = get_message(warn_id)
    assert row.status == "sent" and row.sent_at is not None
    # Sent nunca reenvia.
    before = len(evo.texts_to(number))
    process()
    assert len(evo.texts_to(number)) == before


def test_renewed_com_novo_vencimento(ctx, evo):
    acc, number = make_account(ctx)
    out = buy_and_confirm(ctx, acc)
    panel_id = out["panel"]["id"]
    pay = services.create_renewal(acc.id, panel_id, ctx["plan"]["id"])
    services.confirm_payment(pay.id, actor="teste")
    process()
    renewed = [t for t in evo.texts_to(number)
               if "Renovação confirmada" in t]
    assert len(renewed) == 1
    assert "Novo vencimento:" in renewed[0]


def test_pix_charge_imagem_e_copia_e_cola(ctx, evo):
    acc, number = make_account(ctx)
    pay = services.create_purchase(acc.id, ctx["plan"]["id"])
    payload = {
        "payment_id": pay.id, "kind": "purchase",
        "plan_name": "Whats Mensal", "amount_cents": 4990,
        "pix_qr_code": "000201pix-copia-e-cola-teste",
        "pix_qr_base64": "aGVsbG8tcXItY29kZQ==",
        "pix_expires_at": (utcnow_dt() + timedelta(minutes=30))
        .isoformat(timespec="seconds"),
    }
    msg_id = queue_message(acc, None, "pix_charge",
                           expires_on=str(pay.id), payload=payload,
                           payment_id=pay.id)
    process()
    images = evo.images_to(number)
    assert len(images) == 1
    assert images[0][0] == "aGVsbG8tcXItY29kZQ=="
    assert "R$ 49,90" in images[0][1] and "Whats Mensal" in images[0][1]
    texts = evo.texts_to(number)
    assert any("000201pix-copia-e-cola-teste" in t for t in texts)
    assert get_message(msg_id).status == "sent"


def test_pix_ja_pago_ou_vencido_nao_envia(ctx, evo):
    acc, number = make_account(ctx)
    out = buy_and_confirm(ctx, acc)  # pedido pago
    paid_pay_id = out["payment"]["id"]
    payload = {"payment_id": paid_pay_id, "kind": "purchase",
               "plan_name": "Whats Mensal", "amount_cents": 4990,
               "pix_qr_code": "000201ja-pago",
               "pix_qr_base64": "aGVsbG8=",
               "pix_expires_at": (utcnow_dt() + timedelta(minutes=30))
               .isoformat(timespec="seconds")}
    paid_msg = queue_message(acc, None, "pix_charge",
                             expires_on=str(paid_pay_id), payload=payload,
                             payment_id=paid_pay_id)
    pay2 = services.create_purchase(acc.id, ctx["plan"]["id"])
    payload2 = {**payload, "payment_id": pay2.id,
                "pix_qr_code": "000201vencido",
                "pix_expires_at": (utcnow_dt() - timedelta(minutes=1))
                .isoformat(timespec="seconds")}
    expired_msg = queue_message(acc, None, "pix_charge",
                                expires_on=str(pay2.id), payload=payload2,
                                payment_id=pay2.id)
    process()
    assert get_message(paid_msg).status == "skipped"
    assert get_message(expired_msg).status == "skipped"
    assert evo.images_to(number) == []
    assert not any("000201" in t for t in evo.texts_to(number))


def test_erro_marca_failed_com_retry_e_espera(ctx, evo):
    acc, number = make_account(ctx)
    out = buy_and_confirm(ctx, acc)
    panel_id = out["panel"]["id"]
    with models.session() as s:
        expires_on = s.get(models.Panel, panel_id) \
            .expires_at.date().isoformat()
    warn_id = queue_message(acc, panel_id, "warn_1",
                            expires_on=expires_on)
    evo.fail_numbers.add(number)
    process()  # welcome + warn falham, sem quebrar o processador
    row = get_message(warn_id)
    assert row.status == "failed" and row.attempts == 1
    assert "Evolution API" in (row.last_error or "")
    assert FAKE_KEY not in (row.last_error or "")
    # Retry imediato não acontece (espera crescente).
    process()
    assert get_message(warn_id).attempts == 1
    # Passada a espera e com a API de volta, envia.
    evo.fail_numbers.discard(number)
    with models.session() as s:
        for row in [r for r in s.query(models.MessageLog)
                    .filter_by(status="failed").all()
                    if r.destination == number]:
            row.last_attempt_at = utcnow_dt() - timedelta(hours=2)
        s.commit()
    process()
    row = get_message(warn_id)
    assert row.status == "sent" and row.attempts == 2
    assert any("vence em 1 dia" in t for t in evo.texts_to(number))


def test_scheduler_processa_fila_whatsapp(ctx, evo):
    acc, number = make_account(ctx)
    out = buy_and_confirm(ctx, acc)
    panel_id = out["panel"]["id"]
    with models.session() as s:
        expires_on = s.get(models.Panel, panel_id) \
            .expires_at.date().isoformat()
    msg_id = queue_message(acc, panel_id, "warn_0",
                           expires_on=expires_on)
    scheduler.tick()
    assert get_message(msg_id).status == "sent"
    assert any("vence HOJE" in t for t in evo.texts_to(number))


# ---------------- admin ----------------
def test_admin_testar_conexao_e_mensagem_de_teste(ctx, evo):
    settings = ctx["admin"].get("/api/admin/settings",
                                headers=ADMIN).json()["settings"]
    key = settings["evolution_api_key"]
    assert key["configured"] is True
    assert key["masked"].endswith("9876") and FAKE_KEY not in str(key)
    # Em branco mantém a chave salva.
    ctx["admin"].put("/api/admin/settings", headers=ADMIN, json={
        "settings": {"evolution_api_key": ""}})
    assert services.get_secret_setting("evolution_api_key") == FAKE_KEY
    # Testar conexão (mock): estado da instância, sem vazar a chave.
    r = ctx["admin"].post("/api/admin/integrations/evolution/test",
                          headers=ADMIN)
    assert r.status_code == 200, r.text
    assert r.json()["state"] == "open"
    assert "conectado" in r.json()["message"]
    assert FAKE_KEY not in r.text
    # Mensagem de teste para número informado (normalizado com 55).
    r = ctx["admin"].post(
        "/api/admin/integrations/evolution/test-message",
        headers=ADMIN, json={"number": "(11) 96666-5555"})
    assert r.status_code == 200, r.text
    assert FAKE_KEY not in r.text
    assert any("Teste do AlpSync" in t
               for t in evo.texts_to("5511966665555"))
    # Número inválido é recusado com mensagem clara.
    r = ctx["admin"].post(
        "/api/admin/integrations/evolution/test-message",
        headers=ADMIN, json={"number": "123"})
    assert r.status_code == 400
    # Sem login de admin, nada responde.
    anon = TestClient(app)
    r = anon.post("/api/admin/integrations/evolution/test",
                  headers=ADMIN)
    assert r.status_code == 401
    r = anon.post("/api/admin/integrations/evolution/test-message",
                  headers=ADMIN, json={"number": "5511966665555"})
    assert r.status_code == 401


# ---------------- QR de pareamento / instância ----------------
def test_cliente_evolution_criar_e_conectar_instancia(monkeypatch):
    calls = []

    class Resp:
        status_code = 201

        def json(self):
            return {"instance": {"instanceName": "alpsync-teste",
                                 "status": "connecting"},
                    "qrcode": {"base64": "data:image/png;base64,UVI=",
                               "pairingCode": None}}

    def fake_request(method, url, json=None, headers=None, timeout=None):
        calls.append({"method": method, "url": url, "json": json,
                      "headers": headers})
        if "/instance/connect/" in url:
            Resp.status_code = 200
            Resp.json = lambda self: {"base64": "UVI=", "code": "2@x"}
        return Resp()

    monkeypatch.setattr(evolution.requests, "request", fake_request)
    out = evolution.create_instance(FAKE_URL, FAKE_INSTANCE, FAKE_KEY)
    assert calls[-1]["method"] == "POST"
    assert calls[-1]["url"].endswith("/instance/create")
    assert calls[-1]["json"] == {"instanceName": FAKE_INSTANCE,
                                 "qrcode": True,
                                 "integration": "WHATSAPP-BAILEYS"}
    assert calls[-1]["headers"]["apikey"] == FAKE_KEY
    assert out["qrcode_base64"] == "data:image/png;base64,UVI="
    out = evolution.connect_instance(FAKE_URL, FAKE_INSTANCE, FAKE_KEY)
    assert calls[-1]["method"] == "GET"
    assert "/instance/connect/" in calls[-1]["url"]
    # base64 sem prefixo ganha o data URL para exibir no admin
    assert out["qrcode_base64"] == "data:image/png;base64,UVI="


def test_admin_qrcode_pareamento(ctx, evo):
    # Já conectado: sem QR.
    r = ctx["admin"].post("/api/admin/integrations/evolution/qrcode",
                          headers=ADMIN)
    assert r.status_code == 200, r.text
    assert r.json()["state"] == "open" and not r.json()["qrcode_base64"]
    # Desconectado: QR para escanear.
    evo.state = "close"
    r = ctx["admin"].post("/api/admin/integrations/evolution/qrcode",
                          headers=ADMIN)
    assert r.status_code == 200, r.text
    assert r.json()["qrcode_base64"].startswith("data:image/png;base64,")
    assert evo.connect_calls == 1 and FAKE_KEY not in r.text
    # Instância ainda não existe: cria e devolve o QR.
    evo.state = "not_found"
    r = ctx["admin"].post("/api/admin/integrations/evolution/qrcode",
                          headers=ADMIN)
    assert r.status_code == 200, r.text
    assert evo.create_calls == 1
    assert r.json()["qrcode_base64"].startswith("data:image/png;base64,")
    # Estado para o admin, sem vazar a chave.
    r = ctx["admin"].get("/api/admin/integrations/evolution/status",
                         headers=ADMIN)
    assert r.status_code == 200, r.text
    assert r.json()["configured"] is True and FAKE_KEY not in r.text
    anon = TestClient(app)
    assert anon.post("/api/admin/integrations/evolution/qrcode",
                     headers=ADMIN).status_code == 401


# ---------------- modelos editáveis ----------------
def test_modelos_editaveis_no_admin(ctx, evo):
    acc, number = make_account(ctx)
    out = buy_and_confirm(ctx, acc)
    panel = out["panel"]
    r = ctx["admin"].put("/api/admin/settings", headers=ADMIN, json={
        "settings": {"whatsapp_templates": {
            "welcome": "Oi {primeiro_nome}, painel {codigo} em "
                       "{painel} até {vencimento}."}}})
    assert r.status_code == 200, r.text
    settings = ctx["admin"].get("/api/admin/settings",
                                headers=ADMIN).json()["settings"]
    assert "{codigo}" in settings["whatsapp_templates"]["welcome"]
    assert settings["whatsapp_template_labels"]["warn_5"]
    # Marco desconhecido é recusado.
    r = ctx["admin"].put("/api/admin/settings", headers=ADMIN, json={
        "settings": {"whatsapp_templates": {"spam": "oi"}}})
    assert r.status_code == 400
    process()
    texts = evo.texts_to(number)
    assert any(f"Oi Cliente, painel {panel['code']} em {panel['url']}"
               in t for t in texts)


# ---------------- aviso com QR da renovação pendente ----------------
def test_aviso_com_qr_da_cobranca_pendente(ctx, evo):
    acc, number = make_account(ctx)
    panel = buy_and_confirm(ctx, acc)["panel"]
    with models.session() as s:
        row = s.get(models.Panel, panel["id"])
        row.expires_at = utcnow_dt() + timedelta(days=3)
        expires_on = row.expires_at.date().isoformat()
        pay = models.Payment(
            account_id=acc.id, panel_id=panel["id"],
            plan_id=ctx["plan"]["id"], kind="renewal",
            amount_cents=4990, status="pending", provider="mercadopago",
            pix_qr_code="000201pix-renovacao-teste",
            pix_qr_base64="aGVsbG8tcXItcmVub3ZhY2Fv",
            pix_expires_at=utcnow_dt() + timedelta(minutes=30))
        s.add(pay)
        s.commit()
    queue_message(acc, panel["id"], "warn_3", expires_on=expires_on)
    process()
    images = evo.images_to(number)
    assert any(b == "aGVsbG8tcXItcmVub3ZhY2Fv" and "vence em 3 dias" in c
               for b, c in images)
    assert any("000201pix-renovacao-teste" in t
               for t in evo.texts_to(number))


# ---------------- régua completa 5/3/1/0/vencido ----------------
def test_regua_completa_sem_duplicar(ctx, evo):
    from datetime import datetime
    acc, number = make_account(ctx)
    panel = buy_and_confirm(ctx, acc)["panel"]
    now_sp = datetime.now(scheduler.TZ)
    expected = {5: "warn_5", 3: "warn_3", 1: "warn_1", 0: "warn_0",
                -1: "expired"}
    for days, marco in expected.items():
        with models.session() as s:
            row = s.get(models.Panel, panel["id"])
            row.expires_at = (now_sp + timedelta(days=days)).replace(
                hour=12, minute=0, second=0, microsecond=0,
                tzinfo=None)
            s.commit()
        scheduler._enqueue_warnings(now_sp)
        scheduler._enqueue_warnings(now_sp)  # segunda vez não duplica
        with models.session() as s:
            rows = (s.query(models.MessageLog)
                    .filter_by(panel_id=panel["id"], marco=marco,
                               channel="whatsapp").all())
            assert len(rows) == 1, marco
        process()
        assert get_message(rows[0].id).status == "sent", marco
    texts = "\n".join(evo.texts_to(number))
    for trecho in ("vence em 5 dias", "vence em 3 dias",
                   "vence em 1 dia", "vence HOJE", "venceu em"):
        assert trecho in texts


# ---------------- WhatsApp fora não quebra compra/renovação ----------------
def test_whatsapp_fora_nao_impede_ativacao_e_renovacao(ctx, evo):
    acc, number = make_account(ctx)
    evo.fail_numbers.add(number)
    out = buy_and_confirm(ctx, acc)
    panel = out["panel"]
    assert panel["status"] in ("active", "expiring")
    process()  # welcome falha, painel continua liberado
    pay = services.create_renewal(acc.id, panel["id"],
                                  ctx["plan"]["id"])
    renewed = services.confirm_payment(pay.id, actor="teste")
    assert renewed["panel"]["expires_at"] > panel["expires_at"]
    process()
    with models.session() as s:
        rows = (s.query(models.MessageLog)
                .filter_by(panel_id=panel["id"], channel="whatsapp")
                .all())
        assert rows and all(r.status == "failed" for r in rows)
        row = s.get(models.Panel, panel["id"])
        assert services.panel_is_usable(row)


# ---------------- intervalo e limite diário (anti-bloqueio) ----------------
def test_intervalo_e_limite_diario(ctx, evo):
    acc, number = make_account(ctx)
    panel = buy_and_confirm(ctx, acc)["panel"]
    # Isola a fila: só as mensagens deste teste ficam pendentes.
    with models.session() as s:
        (s.query(models.MessageLog)
         .filter(models.MessageLog.channel == "whatsapp",
                 models.MessageLog.status.in_(
                     ("queued", "failed", "sending")))
         .update({"status": "skipped"}, synchronize_session=False))
        s.commit()
    with models.session() as s:
        row = s.get(models.Panel, panel["id"])
        expires_on = row.expires_at.date().isoformat()
    queue_message(acc, panel["id"], "warn_5", expires_on=expires_on)
    queue_message(acc, panel["id"], "warn_3", expires_on=expires_on)
    r = ctx["admin"].put("/api/admin/settings", headers=ADMIN, json={
        "settings": {"evolution_send_delay_seconds": "7",
                     "evolution_daily_limit": "0"}})
    assert r.status_code == 200, r.text
    sleeps = []
    result = whatsapp.process_queue(limit=10, sleep=sleeps.append)
    assert result["sent"] == 2
    assert sleeps == [7]  # intervalo entre os dois envios
    # Teto diário já atingido: nada sai, mensagem fica na fila.
    msg_id = queue_message(acc, panel["id"], "warn_1",
                           expires_on=expires_on)
    sent_today = whatsapp._sent_today_count()
    ctx["admin"].put("/api/admin/settings", headers=ADMIN, json={
        "settings": {"evolution_daily_limit": str(sent_today)}})
    result = whatsapp.process_queue(limit=10, sleep=lambda _: None)
    assert result.get("daily_limit_reached") is True
    assert get_message(msg_id).status == "queued"
    # Envio pausado no admin também segura a fila sem consumir tentativa.
    ctx["admin"].put("/api/admin/settings", headers=ADMIN, json={
        "settings": {"evolution_daily_limit": "0",
                     "whatsapp_enabled": "0"}})
    result = whatsapp.process_queue(limit=10, sleep=lambda _: None)
    assert result["configured"] is False
    row = get_message(msg_id)
    assert row.status == "queued" and (row.attempts or 0) == 0
