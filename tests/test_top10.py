"""Categoria automática Top 10 (sincronia Filmes/Séries).

Cobre: ranking só com quem já existe no catálogo (casamento pelo
TMDB id, sem chute de nome), sem duplicar item (segunda categoria
no array category_id, original preservada em primeiro), adulto
fora (categoria adulta e título adulto do TMDB), ordem do ranking
(coluna de ordem quando existe, com restauração da anterior),
ligar/desligar independente por tipo, desligar esvazia sem apagar
filme/série, falha (sem chave TMDB no XUI, TMDB fora, nenhum
título do ranking no catálogo) mantém a categoria como estava,
atualização ao fim da sincronia manual e automática sem travar a
sincronia, isolamento entre painéis e 401 sem login. Nada aqui
toca XUI real: XUI falso em memória e TMDB injetado.
"""
import json
import secrets
import time
from datetime import timedelta

import pytest
from fastapi.testclient import TestClient

from app import models, panel_api, services
from app.main import app
from app.panel import tmdb as tmdb_mod
from app.panel import top10
from app.panel.m3u import M3UItem, M3UList
from app.panel.sync import category_value_preserving_extras
from app.panel.target import XuiTarget
from app.panel.tmdb import TmdbError
from app.tenant_db import TenantDB, utcnow_dt


# ---------------- XUI falso em memória ----------------
class FakeCursor:
    def __init__(self, conn):
        self.conn = conn
        self.rowcount = 0
        self.lastrowid = None
        self._rows = []

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def execute(self, sql, args=None):
        self.conn.queries.append((sql, args))
        s = " ".join(sql.split())
        args = args or ()
        if s.startswith("SHOW COLUMNS FROM"):
            table = s.rsplit(" ", 1)[-1]
            self._rows = [{"Field": f}
                          for f in self.conn.columns.get(table, [])]
        elif "FROM settings" in s:
            self._rows = ([{"tmdb_api_key": self.conn.tmdb_key,
                            "tmdb_language": "pt-BR"}]
                          if self.conn.tmdb_key is not None else [])
        elif "FROM streams_categories" in s and "is_adult=1" in s:
            self._rows = [{"id": c["id"]}
                          for c in self.conn.categories
                          if c["is_adult"]]
        elif "FROM streams_categories" in s:
            self._rows = [dict(c) for c in self.conn.categories
                          if c["category_type"] == args[0]]
        elif s.startswith("INSERT INTO streams_categories"):
            new_id = max([c["id"] for c in self.conn.categories],
                         default=0) + 1
            self.conn.categories.append({
                "id": new_id, "category_type": args[0],
                "category_name": args[1], "parent_id": 0,
                "cat_order": 0, "is_adult": 0})
            self.lastrowid = new_id
            self._rows = []
        elif "FROM streams_series" in s:
            self._rows = [{
                "id": r["id"], "name": r["title"],
                "tmdb_id": r.get("tmdb_id"),
                "category_id": r.get("category_id"),
                "item_order": r.get("order")}
                for r in self.conn.series if r["id"] > args[0]]
        elif "FROM streams" in s:
            self._rows = [{
                "id": r["id"], "name": r["stream_display_name"],
                "tmdb_id": r.get("tmdb_id"),
                "category_id": r.get("category_id"),
                "item_order": r.get("order")}
                for r in self.conn.streams
                if r["type"] == 2 and r["id"] > args[0]]
        else:
            raise AssertionError(f"SQL não simulado: {s}")
        self.rowcount = len(self._rows)

    def executemany(self, sql, pairs):
        self.conn.queries.append((sql, list(pairs)))
        s = " ".join(sql.split())
        table = s.split(" ")[1]
        rows = (self.conn.streams if table == "streams"
                else self.conn.series)
        by_id = {r["id"]: r for r in rows}
        for pair in pairs:
            if "`order`" in s:
                cat_value, order, item_id = pair
                by_id[item_id]["order"] = order
            else:
                cat_value, item_id = pair
            by_id[item_id]["category_id"] = cat_value
        self.rowcount = len(pairs)

    def fetchall(self):
        return self._rows

    def fetchone(self):
        return self._rows[0] if self._rows else None


class FakeConn:
    """Banco XUI simulado: categorias, filmes (streams type 2),
    séries (streams_series) e a chave TMDB das settings."""

    def __init__(self, tmdb_key="chave-tmdb-do-xui"):
        self.tmdb_key = tmdb_key
        self.queries = []
        self.committed = 0
        self.categories = [
            {"id": 10, "category_type": "movie",
             "category_name": "FILMES | AÇÃO", "cat_order": 10,
             "is_adult": 0},
            {"id": 20, "category_type": "series",
             "category_name": "SÉRIES | DRAMA", "cat_order": 10,
             "is_adult": 0},
            {"id": 99, "category_type": "movie",
             "category_name": "ADULTOS", "cat_order": 20,
             "is_adult": 1},
        ]
        self.streams = []
        self.series = []
        self.columns = {
            "streams": ["id", "type", "category_id", "order"],
            "streams_series": ["id", "title", "category_id",
                               "order"],
        }

    def cursor(self):
        return FakeCursor(self)

    def get_autocommit(self):
        return False

    def commit(self):
        self.committed += 1

    def close(self):
        pass

    def add_movie(self, item_id, name, tmdb_id, category_id="[10]",
                  order=500):
        self.streams.append({
            "id": item_id, "type": 2,
            "stream_display_name": name, "tmdb_id": tmdb_id,
            "category_id": category_id, "order": order})

    def add_series(self, item_id, title, tmdb_id,
                   category_id="[20]", order=500):
        self.series.append({
            "id": item_id, "title": title, "tmdb_id": tmdb_id,
            "category_id": category_id, "order": order})


def _target(conn):
    t = XuiTarget({"host": "x", "database": "xui"}, "segredo")
    t._conn = lambda: conn
    return t


class FakeSettingsDB:
    def __init__(self):
        self.settings = {}

    def get_setting(self, key, default=None):
        return self.settings.get(key, default)

    def set_setting(self, key, value):
        self.settings[key] = value


def _enable(db, kind):
    cfg = top10.load_config(db)
    cfg[kind]["enabled"] = True
    top10.save_config(db, cfg)


def _trending(*tmdb_ids):
    return [{"tmdb_id": str(i), "title": f"Título {i}",
             "popularity": 100 - n}
            for n, i in enumerate(tmdb_ids)]


def _members(conn, rows, category_id):
    return [r["id"] for r in rows
            if category_id in top10.parse_category_ids(
                r["category_id"])]


# ---------------- cruzamento ranking x catálogo ----------------
def test_ranking_so_existentes_na_ordem_sem_duplicar():
    catalog = [
        {"id": 1, "name": "Filme A", "tmdb_id": 100,
         "adult": False},
        {"id": 2, "name": "Filme B", "tmdb_id": "200",
         "adult": False},
        {"id": 3, "name": "Filme B 4K", "tmdb_id": 200,
         "adult": False},
        {"id": 4, "name": "Sem TMDB", "tmdb_id": None,
         "adult": False},
        {"id": 5, "name": "Adulto", "tmdb_id": 300,
         "adult": True},
        {"id": 6, "name": "Filme C", "tmdb_id": 0,
         "adult": False},
    ]
    trending = _trending(999, 200, 300, 100, 200) + [
        {"tmdb_id": "100", "title": "Adulto TMDB",
         "adult": True}]
    ranked = top10.rank_existing(catalog, trending)
    # 999 não existe (não cria), 300 é adulto, repetido não entra
    # duas vezes e a variante 4K perde para a versão comum.
    assert [it["id"] for it in ranked] == [2, 1]


def test_ranking_limita_a_dez():
    catalog = [{"id": i, "name": f"F{i}", "tmdb_id": i,
                "adult": False} for i in range(1, 30)]
    ranked = top10.rank_existing(catalog, _trending(*range(1, 30)))
    assert [it["id"] for it in ranked] == list(range(1, 11))


def test_plano_preserva_original_e_restaura_ordem():
    items = [
        {"id": 1, "category_ids": [10], "order": 500},
        {"id": 2, "category_ids": [10, 900], "order": 2},
        {"id": 3, "category_ids": [10, 900], "order": 1},
        {"id": 4, "category_ids": [10], "order": 700},
    ]
    plan = top10.plan_updates(items, 900, [1, 3],
                              prev_orders={2: 640, 3: 610})
    by_id = {u["id"]: u for u in plan["updates"]}
    # 1 entra como segunda categoria, posição 1 do ranking.
    assert by_id[1] == {"id": 1, "category_ids": [10, 900],
                        "order": 1}
    # 2 sai (inclusive se foi colocado à mão) e a ordem anterior
    # volta; a categoria original fica.
    assert by_id[2] == {"id": 2, "category_ids": [10],
                        "order": 640}
    # 3 fica, só muda a posição para 2.
    assert by_id[3] == {"id": 3, "category_ids": [10, 900],
                        "order": 2}
    # 4 não muda: não entra no plano.
    assert 4 not in by_id
    assert (plan["added"], plan["removed"], plan["kept"]) == (1, 1, 1)


def test_parse_e_formato_category_id():
    assert top10.parse_category_ids("[437, 900]") == [437, 900]
    assert top10.parse_category_ids("437") == [437]
    assert top10.parse_category_ids("") == []
    assert top10.parse_category_ids(None) == []
    assert top10.format_category_ids([437, 900]) == "[437, 900]"


def test_correcao_da_sincronia_preserva_categoria_extra():
    # Já está na categoria certa + Top 10: correção não mexe.
    assert category_value_preserving_extras("[10, 900]", 10) == \
        ("[10, 900]", False)
    # Categoria principal errada: corrige e mantém o Top 10.
    assert category_value_preserving_extras("[55, 900]", 10) == \
        ("[10, 900]", True)
    # Sem categoria / formato puro: entra no formato do XUI.
    assert category_value_preserving_extras("", 10) == ("[10]", True)
    assert category_value_preserving_extras("10", 10) == ("10", False)


def test_tmdb_trending_caminhos_e_adulto_fora(monkeypatch):
    calls = []

    def fake_get(api_key, path, params=None, language="pt-BR",
                 timeout=10):
        calls.append((api_key, path, params))
        return {"results": [
            {"id": 1, "title": "Filme", "popularity": 9},
            {"id": 2, "title": "Adulto", "adult": True},
            {"id": 3, "name": "Série", "popularity": 5},
        ]}

    monkeypatch.setattr(tmdb_mod, "_get_json", fake_get)
    out = tmdb_mod.tmdb_trending("chave", "movie", page=2)
    assert [o["tmdb_id"] for o in out] == ["1", "3"]
    assert calls[0][1] == "/trending/movie/week"
    assert calls[0][2] == {"page": 2}
    tmdb_mod.tmdb_trending("chave", "series")
    assert calls[1][1] == "/trending/tv/week"


# ---------------- montar / atualizar / desligar no XUI ----------------
def _conn_com_catalogo():
    conn = FakeConn()
    for i in range(1, 16):
        conn.add_movie(i, f"Filme {i}", 1000 + i, order=500 + i)
    conn.add_movie(50, "Filme Adulto", 2000, category_id="[99]")
    conn.add_movie(51, "Filme Sem TMDB", None)
    conn.add_series(1, "Série 1", 3001, order=800)
    conn.add_series(2, "Série 2", 3002, order=801)
    return conn


def test_refresh_filmes_cria_categoria_sem_duplicar():
    conn = _conn_com_catalogo()
    db = FakeSettingsDB()
    _enable(db, "movie")
    # Ranking: 3 fora do catálogo, o adulto e 12 do catálogo.
    ids = [7777, 2000] + [1000 + i for i in range(3, 15)]
    result = top10.refresh(
        db, _target(conn), "movie",
        trending_fn=lambda page: _trending(*ids) if page == 1
        else [])
    assert result["status"] == "done"
    cat = [c for c in conn.categories
           if c["category_name"] == "Top 10 Filmes"]
    assert len(cat) == 1
    assert cat[0]["category_type"] == "movie"
    assert cat[0]["is_adult"] == 0
    cat_id = cat[0]["id"]
    # Só os 10 primeiros do ranking que existem, na ordem dele
    # (coluna de ordem = posição), adulto e sem-TMDB fora.
    members = _members(conn, conn.streams, cat_id)
    assert sorted(members) == list(range(3, 13))
    by_order = sorted((r for r in conn.streams
                       if r["id"] in members),
                      key=lambda r: r["order"])
    assert [r["id"] for r in by_order] == list(range(3, 13))
    # Nada duplicado: mesmo nº de filmes, categoria original em
    # primeiro e Top 10 como segunda, no formato '[id, id]'.
    assert len(conn.streams) == 17
    filme3 = next(r for r in conn.streams if r["id"] == 3)
    assert filme3["category_id"] == f"[10, {cat_id}]"
    assert 50 not in members and 51 not in members
    # Configuração do painel guarda ranking/categoria, nunca a
    # chave do TMDB (lida do XUI na hora).
    cfg = top10.load_config(db)
    assert cfg["movie"]["category_id"] == cat_id
    assert [it["id"] for it in cfg["movie"]["last_items"]] == \
        list(range(3, 13))
    assert "chave-tmdb-do-xui" not in json.dumps(db.settings)
    # Séries não foram tocadas nem ligadas.
    assert cfg["series"]["enabled"] is False
    assert all(c["category_name"] != "Top 10 Séries"
               for c in conn.categories)
    assert all(r["category_id"] == "[20]" for r in conn.series)


def test_refresh_series_formato_e_independencia():
    conn = _conn_com_catalogo()
    db = FakeSettingsDB()
    _enable(db, "series")
    result = top10.refresh(
        db, _target(conn), "series",
        trending_fn=lambda page: _trending(3002, 3001)
        if page == 1 else [])
    assert result["category_name"] == "Top 10 Séries"
    cat = next(c for c in conn.categories
               if c["category_name"] == "Top 10 Séries")
    assert cat["category_type"] == "series"
    # streams_series referencia categoria no mesmo formato
    # '[original, top10]' dos filmes; episódio não é tocado aqui.
    assert conn.series[1]["category_id"] == f"[20, {cat['id']}]"
    assert conn.series[1]["order"] == 1
    assert conn.series[0]["order"] == 2
    # Filmes intactos e desligados.
    assert top10.load_config(db)["movie"]["enabled"] is False
    assert all(c["category_name"] != "Top 10 Filmes"
               for c in conn.categories)


def test_refresh_pagina_ate_achar_dez_existentes():
    conn = _conn_com_catalogo()
    db = FakeSettingsDB()
    _enable(db, "movie")
    pages = []

    def fetch(page):
        pages.append(page)
        if page == 1:
            return _trending(*range(9000, 9020))
        return _trending(*[1000 + i for i in range(1, 13)])

    result = top10.refresh(db, _target(conn), "movie",
                           trending_fn=fetch)
    assert pages == [1, 2]
    assert len(result["items"]) == 10


def test_desligar_esvazia_sem_apagar_e_restaura_ordem():
    conn = _conn_com_catalogo()
    db = FakeSettingsDB()
    _enable(db, "movie")
    top10.refresh(db, _target(conn), "movie",
                  trending_fn=lambda page: _trending(1001, 1002)
                  if page == 1 else [])
    cat_id = top10.load_config(db)["movie"]["category_id"]
    assert _members(conn, conn.streams, cat_id) == [1, 2]
    cfg = top10.load_config(db)
    cfg["movie"]["enabled"] = False
    top10.save_config(db, cfg)
    result = top10.clear(db, _target(conn), "movie")
    assert result["removed"] == 2
    # Categoria continua existindo, vazia; nenhum filme apagado;
    # categoria original e ordem anterior restauradas.
    assert any(c["id"] == cat_id for c in conn.categories)
    assert _members(conn, conn.streams, cat_id) == []
    assert len(conn.streams) == 17
    filme1 = next(r for r in conn.streams if r["id"] == 1)
    assert filme1["category_id"] == "[10]"
    assert filme1["order"] == 501
    assert top10.load_config(db)["movie"]["last_items"] == []


def test_sem_coluna_de_ordem_categoria_existe_igual():
    conn = _conn_com_catalogo()
    conn.columns["streams"] = ["id", "type", "category_id"]
    db = FakeSettingsDB()
    _enable(db, "movie")
    result = top10.refresh(
        db, _target(conn), "movie",
        trending_fn=lambda page: _trending(1002, 1001)
        if page == 1 else [])
    assert result["order_supported"] is False
    cat_id = result["category_id"]
    assert sorted(_members(conn, conn.streams, cat_id)) == [1, 2]
    # Ordem dos itens não foi inventada/alterada.
    assert next(r for r in conn.streams
                if r["id"] == 1)["order"] == 501


def test_falhas_mantem_categoria_como_estava():
    conn = _conn_com_catalogo()
    db = FakeSettingsDB()
    _enable(db, "movie")
    top10.refresh(db, _target(conn), "movie",
                  trending_fn=lambda page: _trending(1001)
                  if page == 1 else [])
    cat_id = top10.load_config(db)["movie"]["category_id"]
    antes = [dict(r) for r in conn.streams]

    # TMDB fora do ar.
    def fora(page):
        raise TmdbError("TMDB respondeu com erro (503).",
                        status=503)

    with pytest.raises(top10.Top10Error, match="não respondeu"):
        top10.refresh(db, _target(conn), "movie",
                      trending_fn=fora)
    assert conn.streams == antes

    # Nenhum título do ranking existe no catálogo.
    with pytest.raises(top10.Top10Error, match="Nenhum"):
        top10.refresh(db, _target(conn), "movie",
                      trending_fn=lambda page: _trending(424242)
                      if page == 1 else [])
    assert conn.streams == antes
    assert _members(conn, conn.streams, cat_id) == [1]

    # Sem chave TMDB configurada no XUI: nem cria categoria nova
    # num catálogo limpo, e explica onde configurar.
    conn2 = _conn_com_catalogo()
    conn2.tmdb_key = ""
    db2 = FakeSettingsDB()
    _enable(db2, "movie")
    with pytest.raises(top10.Top10Error, match="chave do TMDB"):
        top10.refresh(db2, _target(conn2), "movie",
                      trending_fn=lambda page: _trending(1001))
    assert all(c["category_name"] != "Top 10 Filmes"
               for c in conn2.categories)


def test_refresh_desligado_nao_mexe_em_nada():
    conn = _conn_com_catalogo()
    db = FakeSettingsDB()
    result = top10.refresh(
        db, _target(conn), "movie",
        trending_fn=lambda page: _trending(1001))
    assert result["status"] == "skipped"
    assert all(c["category_name"] != "Top 10 Filmes"
               for c in conn.categories)


def test_categoria_existente_reaproveitada_sem_duplicar():
    conn = _conn_com_catalogo()
    conn.categories.append({
        "id": 900, "category_type": "movie",
        "category_name": "top 10 filmes", "cat_order": 0,
        "is_adult": 0})
    # Item colocado à mão na categoria: sai na atualização.
    conn.streams[14]["category_id"] = "[10, 900]"
    db = FakeSettingsDB()
    _enable(db, "movie")
    result = top10.refresh(
        db, _target(conn), "movie",
        trending_fn=lambda page: _trending(1001)
        if page == 1 else [])
    assert result["category_id"] == 900
    assert len([c for c in conn.categories
                if c["category_type"] == "movie"]) == 3
    assert _members(conn, conn.streams, 900) == [1]


# ---------------- endpoints: isolamento + 401 ----------------
def _host(code):
    return {"X-Alpsync-Host": f"{code}.alpsync.xyz"}


def _make_panel(code):
    data = services.create_standalone_panel(
        "admin", None, code, utcnow_dt() + timedelta(days=30))
    client = TestClient(app)
    r = client.post("/api/auth/login", headers=_host(code), json={
        "username": "admin",
        "password": data["panel_temp_password"]})
    assert r.status_code == 200, r.text
    return data["panel"], client


def test_endpoints_isolamento_ligar_desligar_e_401(monkeypatch):
    models.init_db()
    code_a = "top10-a-" + secrets.token_hex(3)
    code_b = "top10-b-" + secrets.token_hex(3)
    panel_a, ca = _make_panel(code_a)
    panel_b, cb = _make_panel(code_b)

    # Sem login: 401 nos três endpoints do Top 10.
    anon = TestClient(app)
    for method, path in [
            ("GET", "/api/sync/top10?kind=movie"),
            ("POST", "/api/sync/top10/config"),
            ("POST", "/api/sync/top10/start")]:
        r = anon.request(method, path, headers=_host(code_a),
                         json={"kind": "movie"})
        assert r.status_code == 401, (method, path, r.status_code)

    # Job em segundo plano capturado (o trabalho em si é testado
    # com o XUI falso acima); aqui vale a configuração.
    started = []
    monkeypatch.setattr(
        panel_api, "_start_top10_job",
        lambda kind, mode="refresh", automatic=False:
        started.append((kind, mode, automatic)) or "job-top10")

    # Tipo inválido não salva nada.
    r = ca.post("/api/sync/top10/config", headers=_host(code_a),
                json={"kind": "channel", "enabled": True})
    assert r.status_code == 400

    # Ligar filmes no A: só filmes, job de montar disparado.
    r = ca.post("/api/sync/top10/config", headers=_host(code_a),
                json={"kind": "movie", "enabled": True})
    assert r.status_code == 200, r.text
    assert r.json()["config"]["enabled"] is True
    assert r.json()["config"]["category_name"] == "Top 10 Filmes"
    assert started == [("movie", "refresh", True)]
    st = ca.get("/api/sync/top10?kind=series",
                headers=_host(code_a)).json()
    assert st["config"]["enabled"] is False
    assert st["config"]["category_name"] == "Top 10 Séries"

    # Painel B não vê nada do A (isolamento absoluto).
    st_b = cb.get("/api/sync/top10?kind=movie",
                  headers=_host(code_b)).json()
    assert st_b["config"]["enabled"] is False
    assert TenantDB(panel_b["id"]).get_setting(
        top10.SETTING_KEY) is None
    # Atualizar agora desligado no B: recusado com explicação.
    r = cb.post("/api/sync/top10/start", headers=_host(code_b),
                json={"kind": "movie"})
    assert r.status_code == 400
    assert "Ligue o Top 10" in r.json()["detail"]

    # Desligar filmes no A dispara o esvaziamento, sem tocar em
    # séries nem no painel B.
    r = ca.post("/api/sync/top10/config", headers=_host(code_a),
                json={"kind": "movie", "enabled": False})
    assert r.status_code == 200, r.text
    assert started[-1] == ("movie", "clear", True)
    cfg_a = top10.load_config(TenantDB(panel_a["id"]))
    assert cfg_a["movie"]["enabled"] is False
    assert cfg_a["series"]["enabled"] is False


def test_job_top10_em_segundo_plano_com_xui_falso(monkeypatch):
    # _start_top10_job de verdade: monta a categoria no XUI
    # (falso) daquele painel e registra o resultado no job.
    models.init_db()
    code = "top10-job-" + secrets.token_hex(3)
    panel, _client = _make_panel(code)
    db = TenantDB(panel["id"])
    _enable(db, "movie")
    conn = _conn_com_catalogo()
    monkeypatch.setattr(panel_api, "db", db)
    monkeypatch.setattr(panel_api, "get_target",
                        lambda: (_target(conn), "xui"))
    monkeypatch.setattr(
        top10, "tmdb_trending",
        lambda api_key, kind, page=1, language="pt-BR":
        _trending(1002, 1001) if page == 1 else [])
    from app.tenant_db import CURRENT_PANEL_ID
    token = CURRENT_PANEL_ID.set(panel["id"])
    try:
        job_id = panel_api._start_top10_job("movie", "refresh")
        assert job_id
        end = time.time() + 10
        job = None
        while time.time() < end:
            job = db.get_job(job_id)
            if job and job["status"] in ("done", "error"):
                break
            time.sleep(0.05)
    finally:
        CURRENT_PANEL_ID.reset(token)
    assert job["status"] == "done", job
    summary = json.loads(job["summary"])
    assert [it["id"] for it in summary["items"]] == [2, 1]
    cat_id = top10.load_config(db)["movie"]["category_id"]
    assert sorted(_members(conn, conn.streams, cat_id)) == [1, 2]


# ---------------- atualização ao fim da sincronia ----------------
class FakePanelDB:
    def __init__(self):
        self.settings = {}
        self.logs = []
        self.jobs = {}
        self.snapshots = []

    def get_setting(self, key, default=None):
        return self.settings.get(key, default)

    def set_setting(self, key, value):
        self.settings[key] = value

    def log(self, message, level="info", job_id=None):
        self.logs.append((level, message, job_id))

    def save_job(self, job_id, kind, bouquet, status, summary):
        self.jobs[job_id] = (kind, bouquet, status, dict(summary))

    def get_job(self, job_id):
        job = self.jobs.get(job_id)
        if not job:
            return None
        return {"id": job_id, "kind": job[0], "status": job[2],
                "started_at": "2026-12-14T03:00:00"}

    def running_job(self, kind):
        return None

    def running_jobs(self):
        return []

    def latest_jobs(self, limit=50):
        return []

    def latest_snapshot(self):
        return self.snapshots[-1] if self.snapshots else None

    def save_snapshot(self, url, counts, items):
        self.snapshots.append({"url": url, "counts": counts,
                               "items_json": "[]", "items": items})


def _sync_com_top10(monkeypatch, *, enabled, automatic,
                    status="done", starter=None):
    db = FakePanelDB()
    if enabled:
        _enable(db, "movie")
    monkeypatch.setattr(panel_api, "db", db)
    finished = []
    monkeypatch.setattr(panel_api.telegram_bot, "notify_panel",
                        lambda *a, **k: finished.append(1))
    monkeypatch.setattr(panel_api, "get_target",
                        lambda: (object(), "xui"))
    monkeypatch.setattr(panel_api, "_wait_heavy_clear",
                        lambda **kw: True)
    monkeypatch.setattr(
        panel_api, "fetch_m3u",
        lambda url: M3UList([M3UItem(
            name="Filme 1", url="http://x/movie/1.mp4",
            group="Filmes", kind="movie")]))
    calls = []

    def fake_run_sync(db_, tgt, lst, kind, bouquet, **kw):
        summary = {"job_id": kw["job_id"], "kind": kind,
                   "status": status, "inserted": 0, "updated": 0,
                   "skipped": 1}
        db_.save_job(kw["job_id"], kind, bouquet, status, summary)
        return summary

    monkeypatch.setattr(panel_api, "run_sync", fake_run_sync)
    monkeypatch.setattr(
        panel_api, "_start_top10_job",
        starter or (lambda kind, mode="refresh", automatic=False:
                    calls.append((kind, mode, automatic))
                    or "job-top10"))
    job_id = panel_api._start_sync_job(
        "movie", "FILMES", {}, None, source="m3u",
        url="http://prov/lista.m3u", automatic=automatic)
    # O aviso ao Telegram é a última coisa do worker da
    # sincronia (depois do disparo do Top 10): esperar por ele
    # garante que o disparo já aconteceu ou não vai acontecer.
    end = time.time() + 10
    while time.time() < end and not finished:
        time.sleep(0.02)
    assert finished, "worker da sincronia não terminou"
    return db, job_id, calls


def test_top10_atualiza_apos_sincronia_manual_e_automatica(
        monkeypatch):
    for automatic in (False, True):
        _db, _job, calls = _sync_com_top10(
            monkeypatch, enabled=True, automatic=automatic)
        assert calls == [("movie", "refresh", True)]


def test_top10_desligado_ou_erro_nao_dispara(monkeypatch):
    _db, _job, calls = _sync_com_top10(
        monkeypatch, enabled=False, automatic=False)
    assert calls == []
    # Erro de download/catálogo: categoria fica como estava, sem
    # remontagem (status error não dispara).
    _db, _job, calls = _sync_com_top10(
        monkeypatch, enabled=True, automatic=False,
        status="error")
    assert calls == []


def test_falha_ao_disparar_top10_nao_quebra_sincronia(monkeypatch):
    def starter(kind, mode="refresh", automatic=False):
        raise RuntimeError("falha simulada")

    db, job_id, _calls = _sync_com_top10(
        monkeypatch, enabled=True, automatic=False,
        starter=starter)
    assert db.jobs[job_id][2] == "done"
    msgs = " ".join(m for _, m, _ in db.logs)
    assert "A sincronia não foi afetada" in msgs
