"""Jogos do dia: escolha dos servidores onde os jogos vão rodar.

O XUI pode ter só a máquina principal ou também balanceamentos; o
cliente marca em quais servidores as cópias dos jogos são registradas
em streams_servers (sempre ON DEMAND). Sem escolha salva, ou com
escolha que não existe mais, vale o servidor principal.
"""
from types import SimpleNamespace

from app.panel import jogos, xui

STREAM_COLS = ["id", "type", "category_id", "stream_display_name",
               "stream_source", "stream_icon", "notes", "order", "added",
               "custom_sid", "uuid", "updated"]
SERVER_COLS = ["server_stream_id", "stream_id", "server_id", "pid",
               "stream_status", "current_source", "on_demand",
               "ondemand_check", "stream_started", "stream_info"]
SERVERS = [
    {"id": 1, "server_name": "Main Server", "is_main": 1, "enabled": 1},
    {"id": 16, "server_name": "LB 1", "is_main": 0, "enabled": 1},
    {"id": 17, "server_name": "LB 2", "is_main": 0, "enabled": 0},
]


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
        s = " ".join(sql.split())
        self._rows, self._one = [], None
        if s.startswith("SELECT id, server_name, is_main, enabled FROM servers"):
            self._rows = list(SERVERS)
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
                              "stream_source": '["http://fonte/canal"]'})
        elif s.startswith("INSERT INTO streams("):
            self.lastrowid = 900001
        elif s.startswith("SELECT * FROM streams_servers WHERE stream_id"):
            # Original só no principal, sem on demand.
            self._rows = [
                {"server_stream_id": 11, "stream_id": params[0],
                 "server_id": 1, "pid": 123, "stream_status": 1,
                 "current_source": 0, "on_demand": 0, "ondemand_check": 1,
                 "stream_started": 999, "stream_info": "{}"},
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


def _apply(monkeypatch, server_ids="keep"):
    fake = FakeConn()
    monkeypatch.setattr(xui, "connect", lambda cfg, password: fake)
    monkeypatch.setattr(
        jogos, "jogos_preview",
        lambda target, sports=None, server_ids=None, **kw: {
            "date": "2026-12-12", "sports": ["futebol"],
            "games": [{"channel_id": 555, "display_name": "14:20 - A x B",
                       "start": 1797109800}],
        })
    target = SimpleNamespace(cfg={}, password="x")
    kwargs = {} if server_ids == "keep" else {"server_ids": server_ids}
    result = jogos.jogos_apply(target, "CANAIS", **kwargs)
    return fake, result


def test_listar_servidores_do_xui():
    fake = FakeConn()
    target = SimpleNamespace(_conn=lambda: fake, _release=lambda c: None)
    servers = jogos.jogos_servers(target)
    assert servers == [
        {"id": 1, "name": "Main Server", "is_main": True, "enabled": True},
        {"id": 16, "name": "LB 1", "is_main": False, "enabled": True},
        {"id": 17, "name": "LB 2", "is_main": False, "enabled": False},
    ]


def test_clean_server_ids():
    assert jogos.clean_server_ids([16, "1", 16, 0, -3, "x", None]) == [16, 1]
    assert jogos.clean_server_ids(None) == []
    assert jogos.clean_server_ids("16") == []


def test_sem_escolha_salva_usa_principal(monkeypatch):
    fake, result = _apply(monkeypatch)
    assert [r["server_id"] for r in fake.server_inserts] == [1]
    assert [s["id"] for s in result["servers"]] == [1]
    assert fake.server_inserts[0]["on_demand"] == 1


def test_escolha_balanceamento(monkeypatch):
    fake, result = _apply(monkeypatch, server_ids=[16])
    # Só no balanceamento escolhido, mesmo o original estando no
    # principal; continua ON DEMAND e com estado zerado.
    assert [r["server_id"] for r in fake.server_inserts] == [16]
    assert [s["name"] for s in result["servers"]] == ["LB 1"]
    row = fake.server_inserts[0]
    assert row["on_demand"] == 1
    assert row["stream_status"] == 0
    assert row["pid"] is None


def test_escolha_varios_servidores(monkeypatch):
    fake, result = _apply(monkeypatch, server_ids=[1, 16])
    assert [r["server_id"] for r in fake.server_inserts] == [1, 16]
    assert all(r["on_demand"] == 1 for r in fake.server_inserts)
    assert [s["id"] for s in result["servers"]] == [1, 16]


def test_servidor_salvo_inexistente_cai_no_principal(monkeypatch):
    fake, result = _apply(monkeypatch, server_ids=[999])
    assert [r["server_id"] for r in fake.server_inserts] == [1]
    assert [s["id"] for s in result["servers"]] == [1]


def test_servidor_valido_com_inexistente_usa_o_valido(monkeypatch):
    fake, _ = _apply(monkeypatch, server_ids=[999, 16])
    assert [r["server_id"] for r in fake.server_inserts] == [16]


def test_config_salva_e_preserva_servidores(monkeypatch):
    from app import panel_api

    store = {}
    monkeypatch.setattr(panel_api, "db", SimpleNamespace(
        get_setting=lambda key: store.get(key),
        set_setting=lambda key, value: store.__setitem__(key, value)))

    # Configuração antiga, sem servidores: lista vazia (= principal).
    assert panel_api._jogos_config()["servers"] == []

    cfg = panel_api._jogos_save_cfg("CANAIS", "", ["futebol"],
                                    servers=[16, "1", 16])
    assert cfg["servers"] == [16, 1]
    assert panel_api._jogos_config()["servers"] == [16, 1]

    # Salvar sem informar servidores (aplicação manual/automático)
    # preserva a escolha.
    cfg = panel_api._jogos_save_cfg("CANAIS", "", ["futebol"])
    assert cfg["servers"] == [16, 1]
