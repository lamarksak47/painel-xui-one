"""Alertas de servidor/LB: confirmação, pico passageiro, volta,
agrupamento, isolamento, sem WhatsApp e limites."""
import secrets
from datetime import datetime, timedelta

import pytest

from app import models
from app.panel import server_alerts
from app.tenant_db import TenantDB


@pytest.fixture()
def panel_db():
    models.init_db()
    with models.session() as s:
        panel = models.Panel(code="srv-" + secrets.token_hex(4),
                             status="active",
                             expires_at=datetime(2030, 1, 1))
        s.add(panel)
        s.commit()
        pid = panel.id
    return TenantDB(pid)


def _server(sid=1, name="Main Server", status=1, cpu=10, mem=20,
            disk=30, is_main=True):
    return {"id": sid, "name": name, "is_main": is_main,
            "status": status, "cpu": cpu, "mem_percent": mem,
            "disk_percent": disk, "connections": 5,
            "running_streams": 3, "live_clients": 2,
            "uptime": "1d", "stats_time": None}


def _alerts():
    sent = []
    return sent, lambda marco, text: sent.append((marco, text)) or True


def test_queda_confirmada_alerta_na_segunda(panel_db):
    sent, enqueue = _alerts()
    down = [_server(status=0)]
    s1 = server_alerts.run_cycle(panel_db, down, enqueue=enqueue)
    assert s1["active_problems"] == 0 and s1["suspect"] == 1
    assert sent == []
    s2 = server_alerts.run_cycle(panel_db, down, enqueue=enqueue)
    assert s2["active_problems"] == 1 and len(sent) == 1
    assert sent[0][0] == "server_alert" and "Main Server" in sent[0][1]
    # continua caído: não repete
    server_alerts.run_cycle(panel_db, down, enqueue=enqueue)
    assert len(sent) == 1


def test_pico_passageiro_nao_alerta(panel_db):
    sent, enqueue = _alerts()
    server_alerts.run_cycle(panel_db, [_server(cpu=99)], enqueue=enqueue)
    s = server_alerts.run_cycle(panel_db, [_server(cpu=10)],
                                enqueue=enqueue)
    assert s["active_problems"] == 0 and sent == []


def test_cpu_acima_do_limite_e_normalizacao(panel_db):
    sent, enqueue = _alerts()
    hot = [_server(cpu=95)]
    server_alerts.run_cycle(panel_db, hot, enqueue=enqueue)
    server_alerts.run_cycle(panel_db, hot, enqueue=enqueue)
    assert len(sent) == 1 and "CPU em 95%" in sent[0][1]
    server_alerts.run_cycle(panel_db, [_server(cpu=10)], enqueue=enqueue)
    assert len(sent) == 2 and sent[1][0] == "server_recovered"
    hist = server_alerts.status(panel_db)["history"]
    assert [h["kind"] for h in hist] == ["recovered", "problem"]


def test_varios_servidores_agrupados(panel_db):
    sent, enqueue = _alerts()
    servers = [_server(1, "Main Server", status=0),
               _server(2, "LB 1", status=0, is_main=False),
               _server(3, "LB 2", cpu=99, is_main=False)]
    server_alerts.run_cycle(panel_db, servers, enqueue=enqueue)
    server_alerts.run_cycle(panel_db, servers, enqueue=enqueue)
    assert len(sent) == 1
    for name in ("Main Server", "LB 1", "LB 2"):
        assert name in sent[0][1]


def test_sem_whatsapp_registra_e_nao_quebra(panel_db):
    down = [_server(status=0)]
    server_alerts.run_cycle(panel_db, down, enqueue=lambda m, t: False)
    s = server_alerts.run_cycle(panel_db, down,
                                enqueue=lambda m, t: False)
    assert s["active_problems"] == 1
    hist = server_alerts.status(panel_db)["history"]
    assert hist[0]["sent_whatsapp"] is False


def test_limites_configuraveis_e_validacao(panel_db):
    cfg = server_alerts.save_config(panel_db, True, 1, cpu_limit=80,
                                    mem_limit=85, disk_limit=95)
    assert cfg == {"enabled": True, "interval_min": 1,
                   "cpu_limit": 80, "mem_limit": 85, "disk_limit": 95}
    assert server_alerts.load_config(panel_db) == cfg
    sent, enqueue = _alerts()
    server_alerts.run_cycle(panel_db, [_server(cpu=82)], enqueue=enqueue)
    server_alerts.run_cycle(panel_db, [_server(cpu=82)], enqueue=enqueue)
    assert len(sent) == 1  # 82% passa do limite de 80%
    with pytest.raises(ValueError):
        server_alerts.save_config(panel_db, True, 3)
    with pytest.raises(ValueError):
        server_alerts.save_config(panel_db, True, 5, cpu_limit=10)


def test_disco_sem_metrica_nao_inventa(panel_db):
    sent, enqueue = _alerts()
    srv = _server(disk=None)
    server_alerts.run_cycle(panel_db, [srv], enqueue=enqueue)
    s = server_alerts.run_cycle(panel_db, [srv], enqueue=enqueue)
    assert s["active_problems"] == 0 and sent == []
    assert server_alerts.status(panel_db)["servers"][0][
        "disk_percent"] is None


def test_leitura_parada_alerta(panel_db):
    sent, enqueue = _alerts()
    now = datetime.now(server_alerts.TZ)
    srv = _server()
    srv["stats_time"] = (now - timedelta(minutes=40)).isoformat()
    server_alerts.run_cycle(panel_db, [srv], now=now, enqueue=enqueue)
    server_alerts.run_cycle(panel_db, [srv], now=now, enqueue=enqueue)
    assert len(sent) == 1 and "última leitura" in sent[0][1]


def test_isolamento_entre_paineis(panel_db):
    other = TenantDB(panel_db.panel_id + 100000)
    server_alerts.save_config(panel_db, True, 5)
    assert server_alerts.load_config(other)["enabled"] is False
    down = [_server(status=0)]
    server_alerts.run_cycle(panel_db, down)
    server_alerts.run_cycle(panel_db, down)
    assert server_alerts.status(other)["history"] == []
    assert server_alerts.status(other)["servers"] == []


def test_due_respeita_intervalo(panel_db):
    assert server_alerts.due(panel_db) is False  # desligado
    server_alerts.save_config(panel_db, True, 5)
    assert server_alerts.due(panel_db) is True
    now = datetime.now(server_alerts.TZ)
    server_alerts.run_cycle(panel_db, [_server()], now=now)
    assert server_alerts.due(panel_db, now=now + timedelta(minutes=4)) \
        is False
    assert server_alerts.due(panel_db, now=now + timedelta(minutes=6)) \
        is True


def test_endpoints_exigem_login_e_config_salva():
    from fastapi.testclient import TestClient

    from app import services
    from app.main import app
    from app.tenant_db import utcnow_dt

    models.init_db()
    code = "srv-ep-" + secrets.token_hex(4)
    data = services.create_standalone_panel(
        "admin", None, code, utcnow_dt() + timedelta(days=30))
    headers = {"X-Alpsync-Host": f"{code}.alpsync.xyz"}
    anon = TestClient(app)
    assert anon.get("/api/tools/server-alerts",
                    headers=headers).status_code == 401
    client = TestClient(app)
    r = client.post("/api/auth/login", headers=headers, json={
        "username": "admin",
        "password": data["panel_temp_password"]})
    assert r.status_code == 200, r.text
    st = client.get("/api/tools/server-alerts", headers=headers).json()
    assert st["config"] == {"enabled": False, "interval_min": 5,
                            "cpu_limit": 90, "mem_limit": 90,
                            "disk_limit": 90}
    r = client.post("/api/tools/server-alerts/config", headers=headers,
                    json={"enabled": True, "interval_min": 2,
                          "cpu_limit": 85, "mem_limit": 90,
                          "disk_limit": 90})
    assert r.status_code == 200, r.text
    st = client.get("/api/tools/server-alerts", headers=headers).json()
    assert st["config"]["enabled"] is True
    assert st["config"]["cpu_limit"] == 85
