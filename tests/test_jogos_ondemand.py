"""Jogos do dia: cópia de jogo nasce ON DEMAND em streams_servers.

Regressão: a cópia clonava a linha de streams_servers do canal
original sem forçar on_demand; cópia de canal que não era on demand
ficava STOPPED no XUI e não startava no clique do cliente.
"""
from types import SimpleNamespace

from app.panel import jogos, xui

STREAM_COLS = ["id", "type", "category_id", "stream_display_name",
               "stream_source", "stream_icon", "notes", "order", "added",
               "custom_sid", "uuid", "updated"]
SERVER_COLS = ["server_stream_id", "stream_id", "server_id", "pid",
               "stream_status", "current_source", "on_demand",
               "ondemand_check", "stream_started", "stream_info"]


class FakeCursor:
    def __init__(self, conn):
        self.conn = conn
        self.lastrowid = None
        self._rows = []
        self._one = None

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def execute(self, sql, params=None):
        self.conn.queries.append((sql, params))
        s = " ".join(sql.split())
        self._rows, self._one = [], None
        if s.startswith("SELECT id, server_name, is_main, enabled FROM servers"):
            self._rows = [
                {"id": 1, "server_name": "Main Server", "is_main": 1,
                 "enabled": 1},
                {"id": 16, "server_name": "LB 1", "is_main": 0,
                 "enabled": 1},
            ]
        elif s.startswith("SELECT id, bouquet_name"):
            self._one = {"id": 1, "bouquet_name": "CANAIS",
                         "bouquet_channels": "[]"}
        elif s.startswith("SELECT id FROM streams WHERE type=1 AND notes"):
            self._rows = []
        elif s.startswith("SELECT id, cat_order FROM streams_categories"):
            self._one = {"id": 622, "cat_order": 0}
        elif s == "SHOW COLUMNS FROM streams":
            self._rows = [{"Field": c} for c in STREAM_COLS]
        elif s == "SHOW COLUMNS FROM streams_servers":
            self._rows = [{"Field": c} for c in SERVER_COLS]
        elif "MAX(`order`)" in s:
            self._one = {"mx": 100}
        elif s.startswith("SELECT * FROM streams WHERE id"):
            self._one = {c: None for c in STREAM_COLS}
            self._one.update({"id": params[0], "type": 1,
                              "stream_display_name": "ESPN 4",
                              "stream_icon": "https://original.example/logo.png",
                              "stream_source": '["http://fonte/canal"]'})
        elif s.startswith("INSERT INTO streams("):
            cols = [c.strip("`") for c in
                    s[s.index("(") + 1:s.index(")")].split(",")]
            self.conn.stream_inserts.append(dict(zip(cols, params)))
            self.lastrowid = 900001
        elif s.startswith("SELECT * FROM streams_servers WHERE stream_id"):
            # Original em dois servidores: um on demand, outro não.
            self._rows = [
                {"server_stream_id": 11, "stream_id": params[0],
                 "server_id": 1, "pid": 123, "stream_status": 1,
                 "current_source": 0, "on_demand": 0, "ondemand_check": 1,
                 "stream_started": 999, "stream_info": "{}"},
                {"server_stream_id": 12, "stream_id": params[0],
                 "server_id": 16, "pid": None, "stream_status": 0,
                 "current_source": 0, "on_demand": 1, "ondemand_check": 0,
                 "stream_started": None, "stream_info": None},
            ]
        elif s.startswith("INSERT INTO streams_servers("):
            cols = [c.strip("`") for c in
                    s[s.index("(") + 1:s.index(")")].split(",")]
            self.conn.server_inserts.append(dict(zip(cols, params)))
        elif s.startswith("SELECT bouquet_channels FROM bouquets"):
            self._one = {"bouquet_channels": "[]"}
        elif s.startswith("UPDATE bouquets"):
            pass
        else:  # pragma: no cover - ajuda a diagnosticar query nova
            raise AssertionError(f"query inesperada no fake: {s}")

    def fetchone(self):
        return self._one

    def fetchall(self):
        return self._rows


class FakeConn:
    def __init__(self):
        self.queries = []
        self.stream_inserts = []
        self.server_inserts = []
        self.committed = False

    def cursor(self):
        return FakeCursor(self)

    def commit(self):
        self.committed = True

    def rollback(self):
        pass

    def close(self):
        pass


def test_copia_de_jogo_nasce_on_demand(monkeypatch):
    fake = FakeConn()
    monkeypatch.setattr(xui, "connect", lambda cfg, password: fake)
    monkeypatch.setattr(jogos, "jogos_preview",
                        lambda target, sports=None, server_ids=None, **kw: {
        "date": "2026-12-12", "sports": ["futebol"],
        "games": [{"channel_id": 555, "display_name": "14:20 - A x B",
                   "start": 1797109800}],
    })
    target = SimpleNamespace(cfg={}, password="x")
    # Escolhidos os dois servidores: um vínculo em cada um.
    result = jogos.jogos_apply(target, "CANAIS", server_ids=[1, 16])

    assert result["created"] == 1
    assert fake.committed
    # Um vínculo por servidor escolhido.
    assert [r["server_id"] for r in fake.server_inserts] == [1, 16]
    for row in fake.server_inserts:
        assert row["stream_id"] == 900001
        # O ponto da correção: on demand ligado mesmo herdando de
        # original com on_demand=0.
        assert row["on_demand"] == 1
        # Estado de execução continua zerado (starta no clique).
        assert row["stream_status"] == 0
        assert row["pid"] is None
        assert row["stream_started"] is None


def _apply_with_cover(monkeypatch, cover_url):
    fake = FakeConn()
    monkeypatch.setattr(xui, "connect", lambda cfg, password: fake)
    monkeypatch.setattr(jogos, "jogos_preview",
                        lambda target, sports=None, server_ids=None, **kw: {
        "date": "2026-12-12", "sports": ["futebol"],
        "games": [{"channel_id": 555, "display_name": "14:20 - A x B",
                   "start": 1797109800}],
    })
    jogos.jogos_apply(SimpleNamespace(cfg={}, password="x"), "CANAIS",
                      cover_url=cover_url, server_ids=[1])
    return fake.stream_inserts[0]["stream_icon"]


def test_capa_vazia_usa_capa_padrao_do_sistema(monkeypatch):
    assert _apply_with_cover(monkeypatch, "") == jogos.default_cover_url()
    assert _apply_with_cover(monkeypatch, "   ") == jogos.default_cover_url()


def test_capa_customizada_substitui_a_padrao(monkeypatch):
    custom = "https://cliente.example/minha-capa.png"
    assert _apply_with_cover(monkeypatch, custom) == custom
