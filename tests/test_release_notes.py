"""Novidades no painel + trava de atualização segura.

Novidade aparece para todos (ou só painel de teste), marcar lido é
isolado por painel, admin cadastra e libera, e a trava recusa
reinício com job pesado rodando em qualquer painel."""
from datetime import timedelta

from fastapi.testclient import TestClient

from app import deploy_guard, models, services
from app.main import app
from app.tenant_db import utcnow_dt

ADMIN = {"X-Alpsync-Host": "admin.alpsync.xyz"}


def host(code):
    return {"X-Alpsync-Host": f"{code}.alpsync.xyz"}


def make_panel(code):
    data = services.create_standalone_panel(
        "admin", None, code, utcnow_dt() + timedelta(days=30))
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


def test_novidades_semeadas_e_leitura_isolada():
    models.init_db()
    panel_a, ca = make_panel("novidades-a")
    _panel_b, cb = make_panel("novidades-b")

    anon = TestClient(app)
    assert anon.get("/api/release-notes",
                    headers=host("novidades-a")).status_code == 401
    assert anon.get("/api/admin/release-notes",
                    headers=ADMIN).status_code == 401

    # semeadas recentes aparecem, todas não lidas
    mine = ca.get("/api/release-notes",
                  headers=host("novidades-a")).json()
    titles = [n["title"] for n in mine["notes"]]
    assert any("Mover canais" in t for t in titles)
    assert any("Telegram" in t for t in titles)
    assert mine["unread"] == len(mine["notes"]) >= 5

    # A marca tudo lido; B continua com tudo não lido (isolamento)
    r = ca.post("/api/release-notes/read",
                headers=host("novidades-a"), json={})
    assert r.status_code == 200 and r.json()["unread"] == 0
    assert ca.get("/api/release-notes",
                  headers=host("novidades-a")).json()["unread"] == 0
    other = cb.get("/api/release-notes",
                   headers=host("novidades-b")).json()
    assert other["unread"] == len(other["notes"]) >= 5
    assert panel_a["id"]


def test_admin_publica_teste_e_libera_para_todos():
    models.init_db()
    panel_a, ca = make_panel("novidades-teste-a")
    _panel_b, cb = make_panel("novidades-teste-b")
    admin = admin_client()

    r = admin.post("/api/admin/release-notes", headers=ADMIN, json={
        "title": "Função em teste", "body": "Só para o painel A.",
        "audience": "panel", "panel_id": panel_a["id"]})
    assert r.status_code == 200, r.text
    note_id = r.json()["note"]["id"]
    assert r.json()["note"]["panel_code"] == "novidades-teste-a"

    titles_a = [n["title"] for n in ca.get(
        "/api/release-notes", headers=host("novidades-teste-a")
    ).json()["notes"]]
    titles_b = [n["title"] for n in cb.get(
        "/api/release-notes", headers=host("novidades-teste-b")
    ).json()["notes"]]
    assert "Função em teste" in titles_a
    assert "Função em teste" not in titles_b

    r = admin.post(
        f"/api/admin/release-notes/{note_id}/publish-all",
        headers=ADMIN)
    assert r.status_code == 200, r.text
    titles_b = [n["title"] for n in cb.get(
        "/api/release-notes", headers=host("novidades-teste-b")
    ).json()["notes"]]
    assert "Função em teste" in titles_b

    listing = admin.get("/api/admin/release-notes",
                        headers=ADMIN).json()
    assert any(n["id"] == note_id and n["audience"] == "all"
               for n in listing["notes"])
    assert any(p["code"] == "novidades-teste-a"
               for p in listing["panels"])


def test_trava_recusa_reinicio_com_job_rodando():
    models.init_db()
    panel, _client = make_panel("novidades-trava")

    free, jobs = deploy_guard.check_safe_to_restart()
    assert free and jobs == []

    with models.session() as s:
        s.add(models.PanelJob(id="sync-trava-teste",
                              panel_id=panel["id"], kind="movie",
                              bouquet="", status="running",
                              summary="{}"))
        s.commit()
    try:
        free, jobs = deploy_guard.check_safe_to_restart()
        assert not free
        assert jobs[0]["panel_code"] == "novidades-trava"
        assert jobs[0]["kind"] == "movie"
        # espera curta também recusa enquanto roda
        free, _ = deploy_guard.check_safe_to_restart(
            wait_seconds=0.2, poll_seconds=0.05)
        assert not free
    finally:
        with models.session() as s:
            row = s.get(models.PanelJob, "sync-trava-teste")
            row.status = "done"
            s.commit()
    free, jobs = deploy_guard.check_safe_to_restart()
    assert free and jobs == []
