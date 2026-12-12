"""Fonte externa de EPG: só a importação de guia no XUI.

Grade BrazilTVEPG (XMLTV) com cache central. A importação cadastra
as fontes "AlpSync EPG 1" e "AlpSync EPG 2" com o link na source
(o XUI atualiza no cron dele) e nunca toca na fonte que o cliente
já tem. Jogos do dia e Canal de jogos não usam mais esta fonte
(100% API de jogos desde 2026-12-12; ver tests/test_fut_api.py).
"""
from datetime import datetime
from types import SimpleNamespace
from zoneinfo import ZoneInfo

from app import premiere_epg, services
from app.panel import target as target_mod, xui

TZ = ZoneInfo("America/Sao_Paulo")
DAY = datetime(2026, 12, 12, tzinfo=TZ).date()


def _ts(hh, mm=0):
    return int(datetime(2026, 12, 12, hh, mm, tzinfo=TZ).timestamp())


XML = b"""<?xml version="1.0" encoding="UTF-8"?>
<tv>
  <channel id="PREMIERE 2 HD"><display-name>PREMIERE 2 HD</display-name></channel>
  <channel id="PREMIERE CLUBES HD"><display-name>PREMIERE CLUBES HD</display-name></channel>
  <channel id="UNIVERSAL PREMIERE HD"><display-name>UNIVERSAL PREMIERE HD</display-name></channel>
  <channel id="ESPN 2"><display-name>ESPN 2</display-name></channel>
  <programme start="20261212160000 -0300" stop="20261212180000 -0300" channel="PREMIERE 2 HD">
    <title>Flamengo x Vasco - ao vivo</title><desc>Classico</desc>
  </programme>
  <programme start="20261212180000 -0300" stop="20261212200000 -0300" channel="PREMIERE 2 HD">
    <title>Com o PREMIERE da jogo!</title>
  </programme>
  <programme start="20261212160000 -0300" stop="20261212163000 -0300" channel="PREMIERE CLUBES HD">
    <title>Flamengo x Vasco</title>
  </programme>
  <programme start="20261212140000 -0300" stop="20261212160000 -0300" channel="ESPN 2">
    <title>Liverpool x Leeds United</title>
  </programme>
</tv>"""


def test_parse_xmltv_e_filtro_premiere():
    guide = premiere_epg.parse_xmltv_guide(XML)
    assert [c["id"] for c in guide["channels"]] == [
        "PREMIERE 2 HD", "PREMIERE CLUBES HD",
        "UNIVERSAL PREMIERE HD", "ESPN 2"]
    assert len(guide["programmes"]) == 4
    premiere = premiere_epg.premiere_from_guide(guide)
    # Clubes (reprise) fora; numerado entra com fuso convertido.
    assert [(p["number"], p["title"]) for p in premiere] == [
        (2, "Flamengo x Vasco - ao vivo"),
        (2, "Com o PREMIERE da jogo!")]
    assert premiere[0]["start"] == _ts(16)



def test_cache_e_falha_da_fonte(tmp_path, monkeypatch):
    monkeypatch.setattr(premiere_epg.config, "DATA_DIR", str(tmp_path))
    calls = []

    def fetcher(url):
        calls.append(url)
        return XML

    guide = premiere_epg.external_guide(now=1000, fetcher=fetcher)
    assert len(guide["programmes"]) == 4
    # Segunda chamada dentro do TTL usa o cache, sem baixar de novo.
    guide2 = premiere_epg.external_guide(now=2000, fetcher=fetcher)
    assert len(calls) == 1
    assert guide2["programmes"] == guide["programmes"]
    # Fonte fora do ar depois do TTL: devolve o cache, sem erro.
    def broken(url):
        raise OSError("fora do ar")
    guide3 = premiere_epg.external_guide(
        now=1000 + premiere_epg.CACHE_TTL_SECONDS + 1, fetcher=broken)
    assert len(guide3["programmes"]) == 4


def test_fonte_fora_sem_cache_devolve_vazio(tmp_path, monkeypatch):
    monkeypatch.setattr(premiere_epg.config, "DATA_DIR", str(tmp_path))

    def broken(url):
        raise OSError("fora do ar")
    assert premiere_epg.premiere_programmes(fetcher=broken) == []



class ImportCursor:
    """Fake do banco XUI para o cadastro das fontes EPG: devolve as
    linhas existentes de `epg` que casam com nome/source pedidos e
    registra tudo que foi executado."""

    def __init__(self, conn):
        self.conn = conn
        self._rows = []
        self.lastrowid = None
        self.rowcount = 0

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def execute(self, sql, params=None):
        s = " ".join(sql.split())
        self.conn.executed.append((s, params))
        self._rows = []
        self.rowcount = 0
        if s.startswith("SELECT id, epg_name, epg_file FROM epg"):
            wanted = set(params or ())
            self._rows = [dict(r) for r in self.conn.epg_rows
                          if r["epg_name"] in wanted
                          or r["epg_file"] in wanted]
        elif s.startswith("INSERT INTO epg("):
            self.conn.next_id += 1
            self.lastrowid = self.conn.next_id
        elif s.startswith("DELETE FROM epg_data"):
            self.rowcount = 100
        elif s.startswith("DELETE FROM epg_channels"):
            self.rowcount = 5

    def executemany(self, sql, rows):
        self.conn.executed.append((" ".join(sql.split()), list(rows)))

    def fetchall(self):
        return self._rows


class ImportConn:
    def __init__(self, epg_rows=()):
        # Fonte do cliente (id=1) sempre presente e intocável.
        self.epg_rows = [{"id": 1, "epg_name": "EPG",
                          "epg_file": "epgpainel.ddns.net"},
                         *epg_rows]
        self.next_id = 6
        self.executed = []
        self.committed = False

    def cursor(self):
        return ImportCursor(self)

    def commit(self):
        self.committed = True

    def rollback(self):
        pass

    def close(self):
        pass


def _guides():
    guide = premiere_epg.parse_xmltv_guide(XML)
    return [{"name": name, "source": url, **guide}
            for name, url in premiere_epg.NAMED_SOURCES]


def _import(monkeypatch, epg_rows=(), guides=None):
    fake = ImportConn(epg_rows=epg_rows)
    monkeypatch.setattr(xui, "connect", lambda cfg, password: fake)
    target = target_mod.XuiTarget({}, "x")
    result = target.epg_import_external(
        _guides() if guides is None else guides)
    return fake, result


def test_importacao_cadastra_duas_fontes_com_link(monkeypatch):
    fake, result = _import(monkeypatch)
    assert [s["source_name"] for s in result["sources"]] == [
        "AlpSync EPG 1", "AlpSync EPG 2"]
    assert all(s["created_source"] for s in result["sources"])
    assert result["channels_imported"] == 8
    assert result["programmes_imported"] == 8
    assert fake.committed
    inserts = [(s, p) for s, p in fake.executed
               if s.startswith("INSERT INTO epg(")]
    assert len(inserts) == 2
    # Nome + link na source, days_keep=7 e offset=0 no SQL.
    assert inserts[0][1][0] == "AlpSync EPG 1"
    assert inserts[0][1][1].endswith("/claro.xml")
    assert inserts[1][1][0] == "AlpSync EPG 2"
    assert inserts[1][1][1].endswith("/epg.xml")
    assert all("days_keep" in s and ",7," in s.replace(" ", "")
               for s, _ in inserts)
    # Só apaga canais/programas das nossas fontes (ids novos 7 e 8),
    # nunca da fonte do cliente (id=1).
    deletes = [(s, p) for s, p in fake.executed if s.startswith("DELETE")]
    assert deletes and all(p in ((7,), (8,)) for _, p in deletes)


def test_reimportacao_idempotente_nao_duplica(monkeypatch):
    rows = [
        {"id": 7, "epg_name": "AlpSync EPG 1",
         "epg_file": premiere_epg.SOURCES[0]},
        {"id": 8, "epg_name": "AlpSync EPG 2",
         "epg_file": premiere_epg.SOURCES[1]},
    ]
    fake, result = _import(monkeypatch, epg_rows=rows)
    assert [s["source_id"] for s in result["sources"]] == [7, 8]
    assert not any(s["created_source"] for s in result["sources"])
    assert result["removed_duplicates"] == 0
    sqls = [s for s, _ in fake.executed]
    assert not any(s.startswith("INSERT INTO epg(") for s in sqls)
    assert sum(s.startswith("UPDATE epg SET") for s in sqls) == 2
    assert result["channels_replaced"] == 10
    assert result["programmes_replaced"] == 200


def test_migracao_fonte_antiga_vira_alpsync_epg_1(monkeypatch):
    # A fonte "AlpSync EPG" criada pela importação anterior (a que o
    # Alan viu na tela de EPG's) vira AlpSync EPG 1, mesmo id.
    rows = [{"id": 7, "epg_name": "AlpSync EPG",
             "epg_file": premiere_epg.SOURCES[0]}]
    fake, result = _import(monkeypatch, epg_rows=rows)
    first, second = result["sources"]
    assert first["source_id"] == 7
    assert first["migrated_source"] is True
    assert first["created_source"] is False
    assert second["created_source"] is True
    updates = [(s, p) for s, p in fake.executed
               if s.startswith("UPDATE epg SET")]
    assert updates and updates[0][1][0] == "AlpSync EPG 1"
    assert updates[0][1][-1] == 7
    # Nenhuma terceira fonte órfã sobrando.
    assert result["removed_duplicates"] == 0
    assert not any(s.startswith("DELETE FROM epg WHERE")
                   for s, _ in fake.executed)


def test_fonte_antiga_com_alp1_existente_nao_deixa_orfa(monkeypatch):
    rows = [
        {"id": 7, "epg_name": "AlpSync EPG",
         "epg_file": premiere_epg.SOURCES[0]},
        {"id": 9, "epg_name": "AlpSync EPG 1",
         "epg_file": premiere_epg.SOURCES[0]},
        {"id": 10, "epg_name": "AlpSync EPG 2",
         "epg_file": premiere_epg.SOURCES[1]},
    ]
    fake, result = _import(monkeypatch, epg_rows=rows)
    assert [s["source_id"] for s in result["sources"]] == [9, 10]
    assert result["removed_duplicates"] == 1
    # Canais já aplicados na fonte antiga passam para a que ficou.
    assert any(s.startswith("UPDATE streams SET epg_id")
               and p == (9, 7) for s, p in fake.executed)
    assert any(s.startswith("DELETE FROM epg WHERE") and p == (7,)
               for s, p in fake.executed)
    # Fonte do cliente (id=1) intacta em todos os cenários.
    assert not any(p and 1 in p for s, p in fake.executed
                   if s.startswith(("DELETE", "UPDATE")))


def test_cadastro_sem_grade_confia_no_cron_do_xui(monkeypatch):
    # Download falhou aqui: cadastra as fontes com o link mesmo
    # assim (o XUI busca no cron dele), sem apagar dados existentes.
    guides = [{"name": n, "source": u, "channels": [], "programmes": []}
              for n, u in premiere_epg.NAMED_SOURCES]
    fake, result = _import(monkeypatch, guides=guides)
    assert all(s["created_source"] and not s["filled"]
               for s in result["sources"])
    assert result["channels_imported"] == 0
    assert not any(s.startswith("DELETE") for s, _ in fake.executed)


def test_importacao_palavras_reservadas_com_crase(monkeypatch):
    # Regressão: `offset` é palavra reservada no MariaDB; sem crase a
    # importação quebrava com erro 1064 no XUI real do Alan.
    scenarios = [(), ({"id": 7, "epg_name": "AlpSync EPG",
                        "epg_file": premiere_epg.SOURCES[0]},)]
    for rows in scenarios:
        fake, _ = _import(monkeypatch, epg_rows=rows)
        sqls = [s for s, _ in fake.executed]
        assert any("`offset`" in s for s in sqls)
        assert not any(" offset" in s.replace("`offset`", "")
                       for s in sqls)


def test_configuracao_liga_desliga_padrao_ligado():
    assert services.DEFAULT_PLAIN_SETTINGS["premiere_epg_enabled"] == "1"
    assert services.SETTINGS_SECTIONS["premiere_epg"] == {
        "premiere_epg_enabled"}
