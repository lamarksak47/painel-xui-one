"""Canais mais assistidos: amostragem e ranking de audiência.

Cobre: agregação por período (pico/média/horário de pico),
amostragem sem duplicar o mesmo instante, limpeza de retenção,
isolamento entre painéis e estado vazio sem número inventado.
"""
import secrets
from datetime import datetime, timedelta, timezone

import pytest

from app import models
from app.panel import audience


@pytest.fixture()
def panels():
    models.init_db()
    ids = []
    with models.session() as s:
        for _ in range(2):
            panel = models.Panel(
                code="aud-" + secrets.token_hex(4), status="active",
                expires_at=datetime(2030, 1, 1))
            s.add(panel)
            s.commit()
            ids.append(panel.id)
    return ids


def _row(cid, name, viewers, category="CANAIS | TESTE"):
    return {"id": cid, "name": name, "category": category,
            "viewers": viewers}


# 2026-12-14 12:00 em Brasília = 15:00 UTC.
NOON_UTC = datetime(2026, 12, 14, 15, 0)


def test_estado_vazio_sem_numero_inventado(panels):
    r = audience.report(panels[0], period="today", live_rows=None,
                        now=NOON_UTC)
    assert r["ranking"] == []
    assert r["total_now"] == 0 and r["channels_now"] == 0
    assert r["has_data"] is False
    assert r["collecting_since"] is None
    assert all(c["viewers"] == 0 for c in r["chart"])


def test_amostragem_nao_duplica_mesmo_instante(panels):
    pid = panels[0]
    rows = [_row(1, "Globo", 10), _row(2, "SBT", 0),
            _row(3, "Record", 4)]
    assert audience.record_sample(pid, rows, now=NOON_UTC) == 2
    # Mesmo bloco de 5 minutos: nada entra de novo.
    assert audience.record_sample(
        pid, rows, now=NOON_UTC + timedelta(minutes=3)) == 0
    # Bloco seguinte: coleta nova.
    assert audience.record_sample(
        pid, [_row(1, "Globo", 12)],
        now=NOON_UTC + timedelta(minutes=5)) == 1
    with models.session() as s:
        n = (s.query(models.ChannelAudienceSample)
             .filter_by(panel_id=pid).count())
    assert n == 3


def test_due_respeita_intervalo_e_marcador(panels):
    pid = panels[0]
    assert audience.due(pid, now=NOON_UTC) is True
    audience.record_sample(pid, [], now=NOON_UTC)  # ninguém assistindo
    assert audience.due(pid, now=NOON_UTC + timedelta(minutes=2)) is False
    assert audience.due(pid, now=NOON_UTC + timedelta(minutes=5)) is True


def test_agregacao_pico_media_horario_de_pico(panels):
    pid = panels[0]
    # Hoje (Brasília): Globo 10 às 12h, 30 às 13h, 20 às 14h.
    audience.record_sample(pid, [_row(1, "Globo", 10), _row(2, "SBT", 5)],
                           now=datetime(2026, 12, 14, 15, 0))
    audience.record_sample(pid, [_row(1, "Globo", 30), _row(2, "SBT", 5)],
                           now=datetime(2026, 12, 14, 16, 0))
    audience.record_sample(pid, [_row(1, "Globo", 20)],
                           now=datetime(2026, 12, 14, 17, 0))
    r = audience.report(pid, period="today",
                        live_rows=[_row(1, "Globo", 7)],
                        now=datetime(2026, 12, 14, 18, 0))
    assert r["total_now"] == 7 and r["channels_now"] == 1
    top = r["ranking"][0]
    assert top["name"] == "Globo" and top["peak"] == 30
    assert top["average"] == 20.0 and top["now"] == 7
    assert top["peak_at"].startswith("2026-12-14T13:00")
    sbt = r["ranking"][1]
    assert sbt["peak"] == 5 and sbt["average"] == 5.0
    assert sbt["now"] == 0
    chart = {c["label"]: c["viewers"] for c in r["chart"]}
    assert chart["12h"] == 15 and chart["13h"] == 35
    assert chart["14h"] == 20 and chart["03h"] == 0


def test_periodo_7d_e_30d_exclui_fora_da_janela(panels):
    pid = panels[0]
    audience.record_sample(pid, [_row(1, "Globo", 99)],
                           now=datetime(2026, 11, 1, 15, 0))  # velho
    audience.record_sample(pid, [_row(1, "Globo", 10)],
                           now=datetime(2026, 12, 10, 15, 0))  # 4 dias
    r7 = audience.report(pid, period="7d", live_rows=[],
                         now=NOON_UTC)
    assert r7["ranking"][0]["peak"] == 10
    r30 = audience.report(pid, period="30d", live_rows=[],
                          now=NOON_UTC)
    assert r30["ranking"][0]["peak"] == 10
    assert len(r30["chart"]) == 30


def test_isolamento_entre_paineis(panels):
    a, b = panels
    audience.record_sample(a, [_row(1, "Canal do A", 50)], now=NOON_UTC)
    audience.record_sample(b, [_row(1, "Canal do B", 3)], now=NOON_UTC)
    ra = audience.report(a, period="today", live_rows=[], now=NOON_UTC)
    rb = audience.report(b, period="today", live_rows=[], now=NOON_UTC)
    assert [c["name"] for c in ra["ranking"]] == ["Canal do A"]
    assert [c["name"] for c in rb["ranking"]] == ["Canal do B"]
    assert ra["ranking"][0]["peak"] == 50
    assert rb["ranking"][0]["peak"] == 3


def test_retencao_limpa_amostras_velhas_do_painel(panels):
    pid, other = panels
    old = NOON_UTC - timedelta(days=audience.RETENTION_DAYS + 1)
    audience.record_sample(pid, [_row(1, "Globo", 10)], now=old)
    audience.record_sample(other, [_row(1, "Globo", 10)], now=old)
    audience.record_sample(pid, [_row(1, "Globo", 8)], now=NOON_UTC)
    with models.session() as s:
        mine = (s.query(models.ChannelAudienceSample)
                .filter_by(panel_id=pid).count())
        theirs = (s.query(models.ChannelAudienceSample)
                  .filter_by(panel_id=other).count())
    assert mine == 1  # a velha saiu na limpeza
    assert theirs == 1  # limpeza não toca outro painel


def test_modo_agora_usa_leitura_ao_vivo(panels):
    r = audience.report(
        panels[0], period="now",
        live_rows=[_row(2, "SBT", 4), _row(1, "Globo", 9)],
        now=NOON_UTC)
    assert [c["name"] for c in r["ranking"]] == ["Globo", "SBT"]
    assert r["total_now"] == 13 and r["channels_now"] == 2
    assert r["now_source"] == "live"
