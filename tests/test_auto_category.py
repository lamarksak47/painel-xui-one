"""Categorização automática por plataforma/gênero (sincronia
Filmes/Séries), alternativa ao mapeamento manual.

Cobre: plataforma e gênero vindos do TMDB (chave do XUI lida na
hora, nunca gravada), categoria de reserva sem chute, adulto
fora da automação (fluxo manual + buquê adulto), sem TMDB avisa
e segue pelo mapeamento manual, modo Padrão igual ao atual,
independência por tipo, Top 10 preservado como segunda
categoria, categorias sem duplicar e em ordem sensata, buquê
valendo, modo do zero, automática respeitando o modo salvo,
cache por painel, prévia, isolamento e 401 sem login. Nada aqui
toca XUI real: alvo falso em memória e TMDB injetado.
"""
import json
import secrets
from datetime import datetime, timedelta
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app import models, panel_api, scheduler, services
from app.main import app
from app.panel import auto_category as auto_cat
from app.panel import sync as sync_mod
from app.panel import tmdb as tmdb_mod
from app.panel.m3u import M3UItem, M3UList
from app.panel.normalize import normalize, normalize_category
from app.panel.sync import report_text, run_sync
from app.panel.tmdb import TmdbError
from app.tenant_db import TenantDB, utcnow_dt


# ---------------- alvo XUI falso em memória ----------------
class FakeDB:
    def __init__(self):
        self.settings = {}
        self.logs = []
        self.jobs = {}

    def get_setting(self, key, default=None):
        return self.settings.get(key, default)

    def set_setting(self, key, value):
        self.settings[key] = value

    def log(self, message, level="info", job_id=None):
        self.logs.append((level, message, job_id))

    def save_job(self, job_id, kind, bouquet, status, summary):
        self.jobs[job_id] = (kind, bouquet, status, dict(summary))


class FakeTarget:
    kind = "xui"

    def __init__(self, tmdb_key="chave-tmdb-do-xui"):
        self.tmdb_key = tmdb_key
        self.categories_list = []
        self.streams = []      # filmes
        self.episodes = []     # episódios de série
        self.series_rows = []  # streams_series
        self.bouquets = {}
        self.ensured = []
        self.wiped_order = None
        self._next_id = 1000

    def _nid(self):
        self._next_id += 1
        return self._next_id

    def enable_persistent(self):
        pass

    def close(self):
        pass

    def counts(self):
        return {"channel": 0, "movie": len(self.streams),
                "series": len(self.series_rows),
                "episodes": len(self.episodes)}

    def categories(self):
        return [dict(c) for c in self.categories_list]

    def add_category(self, cat_id, name, kind, is_adult=False,
                     cat_order=10):
        self.categories_list.append({
            "id": cat_id, "name": name, "kind": kind,
            "is_adult": is_adult, "cat_order": cat_order})
        return cat_id

    def ensure_category(self, name, kind, is_adult=False,
                        typed=False, cat_order=None):
        self.ensured.append((name, kind, is_adult, typed,
                             cat_order))
        for c in self.categories_list:
            if normalize_category(c["name"]) == \
                    normalize_category(name) \
                    and (not typed or c["kind"] == kind):
                if is_adult:
                    c["is_adult"] = True
                return c["id"]
        cat_id = self._nid()
        self.categories_list.append({
            "id": cat_id, "name": name, "kind": kind,
            "is_adult": bool(is_adult),
            "cat_order": int(cat_order or 0)})
        return cat_id

    def cat_by_name(self, name):
        for c in self.categories_list:
            if normalize_category(c["name"]) == \
                    normalize_category(name):
                return c
        return None

    def get_tmdb_key(self):
        return self.tmdb_key, "pt-BR"

    def top10_catalog(self, kind):
        from app.panel.top10 import parse_category_ids
        adult_ids = {c["id"] for c in self.categories_list
                     if c["is_adult"]}
        rows = self.streams if kind == "movie" else self.series_rows
        out = []
        for r in rows:
            cats = parse_category_ids(r.get("category_id"))
            out.append({
                "id": r["id"],
                "name": r.get("name") or r.get("title") or "",
                "tmdb_id": r.get("tmdb_id"),
                "category_ids": cats,
                "adult": any(c in adult_ids for c in cats)})
        return out

    def name_index(self, kind):
        return {normalize(r["name"]): {
            "id": r["id"], "source": list(r["source"])}
            for r in self.streams}

    def series_index(self):
        out = {}
        for r in self.episodes:
            out.setdefault(normalize(r["series"]), {})[
                (r["season"], r["episode"])] = {
                    "id": r["id"], "source": list(r["source"])}
        return out

    def insert(self, item):
        cat_id = item.category_id or self.ensure_category(
            item.group or "Sem categoria", item.kind)
        row = {"id": self._nid(), "name": item.name,
               "category_id": f"[{cat_id}]",
               "source": [item.url] if item.url else [],
               "tmdb_id": item.tmdb_id or None,
               "icon": item.tvg_logo or item.cover or "",
               "movie_properties": item.movie_properties or "",
               "direct_source": 1, "target_container": "mp4",
               "rating": item.rating or 0}
        self.streams.append(row)
        return row["id"]

    def insert_many(self, items):
        ids = []
        for item in items:
            cat_id = item.category_id or self.ensure_category(
                item.group or "Sem categoria", item.kind)
            row = {"id": self._nid(), "name": item.name,
                   "series": item.series, "season": item.season,
                   "episode": item.episode,
                   "category_id": str(cat_id),
                   "source": [item.url] if item.url else [],
                   "tmdb_id": None, "icon": item.tvg_logo or "",
                   "movie_properties": "", "direct_source": 1,
                   "target_container": "mp4", "rating": 0}
            self.episodes.append(row)
            ids.append(row["id"])
        return ids

    def update_source(self, item_id, links):
        for r in self.streams + self.episodes:
            if r["id"] == item_id:
                r["source"] = list(links)

    def update_many(self, pairs):
        for item_id, links in pairs:
            self.update_source(item_id, links)
        return len(pairs)

    def stream_details(self, kind):
        rows = self.streams if kind == "movie" else self.episodes
        out = {}
        for r in rows:
            out.setdefault(normalize(r["name"]), []).append({
                "id": r["id"], "category_id": r["category_id"],
                "direct_source": r["direct_source"],
                "target_container": r["target_container"],
                "tmdb_id": r["tmdb_id"], "icon": r["icon"],
                "movie_properties": r["movie_properties"],
                "rating": r["rating"],
                "source": list(r["source"])})
        return out

    def fix_streams(self, rows):
        by_id = {r["id"]: r
                 for r in self.streams + self.episodes}
        for row in rows:
            target = by_id.get(row["id"])
            if target is None:
                continue
            for field in ("category_id", "direct_source",
                          "target_container", "tmdb_id", "rating"):
                if row.get(field) is not None:
                    target[field] = row[field]
            if row.get("stream_icon"):
                target["icon"] = row["stream_icon"]
            if row.get("movie_properties"):
                target["movie_properties"] = row["movie_properties"]
        return len(rows)

    def series_details(self):
        return {normalize(r["title"]): dict(r)
                for r in self.series_rows}

    def ensure_series_row(self, title, cat_id, meta, existing=None):
        existing = existing if existing is not None \
            else self.series_details()
        row = existing.get(normalize(title))
        if row:
            return row["id"]
        row = {"id": self._nid(), "title": title,
               "category_id": f"[{cat_id}]",
               "cover": (meta or {}).get("cover") or "",
               "tmdb_id": (meta or {}).get("tmdb_id") or None,
               "genre": (meta or {}).get("genre") or "",
               "plot": "", "rating": 0, "release_date": "",
               "director": ""}
        self.series_rows.append(row)
        return row["id"]

    def update_series_row(self, series_id, fields):
        for r in self.series_rows:
            if r["id"] == series_id:
                r.update(fields)
                return 1
        return 0

    def series_episode_links(self, series_ids):
        return {}

    def insert_episode_links(self, rows):
        return len(rows)

    def bouquet_get(self, name):
        ids = self.bouquets.get(name)
        if ids is None:
            return None
        return {"bouquet_movies": json.dumps(
            [str(i) for i in ids]),
            "bouquet_series": json.dumps(list(ids))}

    def bouquet_add(self, name, col, ids, as_str=False):
        current = self.bouquets.setdefault(name, [])
        added = 0
        for i in ids:
            if int(i) not in current:
                current.append(int(i))
                added += 1
        return added

    def bouquet_remove(self, name, col, ids, as_str=False):
        current = self.bouquets.get(name, [])
        self.bouquets[name] = [i for i in current
                               if i not in {int(x) for x in ids}]
        return 0

    def wipe_kind(self, kind, categories_in_order):
        self.wiped_order = list(categories_in_order)
        streams = len(self.streams) if kind == "movie" \
            else len(self.episodes)
        series_rows = len(self.series_rows) \
            if kind == "series" else 0
        if kind == "movie":
            self.streams = []
        else:
            self.episodes = []
            self.series_rows = []
        self.bouquets = {}
        before = len([c for c in self.categories_list
                      if c["kind"] == kind])
        self.categories_list = [
            c for c in self.categories_list if c["kind"] != kind]
        for n, (name, adult) in enumerate(categories_in_order):
            self.categories_list.append({
                "id": self._nid(), "name": name, "kind": kind,
                "is_adult": bool(adult),
                "cat_order": 10 + n * 10})
        return {"streams": streams, "series_rows": series_rows,
                "episode_links": 0, "categories_deleted": before,
                "categories_created": len(categories_in_order),
                "bouquets_cleaned": 0}


# ---------------- TMDB falso injetado ----------------
SEARCH = {}   # título normalizado -> tmdb_id
DETAILS = {}  # tmdb_id -> {adult, genres, platform}
CALLS = {"search": [], "details": []}


def _fake_search(api_key, name, year, media_type, language):
    CALLS["search"].append((api_key, name, media_type))
    tmdb_id = SEARCH.get(normalize(name))
    return {"tmdb_id": str(tmdb_id)} if tmdb_id else None


def _fake_details(api_key, tmdb_id, media_type, language):
    CALLS["details"].append((api_key, str(tmdb_id), media_type))
    data = DETAILS.get(str(tmdb_id))
    return dict(data) if data else None


@pytest.fixture(autouse=True)
def _tmdb_fake(monkeypatch):
    SEARCH.clear()
    DETAILS.clear()
    CALLS["search"].clear()
    CALLS["details"].clear()
    monkeypatch.setattr(auto_cat, "_default_search", _fake_search)
    monkeypatch.setattr(auto_cat, "_default_details", _fake_details)

    def enrich_search(api_key, title, year=None,
                      media_type="movie", language="pt-BR",
                      timeout=10, raise_errors=False):
        tmdb_id = SEARCH.get(normalize(title))
        if not tmdb_id:
            return None
        return {"tmdb_id": str(tmdb_id), "title": title,
                "original_title": title,
                "backdrop_path": "", "poster_path": "/capa.jpg",
                "release_date": "2026-01-01", "vote_average": 8,
                "overview": "Sinopse."}

    monkeypatch.setattr(sync_mod, "search_tmdb", enrich_search)


def _movie(name, group="Lançamentos"):
    return M3UItem(name=name, url=f"http://x/movie/{name}.mp4",
                   group=group, kind="movie")


def _episode(series, season, episode, group="Séries"):
    return M3UItem(
        name=f"{series} S{season:02d}E{episode:02d}",
        url=f"http://x/series/{series}/{season}/{episode}.mp4",
        group=group, kind="series", series=series,
        season=season, episode=episode)


# ---------------- unidade: TMDB e nomes ----------------
def test_tmdb_classification_plataforma_br_e_generos(monkeypatch):
    calls = []

    def fake_get(api_key, path, params=None, language="pt-BR",
                 timeout=10):
        calls.append((path, params))
        return {
            "id": 42, "adult": False,
            "genres": [{"name": "Ação"}, {"name": "Aventura"}],
            "watch/providers": {"results": {"BR": {
                "rent": [{"provider_name": "Loja",
                          "display_priority": 1}],
                "flatrate": [
                    {"provider_name": "Amazon Prime Video",
                     "display_priority": 5},
                    {"provider_name": "Netflix",
                     "display_priority": 2}],
                "free": [{"provider_name": "Pluto TV",
                          "display_priority": 1}],
            }, "US": {"flatrate": [
                {"provider_name": "Hulu",
                 "display_priority": 1}]}}}}

    monkeypatch.setattr(tmdb_mod, "_get_json", fake_get)
    out = tmdb_mod.tmdb_classification("chave", 42, "movie")
    assert calls == [("/movie/42",
                      {"append_to_response": "watch/providers"})]
    # Assinatura no Brasil primeiro, pela prioridade do TMDB;
    # aluguel e outro país não contam.
    assert out["platform"] == "Netflix"
    assert out["providers"] == ["Netflix", "Amazon Prime Video",
                                 "Pluto TV"]
    assert out["genres"] == ["Ação", "Aventura"]
    tmdb_mod.tmdb_classification("chave", 7, "series")
    assert calls[-1][0] == "/tv/7"

    def not_found(api_key, path, params=None, language="pt-BR",
                  timeout=10):
        raise TmdbError("erro", status=404)

    monkeypatch.setattr(tmdb_mod, "_get_json", not_found)
    assert tmdb_mod.tmdb_classification("chave", 9) is None


def test_nomes_canonicos_ordem_e_reserva():
    assert auto_cat.category_name("movie", "platform", "NETFLIX") \
        == "FILMES | NETFLIX"
    assert auto_cat.category_name("series", "platform", "") \
        == "SÉRIES | SEM PLATAFORMA"
    assert auto_cat.category_name("movie", "genre", "") \
        == "FILMES | SEM GÊNERO"
    assert auto_cat.canonical_platform("Amazon Prime Video") \
        == "PRIME VIDEO"
    assert auto_cat.canonical_platform("Disney Plus") == "DISNEY+"
    assert auto_cat.canonical_genre("Ação") == "AÇÃO"
    ordered = auto_cat.sort_category_names("movie", "platform", [
        "FILMES | SEM PLATAFORMA", "FILMES | PRIME VIDEO",
        "FILMES | ZZZ", "FILMES | NETFLIX"])
    assert ordered == ["FILMES | NETFLIX", "FILMES | PRIME VIDEO",
                       "FILMES | ZZZ",
                       "FILMES | SEM PLATAFORMA"]
    assert auto_cat.clean_mode("platform", "movie") == "platform"
    assert auto_cat.clean_mode("platform", "channel") == "manual"
    assert auto_cat.clean_mode("qualquer", "movie") == "manual"


def test_classify_cache_adulto_e_fatal():
    SEARCH[normalize("Filme Um")] = 101
    DETAILS["101"] = {"adult": False, "genres": ["Ação"],
                      "platform": "Netflix"}
    DETAILS["102"] = {"adult": True, "genres": [],
                      "platform": "Netflix"}
    entries = [
        {"key": normalize("Filme Um"), "name": "Filme Um",
         "year": 0, "tmdb_id": ""},
        {"key": normalize("Filme Adulto"), "name": "Filme Adulto",
         "year": 0, "tmdb_id": "102"},
        {"key": normalize("Sem Nada"), "name": "Sem Nada",
         "year": 0, "tmdb_id": ""},
    ]
    cache = {}
    out = auto_cat.classify_entries(
        entries, "movie", "platform", "chave",
        cache_entries=cache)
    assert out["fatal"] == ""
    assert out["results"][normalize("Filme Um")]["label"] \
        == "NETFLIX"
    assert out["results"][normalize("Filme Adulto")]["label"] \
        == auto_cat.ADULT_LABEL
    assert out["results"][normalize("Sem Nada")]["label"] == ""
    # Segunda vez: tudo do cache, sem consultar o TMDB de novo.
    CALLS["search"].clear()
    CALLS["details"].clear()
    out2 = auto_cat.classify_entries(
        entries, "movie", "platform", "chave",
        cache_entries=cache)
    assert CALLS == {"search": [], "details": []}
    assert out2["stats"]["from_cache"] == 3
    assert "chave" not in json.dumps(cache)

    def recusada(api_key, tmdb_id, media_type, language):
        raise TmdbError("erro", status=401)

    out3 = auto_cat.classify_entries(
        [{"key": "x", "name": "X", "year": 0, "tmdb_id": "555"}],
        "movie", "genre", "chave-errada", cache_entries={},
        details_fn=recusada)
    assert "recusada" in out3["fatal"]


def test_preview_from_catalog_sem_chute():
    cache = {}
    auto_cat.cache_put(cache, auto_cat.id_cache_key("101"),
                       "NETFLIX", "101")
    auto_cat.cache_put(cache, auto_cat.id_cache_key("102"),
                       "", "102")
    catalog = [
        {"name": "A", "tmdb_id": 101, "adult": False},
        {"name": "B", "tmdb_id": 102, "adult": False},
        {"name": "C", "tmdb_id": 999, "adult": False},
        {"name": "D", "tmdb_id": 101, "adult": True},
    ]
    pv = auto_cat.preview_from_catalog(
        catalog, "movie", "platform", cache)
    assert pv["categories"] == [
        {"name": "FILMES | NETFLIX", "items": 1},
        {"name": "FILMES | SEM PLATAFORMA", "items": 1}]
    assert pv["unknown_items"] == 1
    assert pv["adult_items"] == 1


# ---------------- sincronia de filmes por plataforma ----------------
def _target_filmes():
    target = FakeTarget()
    target.add_category(10, "FILMES | ANTIGA", "movie",
                        cat_order=10)
    target.add_category(900, "Top 10 Filmes", "movie",
                        cat_order=0)
    target.streams.append({
        "id": 1, "name": "Filme Netflix", "category_id": "[10, 900]",
        "source": ["http://x/movie/Filme Netflix.mp4"],
        "tmdb_id": 101, "icon": "capa", "movie_properties": "{}",
        "direct_source": 1, "target_container": "mp4",
        "rating": 8})
    target.bouquets = {"FILMES": [], "FILMES +18": []}
    return target


def _lista_filmes():
    return M3UList([
        _movie("Filme Netflix"),
        _movie("Filme Prime"),
        _movie("Filme Reserva"),
        _movie("Filme Adulto", group="Adultos"),
    ])


def _setup_filmes_tmdb():
    SEARCH[normalize("Filme Prime")] = 102
    SEARCH[normalize("Filme Reserva")] = 103
    DETAILS["101"] = {"adult": False, "genres": ["Ação"],
                      "platform": "Netflix"}
    DETAILS["102"] = {"adult": False, "genres": ["Drama"],
                      "platform": "Amazon Prime Video"}
    DETAILS["103"] = {"adult": False, "genres": ["Drama"],
                      "platform": ""}


def test_sync_filmes_por_plataforma_top10_adulto_e_buque():
    _setup_filmes_tmdb()
    db = FakeDB()
    target = _target_filmes()
    summary = run_sync(
        db, target, _lista_filmes(), "movie", "FILMES",
        mappings={"Lançamentos": "FILMES LANÇAMENTOS",
                  "Adultos": "FILMES ADULTOS"},
        selected=["Lançamentos", "Adultos"],
        adult_map={"Adultos": True},
        adult_bouquet="FILMES +18",
        category_mode="platform")
    assert summary["status"] == "done"
    auto = summary["auto_category"]
    assert auto["applied"] is True
    assert auto["categories"] == [
        {"name": "FILMES | NETFLIX", "items": 1},
        {"name": "FILMES | PRIME VIDEO", "items": 1},
        {"name": "FILMES | SEM PLATAFORMA", "items": 1}]
    assert auto["classified"] == 2 and auto["reserve"] == 1
    assert auto["adult_excluded"] == 1
    # Categorias automáticas criadas uma vez, agrupadas depois
    # das existentes e na ordem sensata (reserva por último).
    netflix = target.cat_by_name("FILMES | NETFLIX")
    prime = target.cat_by_name("FILMES | PRIME VIDEO")
    reserva = target.cat_by_name("FILMES | SEM PLATAFORMA")
    assert (netflix["cat_order"], prime["cat_order"],
            reserva["cat_order"]) == (20, 30, 40)
    assert netflix["kind"] == "movie"
    # Destino manual do grupo comum não foi criado à toa; o
    # mapeamento salvo continua guardado para voltar ao Padrão.
    assert target.cat_by_name("FILMES LANÇAMENTOS") is None
    # Existente mudou de categoria principal e o Top 10 ficou
    # como segunda categoria.
    existente = next(r for r in target.streams if r["id"] == 1)
    assert existente["category_id"] == f"[{netflix['id']}, 900]"
    by_name = {r["name"]: r for r in target.streams}
    assert by_name["Filme Prime"]["category_id"] == \
        f"[{prime['id']}]"
    assert by_name["Filme Reserva"]["category_id"] == \
        f"[{reserva['id']}]"
    # Adulto fora da automação: destino manual adulto, marcado
    # adulto, e buquê adulto; comuns no buquê principal.
    adultos = target.cat_by_name("FILMES ADULTOS")
    assert adultos["is_adult"] is True
    assert by_name["Filme Adulto"]["category_id"] == \
        f"[{adultos['id']}]"
    assert by_name["Filme Adulto"]["id"] in \
        target.bouquets["FILMES +18"]
    assert by_name["Filme Adulto"]["id"] not in \
        target.bouquets["FILMES"]
    assert by_name["Filme Prime"]["id"] in target.bouquets["FILMES"]
    # Cache deste painel guardado, sem a chave do TMDB em lugar
    # nenhum (settings, log, relatório).
    assert "chave-tmdb-do-xui" not in json.dumps(db.settings)
    assert "chave-tmdb-do-xui" not in json.dumps(db.logs)
    relatorio = report_text(summary)
    assert "Categorização automática por plataforma" in relatorio
    assert "FILMES | NETFLIX: 1" in relatorio
    assert "chave-tmdb-do-xui" not in relatorio
    # Categoria antiga não foi apagada ao trocar de modo.
    assert target.cat_by_name("FILMES | ANTIGA") is not None


def test_sync_filmes_categoria_existente_reaproveita():
    _setup_filmes_tmdb()
    db = FakeDB()
    target = _target_filmes()
    target.add_category(50, "filmes | netflix", "movie",
                        cat_order=50)
    summary = run_sync(
        db, target, _lista_filmes(), "movie", "FILMES",
        mappings={"Adultos": "FILMES ADULTOS"},
        selected=["Lançamentos", "Adultos"],
        adult_map={"Adultos": True},
        adult_bouquet="FILMES +18",
        category_mode="platform")
    netflix = [c for c in target.categories_list
               if normalize_category(c["name"])
               == "filmes netflix"]
    assert len(netflix) == 1 and netflix[0]["id"] == 50
    # Ordem da existente não é mexida; as novas entram depois.
    assert netflix[0]["cat_order"] == 50
    assert target.cat_by_name("FILMES | PRIME VIDEO")[
        "cat_order"] == 60
    existente = next(r for r in target.streams if r["id"] == 1)
    assert existente["category_id"] == "[50, 900]"
    assert summary["categories_reused"] >= 1


def test_sync_sem_tmdb_avisa_e_segue_manual():
    _setup_filmes_tmdb()
    db = FakeDB()
    target = _target_filmes()
    target.tmdb_key = ""
    summary = run_sync(
        db, target, _lista_filmes(), "movie", "FILMES",
        mappings={"Lançamentos": "FILMES LANÇAMENTOS",
                  "Adultos": "FILMES ADULTOS"},
        selected=["Lançamentos", "Adultos"],
        adult_map={"Adultos": True},
        adult_bouquet="FILMES +18",
        category_mode="platform")
    assert summary["status"] == "done"
    auto = summary["auto_category"]
    assert auto["applied"] is False
    assert "não foi aplicada" in auto["warning"]
    assert "mapeamento manual" in auto["warning"]
    # Nenhuma categoria automática; destino manual de sempre.
    assert target.cat_by_name("FILMES | NETFLIX") is None
    manual = target.cat_by_name("FILMES LANÇAMENTOS")
    assert manual is not None
    by_name = {r["name"]: r for r in target.streams}
    assert by_name["Filme Prime"]["category_id"] == \
        f"[{manual['id']}]"
    assert any("não foi aplicada" in m for _l, m, _j in db.logs)
    assert "não foi aplicada" in report_text(summary)


def test_sync_chave_tmdb_recusada_segue_manual(monkeypatch):
    _setup_filmes_tmdb()

    def recusada(api_key, tmdb_id, media_type, language):
        raise TmdbError("erro", status=401)

    monkeypatch.setattr(auto_cat, "_default_details", recusada)
    db = FakeDB()
    target = _target_filmes()
    summary = run_sync(
        db, target, _lista_filmes(), "movie", "FILMES",
        mappings={"Lançamentos": "FILMES LANÇAMENTOS",
                  "Adultos": "FILMES ADULTOS"},
        selected=["Lançamentos", "Adultos"],
        adult_map={"Adultos": True},
        category_mode="genre")
    assert summary["auto_category"]["applied"] is False
    assert "recusada" in summary["auto_category"]["warning"]
    assert target.cat_by_name("FILMES | AÇÃO") is None
    assert target.cat_by_name("FILMES LANÇAMENTOS") is not None


def test_sync_modo_padrao_igual_ao_atual(monkeypatch):
    _setup_filmes_tmdb()

    def nao_pode(*a, **k):
        raise AssertionError("modo Padrão não classifica no TMDB")

    monkeypatch.setattr(auto_cat, "_default_search", nao_pode)
    monkeypatch.setattr(auto_cat, "_default_details", nao_pode)
    db = FakeDB()
    target = _target_filmes()
    summary = run_sync(
        db, target, _lista_filmes(), "movie", "FILMES",
        mappings={"Lançamentos": "FILMES LANÇAMENTOS",
                  "Adultos": "FILMES ADULTOS"},
        selected=["Lançamentos", "Adultos"],
        adult_map={"Adultos": True},
        adult_bouquet="FILMES +18")
    assert summary["category_mode"] == "manual"
    assert summary["auto_category"]["applied"] is False
    assert target.cat_by_name("FILMES | NETFLIX") is None
    manual = target.cat_by_name("FILMES LANÇAMENTOS")
    existente = next(r for r in target.streams if r["id"] == 1)
    # Correção manual preservando o Top 10, como sempre.
    assert existente["category_id"] == f"[{manual['id']}, 900]"


def test_sync_filmes_do_zero_categorias_automaticas():
    _setup_filmes_tmdb()
    db = FakeDB()
    target = _target_filmes()
    summary = run_sync(
        db, target, _lista_filmes(), "movie", "FILMES",
        mappings={"Lançamentos": "FILMES LANÇAMENTOS",
                  "Adultos": "FILMES ADULTOS"},
        selected=["Lançamentos", "Adultos"],
        adult_map={"Adultos": True},
        adult_bouquet="FILMES +18", mode="fresh",
        category_mode="platform")
    assert summary["status"] == "done"
    assert target.wiped_order == [
        ("FILMES | NETFLIX", False),
        ("FILMES | PRIME VIDEO", False),
        ("FILMES | SEM PLATAFORMA", False),
        ("FILMES ADULTOS", True)]
    by_name = {r["name"]: r for r in target.streams}
    netflix = target.cat_by_name("FILMES | NETFLIX")
    assert by_name["Filme Netflix"]["category_id"] == \
        f"[{netflix['id']}]"
    assert len(target.streams) == 4



def test_sync_adulto_existente_no_xui_nao_e_exposto():
    # Filme já em categoria adulta no XUI, mas o grupo da lista
    # não veio marcado como adulto: a automação não recategoriza
    # ele para a categoria comum nem para o buquê principal.
    _setup_filmes_tmdb()
    db = FakeDB()
    target = _target_filmes()
    target.add_category(99, "FILMES ADULTOS", "movie",
                        is_adult=True, cat_order=20)
    target.streams.append({
        "id": 2, "name": "Filme Já Adulto",
        "category_id": "[99]",
        "source": ["http://x/movie/Filme Já Adulto.mp4"],
        "tmdb_id": 101, "icon": "capa", "movie_properties": "{}",
        "direct_source": 1, "target_container": "mp4",
        "rating": 0})
    target.bouquets["FILMES +18"] = [2]
    lista = M3UList([_movie("Filme Netflix"),
                     _movie("Filme Já Adulto"),
                     _movie("Filme Prime")])
    summary = run_sync(
        db, target, lista, "movie", "FILMES",
        mappings={"Lançamentos": "FILMES LANÇAMENTOS"},
        selected=["Lançamentos"],
        adult_bouquet="FILMES +18",
        category_mode="platform")
    assert summary["auto_category"]["applied"] is True
    assert summary["auto_category"]["adult_excluded"] == 1
    adulto = next(r for r in target.streams if r["id"] == 2)
    assert adulto["category_id"] == "[99]"
    assert 2 in target.bouquets["FILMES +18"]
    assert 2 not in target.bouquets["FILMES"]

# ---------------- sincronia de séries por gênero ----------------
def test_sync_series_por_genero_top10_e_adulto():
    SEARCH[normalize("Série Ação")] = 202
    DETAILS["201"] = {"adult": False, "genres": ["Drama"],
                      "platform": "Netflix"}
    DETAILS["202"] = {"adult": False, "genres": ["Ação"],
                      "platform": ""}
    db = FakeDB()
    target = FakeTarget()
    target.add_category(20, "SÉRIES | ANTIGA", "series",
                        cat_order=10)
    target.add_category(901, "Top 10 Séries", "series",
                        cat_order=0)
    target.series_rows.append({
        "id": 1, "title": "Série Drama",
        "category_id": "[20, 901]", "cover": "capa",
        "tmdb_id": 201, "genre": "", "plot": "", "rating": 0,
        "release_date": "", "director": ""})
    target.episodes.append({
        "id": 11, "name": "Série Drama S01E01",
        "series": "Série Drama", "season": 1, "episode": 1,
        "category_id": "20",
        "source": ["http://x/series/Série Drama/1/1.mp4"],
        "tmdb_id": None, "icon": "capa", "movie_properties": "",
        "direct_source": 1, "target_container": "mp4",
        "rating": 0})
    target.bouquets = {"SERIES": [], "SERIES +18": []}
    lista = M3UList([
        _episode("Série Drama", 1, 1),
        _episode("Série Ação", 1, 1),
        _episode("Série Ação", 1, 2),
        _episode("Série Adulta", 1, 1, group="Adultos"),
    ])
    summary = run_sync(
        db, target, lista, "series", "SERIES",
        mappings={"Séries": "SÉRIES GERAIS",
                  "Adultos": "SÉRIES ADULTAS"},
        selected=["Séries", "Adultos"],
        adult_map={"Adultos": True},
        adult_bouquet="SERIES +18",
        category_mode="genre")
    assert summary["status"] == "done"
    auto = summary["auto_category"]
    assert auto["applied"] is True
    assert auto["categories"] == [
        {"name": "SÉRIES | AÇÃO", "items": 1},
        {"name": "SÉRIES | DRAMA", "items": 1}]
    assert auto["adult_excluded"] == 1
    drama = target.cat_by_name("SÉRIES | DRAMA")
    acao = target.cat_by_name("SÉRIES | AÇÃO")
    assert target.cat_by_name("SÉRIES GERAIS") is None
    row = next(r for r in target.series_rows if r["id"] == 1)
    # Linha da série: gênero como principal, Top 10 preservado.
    assert row["category_id"] == f"[{drama['id']}, 901]"
    ep = next(r for r in target.episodes if r["id"] == 11)
    assert ep["category_id"] == str(drama["id"])
    nova = next(r for r in target.series_rows
                if r["title"] == "Série Ação")
    assert nova["category_id"] == f"[{acao['id']}]"
    eps_novos = [r for r in target.episodes
                 if r["series"] == "Série Ação"]
    assert len(eps_novos) == 2
    assert all(r["category_id"] == str(acao["id"])
               for r in eps_novos)
    adulta = target.cat_by_name("SÉRIES ADULTAS")
    assert adulta["is_adult"] is True
    row_adulta = next(r for r in target.series_rows
                      if r["title"] == "Série Adulta")
    assert row_adulta["category_id"] == f"[{adulta['id']}]"
    assert row_adulta["id"] in target.bouquets["SERIES +18"]
    assert nova["id"] in target.bouquets["SERIES"]


# ---------------- automática respeita o modo salvo ----------------
def test_automatica_usa_category_mode_salvo(monkeypatch):
    models.init_db()
    with models.session() as s:
        p = models.Panel(code="autocat-" + secrets.token_hex(4),
                         status="active",
                         expires_at=datetime(2030, 1, 1))
        s.add(p)
        s.commit()
        panel_id = p.id
    db = TenantDB(panel_id)
    db.set_setting("auto_sync_movie",
                   json.dumps({"enabled": True, "time": "03:00"}))
    db.set_setting("sync_config_movie", json.dumps({
        "kind": "movie", "url": "http://a/lista.m3u",
        "source": "m3u", "bouquet": "FILMES", "mappings": {},
        "selected": ["Ação"], "mode": "fresh",
        "category_mode": "platform"}))
    db.set_setting("auto_sync_series",
                   json.dumps({"enabled": True, "time": "03:00"}))
    db.set_setting("sync_config_series", json.dumps({
        "kind": "series", "url": "http://a/lista.m3u",
        "source": "m3u", "bouquet": "SERIES", "mappings": {},
        "selected": ["Séries"], "mode": "update",
        "category_mode": "genre"}))
    capturado = {}
    monkeypatch.setattr(
        panel_api, "_start_sync_job",
        lambda kind, *a, **k: capturado.update({kind: k}))
    scheduler._panel_auto_sync(
        panel_id, datetime(2026, 12, 15, 3, 0))
    # Independência por tipo e automática nunca do zero.
    assert capturado["movie"]["category_mode"] == "platform"
    assert capturado["movie"]["mode"] == "update"
    assert capturado["series"]["category_mode"] == "genre"


# ---------------- endpoints: config, prévia, isolamento, 401 ----------------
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


def test_endpoints_config_previa_isolamento_e_401(monkeypatch):
    models.init_db()
    code_a = "autocat-a-" + secrets.token_hex(3)
    code_b = "autocat-b-" + secrets.token_hex(3)
    panel_a, ca = _make_panel(code_a)
    _panel_b, cb = _make_panel(code_b)

    anon = TestClient(app)
    for method, path in [
            ("POST", "/api/sync/auto-category/preview"),
            ("POST", "/api/sync/config"),
            ("POST", "/api/sync/movie")]:
        r = anon.request(method, path, headers=_host(code_a),
                         json={"kind": "movie",
                               "category_mode": "platform"})
        assert r.status_code == 401, (method, path, r.status_code)

    # Filmes por plataforma e séries por gênero no painel A:
    # independência por tipo na configuração salva.
    r = ca.post("/api/sync/config", headers=_host(code_a), json={
        "kind": "movie", "url": "http://a/lista.m3u",
        "bouquet": "FILMES", "mappings": {"Ação": "AÇÃO"},
        "selected": ["Ação"], "category_mode": "platform"})
    assert r.status_code == 200, r.text
    assert r.json()["config"]["category_mode"] == "platform"
    r = ca.post("/api/sync/config", headers=_host(code_a), json={
        "kind": "series", "url": "http://a/lista.m3u",
        "bouquet": "SERIES", "mappings": {},
        "selected": ["Séries"], "category_mode": "genre"})
    assert r.status_code == 200, r.text
    cfg_movie = ca.get("/api/sync/config?kind=movie",
                       headers=_host(code_a)).json()["config"]
    cfg_series = ca.get("/api/sync/config?kind=series",
                        headers=_host(code_a)).json()["config"]
    assert cfg_movie["category_mode"] == "platform"
    assert cfg_series["category_mode"] == "genre"
    # Mapeamento manual continua salvo junto (voltar ao Padrão).
    assert cfg_movie["mappings"] == {"Ação": "AÇÃO"}
    # Painel B não vê nada do A.
    assert cb.get("/api/sync/config?kind=movie",
                  headers=_host(code_b)).json()["config"] is None

    # Prévia com catálogo/cache falsos: A já identificou um
    # título; B, com o mesmo catálogo, não vê o cache do A.
    target = FakeTarget()
    target.streams.append({
        "id": 1, "name": "Filme Netflix",
        "category_id": "[10]", "source": [], "tmdb_id": 101,
        "icon": "", "movie_properties": "", "direct_source": 1,
        "target_container": "mp4", "rating": 0})
    monkeypatch.setattr(panel_api, "get_target",
                        lambda: (target, "xui"))
    cache = {}
    auto_cat.cache_put(cache, auto_cat.id_cache_key("101"),
                       "NETFLIX", "101")
    auto_cat.save_cache(TenantDB(panel_a["id"]), "movie",
                        "platform", cache)
    r = ca.post("/api/sync/auto-category/preview",
                headers=_host(code_a),
                json={"kind": "movie",
                      "category_mode": "platform"})
    assert r.status_code == 200, r.text
    out = r.json()
    assert out["tmdb_active"] is True
    assert out["preview"]["categories"] == [
        {"name": "FILMES | NETFLIX", "items": 1}]
    assert out["reserve_name"] == "FILMES | SEM PLATAFORMA"
    assert "chave-tmdb-do-xui" not in r.text
    r_b = cb.post("/api/sync/auto-category/preview",
                  headers=_host(code_b),
                  json={"kind": "movie",
                        "category_mode": "platform"})
    assert r_b.json()["preview"]["categories"] == []
    assert r_b.json()["preview"]["unknown_items"] == 1

    # Sem TMDB ativo: prévia avisa e não promete automação.
    target.tmdb_key = ""
    r = ca.post("/api/sync/auto-category/preview",
                headers=_host(code_a),
                json={"kind": "movie",
                      "category_mode": "platform"})
    assert r.json()["tmdb_active"] is False
    assert "mapeamento manual" in r.json()["warning"]

    # Modo inválido na prévia e na sincronia: recusado claro.
    r = ca.post("/api/sync/auto-category/preview",
                headers=_host(code_a),
                json={"kind": "movie", "category_mode": "manual"})
    assert r.status_code == 400
    r = ca.post("/api/sync/movie", headers=_host(code_a),
                json={"category_mode": "qualquer"})
    assert r.status_code == 400


# ---------------- tela e novidade ----------------
def test_tela_categorizacao_e_novidade():
    js = Path("app/static/panel/app.js").read_text(
        encoding="utf-8")
    html = Path("app/static/panel/index.html").read_text(
        encoding="utf-8")
    assert "Como categorizar" in js
    assert "Padrão — mapeamento manual" in js
    assert "Por plataforma" in js and "Por gênero" in js
    assert "SEM PLATAFORMA" in js and "SEM GÊNERO" in js
    # Efeito explicado antes de sincronizar.
    assert "não apaga nenhum" in js
    assert "Conteúdo adulto fica fora da automação" in js
    assert "TMDB ativo no seu XUI" in js
    assert "Ver prévia das categorias" in js
    assert "/api/sync/auto-category/preview" in js
    assert "category_mode: S.categoryMode" in js
    # Top 10 e logo nas capas não regrediram na tela.
    assert "top10Html(kind)" in js
    assert "coverLogoHtml(kind)" in js
    # Assets versionados para esta função.
    assert "app.js?v=20261214-banner-video-novidades" in html
    assert "style.css?v=20261214-banner-video-novidades" in html
    from app.models import _SEED_RELEASE_NOTES
    nota = [n for n in _SEED_RELEASE_NOTES
            if n[0] == "categorizacao-automatica-20261214"]
    assert nota and "Por plataforma" in nota[0][2]
    assert "SEM PLATAFORMA" in nota[0][2]
    # Linguagem simples, sem a frase proibida.
    assert "canal público" not in nota[0][2]
