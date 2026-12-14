"""Isolamento entre painéis: conexão XUI, chave exclusiva do
painel (conexão automática), criação de painel novo e sessão —
um painel nunca interfere no outro. O campo de SSH manual
saiu: acesso à máquina só pela chave de cada painel."""
from datetime import timedelta

from fastapi.testclient import TestClient

from app import models, services
from app.main import app
from app.tenant_db import TenantDB, utcnow_dt

ROOT = {"X-Alpsync-Host": "alpsync.xyz"}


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


def _auto_connect(client, code, ip):
    """Conexão automática completa (script simulado): gera o
    código, instala a chave e resgata com host/usuário/porta."""
    r = client.post("/api/connection/code/generate",
                    headers=host(code))
    assert r.status_code == 200, r.text
    gen = r.json()
    anon = TestClient(app)
    r = anon.get("/api/connection/code/public-key",
                 params={"code": gen["code"]}, headers=ROOT)
    assert r.status_code == 200, r.text
    assert r.text.strip().endswith(f"alpsync-capas-{code}")
    r = anon.post("/api/connection/code/redeem", headers=ROOT,
                  json={"code": gen["code"], "host": ip,
                        "port": 3306, "database": "xui",
                        "username": "alpsync_auto",
                        "password": "xui-segredo",
                        "ssh_key_installed": True,
                        "ssh_host": ip, "ssh_user": "root",
                        "ssh_port": 2222})
    assert r.status_code == 200, r.text
    assert r.json()["ssh_key_status"] == "active"


def test_chave_e_conexao_isolados_e_criar_painel_nao_toca_no_existente():
    models.init_db()
    panel_a, ca = make_panel("isolamento-a")

    # Conexão automática (banco + chave) só no painel A
    _auto_connect(ca, "isolamento-a", "192.0.2.50")
    # outras configurações por painel também só no A
    TenantDB(panel_a["id"]).set_setting("telegram_bot", '{"chat_id": "1"}')
    TenantDB(panel_a["id"]).set_setting("sync_config_movie", '{"x": 1}')
    pub_a = TenantDB(panel_a["id"]).get_setting("ssh_key_public")

    # criar um painel novo NÃO apaga nem altera nada do existente
    panel_b, cb = make_panel("isolamento-b")
    conn_a = ca.get("/api/connection", headers=host("isolamento-a")).json()
    assert conn_a["host"] == "192.0.2.50" and conn_a["has_password"]
    assert conn_a["cover_access"]["mode"] == "automatica"
    assert conn_a["cover_access"]["key"]["host"] == "192.0.2.50"
    assert conn_a["cover_access"]["key"]["port"] == 2222
    assert conn_a["panel_code"] == "isolamento-a"

    # painel novo nasce vazio: sem conexão, sem chave, sem settings do A
    conn_b = cb.get("/api/connection", headers=host("isolamento-b")).json()
    assert not conn_b["host"] and not conn_b["has_password"]
    assert conn_b["cover_access"]["mode"] == "falta"
    assert TenantDB(panel_b["id"]).get_setting("telegram_bot") is None
    assert TenantDB(panel_b["id"]).get_setting("sync_config_movie") is None
    assert not TenantDB(panel_b["id"]).get_setting("ssh_key_public")

    # conectar o B (chave própria, exclusiva) não altera o A
    _auto_connect(cb, "isolamento-b", "198.51.100.9")
    conn_a = ca.get("/api/connection", headers=host("isolamento-a")).json()
    assert conn_a["cover_access"]["key"]["host"] == "192.0.2.50"
    assert TenantDB(panel_a["id"]).get_setting("ssh_key_public") == pub_a
    conn_b = cb.get("/api/connection", headers=host("isolamento-b")).json()
    assert conn_b["cover_access"]["key"]["host"] == "198.51.100.9"
    assert TenantDB(panel_b["id"]).get_setting(
        "ssh_key_public") != pub_a

    # sessão de um painel não vale no outro
    r = ca.get("/api/auth/me", headers=host("isolamento-b"))
    assert r.status_code == 401
    r = cb.get("/api/auth/me", headers=host("isolamento-a"))
    assert r.status_code == 401
