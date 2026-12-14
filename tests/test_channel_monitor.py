"""Monitor de canais: alerta e troca automática para o backup.

Cobre: confirmação rápida no próprio ciclo antes de declarar
caído, intervalo a partir de 1 minuto, alerta próprio de todas as
fontes offline, dedupe (mesmo canal
caído não alerta de novo), volta avisa, agrupamento de muitos
caindo de uma vez, isolamento entre painéis, sem WhatsApp não
quebra, troca promovendo o primeiro backup vivo com o link morto
ao fim da lista, backup morto não promove, chavinha desligada não
troca, registro da troca e métricas de quedas por DNS/fornecedor
e ranking de canais (só domínio, sem credencial).
"""
import json
import secrets
from datetime import datetime, timedelta

import pytest

from app import models
from app.panel import monitor
from app.tenant_db import TenantDB


class FakeTarget:
    """Alvo falso: leitura e escrita de stream_source em lote,
    registrando cada escrita para o teste conferir."""
    kind = "xui"

    def __init__(self, items):
        self.items = items
        self.writes = []

    def list_items(self, kind=None, category=None, limit=500):
        assert kind == "channel"
        return [dict(it, source=list(it["source"]))
                for it in self.items[:limit]]

    def update_many(self, pairs):
        pairs = list(pairs)
        self.writes.append(pairs)
        by_id = {it["id"]: it for it in self.items}
        for item_id, links in pairs:
            by_id[item_id]["source"] = list(links)
        return len(pairs)

    def sources(self, cid):
        return next(it["source"] for it in self.items if it["id"] == cid)


def _item(cid, name, url=None):
    return {"id": cid, "name": name, "category": "CANAIS | TESTE",
            "source": [url or f"http://fonte.exemplo.com/live/u/p/{cid}.ts",
                       "http://backup.exemplo.com/live/u/p/x.ts"]}


def _probe_from(mapping):
    """mapping: trecho do link -> status."""
    def probe(url):
        for trecho, status in mapping.items():
            if trecho in url:
                return {"status": status, "detail": status}
        return {"status": "ok", "detail": "HTTP 200"}
    return probe


@pytest.fixture(autouse=True)
def _sem_espera_confirmacao(monkeypatch):
    monkeypatch.setattr(monitor, "CONFIRM_DELAY_S", 0)


@pytest.fixture()
def panel_db():
    models.init_db()
    with models.session() as s:
        panel = models.Panel(code="monitor-" + secrets.token_hex(4), status="active",
                             expires_at=datetime(2030, 1, 1))
        s.add(panel)
        s.commit()
        pid = panel.id
    return TenantDB(pid)


def _alerts():
    sent = []
    return sent, lambda marco, text: sent.append((marco, text)) or True


def test_confirmacao_rapida_no_mesmo_ciclo_declara_caido(panel_db):
    target = FakeTarget([_item(1, "Globo"), _item(2, "SBT")])
    probe = _probe_from({"/1.ts": "morto"})
    sent, enqueue = _alerts()
    # Um ciclo só: falhou, confirmou segundos depois, declarou caído
    # e alertou — sem esperar o próximo ciclo de varredura.
    s1 = monitor.run_cycle(panel_db, target, probe=probe,
                           enqueue=enqueue)
    assert s1["down"] == 1 and s1["newly_down"] == ["Globo"]
    assert s1["suspect"] == 0
    assert len(sent) == 1
    marco, text = sent[0]
    assert marco == "channel_alert" and "Globo" in text
    assert "checagem rápida" in text


def test_falha_passageira_na_confirmacao_nao_alerta(panel_db):
    target = FakeTarget([_item(1, "Globo")])
    calls = {"n": 0}
    def flaky(url):
        if "/1.ts" in url:
            calls["n"] += 1
            if calls["n"] == 1:
                return {"status": "lento", "detail": "timeout"}
        return {"status": "ok", "detail": "HTTP 200"}
    sent, enqueue = _alerts()
    s = monitor.run_cycle(panel_db, target, probe=flaky,
                          enqueue=enqueue)
    assert s["ok"] == 1 and s["down"] == 0 and sent == []
    assert monitor.status(panel_db)["down"] == []


def test_mesmo_canal_caido_nao_alerta_repetido(panel_db):
    target = FakeTarget([_item(1, "Globo")])
    probe = _probe_from({"/1.ts": "morto"})
    sent, enqueue = _alerts()
    for _ in range(4):
        monitor.run_cycle(panel_db, target, probe=probe,
                          enqueue=enqueue)
    assert len(sent) == 1                  # só na queda confirmada
    st = monitor.status(panel_db)
    assert [c["name"] for c in st["down"]] == ["Globo"]
    assert len(st["history"]) == 1


def test_volta_do_canal_avisa(panel_db):
    target = FakeTarget([_item(1, "Globo")])
    sent, enqueue = _alerts()
    morto = _probe_from({"/1.ts": "morto"})
    monitor.run_cycle(panel_db, target, probe=morto, enqueue=enqueue)
    ok = _probe_from({})
    s = monitor.run_cycle(panel_db, target, probe=ok, enqueue=enqueue)
    assert s["recovered"] == ["Globo"] and s["down"] == 0
    assert [m for m, _ in sent] == ["channel_alert", "channel_recovered"]
    assert "de volta" in sent[1][1]
    assert monitor.status(panel_db)["down"] == []


def test_muitos_caindo_vao_agrupados(panel_db):
    items = [_item(i, f"Canal {i}") for i in range(1, 41)]
    target = FakeTarget(items)
    probe = _probe_from({"fonte.exemplo.com": "morto"})
    sent, enqueue = _alerts()
    s = monitor.run_cycle(panel_db, target, probe=probe,
                          enqueue=enqueue)
    assert s["down"] == 40
    assert len(sent) == 1                  # resumo só, não 40 msgs
    assert "40 canais caídos" in sent[0][1]
    assert "e mais 10" in sent[0][1]


def test_sem_whatsapp_nao_quebra_e_registra(panel_db):
    target = FakeTarget([_item(1, "Globo")])
    probe = _probe_from({"/1.ts": "morto"})
    s = monitor.run_cycle(panel_db, target, probe=probe,
                          enqueue=lambda m, t: False)
    assert s["down"] == 1
    hist = monitor.status(panel_db)["history"]
    assert hist and hist[0]["sent_whatsapp"] is False


def test_isolamento_entre_paineis():
    models.init_db()
    with models.session() as s:
        a = models.Panel(code="monitor-a-" + secrets.token_hex(4), status="active",
                         expires_at=datetime(2030, 1, 1))
        b = models.Panel(code="monitor-b-" + secrets.token_hex(4), status="active",
                         expires_at=datetime(2030, 1, 1))
        s.add_all([a, b])
        s.commit()
        ida, idb = a.id, b.id
    db_a, db_b = TenantDB(ida), TenantDB(idb)
    monitor.save_config(db_a, True, 20)
    target = FakeTarget([_item(1, "Globo")])
    probe = _probe_from({"/1.ts": "morto"})
    sent, enqueue = _alerts()
    monitor.run_cycle(db_a, target, probe=probe, enqueue=enqueue)
    assert monitor.status(db_a)["down"]
    # Painel B: sem config, sem estado, sem histórico do A.
    assert monitor.load_config(db_b)["enabled"] is False
    assert monitor.status(db_b)["down"] == []
    assert monitor.status(db_b)["history"] == []
    assert not monitor.due(db_b)


def test_config_e_intervalo(panel_db):
    assert monitor.load_config(panel_db) == {
        "enabled": False, "interval_min": 5, "auto_swap": False,
        "scope": "assistidos_online"}
    assert monitor.INTERVALS == (1, 2, 5, 10, 20, 30, 60)
    monitor.save_config(panel_db, True, 1)   # mínimo de 1 minuto
    assert monitor.load_config(panel_db)["interval_min"] == 1
    assert monitor.due(panel_db)
    target = FakeTarget([_item(1, "Globo")])
    agora = datetime.now(monitor.TZ)
    monitor.run_cycle(panel_db, target, probe=_probe_from({}),
                      enqueue=lambda m, t: True, now=agora)
    assert not monitor.due(panel_db, now=agora)          # não empilha
    assert not monitor.due(panel_db,
                           now=agora + timedelta(seconds=30))
    assert monitor.due(panel_db, now=agora + timedelta(seconds=61))
    with pytest.raises(ValueError):
        monitor.save_config(panel_db, True, 7)


def test_alerta_nunca_menciona_telegram_e_nao_expoe_credencial(panel_db):
    target = FakeTarget([_item(1, "Globo")])
    probe = _probe_from({"/1.ts": "morto"})
    sent, enqueue = _alerts()
    monitor.run_cycle(panel_db, target, probe=probe, enqueue=enqueue)
    monitor.run_cycle(panel_db, target, probe=probe, enqueue=enqueue)
    assert len(sent) == 1
    text = sent[0][1]
    assert "Telegram" not in text
    assert "/u/p/" not in text
    down = monitor.status(panel_db)["down"][0]
    assert "•••" in down["masked"]         # link mascarado na tela


def test_whatsapp_monta_alerta_do_monitor():
    from app import whatsapp
    for marco in ("channel_alert", "channel_all_offline",
                  "channel_source_back", "channel_swap",
                  "channel_recovered"):
        with models.session() as s:
            msg = models.MessageLog(
                channel="whatsapp", marco=marco,
                expires_on="1" + marco,
                destination="5511999999999",
                payload=json.dumps({"text": "⚠️ canal caído"}))
            s.add(msg)
            s.commit()
            msgs = whatsapp._build_messages(s, msg)
        assert msgs == [("text", "⚠️ canal caído")]


def test_endpoints_exigem_login_e_config_salva():
    from datetime import timedelta

    from fastapi.testclient import TestClient

    from app import services
    from app.main import app
    from app.tenant_db import utcnow_dt

    models.init_db()
    code = "monitor-ep-" + secrets.token_hex(4)
    data = services.create_standalone_panel(
        "admin", None, code, utcnow_dt() + timedelta(days=30))
    headers = {"X-Alpsync-Host": f"{code}.alpsync.xyz"}
    anon = TestClient(app)
    assert anon.get("/api/tools/monitor",
                    headers=headers).status_code == 401
    client = TestClient(app)
    r = client.post("/api/auth/login", headers=headers, json={
        "username": "admin",
        "password": data["panel_temp_password"]})
    assert r.status_code == 200, r.text
    st = client.get("/api/tools/monitor", headers=headers).json()
    assert st["config"] == {"enabled": False, "interval_min": 5,
                            "auto_swap": False,
                            "scope": "assistidos_online"}
    assert st["intervals"] == [1, 2, 5, 10, 20, 30, 60]
    assert st["stats"]["by_domain"] == [] and st["stats"]["ranking"] == []
    assert st["has_whatsapp"] is False     # painel avulso, sem dono
    r = client.post("/api/tools/monitor/config", headers=headers,
                    json={"enabled": True, "interval_min": 1,
                          "auto_swap": True})
    assert r.status_code == 200, r.text
    st = client.get("/api/tools/monitor?days=7", headers=headers).json()
    assert st["config"]["enabled"] is True
    assert st["config"]["interval_min"] == 1
    assert st["config"]["auto_swap"] is True
    assert st["stats"]["days"] == 7
    r = client.post("/api/tools/monitor/config", headers=headers,
                    json={"enabled": True, "interval_min": 7})
    assert r.status_code == 400


def _item_links(cid, name, links):
    return {"id": cid, "name": name, "category": "CANAIS | TESTE",
            "source": list(links)}


def test_troca_promove_primeiro_backup_vivo_e_morto_vai_ao_fim(panel_db):
    main = "http://fonte.exemplo.com/live/u/p/1.ts"
    b1 = "http://morto.exemplo.com/live/u/p/b1.ts"
    b2 = "http://backup.exemplo.com/live/u/p/b2.ts"
    b3 = "http://outro.exemplo.com/live/u/p/b3.ts"
    target = FakeTarget([_item_links(1, "Globo", [main, b1, b2, b3])])
    monitor.save_config(panel_db, True, 20, auto_swap=True)
    probe = _probe_from({"/1.ts": "morto", "morto.exemplo.com": "morto"})
    sent, enqueue = _alerts()
    # Um ciclo só (varredura + confirmação rápida): já troca, sem
    # esperar o próximo ciclo — é o "cerca de 1 minuto" do Alan.
    s2 = monitor.run_cycle(panel_db, target, probe=probe, enqueue=enqueue)
    assert s2["swapped"] == ["Globo"] and s2["down"] == 0
    # b2 (primeiro vivo) vira principal; morto vai ao fim; nada apagado.
    assert target.sources(1) == [b2, b1, b3, main]
    assert [m for m, _ in sent] == ["channel_swap"]
    assert "backup assumiu" in sent[0][1] and "/u/p/" not in sent[0][1]
    st = monitor.status(panel_db)
    assert st["down"] == []
    swap = st["history"][0]
    assert swap["kind"] == "swap"
    assert swap["swaps"][0]["from_position"] == 3
    assert swap["swaps"][0]["to_position"] == 1
    assert swap["swaps"][0]["dead_to_position"] == 4
    assert swap["swaps"][0]["domain"] == "fonte.exemplo.com"
    # Próximo ciclo monitora o novo principal: vivo, sem trocar de novo.
    s3 = monitor.run_cycle(panel_db, target, probe=probe, enqueue=enqueue)
    assert s3["ok"] == 1 and s3["swapped"] == []
    assert len(target.writes) == 1


def test_novo_principal_que_cai_troca_de_novo(panel_db):
    main = "http://a.exemplo.com/live/u/p/main.ts"
    b1 = "http://b.exemplo.com/live/u/p/b1.ts"
    b2 = "http://c.exemplo.com/live/u/p/b2.ts"
    target = FakeTarget([_item_links(1, "Globo", [main, b1, b2])])
    monitor.save_config(panel_db, True, 20, auto_swap=True)
    sent, enqueue = _alerts()
    probe1 = _probe_from({"a.exemplo.com": "morto"})
    monitor.run_cycle(panel_db, target, probe=probe1, enqueue=enqueue)
    assert target.sources(1) == [b1, b2, main]
    probe2 = _probe_from({"a.exemplo.com": "morto",
                          "b.exemplo.com": "morto"})
    s = monitor.run_cycle(panel_db, target, probe=probe2, enqueue=enqueue)
    assert s["swapped"] == ["Globo"]
    assert target.sources(1) == [b2, main, b1]


def test_backup_morto_ou_sem_backup_alerta_todas_fontes_offline(panel_db):
    main = "http://fonte.exemplo.com/live/u/p/1.ts"
    b1 = "http://morto.exemplo.com/live/u/p/b1.ts"
    target = FakeTarget([
        _item_links(1, "Globo", [main, b1]),          # 2 fontes, mortas
        _item_links(2, "SBT", ["http://fonte.exemplo.com/live/u/p/2.ts"]),
    ])
    monitor.save_config(panel_db, True, 1, auto_swap=True)
    probe = _probe_from({"fonte.exemplo.com": "morto",
                         "morto.exemplo.com": "morto"})
    sent, enqueue = _alerts()
    s = monitor.run_cycle(panel_db, target, probe=probe, enqueue=enqueue)
    assert s["swapped"] == [] and s["down"] == 2
    assert sorted(s["all_offline"]) == ["Globo", "SBT"]
    assert target.writes == []
    assert target.sources(1) == [main, b1]
    # Alerta diferente do canal caído comum, agrupado, sem repetir.
    assert [m for m, _ in sent] == ["channel_all_offline"]
    assert "todas as fontes offline" in sent[0][1]
    assert "Globo" in sent[0][1] and "2 fonte(s) offline" in sent[0][1]
    monitor.run_cycle(panel_db, target, probe=probe, enqueue=enqueue)
    assert len(sent) == 1                       # dedupe
    st = monitor.status(panel_db)
    assert all(c["all_offline"] for c in st["down"])
    assert st["history"][0]["kind"] == "all_offline"
    stats = monitor.stats(panel_db, days=30)
    assert stats["total_all_offline"] == 2
    assert stats["total_falls"] == 2            # queda conta uma vez


def test_todas_offline_uma_fonte_e_duas_fontes_texto(panel_db):
    target = FakeTarget([
        _item_links(1, "Globo", ["http://a.exemplo.com/live/u/p/1.ts",
                                 "http://b.exemplo.com/live/u/p/2.ts"]),
    ])
    probe = _probe_from({"exemplo.com": "morto"})
    sent, enqueue = _alerts()
    monitor.run_cycle(panel_db, target, probe=probe, enqueue=enqueue)
    assert sent[0][0] == "channel_all_offline"
    assert "As duas fontes de *Globo* estão offline" in sent[0][1]


def test_fonte_que_volta_avisa_e_backup_que_morre_depois_alerta(panel_db):
    main = "http://a.exemplo.com/live/u/p/main.ts"
    b1 = "http://b.exemplo.com/live/u/p/b1.ts"
    target = FakeTarget([_item_links(1, "Globo", [main, b1])])
    sent, enqueue = _alerts()
    # Principal morto, backup vivo, troca desligada: alerta comum.
    probe = _probe_from({"a.exemplo.com": "morto"})
    monitor.run_cycle(panel_db, target, probe=probe, enqueue=enqueue)
    assert [m for m, _ in sent] == ["channel_alert"]
    # Backup morre depois: vira todas-offline, alerta próprio.
    probe = _probe_from({"exemplo.com": "morto"})
    monitor.run_cycle(panel_db, target, probe=probe, enqueue=enqueue)
    assert [m for m, _ in sent] == ["channel_alert",
                                    "channel_all_offline"]
    monitor.run_cycle(panel_db, target, probe=probe, enqueue=enqueue)
    assert len(sent) == 2                       # não repete
    # Backup volta: avisa que uma fonte voltou, uma vez só.
    probe = _probe_from({"a.exemplo.com": "morto"})
    s = monitor.run_cycle(panel_db, target, probe=probe, enqueue=enqueue)
    assert s["source_back"] == ["Globo"] and s["all_offline"] == []
    assert sent[-1][0] == "channel_source_back"
    assert "fonte de volta" in sent[-1][1]
    monitor.run_cycle(panel_db, target, probe=probe, enqueue=enqueue)
    assert len(sent) == 3
    # Principal volta: canal de volta, como antes.
    monitor.run_cycle(panel_db, target, probe=_probe_from({}),
                      enqueue=enqueue)
    assert sent[-1][0] == "channel_recovered"
    # Queda conta uma vez nas métricas; todas-offline, uma vez.
    stats = monitor.stats(panel_db, days=30)
    assert stats["total_falls"] == 1
    assert stats["total_all_offline"] == 1


def test_chavinha_desligada_nao_troca(panel_db):
    target = FakeTarget([_item(1, "Globo")])   # tem backup vivo
    monitor.save_config(panel_db, True, 20, auto_swap=False)
    probe = _probe_from({"/1.ts": "morto"})
    sent, enqueue = _alerts()
    s = monitor.run_cycle(panel_db, target, probe=probe, enqueue=enqueue)
    assert s["down"] == 1 and s["swapped"] == []
    assert target.writes == []
    assert [m for m, _ in sent] == ["channel_alert"]


def test_troca_ligada_depois_alcanca_canal_ja_caido(panel_db):
    target = FakeTarget([_item(1, "Globo")])
    probe = _probe_from({"/1.ts": "morto"})
    sent, enqueue = _alerts()
    monitor.run_cycle(panel_db, target, probe=probe, enqueue=enqueue)
    assert monitor.status(panel_db)["down"]
    monitor.save_config(panel_db, True, 20, auto_swap=True)
    s = monitor.run_cycle(panel_db, target, probe=probe, enqueue=enqueue)
    assert s["swapped"] == ["Globo"] and s["down"] == 0
    assert target.sources(1)[0].startswith("http://backup.exemplo.com")
    # Troca de canal já caído não conta como queda nova nas métricas.
    st = monitor.stats(panel_db, days=30)
    assert st["total_falls"] == 1 and st["total_swaps"] == 1


def test_stats_quedas_por_dominio_e_ranking(panel_db):
    now = datetime.now(monitor.TZ)
    def entry(kind, days_ago, details):
        return {"kind": kind,
                "at": (now - timedelta(days=days_ago)).isoformat(),
                "channels": [d["name"] for d in details],
                "details": details, "sent_whatsapp": True, "text": ""}
    def det(cid, name, domain, newly=True):
        return {"id": cid, "name": name, "domain": domain,
                "newly_down": newly}
    state = monitor.load_state(panel_db)
    state["history"] = [
        entry("down", 1, [det(1, "Globo", "fonte-a.com"),
                          det(2, "SBT", "fonte-a.com")]),
        entry("swap", 1, [det(1, "Globo", "fonte-a.com")]),
        entry("down", 2, [det(1, "Globo", "fonte-b.com"),
                          det(3, "Record", "fonte-b.com")]),
        entry("swap", 2, [det(3, "Record", "fonte-b.com", newly=False)]),
        entry("all_offline", 1, [det(2, "SBT", "fonte-a.com",
                                     newly=False)]),
        entry("recovered", 1, [det(2, "SBT", "fonte-a.com", newly=False)]),
        entry("down", 40, [det(9, "Antigo", "fonte-velha.com")]),
    ]
    monitor._save_state(panel_db, state)
    st = monitor.stats(panel_db, days=30, now=now)
    assert st["total_falls"] == 5 and st["total_swaps"] == 2
    assert st["total_all_offline"] == 1
    assert {d["domain"]: d for d in st["by_domain"]}["fonte-a.com"]["all_offline"] == 1
    dom = {d["domain"]: d for d in st["by_domain"]}
    assert dom["fonte-a.com"]["falls"] == 3
    assert dom["fonte-a.com"]["swaps"] == 1
    assert dom["fonte-a.com"]["channels"] == 2
    assert dom["fonte-b.com"]["falls"] == 2
    assert "fonte-velha.com" not in dom          # fora do período
    assert st["by_domain"][0]["domain"] == "fonte-a.com"
    rank = st["ranking"]
    assert rank[0]["name"] == "Globo" and rank[0]["falls"] == 3
    assert rank[0]["swaps"] == 1
    assert {c["name"] for c in rank} == {"Globo", "SBT", "Record"}
    # 7 dias: mesmo recorte aqui; período inválido cai para 30.
    assert monitor.stats(panel_db, days=7, now=now)["total_falls"] == 5
    assert monitor.stats(panel_db, days=99, now=now)["days"] == 30


def test_stats_sem_historico_vazio(panel_db):
    st = monitor.stats(panel_db, days=30)
    assert st["total_falls"] == 0 and st["by_domain"] == []
    assert st["ranking"] == []


def test_canal_sem_link_nao_quebra_troca(panel_db):
    target = FakeTarget([_item_links(1, "Sem link", []),
                         _item(2, "Globo")])
    monitor.save_config(panel_db, True, 20, auto_swap=True)
    probe = _probe_from({"/2.ts": "morto"})
    sent, enqueue = _alerts()
    s = monitor.run_cycle(panel_db, target, probe=probe, enqueue=enqueue)
    assert s["swapped"] == ["Globo"] and s["down"] == 1
    assert s["all_offline"] == []       # sem link não é fonte offline


def test_progresso_e_alerta_por_fatia_sem_esperar_ciclo_todo(panel_db,
                                                             monkeypatch):
    monkeypatch.setattr(monitor, "_CHUNK", 2)
    items = [_item(i, f"Canal {i}") for i in range(1, 7)]
    target = FakeTarget(items)
    sent, enqueue = _alerts()
    seen = {}

    def probe(url):
        # Ao testar a última fatia, a primeira já alertou e o
        # progresso já estava gravado — nada espera o ciclo todo.
        if "/5.ts" in url or "/6.ts" in url:
            seen["alertas_antes_do_fim"] = len(sent)
            seen["progresso"] = monitor.status(panel_db)["progress"]
        if "/1.ts" in url:
            return {"status": "morto", "detail": "morto"}
        return {"status": "ok", "detail": "HTTP 200"}

    infos = []
    s = monitor.run_cycle(panel_db, target, probe=probe,
                          enqueue=enqueue, progress=infos.append)
    assert s["down"] == 1 and s["total"] == 6
    assert seen["alertas_antes_do_fim"] >= 1
    assert seen["progresso"]["done"] >= 2
    assert seen["progresso"]["total"] == 6
    assert infos[-1]["phase"] == "concluido"
    assert infos[-1]["percent"] == 100
    assert monitor.status(panel_db)["progress"]["phase"] == "concluido"
    # Histórico da primeira fatia já existia antes do fim.
    assert monitor.status(panel_db)["history"]


def test_volume_2000_canais_mesmo_dominio_ciclo_rapido(panel_db):
    """Escala realista: 2.000 canais no mesmo domínio, latência e
    timeouts simulados. Com 8 trabalhadores/2 por domínio isso
    levava dezenas de minutos; agora tem que caber em segundos."""
    import time as _time
    items = [_item(i, f"Canal {i}") for i in range(1, 2001)]
    target = FakeTarget(items)

    def probe(url):
        if "backup.exemplo.com" in url:
            return {"status": "ok", "detail": "HTTP 200"}
        cid = int(url.rsplit("/", 1)[1].split(".")[0])
        if cid % 10 == 0:            # 10% mortos com timeout
            _time.sleep(0.2)
            return {"status": "lento", "detail": "timeout"}
        _time.sleep(0.02)
        return {"status": "ok", "detail": "HTTP 200"}

    sent, enqueue = _alerts()
    started = _time.monotonic()
    s = monitor.run_cycle(panel_db, target, probe=probe,
                          enqueue=enqueue)
    elapsed = _time.monotonic() - started
    assert s["total"] == 2000 and s["ok"] == 1800 and s["down"] == 200
    assert elapsed < 25, f"ciclo de volume levou {elapsed:.1f}s"
    assert monitor._MAX_WORKERS >= 32 and monitor._PER_HOST >= 8
    assert monitor.PROBE_TIMEOUT[0] <= 2 and monitor.PROBE_TIMEOUT[1] <= 3


class ScopedTarget(FakeTarget):
    """Alvo com sinal de assistidos/online, como o XUI real:
    watched = cliente conectado agora, online = rodando (pid)."""
    def __init__(self, items, watched=(), online=()):
        super().__init__(items)
        self.watched = set(watched)
        self.online = set(online)

    def monitor_scope(self):
        return {"watched_ids": set(self.watched),
                "online_ids": set(self.online),
                "signals": ["assistidos", "online"]}


def test_escopo_padrao_fora_nao_alerta_nem_troca(panel_db):
    # Canal 1 morto mas ninguém assiste e não está online: fora do
    # escopo, não testa, não alerta, não troca, não entra no estado.
    target = ScopedTarget([_item(1, "Esquecido"), _item(2, "Globo")],
                          watched={2}, online=set())
    monitor.save_config(panel_db, True, 1, auto_swap=True)
    probe = _probe_from({"/1.ts": "morto"})
    sent, enqueue = _alerts()
    s = monitor.run_cycle(panel_db, target, probe=probe,
                          enqueue=enqueue)
    assert s["total"] == 1 and s["total_all"] == 2
    assert s["scope"]["in_scope"] == 1 and s["scope"]["watched"] == 1
    assert s["down"] == 0 and sent == [] and target.writes == []
    assert monitor.status(panel_db)["down"] == []
    assert monitor.status(panel_db)["scope"]["total_all"] == 2


def test_assistido_que_nao_starta_alerta_e_troca(panel_db):
    # Cliente clicou (assistido) mas o canal não subiu (sem pid) e
    # o principal está morto: entra no escopo, alerta e troca.
    target = ScopedTarget([_item(1, "Globo"), _item(2, "SBT")],
                          watched={1}, online={2})
    monitor.save_config(panel_db, True, 1, auto_swap=True)
    probe = _probe_from({"/1.ts": "morto"})
    sent, enqueue = _alerts()
    s = monitor.run_cycle(panel_db, target, probe=probe,
                          enqueue=enqueue)
    assert s["total"] == 2 and s["swapped"] == ["Globo"]
    assert [m for m, _ in sent] == ["channel_swap"]
    assert target.sources(1)[0].startswith("http://backup.exemplo.com")


def test_online_sem_espectador_tambem_monitora(panel_db):
    target = ScopedTarget([_item(1, "Globo")], watched=set(),
                          online={1})
    probe = _probe_from({"/1.ts": "morto"})
    sent, enqueue = _alerts()
    s = monitor.run_cycle(panel_db, target, probe=probe,
                          enqueue=enqueue)
    assert s["down"] == 1 and [m for m, _ in sent] == ["channel_alert"]


def test_canal_que_entra_no_escopo_e_pego_e_que_sai_para_de_alertar(panel_db):
    target = ScopedTarget([_item(1, "Globo")], watched=set(),
                          online=set())
    probe = _probe_from({"/1.ts": "morto"})
    sent, enqueue = _alerts()
    s = monitor.run_cycle(panel_db, target, probe=probe,
                          enqueue=enqueue)
    assert s["total"] == 0 and sent == []
    # Cliente clicou: próximo ciclo já pega e alerta.
    target.watched = {1}
    s = monitor.run_cycle(panel_db, target, probe=probe,
                          enqueue=enqueue)
    assert s["down"] == 1 and len(sent) == 1
    # Saiu do escopo: some do estado, sem alerta repetido nem volta.
    target.watched = set()
    s = monitor.run_cycle(panel_db, target, probe=probe,
                          enqueue=enqueue)
    assert s["total"] == 0 and len(sent) == 1
    assert monitor.status(panel_db)["down"] == []
    # Voltou ao escopo ainda morto: alerta de novo (queda nova).
    target.online = {1}
    monitor.run_cycle(panel_db, target, probe=probe, enqueue=enqueue)
    assert len(sent) == 2


def test_escopo_todos_monitora_tudo(panel_db):
    target = ScopedTarget([_item(1, "Globo"), _item(2, "SBT")],
                          watched=set(), online=set())
    monitor.save_config(panel_db, True, 1, scope="todos")
    probe = _probe_from({"/1.ts": "morto"})
    sent, enqueue = _alerts()
    s = monitor.run_cycle(panel_db, target, probe=probe,
                          enqueue=enqueue)
    assert s["total"] == 2 and s["down"] == 1 and len(sent) == 1
    with pytest.raises(ValueError):
        monitor.save_config(panel_db, True, 1, scope="outro")


def test_escopo_sem_sinal_no_xui_erro_claro(panel_db):
    class SemSinal(FakeTarget):
        def monitor_scope(self):
            return {"watched_ids": set(), "online_ids": set(),
                    "signals": []}
    target = SemSinal([_item(1, "Globo")])
    with pytest.raises(ValueError, match="assistidos e online"):
        monitor.run_cycle(panel_db, target, probe=_probe_from({}),
                          enqueue=lambda m, t: True)


def test_limpar_logs_zera_tela_preserva_config_e_isola(panel_db):
    target = FakeTarget([_item(1, "Globo")])
    monitor.save_config(panel_db, True, 1, auto_swap=True,
                        scope="todos")
    probe = _probe_from({"/1.ts": "morto"})
    sent, enqueue = _alerts()
    monitor.run_cycle(panel_db, target, probe=probe, enqueue=enqueue)
    antes = monitor.status(panel_db)
    assert antes["history"] and antes["last_summary"]
    assert antes["stats"]["total_falls"] == 1
    # Outro painel com histórico próprio: limpar um não toca o outro.
    with models.session() as s:
        outro = models.Panel(code="monitor-" + secrets.token_hex(4),
                             status="active",
                             expires_at=datetime(2030, 1, 1))
        s.add(outro)
        s.commit()
        outro_db = TenantDB(outro.id)
    monitor.save_config(outro_db, True, 1, scope="todos")
    monitor.run_cycle(outro_db, FakeTarget([_item(1, "Globo")]),
                      probe=probe, enqueue=enqueue)
    monitor.clear_logs(panel_db)
    st = monitor.status(panel_db)
    assert st["history"] == [] and st["down"] == []
    assert st["suspect"] == [] and st["last_summary"] is None
    assert st["last_run_at"] is None and st["last_error"] is None
    assert st["stats"]["total_falls"] == 0
    assert st["stats"]["by_domain"] == []
    assert st["config"] == {"enabled": True, "interval_min": 1,
                            "auto_swap": True, "scope": "todos"}
    assert monitor.status(outro_db)["history"]


def test_limpar_logs_endpoint_exige_login_e_limpa():
    from datetime import timedelta

    from fastapi.testclient import TestClient

    from app import services
    from app.main import app
    from app.tenant_db import utcnow_dt

    models.init_db()
    code = "monitor-clear-" + secrets.token_hex(4)
    data = services.create_standalone_panel(
        "admin", None, code, utcnow_dt() + timedelta(days=30))
    headers = {"X-Alpsync-Host": f"{code}.alpsync.xyz"}
    anon = TestClient(app)
    assert anon.post("/api/tools/monitor/clear-logs",
                     headers=headers, json={}).status_code == 401
    client = TestClient(app)
    r = client.post("/api/auth/login", headers=headers, json={
        "username": "admin",
        "password": data["panel_temp_password"]})
    assert r.status_code == 200, r.text
    r = client.post("/api/tools/monitor/clear-logs",
                    headers=headers, json={})
    assert r.status_code == 200, r.text
    assert r.json()["history"] == []
