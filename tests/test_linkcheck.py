"""Ferramenta de links: verificação de links mortos e apagar por domínio.

HTTP e banco alvo mockados: classificação ok/morto/erro/timeout,
principal morto com backup ok, mascaramento de credencial, abortar,
casamento por domínio/prefixo, apagar só link mantendo item com
backup, apagar item sem link restante, apagar item inteiro, limpeza
de buquês/vínculos e domínio sem casamento não apaga nada.
"""
import json

import pytest
import requests

from app.panel import linkcheck
from app.panel.linkcheck import (classify_item, domain_delete,
                                 domain_preview, link_matches_prefix,
                                 mask_url, probe_link, run_link_check)
from app.panel.sync import ABORT_REQUESTS


# ------------------------------------------------------------------ máscara
def test_mask_url_esconde_credencial_xtream():
    masked = mask_url("http://fonte.exemplo.com:8080/live/usuario1/senha123/456.ts")
    assert "usuario1" not in masked
    assert "senha123" not in masked
    assert masked.startswith("fonte.exemplo.com:8080/live/")
    assert masked.endswith("/456.ts")


def test_mask_url_esconde_userinfo_e_query():
    masked = mask_url("https://user:pass@cdn.exemplo.com/filme.mp4?username=u&password=p")
    assert "user:pass" not in masked and "=u" not in masked
    assert "username=•••" in masked and "password=•••" in masked
    assert mask_url("") == ""
    assert mask_url("sem-dominio") == "link sem domínio"


# -------------------------------------------------------------------- probe
def test_probe_classifica_status():
    assert probe_link("http://x/1", getter=lambda u, t: 200)["status"] == "ok"
    assert probe_link("http://x/1", getter=lambda u, t: 206)["status"] == "ok"
    assert probe_link("http://x/1", getter=lambda u, t: 404)["status"] == "morto"
    assert probe_link("http://x/1", getter=lambda u, t: 410)["status"] == "morto"
    assert probe_link("http://x/1", getter=lambda u, t: 403)["status"] == "erro"
    assert probe_link("http://x/1", getter=lambda u, t: 500)["status"] == "erro"


def test_probe_classifica_excecoes():
    def timeout(u, t):
        raise requests.Timeout("timed out")
    assert probe_link("http://x/1", getter=timeout)["status"] == "lento"

    def dns(u, t):
        raise requests.ConnectionError(
            "Failed to resolve: Name or service not known")
    r = probe_link("http://x/1", getter=dns)
    assert r["status"] == "morto" and "DNS" in r["detail"]

    def refused(u, t):
        raise requests.ConnectionError("Connection refused")
    assert probe_link("http://x/1", getter=refused)["status"] == "morto"


def test_classify_item_principal_morto_backup_ok():
    r = lambda s: {"status": s}
    assert classify_item([r("ok")]) == "ok"
    assert classify_item([r("morto"), r("ok")]) == "principal_morto_backup_ok"
    assert classify_item([r("erro"), r("ok")]) == "principal_morto_backup_ok"
    assert classify_item([r("morto"), r("morto")]) == "morto"
    assert classify_item([r("lento")]) == "lento"
    assert classify_item([r("erro"), r("morto")]) == "erro"
    assert classify_item([]) == "sem_link"


# --------------------------------------------------------------- casamento
def test_link_matches_prefix():
    url = "http://fonte-antiga.com:8080/live/u/p/1.ts"
    assert link_matches_prefix(url, "fonte-antiga.com")
    assert link_matches_prefix(url, "FONTE-ANTIGA.COM")
    assert link_matches_prefix("http://cdn.fonte-antiga.com/x.ts",
                               "fonte-antiga.com")
    assert link_matches_prefix(url, "fonte-antiga.com:8080")
    assert not link_matches_prefix(url, "fonte-antiga.com:9090")
    assert link_matches_prefix(url, "fonte-antiga.com/live")
    assert not link_matches_prefix(url, "fonte-antiga.com/movie")
    assert link_matches_prefix(url, "http://fonte-antiga.com:8080/live")
    assert not link_matches_prefix(url, "outra-fonte.com")
    assert not link_matches_prefix(url, "antiga.com")  # não é subdomínio
    assert not link_matches_prefix("", "fonte-antiga.com")
    assert not link_matches_prefix(url, "")


# ------------------------------------------------------------- alvo falso
class FakeDB:
    def __init__(self):
        self.jobs = {}
        self.logs = []

    def save_job(self, job_id, kind, bouquet, status, summary):
        self.jobs[job_id] = {"kind": kind, "bouquet": bouquet,
                             "status": status, "summary": summary}

    def log(self, message, level="info", job_id=None):
        self.logs.append(message)


class FakeTarget:
    kind = "local"

    def __init__(self, items):
        self.items = items

    def list_items(self, kind=None, category=None, limit=500):
        out = self.items
        if category:
            out = [i for i in out if i.get("category") == category]
        return out[:limit]


def _item(id, name, sources, category="CANAIS | TESTE"):
    return {"id": id, "name": name, "category": category,
            "source": sources}


ITEMS = [
    _item(1, "Globo HD", ["http://fonte-antiga.com/live/u/p/1.ts",
                          "http://fonte-nova.com/live/u/p/1.ts"]),
    _item(2, "SBT HD", ["http://fonte-antiga.com/live/u/p/2.ts"]),
    _item(3, "Record HD", ["http://fonte-nova.com/live/u/p/3.ts"]),
]


def test_domain_preview_conta_sem_expor_credencial():
    prev = domain_preview(FakeTarget(ITEMS), "channel", "fonte-antiga.com")
    assert prev["items"] == 2
    assert prev["links"] == 2
    assert prev["items_without_link_left"] == 1   # SBT ficaria sem link
    assert prev["items_with_backup_left"] == 1    # Globo tem backup
    assert "senha" not in json.dumps(prev)
    assert "/u/p/" not in json.dumps(prev["examples"])
    with pytest.raises(ValueError):
        domain_preview(FakeTarget(ITEMS), "channel", "ab")


def test_domain_preview_sem_casamento():
    prev = domain_preview(FakeTarget(ITEMS), "channel", "nada.com")
    assert prev["items"] == 0 and prev["examples"] == []


class FakeLocalTarget(FakeTarget):
    """Alvo local de verdade (SQLite em memória via objeto simples):
    usa o caminho _delete_local com um conn falso que registra SQL."""
    pass


def test_domain_delete_local_modos(monkeypatch):
    calls = []
    monkeypatch.setattr(linkcheck, "_delete_local",
                        lambda t, upd, dele: calls.append((upd, dele)))
    db = FakeDB()
    # modo links: Globo mantido com backup, SBT apagado (sem link)
    r = domain_delete(db, FakeTarget(ITEMS), "channel",
                      "fonte-antiga.com", mode="links")
    assert r["items_deleted"] == 1 and r["items_kept"] == 1
    assert r["deleted_names"] == ["SBT HD"]
    assert r["kept_names"] == ["Globo HD"]
    upd, dele = calls[-1]
    assert dele == [2]
    assert upd == [(1, ["http://fonte-nova.com/live/u/p/1.ts"])]
    assert "SBT HD" in r["report_text"]
    # modo items: apaga o item inteiro mesmo tendo backup
    r = domain_delete(db, FakeTarget(ITEMS), "channel",
                      "fonte-antiga.com", mode="items")
    assert r["items_deleted"] == 2 and r["items_kept"] == 0
    assert sorted(calls[-1][1]) == [1, 2]
    # domínio sem casamento não apaga nada
    calls.clear()
    r = domain_delete(db, FakeTarget(ITEMS), "channel", "nada.com")
    assert r["items_matched"] == 0 and calls == []


# ------------------------------------------------- exclusão no XUI (mock)
class FakeCursor:
    def __init__(self, conn):
        self.conn = conn
        self._rows = []

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def execute(self, sql, params=None):
        self.conn.queries.append((" ".join(sql.split()), params))
        s = " ".join(sql.split())
        self._rows = []
        if s.startswith("SELECT DISTINCT series_id FROM streams_episodes"):
            self._rows = [{"series_id": 77}]
        elif "information_schema.COLUMNS" in s:
            self._rows = [{"t": t} for t in
                          ("streams_servers", "streams_episodes",
                           "streams_options", "lines_live")]
        elif s.startswith("SELECT COUNT(*) AS n FROM streams_episodes"):
            self._rows = [{"n": 0}]
        elif s.startswith("SELECT id, bouquet_channels"):
            self._rows = [{"id": 1, "bouquet_channels": "[1, 2, 3]",
                           "bouquet_movies": '["2", "9"]',
                           "bouquet_series": "[77, 78]",
                           "bouquet_radios": "[]"}]

    def fetchall(self):
        return self._rows

    def fetchone(self):
        return self._rows[0] if self._rows else None


class FakeConn:
    def __init__(self):
        self.queries = []
        self.committed = False

    def cursor(self):
        return FakeCursor(self)

    def commit(self):
        self.committed = True

    def rollback(self):
        pass

    def close(self):
        pass


def test_delete_xui_limpa_buques_e_vinculos(monkeypatch):
    conn = FakeConn()
    monkeypatch.setattr("app.panel.xui.connect",
                        lambda cfg, password: conn)
    target = FakeTarget(ITEMS)
    target.kind = "xui"
    target.cfg, target.password = {}, "x"
    linkcheck._delete_xui(target, [(1, ["http://fonte-nova.com/1.ts"])],
                          [2])
    sqls = [q for q, _ in conn.queries]
    assert conn.committed
    assert any(q.startswith("UPDATE streams SET stream_source") for q in sqls)
    assert any(q.startswith("DELETE FROM streams_servers") for q in sqls)
    assert any(q.startswith("DELETE FROM streams_episodes") for q in sqls)
    assert any(q.startswith("DELETE FROM streams_options") for q in sqls)
    # lines_live nunca é tocada
    assert not any("lines_live" in q and q.startswith("DELETE")
                   for q in sqls)
    assert any(q.startswith("DELETE FROM streams WHERE") for q in sqls)
    # série que ficou sem episódio é apagada
    assert any(q.startswith("DELETE FROM streams_series") for q in sqls)
    # buquê atualizado sem os ids apagados (2 e a série 77)
    bouquet_updates = [(q, p) for q, p in conn.queries
                       if q.startswith("UPDATE bouquets")]
    assert bouquet_updates
    params = bouquet_updates[0][1]
    assert json.loads(params[0]) == [1, 3]          # bouquet_channels
    assert json.loads(params[1]) == ["9"]           # bouquet_movies
    assert json.loads(params[2]) == [78]            # bouquet_series


# ------------------------------------------------------------ verificação
def _probe_por_dominio(url):
    if "morta" in url:
        return {"status": "morto", "http_code": 404, "detail": "HTTP 404",
                "elapsed": 0.1}
    if "lenta" in url:
        return {"status": "lento", "http_code": None, "detail": "timeout",
                "elapsed": 5}
    return {"status": "ok", "http_code": 200, "detail": "HTTP 200",
            "elapsed": 0.1}


def test_run_link_check_relatorio_e_mascara():
    items = [
        _item(1, "Canal Bom", ["http://boa.com/live/u1/s1/1.ts"]),
        _item(2, "Canal Backup", ["http://morta.com/live/u2/s2/2.ts",
                                  "http://boa.com/live/u2/s2/2.ts"]),
        _item(3, "Canal Morto", ["http://morta.com/live/u3/s3/3.ts"]),
        _item(4, "Canal Lento", ["http://lenta.com/live/u4/s4/4.ts"]),
        _item(5, "Canal Sem Link", []),
    ]
    db = FakeDB()
    summary = run_link_check(db, FakeTarget(items), "channel", "",
                             "job-teste", probe=_probe_por_dominio,
                             workers=4)
    assert summary["status"] == "done"
    assert summary["processed"] == 5
    assert summary["counts"] == {"ok": 1,
                                 "principal_morto_backup_ok": 1,
                                 "morto": 1, "erro": 0, "lento": 1,
                                 "sem_link": 1}
    report = summary["report_text"]
    assert "Canal Backup" in report
    assert "principal morto, backup OK" in report
    assert "Canal Morto" in report and "Canal Lento" in report
    # nenhuma credencial no relatório/job/log
    blob = json.dumps(summary) + " ".join(db.logs)
    for secret in ("u1", "s1", "u2", "s2", "u3", "s3", "u4", "s4"):
        assert f"/{secret}/" not in blob
    assert db.jobs["job-teste"]["status"] == "done"


def test_run_link_check_abortar():
    items = [_item(i, f"Canal {i}", [f"http://boa.com/live/u/p/{i}.ts"])
             for i in range(30)]
    db = FakeDB()
    ABORT_REQUESTS.add("job-abort")
    try:
        summary = run_link_check(db, FakeTarget(items), "channel", "",
                                 "job-abort", probe=_probe_por_dominio,
                                 workers=2)
    finally:
        ABORT_REQUESTS.discard("job-abort")
    assert summary["status"] == "aborted"
    assert summary["processed"] < 30
