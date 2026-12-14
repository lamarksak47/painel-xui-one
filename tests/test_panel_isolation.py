"""Isolamento entre painéis: conexão XUI, SSH, criação de painel novo
e sessão — um painel nunca interfere no outro."""
from datetime import timedelta

from fastapi.testclient import TestClient

from app import models, services
from app.main import app
from app.tenant_db import TenantDB, utcnow_dt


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


def test_ssh_e_conexao_isolados_e_criar_painel_nao_toca_no_existente():
    models.init_db()
    panel_a, ca = make_panel("isolamento-a")

    # SSH + conexão XUI salvos só no painel A
    r = ca.post("/api/connection/ssh", headers=host("isolamento-a"), json={
        "host": "192.0.2.50", "user": "root", "port": 2222,
        "password": "ssh-segredo-a"})
    assert r.status_code == 200, r.text
    r = ca.post("/api/connection/save", headers=host("isolamento-a"), json={
        "host": "192.0.2.50", "port": 3306, "database": "xui",
        "username": "alpsync_a", "password": "xui-segredo-a"})
    assert r.status_code == 200, r.text
    # outras configurações por painel também só no A
    TenantDB(panel_a["id"]).set_setting("telegram_bot", '{"chat_id": "1"}')
    TenantDB(panel_a["id"]).set_setting("sync_config_movie", '{"x": 1}')

    # criar um painel novo NÃO apaga nem altera nada do existente
    panel_b, cb = make_panel("isolamento-b")
    conn_a = ca.get("/api/connection", headers=host("isolamento-a")).json()
    assert conn_a["host"] == "192.0.2.50" and conn_a["has_password"]
    assert conn_a["ssh_host"] == "192.0.2.50" and conn_a["ssh_port"] == 2222
    assert conn_a["has_ssh_password"] is True
    assert conn_a["panel_code"] == "isolamento-a"

    # painel novo nasce vazio: sem conexão, sem SSH, sem settings do A
    conn_b = cb.get("/api/connection", headers=host("isolamento-b")).json()
    assert not conn_b["host"] and not conn_b["has_password"]
    assert not conn_b["ssh_host"] and conn_b["has_ssh_password"] is False
    assert TenantDB(panel_b["id"]).get_setting("telegram_bot") is None
    assert TenantDB(panel_b["id"]).get_setting("sync_config_movie") is None

    # salvar SSH/conexão no B não altera o A
    r = cb.post("/api/connection/ssh", headers=host("isolamento-b"), json={
        "host": "198.51.100.9", "user": "admin", "port": 22,
        "password": "ssh-segredo-b"})
    assert r.status_code == 200, r.text
    conn_a = ca.get("/api/connection", headers=host("isolamento-a")).json()
    assert conn_a["ssh_host"] == "192.0.2.50" and conn_a["ssh_user"] == "root"
    conn_b = cb.get("/api/connection", headers=host("isolamento-b")).json()
    assert conn_b["ssh_host"] == "198.51.100.9"

    # sessão de um painel não vale no outro
    r = ca.get("/api/auth/me", headers=host("isolamento-b"))
    assert r.status_code == 401
    r = cb.get("/api/auth/me", headers=host("isolamento-a"))
    assert r.status_code == 401
