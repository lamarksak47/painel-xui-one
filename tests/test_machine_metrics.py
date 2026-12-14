"""Métricas da máquina no dashboard do admin."""
import pytest
from fastapi.testclient import TestClient

from app import machine_metrics, models, services
from app.main import app

ADMIN = {"X-Alpsync-Host": "admin.alpsync.xyz"}
ROOT = {"X-Alpsync-Host": "alpsync.xyz"}


def test_parse_cpu_e_percentual():
    idle, total = machine_metrics.parse_cpu_stat(
        "cpu  100 0 100 800 0 0 0 0 0 0\ncpu0 50 0 50 400 0 0 0 0 0 0\n")
    assert (idle, total) == (800, 1000)
    # 200 jiffies depois, 100 ociosos -> 50% de uso
    assert machine_metrics.cpu_percent_between(
        (800, 1000), (900, 1200)) == 50.0
    assert machine_metrics.cpu_percent_between(
        (800, 1000), (800, 1000)) is None


def test_parse_memoria_e_rede():
    mem = machine_metrics.parse_meminfo(
        "MemTotal:       16384000 kB\nMemAvailable:    8192000 kB\n"
        "SwapTotal:       2097152 kB\nSwapFree:        2097152 kB\n")
    assert mem["MemTotal"] == 16384000 * 1024
    assert mem["MemAvailable"] == 8192000 * 1024
    rx, tx = machine_metrics.parse_net_dev(
        "Inter-|   Receive                                                |  Transmit\n"
        " face |bytes    packets errs drop fifo frame compressed multicast|bytes\n"
        "    lo: 999999 10 0 0 0 0 0 0 999999 10 0 0 0 0 0 0\n"
        "  eth0: 1000000 10 0 0 0 0 0 0 500000 10 0 0 0 0 0 0\n")
    assert (rx, tx) == (1000000, 500000)  # loopback fora da conta
    assert machine_metrics.rate_between(1000, 4000, 2.0) == 1500.0
    assert machine_metrics.rate_between(4000, 1000, 2.0) is None


def test_metricas_reais_plausiveis():
    machine_metrics._last = None
    first = machine_metrics.machine_metrics(now=1000.0)
    assert first["cpu_percent"] is None  # primeira leitura: medindo
    assert first["cpu_cores"] >= 1
    assert 0 < first["memory"]["total_bytes"]
    assert 0 <= first["memory"]["percent"] <= 100
    assert 0 < first["disk"]["total_bytes"]
    assert 0 <= first["disk"]["percent"] <= 100
    assert first["uptime_seconds"] > 0
    second = machine_metrics.machine_metrics(now=1002.0)
    assert second["cpu_percent"] is None or 0 <= second["cpu_percent"] <= 100
    assert second["network"]["rx_bytes_per_second"] is not None
    assert second["network"]["rx_bytes_per_second"] >= 0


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


def test_endpoint_exige_admin(admin):
    anon = TestClient(app)
    assert anon.get("/api/admin/machine-metrics",
                    headers=ADMIN).status_code == 401
    # nem na raiz o endpoint responde (só em admin.<domínio>)
    assert admin.get("/api/admin/machine-metrics",
                     headers=ROOT).status_code in (404, 405)
    r = admin.get("/api/admin/machine-metrics", headers=ADMIN)
    assert r.status_code == 200, r.text
    data = r.json()
    for key in ("cpu_percent", "cpu_cores", "memory", "disk",
                "network", "uptime_seconds"):
        assert key in data
