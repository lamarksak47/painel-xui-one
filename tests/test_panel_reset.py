"""Redefinir tudo (tela Conexão): desconecta e zera a
configuração do painel mantendo conta/plano/vencimento/login,
limite de 5 por painel com bloqueio da sexta e auditoria,
admin libera mais uma, isolamento entre painéis e campo de
SSH manual fora da tela. A remoção da chave na máquina do
cliente é simulada (nenhuma máquina real é tocada)."""
import os
import secrets

import pytest
from fastapi.testclient import TestClient

from app import config, models, panel_api, services
from app.main import app
from app.panel import cover_logo
from app.tenant_db import TenantDB
from test_cover_logo import _host, _make_panel

ROOT = {"X-Alpsync-Host": "alpsync.xyz"}
ADMIN = {"X-Alpsync-Host": "admin.alpsync.xyz"}


def _panel(prefix="reset"):
    models.init_db()
    code = f"{prefix}-" + secrets.token_hex(3)
    panel, client = _make_panel(code)
    return panel, code, client


def _fill_panel(panel, code, client):
    """Painel 'usado': conexão, chave ativa, sincronia,
    categorias, automática, monitor, logo, telegram, log/job."""
    r = client.post("/api/connection/code/generate",
                    headers=_host(code))
    gen = r.json()
    r = TestClient(app).post(
        "/api/connection/code/redeem", headers=ROOT,
        json={"code": gen["code"], "host": "192.0.2.50",
              "port": 3306, "database": "xui",
              "username": "alpsync_auto", "password": "segredo",
              "ssh_key_installed": True, "ssh_host": "192.0.2.50",
              "ssh_user": "root", "ssh_port": 22})
    assert r.status_code == 200, r.text
    db = TenantDB(panel["id"])
    for key in ("sync_config_movie", "sync_categories_movie",
                "auto_sync_movie", "channel_monitor_config",
                "server_alerts_config", "telegram_bot",
                "top10_config"):
        db.set_setting(key, '{"x": 1}')
    client.post("/api/sync/cover-logo/config",
                headers=_host(code),
                json={"kind": "movie", "enabled": False,
                      "server_url": "http://192.0.2.50:8080"})
    db.log("registro antigo")
    db.save_job(f"job-antigo-{panel["id"]}", "sync-movie", "", "done", {})
    with models.session() as s:
        s.add(models.TelegramDestination(
            panel_id=panel["id"], chat_id="-1001", title="Canal"))
        s.add(models.CoverLogoPending(
            panel_id=panel["id"], kind="movie", item_id=1,
            name="Filme", original_url="https://img.exemplo/a.jpg"))
        s.commit()
    logo_dir = cover_logo.panel_dir(config.DATA_DIR, panel["id"])
    os.makedirs(logo_dir, exist_ok=True)
    with open(os.path.join(logo_dir, "logo.png"), "wb") as f:
        f.write(b"png-falso")
    return db


@pytest.fixture()
def no_client_machine(monkeypatch):
    """Remoção da chave lá simulada: registra a chamada."""
    calls = []
    monkeypatch.setattr(
        panel_api, "_remove_key_from_client_machine",
        lambda: calls.append(1) or True)
    return calls


def test_redefinir_zera_config_e_mantem_conta_plano_login(
        no_client_machine):
    panel, code, client = _panel()
    db = _fill_panel(panel, code, client)
    with models.session() as s:
        before = s.get(models.Panel, panel["id"])
        expires, account_id = before.expires_at, before.account_id

    # Sem confirmação forte, não redefine.
    r = client.post("/api/connection/reset", headers=_host(code),
                    json={"confirm": "sim"})
    assert r.status_code == 400
    assert db.get_connection()

    r = client.post("/api/connection/reset", headers=_host(code),
                    json={"confirm": "REDEFINIR"})
    assert r.status_code == 200, r.text
    assert r.json()["reset"] == {"used": 1, "limit": 5,
                                 "remaining": 4}
    assert r.json()["key_removed_from_client"] is True
    assert no_client_machine == [1]

    # Zerou: conexão, settings, chave, telegram, fila, log/job,
    # arquivos do painel.
    assert not db.get_connection()
    for key in ("sync_config_movie", "sync_categories_movie",
                "auto_sync_movie", "channel_monitor_config",
                "server_alerts_config", "telegram_bot",
                "ssh_key_private_enc", "ssh_key_public"):
        assert not db.get_setting(key), key
    assert db.latest_jobs(5) == []
    assert [ln["message"] for ln in db.logs(10)] == [
        "Painel redefinido (1 de 5 redefinições usadas). "
        "Conecte de novo na tela Conexão para começar do zero."]
    with models.session() as s:
        assert s.query(models.TelegramDestination).filter_by(
            panel_id=panel["id"]).count() == 0
        assert s.query(models.CoverLogoPending).filter_by(
            panel_id=panel["id"]).count() == 0
        row = s.get(models.Panel, panel["id"])
        # Conta/plano/vencimento intactos; contador sobrevive.
        assert row.expires_at == expires
        assert row.account_id == account_id
        assert row.reset_count == 1 and row.reset_limit == 5
        audit = s.query(models.AuditLog).filter_by(
            action="panel.reset").all()
        assert any(code in a.detail for a in audit)
    assert not os.path.isdir(
        cover_logo.panel_dir(config.DATA_DIR, panel["id"]))

    # Login continua valendo e o painel pede conexão nova.
    me = client.get("/api/auth/me", headers=_host(code))
    assert me.status_code == 200, me.text
    conn = client.get("/api/connection", headers=_host(code)).json()
    assert not conn["host"]
    assert conn["cover_access"]["mode"] == "falta"
    assert conn["reset"] == {"used": 1, "limit": 5, "remaining": 4}


def test_limite_bloqueia_a_sexta_e_admin_libera_mais_uma(
        no_client_machine):
    panel, code, client = _panel("reset-limite")
    for used in range(1, 6):
        r = client.post("/api/connection/reset",
                        headers=_host(code),
                        json={"confirm": "REDEFINIR"})
        assert r.status_code == 200, (used, r.text)
        assert r.json()["reset"]["remaining"] == 5 - used
    r = client.post("/api/connection/reset", headers=_host(code),
                    json={"confirm": "REDEFINIR"})
    assert r.status_code == 403
    assert "Limite de redefinições" in r.json()["detail"]
    with models.session() as s:
        assert s.query(models.AuditLog).filter_by(
            action="panel.reset_blocked").count() >= 1
        assert s.get(models.Panel, panel["id"]).reset_count == 5

    # Admin vê usadas/limite e libera mais uma.
    services.ensure_admin()
    admin = TestClient(app)
    r = admin.post("/api/admin/login", headers=ADMIN, json={
        "username": "admin", "password": "senha-admin-teste"})
    assert r.status_code == 200, r.text
    panels = admin.get("/api/admin/panels",
                       headers=ADMIN).json()["panels"]
    mine = next(p for p in panels if p["id"] == panel["id"])
    assert mine["reset_count"] == 5 and mine["reset_limit"] == 5
    r = admin.post(
        f"/api/admin/panels/{panel['id']}/reset-allow",
        headers=ADMIN, json={})
    assert r.status_code == 200, r.text
    assert r.json()["panel"]["reset_limit"] == 6
    r = client.post("/api/connection/reset", headers=_host(code),
                    json={"confirm": "REDEFINIR"})
    assert r.status_code == 200, r.text
    assert r.json()["reset"] == {"used": 6, "limit": 6,
                                 "remaining": 0}


def test_redefinir_isolado_e_sem_login_401(no_client_machine):
    panel_a, code_a, ca = _panel("reset-a")
    panel_b, code_b, cb = _panel("reset-b")
    db_a = _fill_panel(panel_a, code_a, ca)
    db_b = _fill_panel(panel_b, code_b, cb)
    pub_b = db_b.get_setting("ssh_key_public")

    anon = TestClient(app)
    r = anon.post("/api/connection/reset", headers=_host(code_a),
                  json={"confirm": "REDEFINIR"})
    assert r.status_code == 401

    r = ca.post("/api/connection/reset", headers=_host(code_a),
                json={"confirm": "REDEFINIR"})
    assert r.status_code == 200, r.text
    # B intacto: conexão, chave, configurações e contador.
    assert db_b.get_connection()["host"] == "192.0.2.50"
    assert db_b.get_setting("ssh_key_public") == pub_b
    assert db_b.get_setting("sync_config_movie")
    conn_b = cb.get("/api/connection", headers=_host(code_b)).json()
    assert conn_b["reset"] == {"used": 0, "limit": 5,
                               "remaining": 5}


def test_redefinir_com_funcao_rodando_recusa(no_client_machine):
    panel, code, client = _panel("reset-rodando")
    db = TenantDB(panel["id"])
    db.save_job("job-rodando", "sync-movie", "", "running", {})
    r = client.post("/api/connection/reset", headers=_host(code),
                    json={"confirm": "REDEFINIR"})
    assert r.status_code == 409
    assert "em andamento" in r.json()["detail"]
    with models.session() as s:
        assert s.get(models.Panel, panel["id"]).reset_count == 0
    db.save_job("job-rodando", "sync-movie", "", "done", {})


def test_campo_ssh_manual_fora_da_tela_conexao():
    with open(os.path.join(os.path.dirname(__file__), "..", "app",
                           "static", "panel", "app.js"),
              encoding="utf-8") as f:
        js = f.read()
    assert 'id="s-host"' not in js and 'id="s-pass"' not in js
    assert "Salvar acesso SSH" not in js
    assert "Redefinir tudo" in js
    assert "REDEFINIR" in js
