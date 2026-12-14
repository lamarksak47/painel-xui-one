"""Ranking de qualidade das fontes.

Cobre: disponibilidade só com base real (senão "coletando"),
selo de qualidade, agregação por domínio/período, quedas do
histórico antigo sem contar duas vezes depois do agregado,
isolamento entre painéis, retenção de 90 dias, estado vazio e
o ciclo do monitor alimentando o agregado.
"""
import secrets
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import pytest

from app import models
from app.panel import monitor, source_quality
from app.tenant_db import TenantDB

TZ = ZoneInfo("America/Sao_Paulo")
# 2026-12-14 12:00 em Brasília.
NOW = datetime(2026, 12, 14, 12, 0, tzinfo=TZ)


@pytest.fixture()
def panels():
    models.init_db()
    ids = []
    with models.session() as s:
        for _ in range(2):
            panel = models.Panel(
                code="sq-" + secrets.token_hex(4), status="active",
                expires_at=datetime(2030, 1, 1))
            s.add(panel)
            s.commit()
            ids.append(panel.id)
    return ids


def _agg(checks, ok, channels=10, falls=0, affected=(), all_offline=0,
         swaps=0):
    return {"checks": checks, "ok": ok, "channels": channels,
            "falls": falls, "affected_ids": list(affected),
            "all_offline": all_offline, "swaps": swaps}


def test_estado_vazio_honesto(panels):
    r = source_quality.report(panels[0], days=30, history=[],
                              monitor_enabled=False, now=NOW)
    assert r["has_data"] is False and r["ranking"] == []
    assert r["sources_total"] == 0 and r["total_falls"] == 0
    assert r["most_stable"] is None and r["most_falls"] is None
    assert len(r["chart"]) == 30
    assert all(c["falls"] == 0 for c in r["chart"])


def test_selo_de_qualidade():
    assert source_quality.seal_for(None) == "Coletando"
    assert source_quality.seal_for(100.0) == "Excelente"
    assert source_quality.seal_for(99.5) == "Excelente"
    assert source_quality.seal_for(99.4) == "Boa"
    assert source_quality.seal_for(98.0) == "Boa"
    assert source_quality.seal_for(97.9) == "Instável"
    assert source_quality.seal_for(95.0) == "Instável"
    assert source_quality.seal_for(94.9) == "Ruim"


def test_disponibilidade_so_com_base_real_e_ranking(panels):
    pid = panels[0]
    # Fonte boa: 200 verificações, 199 OK = 99,5%.
    source_quality.record_cycle(pid, {
        "boa.exemplo.com": _agg(200, 199, channels=50, falls=1,
                                affected=[7]),
        # Fonte ruim: 200 verificações, 180 OK = 90%.
        "ruim.exemplo.com": _agg(200, 180, channels=30, falls=12,
                                 affected=[1, 2, 3], all_offline=2,
                                 swaps=5),
        # Fonte nova: poucas verificações, sem % inventado.
        "nova.exemplo.com": _agg(5, 5, channels=3),
    }, now=NOW)
    r = source_quality.report(pid, days=7, history=[],
                              monitor_enabled=True, now=NOW)
    assert [s["domain"] for s in r["ranking"]] == [
        "boa.exemplo.com", "ruim.exemplo.com", "nova.exemplo.com"]
    boa, ruim, nova = r["ranking"]
    assert boa["availability"] == 99.5 and boa["seal"] == "Excelente"
    assert boa["channels"] == 50 and boa["falls"] == 1
    assert boa["affected_channels"] == 1
    assert ruim["availability"] == 90.0 and ruim["seal"] == "Ruim"
    assert ruim["falls"] == 12 and ruim["affected_channels"] == 3
    assert ruim["all_offline"] == 2 and ruim["swaps"] == 5
    assert nova["availability"] is None and nova["seal"] == "Coletando"
    assert r["most_stable"]["domain"] == "boa.exemplo.com"
    assert r["most_falls"] == {"domain": "ruim.exemplo.com", "falls": 12}
    assert r["total_falls"] == 13 and r["sources_total"] == 3
    hoje = r["chart"][-1]
    assert hoje["falls"] == 13 and hoje["worst_falls"] == 12
    assert hoje["worst_domain"] == "ruim.exemplo.com"


def test_historico_antigo_sem_contar_duas_vezes(panels):
    pid = panels[0]
    # Queda de ontem no histórico do monitor (antes do agregado).
    ontem = (NOW - timedelta(days=1)).isoformat()
    history = [{"kind": "down", "at": ontem, "details": [
        {"id": 11, "name": "Globo", "domain": "velha.exemplo.com",
         "newly_down": True},
        {"id": 12, "name": "SBT", "domain": "velha.exemplo.com",
         "newly_down": True}]}]
    # Agregado de hoje já conta a queda de hoje; o histórico também
    # a teria, mas ela não pode entrar duas vezes.
    source_quality.record_cycle(pid, {
        "velha.exemplo.com": _agg(100, 97, channels=20, falls=1,
                                  affected=[11])}, now=NOW)
    history.append({"kind": "down", "at": NOW.isoformat(), "details": [
        {"id": 11, "name": "Globo", "domain": "velha.exemplo.com",
         "newly_down": True}]})
    r = source_quality.report(pid, days=30, history=history,
                              monitor_enabled=True, now=NOW)
    fonte = r["ranking"][0]
    assert fonte["falls"] == 3            # 2 de ontem + 1 de hoje
    assert fonte["affected_channels"] == 2
    assert fonte["availability"] == 97.0 and fonte["seal"] == "Instável"
    assert fonte["channels"] == 20
    assert r["chart"][-2]["falls"] == 2   # ontem
    assert r["chart"][-1]["falls"] == 1   # hoje


def test_periodo_7d_exclui_fora_da_janela(panels):
    pid = panels[0]
    source_quality.record_cycle(pid, {
        "a.exemplo.com": _agg(100, 100, falls=4, affected=[1])},
        now=NOW - timedelta(days=10))
    source_quality.record_cycle(pid, {
        "a.exemplo.com": _agg(100, 99, falls=1, affected=[2])}, now=NOW)
    r7 = source_quality.report(pid, days=7, history=[], now=NOW)
    assert r7["ranking"][0]["falls"] == 1
    assert r7["ranking"][0]["availability"] == 99.0
    r30 = source_quality.report(pid, days=30, history=[], now=NOW)
    assert r30["ranking"][0]["falls"] == 5
    assert r30["ranking"][0]["affected_channels"] == 2


def test_isolamento_entre_paineis(panels):
    a, b = panels
    source_quality.record_cycle(a, {
        "do-a.exemplo.com": _agg(100, 100, falls=1, affected=[1])},
        now=NOW)
    source_quality.record_cycle(b, {
        "do-b.exemplo.com": _agg(100, 50, falls=9, affected=[1])},
        now=NOW)
    ra = source_quality.report(a, days=30, history=[], now=NOW)
    rb = source_quality.report(b, days=30, history=[], now=NOW)
    assert [s["domain"] for s in ra["ranking"]] == ["do-a.exemplo.com"]
    assert [s["domain"] for s in rb["ranking"]] == ["do-b.exemplo.com"]
    assert ra["total_falls"] == 1 and rb["total_falls"] == 9


def test_retencao_90_dias(panels):
    pid = panels[0]
    source_quality.record_cycle(pid, {
        "a.exemplo.com": _agg(10, 10)}, now=NOW - timedelta(days=100))
    source_quality.record_cycle(pid, {
        "a.exemplo.com": _agg(10, 10)}, now=NOW)
    with models.session() as s:
        rows = (s.query(models.SourceQualityHour)
                .filter_by(panel_id=pid).all())
    assert len(rows) == 1
    assert rows[0].hour_at >= (NOW.astimezone(timezone.utc)
                               .replace(tzinfo=None)
                               - timedelta(days=90))


def test_ciclo_do_monitor_alimenta_agregado(panels):
    pid = panels[0]
    db = TenantDB(pid)
    monitor.save_config(db, True, 5, auto_swap=False, scope="todos")

    class FakeTarget:
        def list_items(self, kind=None, category=None, limit=500):
            return [
                {"id": 1, "name": "Globo", "category": "C",
                 "source": ["http://fonte.exemplo.com/live/u/p/1.ts"]},
                {"id": 2, "name": "SBT", "category": "C",
                 "source": ["http://fonte.exemplo.com/live/u/p/2.ts"]},
                {"id": 3, "name": "Record", "category": "C",
                 "source": ["http://outra.exemplo.com/live/u/p/3.ts"]},
            ]

    def probe(url):
        if "/2.ts" in url:
            return {"status": "morto", "detail": "morto"}
        return {"status": "ok", "detail": "HTTP 200"}

    monitor.run_cycle(db, FakeTarget(), probe=probe, now=NOW,
                      confirm_delay=0)
    r = source_quality.report(pid, days=7, history=[], now=NOW)
    by_domain = {s["domain"]: s for s in r["ranking"]}
    fonte = by_domain["fonte.exemplo.com"]
    assert fonte["checks"] == 2 and fonte["channels"] == 2
    assert fonte["falls"] == 1 and fonte["affected_channels"] == 1
    assert fonte["availability"] is None  # base pequena: coletando
    outra = by_domain["outra.exemplo.com"]
    assert outra["checks"] == 1 and outra["falls"] == 0
    # Nenhum link/credencial no relatório, só domínio.
    assert "u/p" not in str(r)
