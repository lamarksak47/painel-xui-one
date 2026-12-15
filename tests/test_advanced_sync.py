"""Sincronia avançada (troca de fornecedor, Filmes/Séries).

Cobre o desenho combinado com o Alan (2026-12-14): prévia somente
leitura em três grupos, casamento por TMDB e por nome+ano sem marca
de qualidade, duvidoso para revisão sem chute, aplicação trocando
SÓ o link pelo ID existente (garantia igual à do Refazer capas: o
alvo falso quebra se qualquer outra escrita for tentada), item novo
na categoria em camadas (mapeamento > mesmo nome > gênero > Recém
adicionados), adulto novo descartado e adulto existente preservado,
só-no-banco só sai por decisão do cliente, incremental pulando
inalterados, série/episódio em dois níveis, escala realista e
isolamento por painel/tipo. Nenhum XUI real é tocado.
"""
import json
import time

from app.panel import advanced_sync
from app.panel.m3u import M3UItem, M3UList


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
        self.jobs[job_id] = (kind, bouquet, status, summary)


class FakeTarget:
    """Alvo em memória. Qualquer escrita fora de update_many (só a
    fonte), insert/insert_many (item novo), ensure_category e
    delete_advanced (decisão do cliente) quebra o teste — é a
    garantia de que casado nunca é recriado nem muda de categoria."""
    kind = "xui"

    def __init__(self, movies=None, series=None, categories=None):
        self.movies = {int(m["id"]): dict(m) for m in movies or []}
        self.series = {int(s["id"]): dict(s) for s in series or []}
        self.cats = list(categories or [])
        self.writes = []
        self.deleted = []
        self._next_id = 900000

    def enable_persistent(self):
        pass

    def close(self):
        pass

    # leitura
    def categories(self):
        return [dict(c) for c in self.cats]

    def advanced_catalog(self, kind):
        rows = self.movies if kind == "movie" else self.series
        return [dict(r) for r in rows.values()]

    def get_tmdb_key(self):
        return "", "pt-BR"

    def counts(self):
        return {"channel": 0, "movie": len(self.movies),
                "series": len(self.series), "episodes": 0}

    # escrita permitida
    def update_many(self, pairs):
        self.writes.append(("update_many", list(pairs)))
        for item_id, links in pairs:
            for table in (self.movies, self.series):
                if int(item_id) in table:
                    table[int(item_id)]["source"] = list(links)
            for s in self.series.values():
                for ep in (s.get("episodes") or {}).values():
                    if int(ep["id"]) == int(item_id):
                        ep["source"] = list(links)
        return len(pairs)

    def ensure_category(self, name, kind, is_adult=False, typed=False,
                        cat_order=None):
        for c in self.cats:
            if c["name"].lower() == name.lower() \
                    and c["kind"] == kind:
                return c["id"]
        new_id = max([c["id"] for c in self.cats], default=0) + 1
        self.cats.append({"id": new_id, "name": name, "kind": kind,
                          "is_adult": is_adult, "cat_order": 0})
        self.writes.append(("ensure_category", name))
        return new_id

    def insert(self, item):
        self._next_id += 1
        self.writes.append(("insert", item.name, item.group))
        self.movies[self._next_id] = {
            "id": self._next_id, "name": item.name,
            "tmdb_id": item.tmdb_id or None, "year": item.year,
            "category": item.group, "adult": False,
            "source": [item.url]}
        return self._next_id

    def insert_many(self, items):
        ids = []
        for item in items:
            self._next_id += 1
            ids.append(self._next_id)
            self.writes.append(("insert_episode", item.name,
                                item.group))
        return ids

    def ensure_series_row(self, title, cat_id, meta, existing=None):
        self._next_id += 1
        self.writes.append(("ensure_series_row", title))
        self.series[self._next_id] = {
            "id": self._next_id, "name": title,
            "tmdb_id": (meta or {}).get("tmdb_id"),
            "year": 0, "category": "", "adult": False,
            "episodes": {}}
        return self._next_id

    def insert_episode_links(self, rows):
        self.writes.append(("insert_episode_links", list(rows)))
        return len(rows)

    def bouquet_add(self, name, col, ids, as_str=False):
        self.writes.append(("bouquet_add", name, col, list(ids)))
        return len(ids)

    def delete_advanced(self, kind, stream_ids, series_ids):
        self.writes.append(("delete_advanced", list(stream_ids),
                            list(series_ids)))
        self.deleted.extend(stream_ids)
        for i in stream_ids:
            self.movies.pop(int(i), None)
        for i in series_ids:
            self.series.pop(int(i), None)
        return len(stream_ids)

    def __getattr__(self, name):
        def _forbidden(*a, **k):
            raise AssertionError(
                f"escrita proibida na avançada: {name}")
        return _forbidden


def mv(name, url, group="Ação", year=0, tmdb_id="", genre=""):
    return M3UItem(name=name, url=url, group=group, kind="movie",
                   year=year, tmdb_id=tmdb_id, genre=genre)


def ep(series, season, episode, url, group="Séries", tmdb_id=""):
    return M3UItem(name=f"{series} S{season:02d}E{episode:02d}",
                   url=url, group=group, kind="series",
                   series=series, season=season, episode=episode,
                   tmdb_id=tmdb_id)


CATS = [
    {"id": 1, "name": "Ação", "kind": "movie", "is_adult": False},
    {"id": 2, "name": "FILMES | DRAMA", "kind": "movie",
     "is_adult": False},
    {"id": 3, "name": "Legendados", "kind": "movie",
     "is_adult": False},
    {"id": 4, "name": "Adultos", "kind": "movie", "is_adult": True},
    {"id": 5, "name": "Séries", "kind": "series", "is_adult": False},
]


def _catalogo():
    return [
        {"id": 10, "name": "Filme Um (2024)", "tmdb_id": 111,
         "year": 2024, "category": "Ação", "adult": False,
         "source": ["http://velho/movie/1.mp4"]},
        {"id": 11, "name": "Filme Dois", "tmdb_id": None, "year": 2020,
         "category": "Ação", "adult": False,
         "source": ["http://velho/movie/2.mp4"]},
        {"id": 12, "name": "Filme Só No Banco", "tmdb_id": 333,
         "year": 2019, "category": "Ação", "adult": False,
         "source": ["http://velho/movie/3.mp4"]},
        {"id": 13, "name": "Adulto Antigo", "tmdb_id": None,
         "year": 0, "category": "Adultos", "adult": True,
         "source": ["http://velho/movie/4.mp4"]},
    ]


def _lista_nova():
    return M3UList([
        # Casa por TMDB mesmo com nome organizado diferente.
        mv("FILME UM 4K", "http://novo/movie/1.mp4", group="Cinema",
           tmdb_id="111"),
        # Casa por nome+ano sem acento/qualidade.
        mv("filme dois (2020) Full HD", "http://novo/movie/2.mp4",
           group="Cinema"),
        # Novo: categoria de mesmo nome existe (Legendados).
        mv("Filme Novo Legendado", "http://novo/movie/5.mp4",
           group="Legendados"),
        # Novo sem categoria correspondente: gênero Drama casa com
        # FILMES | DRAMA.
        mv("Filme Novo Drama", "http://novo/movie/6.mp4",
           group="Estreias", genre="Drama"),
        # Novo sem nome nem gênero: Recém adicionados.
        mv("Filme Novo Misterioso", "http://novo/movie/7.mp4",
           group="Estreias"),
        # Adulto novo: descartado.
        mv("Adulto Novo Qualquer", "http://novo/movie/8.mp4",
           group="Adultos"),
    ])


def test_previa_tres_grupos_sem_alterar_nada():
    db, target = FakeDB(), FakeTarget(_catalogo(), categories=CATS)
    summary = advanced_sync.run_advanced(
        db, target, _lista_nova(), "movie", "FILMES",
        phase="preview")
    assert summary["status"] == "preview"
    counts = summary["advanced"]["counts"]
    assert counts == {"matched": 2, "unchanged": 0, "new": 3,
                      "review": 0, "orphans": 1,
                      "episodes_changed": 0, "episodes_new": 0}
    assert summary["advanced"]["adult_discarded"] == 1
    assert summary["advanced"]["adult_existing"] == 1
    # Prévia é somente leitura.
    assert target.writes == []
    # Categoria dos novos resolvida pelas camadas.
    dests = {s["name"]: (s["dest_category"], s["dest_layer"])
             for s in summary["advanced"]["preview"]["new_samples"]}
    assert dests["Filme Novo Legendado"] == ("Legendados",
                                             "mesmo_nome")
    assert dests["Filme Novo Drama"] == ("FILMES | DRAMA", "genero")
    assert dests["Filme Novo Misterioso"] == ("Recém adicionados",
                                              "recentes")
    # Nenhum link na prévia/log.
    assert "http://novo" not in json.dumps(summary)
    assert "http://novo" not in " ".join(m for _l, m, _j in db.logs)


def test_aplicar_troca_so_o_link_preservando_id_e_categoria():
    db, target = FakeDB(), FakeTarget(_catalogo(), categories=CATS)
    summary = advanced_sync.run_advanced(
        db, target, _lista_nova(), "movie", "FILMES", phase="apply",
        decisions={"include_new": True, "remove_orphans": False,
                   "keep_old_link": True})
    assert summary["status"] == "done"
    # IDs preservados, só a fonte mudou (novo principal + antigo
    # reserva).
    assert target.movies[10]["source"] == [
        "http://novo/movie/1.mp4", "http://velho/movie/1.mp4"]
    assert target.movies[11]["source"][0] == \
        "http://novo/movie/2.mp4"
    assert target.movies[10]["category"] == "Ação"
    assert target.movies[10]["name"] == "Filme Um (2024)"
    # Só no banco ficou (cliente não mandou remover); adulto antigo
    # intacto; adulto novo não entrou.
    assert 12 in target.movies and 13 in target.movies
    assert all("Adulto Novo" not in m["name"]
               for m in target.movies.values())
    assert summary["inserted"] == 3
    assert summary["advanced"]["link_swapped"] == 2
    assert summary["advanced"]["removed_orphans"] == 0
    # Novos entraram nas categorias das camadas.
    cats = {m["name"]: m["category"] for m in target.movies.values()}
    assert cats["Filme Novo Legendado"] == "Legendados"
    assert cats["Filme Novo Drama"] == "FILMES | DRAMA"
    assert cats["Filme Novo Misterioso"] == "Recém adicionados"


def test_remover_orfaos_so_por_decisao_e_adulto_nunca():
    db, target = FakeDB(), FakeTarget(_catalogo(), categories=CATS)
    summary = advanced_sync.run_advanced(
        db, target, _lista_nova(), "movie", "FILMES", phase="apply",
        decisions={"include_new": False, "remove_orphans": True})
    assert 12 not in target.movies          # removido por decisão
    assert 13 in target.movies              # adulto existente fica
    assert summary["advanced"]["removed_orphans"] == 1
    # Novos recusados não entram e não voltam a perguntar.
    assert summary["inserted"] == 0
    again = advanced_sync.run_advanced(
        db, target, _lista_nova(), "movie", "FILMES",
        phase="preview")
    assert again["advanced"]["counts"]["new"] == 0


def test_incremental_pula_inalterados_e_sem_diferenca_nem_comeca():
    db, target = FakeDB(), FakeTarget(_catalogo(), categories=CATS)
    advanced_sync.run_advanced(
        db, target, _lista_nova(), "movie", "FILMES", phase="apply",
        decisions={"include_new": True, "remove_orphans": False})
    # Mesma lista de novo: tudo casado/igual, órfão já decidido
    # ficar — prévia volta sem nada para fazer.
    again = advanced_sync.run_advanced(
        db, target, _lista_nova(), "movie", "FILMES",
        phase="preview")
    assert again["advanced"]["nothing_to_do"] is True
    assert again["advanced"]["incremental_skipped"] >= 2
    # Fornecedor adiciona um filme: só ele aparece como novo.
    lista = _lista_nova()
    lista.items.append(mv("Filme Estreia", "http://novo/movie/9.mp4",
                          group="Legendados"))
    preview = advanced_sync.run_advanced(
        db, target, lista, "movie", "FILMES", phase="preview")
    counts = preview["advanced"]["counts"]
    assert counts["new"] == 1 and counts["matched"] == 0
    # Link de um casado muda: só ele troca.
    lista.items[0] = mv("FILME UM 4K", "http://novo2/movie/1.mp4",
                        group="Cinema", tmdb_id="111")
    preview = advanced_sync.run_advanced(
        db, target, lista, "movie", "FILMES", phase="preview")
    assert preview["advanced"]["counts"]["matched"] == 1


def test_duvidoso_vai_para_revisao_sem_chute():
    catalogo = [
        {"id": 20, "name": "Remake", "tmdb_id": None, "year": 1980,
         "category": "Ação", "adult": False,
         "source": ["http://velho/20.mp4"]},
        {"id": 21, "name": "Remake", "tmdb_id": None, "year": 2020,
         "category": "Ação", "adult": False,
         "source": ["http://velho/21.mp4"]},
    ]
    db, target = FakeDB(), FakeTarget(catalogo, categories=CATS)
    # Sem ano e sem TMDB: dois candidatos -> revisão, nada aplicado.
    summary = advanced_sync.run_advanced(
        db, target, M3UList([mv("Remake", "http://novo/r.mp4")]),
        "movie", "FILMES", phase="apply",
        decisions={"include_new": True, "remove_orphans": True})
    assert summary["advanced"]["counts"]["review"] == 1
    assert summary["updated"] == 0 and summary["inserted"] == 0
    assert target.movies[20]["source"] == ["http://velho/20.mp4"]
    # Com ano, casa o certo.
    summary = advanced_sync.run_advanced(
        db, target,
        M3UList([mv("Remake (2020)", "http://novo/r.mp4")]),
        "movie", "FILMES", phase="apply",
        decisions={"include_new": True, "remove_orphans": False})
    assert target.movies[21]["source"] == ["http://novo/r.mp4"]
    assert target.movies[20]["source"] == ["http://velho/20.mp4"]


def test_mapeamento_salvo_manda_na_categoria_do_novo():
    db, target = FakeDB(), FakeTarget([], categories=CATS)
    summary = advanced_sync.run_advanced(
        db, target,
        M3UList([mv("Filme X", "http://novo/x.mp4", group="Estreias",
                    genre="Drama")]),
        "movie", "FILMES", mappings={"Estreias": "Legendados"},
        phase="preview")
    sample = summary["advanced"]["preview"]["new_samples"][0]
    assert sample["dest_category"] == "Legendados"
    assert sample["dest_layer"] == "mapeamento"


def test_series_dois_niveis_episodio_a_episodio():
    series = [{
        "id": 50, "name": "Série Boa", "tmdb_id": 999, "year": 2023,
        "category": "Séries", "adult": False,
        "episodes": {
            (1, 1): {"id": 501, "name": "Série Boa S01E01",
                     "source": ["http://velho/s1e1.mp4"]},
            (1, 2): {"id": 502, "name": "Série Boa S01E02",
                     "source": ["http://velho/s1e2.mp4"]},
        }}]
    db, target = FakeDB(), FakeTarget([], series, categories=CATS)
    lista = M3UList([
        ep("Série Boa", 1, 1, "http://novo/s1e1.mp4", tmdb_id="999"),
        ep("Série Boa", 1, 2, "http://velho/s1e2.mp4",
           tmdb_id="999"),
        ep("Série Boa", 1, 3, "http://novo/s1e3.mp4", tmdb_id="999"),
        ep("Série Nova", 1, 1, "http://novo/n1.mp4"),
    ])
    preview = advanced_sync.run_advanced(
        db, target, lista, "series", "SÉRIES", phase="preview")
    counts = preview["advanced"]["counts"]
    assert counts["matched"] == 1
    assert counts["episodes_changed"] == 1
    assert counts["episodes_new"] == 1
    assert counts["new"] == 1
    assert target.writes == []
    summary = advanced_sync.run_advanced(
        db, target, lista, "series", "SÉRIES", phase="apply",
        decisions={"include_new": True, "remove_orphans": False})
    assert summary["status"] == "done"
    eps = target.series[50]["episodes"]
    assert eps[(1, 1)]["source"] == ["http://novo/s1e1.mp4"]
    assert eps[(1, 1)]["id"] == 501       # ID do episódio preservado
    assert eps[(1, 2)]["source"] == ["http://velho/s1e2.mp4"]
    assert summary["series_new_count"] == 1
    assert summary["inserted"] == 2      # ep novo + série nova (1 ep)


def test_escala_realista_troca_de_fornecedor():
    n = 30000
    catalogo = [{
        "id": 1000 + i, "name": f"Filme {i} ({2000 + i % 25})",
        "tmdb_id": 500000 + i, "year": 2000 + i % 25,
        "category": "Ação", "adult": False,
        "source": [f"http://velho/movie/{i}.mp4"],
    } for i in range(n)]
    lista = M3UList([
        mv(f"FILME {i} 4K", f"http://novo/movie/{i}.mp4",
           group="Cinema", tmdb_id=str(500000 + i))
        for i in range(n)])
    db, target = FakeDB(), FakeTarget(catalogo, categories=CATS)
    start = time.time()
    preview = advanced_sync.run_advanced(
        db, target, lista, "movie", "FILMES", phase="preview")
    assert preview["advanced"]["counts"]["matched"] == n
    summary = advanced_sync.run_advanced(
        db, target, lista, "movie", "FILMES", phase="apply",
        decisions={"include_new": True, "remove_orphans": False})
    elapsed = time.time() - start
    assert summary["advanced"]["link_swapped"] == n
    assert target.movies[1000]["source"] == \
        ["http://novo/movie/0.mp4"]
    assert elapsed < 20, f"casamento lento demais: {elapsed:.1f}s"
    # Incremental na mesma escala: prévia sem diferença, rápida.
    start = time.time()
    again = advanced_sync.run_advanced(
        db, target, lista, "movie", "FILMES", phase="preview")
    assert again["advanced"]["nothing_to_do"] is True
    assert time.time() - start < 20


def test_isolamento_estado_por_tipo():
    db, target = FakeDB(), FakeTarget(_catalogo(), categories=CATS)
    advanced_sync.run_advanced(
        db, target, _lista_nova(), "movie", "FILMES", phase="apply",
        decisions={"include_new": True, "remove_orphans": False})
    assert "advanced_sync_state_movie" in db.settings
    assert "advanced_sync_state_series" not in db.settings


# ---------------- API: prévia, aplicar, automática, 401 ----------------
import secrets
from datetime import timedelta

from fastapi.testclient import TestClient

from app import models, panel_api, scheduler, services
from app.main import app
from app.tenant_db import TenantDB, utcnow_dt


class _ApiFakeDB(FakeDB):
    def running_job(self, kind):
        return None

    def latest_jobs(self, limit=50):
        return []

    def latest_snapshot(self):
        return None

    def save_snapshot(self, url, counts, items):
        pass

    def get_job(self, job_id):
        job = self.jobs.get(job_id)
        if not job:
            return None
        return {"id": job_id, "kind": job[0], "status": job[2],
                "summary": json.dumps(job[3])}


def _wait_status(db, job_id, statuses, timeout=10):
    end = time.time() + timeout
    while time.time() < end:
        job = db.jobs.get(job_id)
        if job and job[2] in statuses:
            return job
        time.sleep(0.02)
    raise AssertionError(f"job {job_id} não terminou: "
                         f"{db.jobs.get(job_id)}")


def test_job_previa_nao_avisa_telegram_nem_altera(monkeypatch):
    db = _ApiFakeDB()
    target = FakeTarget(_catalogo(), categories=CATS)
    monkeypatch.setattr(panel_api, "db", db)
    monkeypatch.setattr(panel_api, "get_target",
                        lambda: (target, "xui"))
    monkeypatch.setattr(panel_api, "fetch_m3u",
                        lambda url: _lista_nova())
    avisos = []
    monkeypatch.setattr(panel_api.telegram_bot, "notify_panel",
                        lambda *a, **k: avisos.append(a))
    job_id = panel_api._start_sync_job(
        "movie", "FILMES", {}, None,
        sources=[{"url": "http://novo/get.php?u=x&p=y",
                  "source": "m3u"}],
        mode="advanced", advanced_phase="preview")
    job = _wait_status(db, job_id, ("preview", "error"))
    assert job[2] == "preview", job[3]
    assert target.writes == []
    assert avisos == []          # prévia nunca avisa Telegram
    # Aplicar pelo mesmo caminho, com decisões.
    job_id = panel_api._start_sync_job(
        "movie", "FILMES", {}, None,
        sources=[{"url": "http://novo/get.php?u=x&p=y",
                  "source": "m3u"}],
        mode="advanced", advanced_phase="apply",
        advanced_decisions={"include_new": True,
                            "remove_orphans": False,
                            "keep_old_link": False})
    job = _wait_status(db, job_id, ("done", "error"))
    assert job[2] == "done", job[3]
    assert target.movies[10]["source"] == ["http://novo/movie/1.mp4"]
    assert len(avisos) == 1      # entrou item novo: avisa


def test_automatica_nunca_usa_avancada(monkeypatch):
    # Config salva em modo avançado: a automática força atualização.
    models.init_db()
    code = "adv-auto-" + secrets.token_hex(3)
    data = services.create_standalone_panel(
        "admin", None, code, utcnow_dt() + timedelta(days=30))
    panel_id = data["panel"]["id"]
    db = TenantDB(panel_id)
    db.set_setting("auto_sync_movie", json.dumps(
        {"enabled": True, "time": "03:00"}))
    db.set_setting("sync_config_movie", json.dumps({
        "kind": "movie", "mode": "advanced", "bouquet": "FILMES",
        "sources": [{"url": "http://novo/get.php?u=x&p=y",
                     "source": "m3u"}],
        "mappings": {}, "selected": [], "adult": {},
        "adult_bouquet": ""}))
    started = []
    monkeypatch.setattr(
        panel_api, "_start_sync_job",
        lambda kind, *a, **k: started.append((kind, k.get("mode")))
        or "job")
    from datetime import datetime
    from zoneinfo import ZoneInfo
    now = datetime(2026, 12, 15, 3, 0,
                   tzinfo=ZoneInfo("America/Sao_Paulo"))
    scheduler._panel_auto_sync(panel_id, now)
    assert started == [("movie", "update")]


def test_aplicar_exige_previa_e_401_sem_login():
    models.init_db()
    code = "adv-api-" + secrets.token_hex(3)
    data = services.create_standalone_panel(
        "admin", None, code, utcnow_dt() + timedelta(days=30))
    headers = {"X-Alpsync-Host": f"{code}.alpsync.xyz"}
    anon = TestClient(app)
    r = anon.post("/api/sync/advanced/apply", headers=headers,
                  json={"kind": "movie"})
    assert r.status_code == 401
    client = TestClient(app)
    r = client.post("/api/auth/login", headers=headers, json={
        "username": "admin",
        "password": data["panel_temp_password"]})
    assert r.status_code == 200, r.text
    # Sem prévia conferida: 409, nada aplicado.
    r = client.post("/api/sync/advanced/apply", headers=headers,
                    json={"kind": "movie",
                          "preview_job_id": "inexistente",
                          "sources": [{"url": "http://novo/x",
                                       "source": "m3u"}]})
    assert r.status_code == 409
    assert "prévia" in r.json()["detail"].lower()
    # Config salva guarda modo avançado e opções daquele tipo.
    r = client.post("/api/sync/config", headers=headers, json={
        "kind": "movie", "mode": "advanced",
        "advanced": {"keep_old_link": True, "new_items": "auto"},
        "sources": [{"url": "http://novo/x", "source": "m3u"}],
        "bouquet": "FILMES", "mappings": {}, "selected": [],
        "adult": {}, "adult_bouquet": ""})
    assert r.status_code == 200, r.text
    cfg = r.json()["config"]
    assert cfg["mode"] == "advanced"
    assert cfg["advanced"] == {"keep_old_link": True,
                               "new_items": "auto"}
    # Séries continua independente.
    r = client.get("/api/sync/config?kind=series", headers=headers)
    assert r.json()["config"] is None
