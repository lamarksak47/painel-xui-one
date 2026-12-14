"""Sugestões: botão flutuante no painel do cliente -> admin.

Enviar, isolamento absoluto entre painéis, admin lista e muda o
status, limites de tamanho e de envios por hora."""
from datetime import timedelta

from fastapi.testclient import TestClient

from app import models, services
from app.main import app
from app.tenant_db import utcnow_dt

ADMIN = {"X-Alpsync-Host": "admin.alpsync.xyz"}


def host(code):
    return {"X-Alpsync-Host": f"{code}.alpsync.xyz"}


def make_panel(code, account_id=None):
    data = services.create_standalone_panel(
        "admin", account_id, code, utcnow_dt() + timedelta(days=30))
    client = TestClient(app)
    r = client.post("/api/auth/login", headers=host(code), json={
        "username": "admin", "password": data["panel_temp_password"]})
    assert r.status_code == 200, r.text
    return data["panel"], client


def admin_client():
    services.ensure_admin()
    admin = TestClient(app)
    r = admin.post("/api/admin/login", headers=ADMIN, json={
        "username": "admin", "password": "senha-admin-teste"})
    assert r.status_code == 200, r.text
    return admin


def test_enviar_isolamento_e_admin_muda_status():
    models.init_db()
    account = services.create_account(
        "Cliente Sugestão", "sugestao@exemplo.com", "45678912364",
        "11999990000", "senha-cliente-1")
    panel_a, ca = make_panel("sugestoes-a", account.id)
    panel_b, cb = make_panel("sugestoes-b")

    # sem login não envia nem lista
    anon = TestClient(app)
    assert anon.get("/api/suggestions",
                    headers=host("sugestoes-a")).status_code == 401
    assert anon.post("/api/suggestions", headers=host("sugestoes-a"),
                     json={"text": "ideia"}).status_code == 401
    assert anon.get("/api/admin/suggestions",
                    headers=ADMIN).status_code == 401

    # cliente A envia; texto com HTML fica como texto puro
    r = ca.post("/api/suggestions", headers=host("sugestoes-a"), json={
        "text": "Queria <script>alert(1)</script> sincronia de rádios"})
    assert r.status_code == 200, r.text
    suggestion_id = r.json()["suggestion"]["id"]
    assert r.json()["suggestion"]["status"] == "new"

    # A vê a dele; B não vê nada (isolamento absoluto)
    mine = ca.get("/api/suggestions", headers=host("sugestoes-a")).json()
    assert [s["id"] for s in mine["suggestions"]] == [suggestion_id]
    other = cb.get("/api/suggestions", headers=host("sugestoes-b")).json()
    assert other["suggestions"] == []

    # gravada ligada ao painel e à conta do cliente
    with models.session() as s:
        row = s.get(models.Suggestion, suggestion_id)
        assert row.panel_id == panel_a["id"]
        assert row.account_id == account.id

    # admin lista com cliente/painel e muda o status
    admin = admin_client()
    listing = admin.get("/api/admin/suggestions", headers=ADMIN).json()
    found = [s for s in listing["suggestions"] if s["id"] == suggestion_id]
    assert found and found[0]["panel_code"] == "sugestoes-a"
    assert found[0]["account_name"] == "Cliente Sugestão"
    assert listing["counts"]["new"] >= 1

    r = admin.put(f"/api/admin/suggestions/{suggestion_id}",
                  headers=ADMIN, json={"status": "reviewing"})
    assert r.status_code == 200, r.text
    # cliente acompanha o andamento no painel dele
    mine = ca.get("/api/suggestions", headers=host("sugestoes-a")).json()
    assert mine["suggestions"][0]["status"] == "reviewing"

    # status inválido e sugestão inexistente são recusados
    assert admin.put(f"/api/admin/suggestions/{suggestion_id}",
                     headers=ADMIN,
                     json={"status": "voando"}).status_code == 400
    assert admin.put("/api/admin/suggestions/999999", headers=ADMIN,
                     json={"status": "done"}).status_code == 404

    # filtro por status no admin
    done = admin.get("/api/admin/suggestions?status=done",
                     headers=ADMIN).json()
    assert all(s["status"] == "done" for s in done["suggestions"])


def test_limites_de_tamanho_e_de_envios():
    models.init_db()
    _, client = make_panel("sugestoes-limite")

    # vazia/curta demais e longa demais
    assert client.post("/api/suggestions", headers=host("sugestoes-limite"),
                       json={"text": "  "}).status_code == 400
    assert client.post("/api/suggestions", headers=host("sugestoes-limite"),
                       json={"text": "x" * 2001}).status_code == 400
    # no limite exato entra
    r = client.post("/api/suggestions", headers=host("sugestoes-limite"),
                    json={"text": "y" * 2000})
    assert r.status_code == 200, r.text

    # teto de envios por hora (anti-spam)
    for i in range(4):
        r = client.post("/api/suggestions",
                        headers=host("sugestoes-limite"),
                        json={"text": f"sugestão número {i}"})
        assert r.status_code == 200, r.text
    r = client.post("/api/suggestions", headers=host("sugestoes-limite"),
                    json={"text": "uma a mais"})
    assert r.status_code == 429
