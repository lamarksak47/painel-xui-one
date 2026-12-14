"""Mesclagem de fontes com prioridade (sincronia Filmes/Séries).

Fonte 1 entra inteira; as seguintes só adicionam o que não existe
nas anteriores pelo nome normalizado (sem acento/caixa/qualidade).
Cobre: prioridade e dedupe, variantes dentro da mesma fonte, ano
diferenciando remake, série episódio a episódio, fonte única igual
ao que era, prévia por fonte, fonte que falha (sem usar lista
velha, sem apagar, sem vazar credencial), automática com as fontes
salvas, isolamento entre painéis e endpoint sem login 401.
Nada aqui toca XUI real: alvo local/falso e download injetado.
"""
import json
import secrets
import time
from datetime import datetime, timedelta
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app import models, panel_api, scheduler, services
from app.main import app
from app.panel import sync_sources
from app.panel.m3u import M3UItem, M3UList
from app.panel.sync import added_text, report_text, run_sync
from app.panel.target import LocalTarget
from app.tenant_db import TenantDB, utcnow_dt


def mv(name, url, group="Ação", year=0):
    return M3UItem(name=name, url=url, group=group, kind="movie",
                   year=year)


def ep(series, season, episode, url, group="Séries"):
    return M3UItem(name=f"{series} S{season:02d}E{episode:02d}",
                   url=url, group=group, kind="series",
                   series=series, season=season, episode=episode)


# ---------------- mesclagem: filmes ----------------
def test_fonte1_prioridade_total_e_seguintes_so_o_que_falta():
    fonte1 = M3UList([
        mv("Filme Ação (2024) 4K", "http://a/movie/1.mp4"),
        mv("Filme Dois", "http://a/movie/2.mp4"),
    ])
    fonte2 = M3UList([
        # Mesmo filme, sem acento/caixa/qualidade: fica a Fonte 1.
        mv("FILME ACAO 2024 Full HD", "http://b/movie/1.mp4"),
        mv("Filme Três Cinema", "http://b/movie/3.mp4", group="Drama"),
    ])
    fonte3 = M3UList([
        mv("Filme Três", "http://c/movie/3.mp4"),
        mv("Filme Quatro", "http://c/movie/4.mp4"),
    ])
    merged, stats, total = sync_sources.merge_lists(
        [fonte1, fonte2, fonte3], "movie",
        [{"method": "m3u", "host": "a"}, {"method": "api", "host": "b"},
         {"method": "m3u", "host": "c"}])
    assert [i.url for i in merged.items] == [
        "http://a/movie/1.mp4", "http://a/movie/2.mp4",
        "http://b/movie/3.mp4", "http://c/movie/4.mp4"]
    assert [s["duplicates_skipped"] for s in stats] == [0, 1, 1]
    assert [s["kept_items"] for s in stats] == [2, 1, 1]
    assert [s["new_titles"] for s in stats] == [2, 1, 1]
    assert total == {"items": 4, "titles": 4, "episodes": 0,
                     "duplicates_skipped": 2, "sources": 3}
    # Estatística nunca carrega link.
    assert "http" not in json.dumps(stats)


def test_variantes_dentro_da_mesma_fonte_continuam_entrando():
    # Full HD/4K/cinema do mesmo título DENTRO de uma fonte não se
    # anulam; só a fonte seguinte é que não repete o título.
    fonte1 = M3UList([
        mv("Filme Um 4K", "http://a/movie/1.mp4"),
        mv("Filme Um Full HD", "http://a/movie/2.mp4"),
        mv("Filme Um Cinema", "http://a/movie/3.mp4"),
    ])
    fonte2 = M3UList([
        mv("Filme Dois 4K", "http://b/movie/1.mp4"),
        mv("Filme Dois Full HD", "http://b/movie/2.mp4"),
    ])
    merged, stats, _total = sync_sources.merge_lists(
        [fonte1, fonte2], "movie")
    assert len(merged.items) == 5
    assert stats[0]["titles"] == 1 and stats[0]["kept_items"] == 3
    assert stats[1]["new_titles"] == 1 and stats[1]["kept_items"] == 2


def test_ano_diferencia_remake_e_fonte_unica_igual():
    fonte1 = M3UList([mv("Filme Dois (2020)", "http://a/movie/1.mp4")])
    fonte2 = M3UList([mv("Filme Dois (2024)", "http://b/movie/1.mp4"),
                      mv("Filme Dois", "http://b/movie/2.mp4", year=2020)])
    merged, stats, _ = sync_sources.merge_lists([fonte1, fonte2], "movie")
    # Remake de outro ano entra; o de 2020 (ano no campo) repete.
    assert [i.url for i in merged.items] == [
        "http://a/movie/1.mp4", "http://b/movie/1.mp4"]
    assert stats[1]["duplicates_skipped"] == 1
    # Fonte única: mesma ordem, mesmos itens, nada deduplicado.
    unica = M3UList([mv("Filme Um 4K", "http://a/movie/1.mp4"),
                     mv("Filme Um 4K", "http://a/movie/1.mp4"),
                     mv("Filme Um Full HD", "http://a/movie/2.mp4")])
    merged1, stats1, _ = sync_sources.merge_lists([unica], "movie")
    assert merged1.items == unica.items
    assert stats1[0]["duplicates_skipped"] == 0


# ---------------- mesclagem: séries ----------------
def test_serie_episodio_a_episodio():
    fonte1 = M3UList([
        ep("Série X", 1, 1, "http://a/series/1.mp4"),
        ep("Série X", 1, 2, "http://a/series/2.mp4"),
    ])
    fonte2 = M3UList([
        ep("Serie X", 1, 1, "http://b/series/1.mp4"),   # repetido
        ep("Série X", 2, 1, "http://b/series/3.mp4"),   # episódio novo
        ep("Série Y", 1, 1, "http://b/series/4.mp4"),   # série nova
    ])
    merged, stats, total = sync_sources.merge_lists(
        [fonte1, fonte2], "series")
    assert [i.url for i in merged.items] == [
        "http://a/series/1.mp4", "http://a/series/2.mp4",
        "http://b/series/3.mp4", "http://b/series/4.mp4"]
    assert stats[1]["titles"] == 2
    assert stats[1]["new_titles"] == 1
    assert stats[1]["kept_items"] == 2
    assert stats[1]["kept_episodes"] == 2
    assert stats[1]["duplicates_skipped"] == 1
    assert total["titles"] == 2 and total["episodes"] == 4


def test_serie_catalogo_api_nao_duplica_com_episodios():
    # Prévia via API: série vira item de catálogo (sem episódio).
    catalogo = M3UList([M3UItem(name="Série X", url="", group="Séries",
                                kind="series", series="Série X")])
    episodios = M3UList([ep("Série X", 1, 1, "http://a/series/1.mp4")])
    # Catálogo depois dos episódios: não entra de novo.
    merged, stats, _ = sync_sources.merge_lists(
        [episodios, catalogo], "series",
        [{}, {"method": "api", "episodes_pending": True}])
    assert len(merged.items) == 1
    assert stats[1]["duplicates_skipped"] == 1
    assert stats[1]["episodes_pending"] is True
    # Catálogo antes: episódio da fonte seguinte entra (é o que a
    # sincronia faz ao buscar os episódios da Fonte 1).
    merged2, _s, total2 = sync_sources.merge_lists(
        [catalogo, episodios], "series")
    assert len(merged2.items) == 2
    assert total2["titles"] == 1 and total2["episodes"] == 1


# ---------------- configuração ----------------
def test_config_antiga_migra_como_fonte1_e_validacao():
    cfg = sync_sources.config_with_sources(
        {"url": "http://prov/get.php?username=u&password=p",
         "source": "api", "bouquet": "FILMES"}, kind="movie")
    assert cfg["sources"] == [
        {"url": "http://prov/get.php?username=u&password=p",
         "source": "api"}]
    assert cfg["url"].startswith("http://prov/") and cfg["source"] == "api"
    # Repetida (mesmo link e método) é recusada sem expor o link.
    with pytest.raises(ValueError, match="repete o link"):
        sync_sources.validate_sources(
            [{"url": "http://x/lista?password=segredo", "source": "m3u"},
             {"url": "http://x/lista?password=segredo", "source": "m3u"}],
            kind="movie")
    with pytest.raises(ValueError, match="Fonte 2"):
        sync_sources.validate_sources(
            [{"url": "http://x/a", "source": "m3u"},
             {"url": "ftp://x/b", "source": "m3u"}], kind="series")
    # Canais continuam com fonte única.
    assert len(sync_sources.clean_sources(
        [{"url": "http://x/a"}, {"url": "http://x/b"}],
        kind="channel")) == 1
    # Mais fontes que o máximo: erro claro, nada some em silêncio.
    with pytest.raises(ValueError, match="No máximo 10 fontes"):
        sync_sources.validate_sources(
            [{"url": f"http://x/{i}", "source": "m3u"}
             for i in range(11)], kind="movie")
    # Esquema em maiúsculas continua sendo link válido.
    assert sync_sources.validate_sources(
        [{"url": "HTTPS://x/lista", "source": "m3u"}],
        kind="movie")[0]["url"] == "HTTPS://x/lista"
    # Impressão digital muda com ordem/método, sem guardar o link.
    fp1 = sync_sources.sources_fingerprint(
        [{"url": "http://x/a?password=p", "source": "m3u"}])
    fp2 = sync_sources.sources_fingerprint(
        [{"url": "http://x/a?password=p", "source": "api"}])
    assert fp1 != fp2 and "password" not in fp1


def test_sanitize_tira_credencial_de_erro():
    msg = ("falha em http://prov/get.php?username=joao&password=abc123"
           "&type=m3u e http://prov/movie/joao/abc123/9.mp4 e "
           "https://joao:abc123@prov/lista")
    limpo = panel_api._sanitize(msg)
    assert "joao" not in limpo and "abc123" not in limpo


# ---------------- job de sincronia (manual/automática) ----------------
class FakeDB:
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

    def running_job(self, kind):
        return None

    def latest_jobs(self, limit=50):
        return []

    def latest_snapshot(self):
        return self.snapshots[-1] if self.snapshots else None

    def save_snapshot(self, url, counts, items):
        self.snapshots.append({"url": url, "counts": counts,
                               "items_json": "[]", "items": items})


@pytest.fixture
def fake(monkeypatch):
    db = FakeDB()
    monkeypatch.setattr(panel_api, "db", db)
    monkeypatch.setattr(panel_api.telegram_bot, "notify_panel",
                        lambda *a, **k: None)
    monkeypatch.setattr(panel_api, "get_target",
                        lambda: (object(), "xui"))
    return db


def _wait_job(db, job_id, timeout=5):
    end = time.time() + timeout
    while time.time() < end:
        job = db.jobs.get(job_id)
        if job and job[2] in ("done", "error", "blocked", "aborted"):
            return job
        time.sleep(0.02)
    raise AssertionError(f"job {job_id} não terminou: {db.jobs.get(job_id)}")


SOURCES = [
    {"url": "http://a/get.php?username=ua&password=pa", "source": "m3u"},
    {"url": "http://b/get.php?username=ub&password=pb", "source": "m3u"},
]


def _listas_por_url(url):
    if url.startswith("http://a/"):
        return M3UList([mv("Filme Um", "http://a/movie/1.mp4"),
                        mv("Filme Dois", "http://a/movie/2.mp4")])
    return M3UList([mv("Filme Um 4K", "http://b/movie/1.mp4"),
                    mv("Filme Três", "http://b/movie/3.mp4",
                       group="Drama")])


def test_job_baixa_todas_as_fontes_e_sincroniza_mesclado(fake, monkeypatch):
    baixadas = []
    monkeypatch.setattr(
        panel_api, "fetch_m3u",
        lambda url: baixadas.append(url) or _listas_por_url(url))
    visto = {}

    def fake_run_sync(db, tgt, lst, kind, bouquet, **kw):
        visto["names"] = [i.name for i in lst.movies]
        visto["urls"] = kw.get("urls")
        visto["stats"] = kw.get("source_stats")
        summary = {"job_id": kw["job_id"], "kind": kind, "status": "done",
                   "inserted": 1, "updated": 0, "skipped": 2}
        db.save_job(kw["job_id"], kind, bouquet, "done", summary)
        return summary

    monkeypatch.setattr(panel_api, "run_sync", fake_run_sync)
    job_id = panel_api._start_sync_job(
        "movie", "FILMES", {}, None, sources=SOURCES)
    _wait_job(fake, job_id)
    assert baixadas == [s["url"] for s in SOURCES]
    assert visto["names"] == ["Filme Um", "Filme Dois", "Filme Três"]
    assert visto["urls"] == [s["url"] for s in SOURCES]
    assert [s["host"] for s in visto["stats"]] == ["a", "b"]
    assert visto["stats"][1]["duplicates_skipped"] == 1
    # Log e snapshot sem credencial das fontes.
    logs = " ".join(m for _l, m, _j in fake.logs)
    assert "password" not in logs and "pa" not in logs.split("Fonte")[0]
    assert "Fonte 2" in logs and "repetidos ignorados" in logs
    assert fake.snapshots[-1]["counts"]["movies"] == 3
    summary = json.loads(fake.settings["m3u_summary_movie"])
    assert summary["sources_preview"][1]["host"] == "b"
    assert "password" not in json.dumps(summary["sources_preview"])


def test_job_fonte_que_falha_nao_sincroniza_nem_apaga(fake, monkeypatch):
    fake.save_snapshot(SOURCES[0]["url"], {"movies": 2}, [])

    def falha(url):
        if url.startswith("http://b/"):
            raise RuntimeError(
                f"HTTP 404 em {url} (password=pb vazaria)")
        return _listas_por_url(url)

    monkeypatch.setattr(panel_api, "fetch_m3u", falha)
    chamado = []
    monkeypatch.setattr(panel_api, "run_sync",
                        lambda *a, **k: chamado.append(1))
    avisos = []
    monkeypatch.setattr(panel_api.telegram_bot, "notify_panel",
                        lambda *a, **k: avisos.append(a))
    job_id = panel_api._start_sync_job(
        "movie", "FILMES", {}, None, sources=SOURCES, mode="fresh")
    job = _wait_job(fake, job_id)
    assert chamado == []          # nem sincronizou, nem apagou (fresh)
    assert job[2] == "error"
    detail = job[3]["details"][0]
    assert "Fonte 2" in detail and "nada foi apagado" in detail
    assert "pb" not in detail and "password=pb" not in detail
    logs = " ".join(m for _l, m, _j in fake.logs)
    assert "password=pb" not in logs
    # Snapshot antigo intacto (não foi usado nem sobrescrito).
    assert len(fake.snapshots) == 1
    # Erro avisa (regra do Telegram: erro sempre avisa).
    assert avisos and avisos[0][-1]["status"] == "error"


def test_fonte_vazia_e_falha_clara_sem_apagar(fake, monkeypatch):
    # Fonte que responde sem nenhum item do tipo (link errado,
    # método errado, provedor fora) não é lista válida: nem prévia
    # parcial, nem sincronia — principalmente no modo do zero.
    def vazia(url):
        if url.startswith("http://b/"):
            return M3UList([])
        return _listas_por_url(url)

    monkeypatch.setattr(panel_api, "fetch_m3u", vazia)
    with pytest.raises(ValueError, match="Fonte 2.*nenhum filme"):
        panel_api._fetch_and_merge_sources(
            "movie", SOURCES, preview=True)
    chamado = []
    monkeypatch.setattr(panel_api, "run_sync",
                        lambda *a, **k: chamado.append(1))
    job_id = panel_api._start_sync_job(
        "movie", "FILMES", {}, None, sources=SOURCES, mode="fresh")
    job = _wait_job(fake, job_id)
    assert chamado == []
    assert job[2] == "error"
    assert "nenhum filme" in job[3]["details"][0]
    assert "nada foi apagado" in job[3]["details"][0]


def test_automatica_usa_fontes_salvas_e_nunca_do_zero(monkeypatch):
    models.init_db()
    with models.session() as s:
        p = models.Panel(code="fontes-" + secrets.token_hex(4),
                         status="active",
                         expires_at=datetime(2030, 1, 1))
        s.add(p)
        s.commit()
        panel_id = p.id
    db = TenantDB(panel_id)
    db.set_setting("auto_sync_movie",
                   json.dumps({"enabled": True, "time": "03:00"}))
    db.set_setting("sync_config_movie", json.dumps({
        "kind": "movie", "url": SOURCES[0]["url"], "source": "m3u",
        "sources": SOURCES, "bouquet": "FILMES", "mappings": {},
        "selected": ["Ação"], "mode": "fresh"}))
    capturado = {}
    monkeypatch.setattr(
        panel_api, "_start_sync_job",
        lambda *a, **k: capturado.update(args=a, kwargs=k))
    scheduler._panel_auto_sync(
        panel_id, datetime(2026, 12, 15, 3, 0))
    assert capturado["kwargs"]["sources"] == SOURCES
    assert capturado["kwargs"]["mode"] == "update"  # nunca do zero
    assert capturado["kwargs"]["automatic"] is True


# ---------------- sincronia de verdade (alvo local) ----------------
def test_run_sync_com_mesclagem_e_relatorio():
    models.init_db()
    with models.session() as s:
        p = models.Panel(code="fontes-" + secrets.token_hex(4),
                         status="active",
                         expires_at=datetime(2030, 1, 1))
        s.add(p)
        s.commit()
        panel_id = p.id
    db = TenantDB(panel_id)
    target = LocalTarget(db)
    merged, stats, _ = sync_sources.merge_lists(
        [_listas_por_url(SOURCES[0]["url"]),
         _listas_por_url(SOURCES[1]["url"])], "movie",
        [{"method": "m3u", "host": "a"}, {"method": "m3u", "host": "b"}])
    summary = run_sync(db, target, merged, "movie", "",
                       urls=[s["url"] for s in SOURCES],
                       source_stats=stats)
    assert summary["inserted"] == 3
    assert summary["sources"][1]["duplicates_skipped"] == 1
    relatorio = report_text(summary)
    assert "Fonte 1 (M3U, a)" in relatorio
    assert "Fonte 2 (M3U, b)" in relatorio
    assert "password" not in relatorio
    # Texto de adicionados (Telegram/WhatsApp) no formato de sempre,
    # sem cabeçalho de contagens da mesclagem.
    texto = added_text("movie", summary)
    assert "Filme Três" in texto and "Fonte 2" not in texto


# ---------------- endpoints: prévia, isolamento, 401 ----------------
def _host(code):
    return {"X-Alpsync-Host": f"{code}.alpsync.xyz"}


def _make_panel(code):
    data = services.create_standalone_panel(
        "admin", None, code, utcnow_dt() + timedelta(days=30))
    client = TestClient(app)
    r = client.post("/api/auth/login", headers=_host(code), json={
        "username": "admin", "password": data["panel_temp_password"]})
    assert r.status_code == 200, r.text
    return data["panel"], client


def test_endpoints_previa_isolamento_e_sem_login_401(monkeypatch):
    models.init_db()
    code_a = "fontes-a-" + secrets.token_hex(3)
    code_b = "fontes-b-" + secrets.token_hex(3)
    panel_a, ca = _make_panel(code_a)
    _panel_b, cb = _make_panel(code_b)

    anon = TestClient(app)
    for method, path in [
            ("GET", "/api/sync/config?kind=movie"),
            ("POST", "/api/sync/config"),
            ("POST", "/api/m3u/read"),
            ("GET", "/api/m3u/snapshot?kind=movie"),
            ("POST", "/api/sync/movie")]:
        r = anon.request(method, path, headers=_host(code_a), json={})
        assert r.status_code == 401, (method, path, r.status_code)

    # Configuração antiga (fonte única) salva e migra como Fonte 1.
    r = ca.post("/api/sync/config", headers=_host(code_a), json={
        "kind": "movie", "url": SOURCES[0]["url"], "source": "m3u",
        "bouquet": "FILMES", "mappings": {"Ação": "AÇÃO"},
        "selected": ["Ação"], "mode": "update"})
    assert r.status_code == 200, r.text
    assert r.json()["config"]["sources"] == [SOURCES[0]]

    monkeypatch.setattr(panel_api, "fetch_m3u", _listas_por_url)
    # Adiciona a Fonte 2 e lê: prévia por fonte + total, mapeamento
    # salvo preservado, categoria nova (Drama) aparece desmarcada
    # pelo critério da tela (selected continua só com Ação).
    r = ca.post("/api/m3u/read", headers=_host(code_a), json={
        "kind": "movie", "sources": SOURCES})
    assert r.status_code == 200, r.text
    out = r.json()
    assert out["counts"]["movies"] == 3
    assert [s["kept_items"] for s in out["sources_preview"]] == [2, 1]
    assert out["sources_preview"][1]["duplicates_skipped"] == 1
    assert out["merge_total"]["titles"] == 3
    assert "password" not in json.dumps(out["sources_preview"])
    cats = {c["name"]: c["count"] for c in out["category_counts"]
            if c["kind"] == "movie"}
    assert cats == {"Ação": 2, "Drama": 1}
    assert out["saved_config"]["mappings"] == {"Ação": "AÇÃO"}
    assert out["saved_config"]["selected"] == ["Ação"]

    # Salva com as duas fontes; snapshot abre com a prévia guardada.
    r = ca.post("/api/sync/config", headers=_host(code_a), json={
        "kind": "movie", "sources": SOURCES, "bouquet": "FILMES",
        "mappings": {"Ação": "AÇÃO", "Drama": "DRAMA"},
        "selected": ["Ação", "Drama"], "mode": "update"})
    assert r.status_code == 200, r.text
    assert r.json()["config"]["url"] == SOURCES[0]["url"]
    snap = ca.get("/api/m3u/snapshot?kind=movie",
                  headers=_host(code_a)).json()
    assert snap["sources_stale"] is False
    assert snap["saved_config"]["sources"] == SOURCES
    assert snap["sources_preview"][1]["host"] == "b"

    # Mudou as fontes salvas sem reler: prévia fica marcada velha.
    r = ca.post("/api/sync/config", headers=_host(code_a), json={
        "kind": "movie", "sources": SOURCES[:1], "bouquet": "FILMES",
        "mappings": {}, "selected": [], "mode": "update"})
    assert r.status_code == 200, r.text
    snap = ca.get("/api/m3u/snapshot?kind=movie",
                  headers=_host(code_a)).json()
    assert snap["sources_stale"] is True

    # Isolamento: painel B não vê config nem leitura do A.
    cfg_b = cb.get("/api/sync/config?kind=movie",
                   headers=_host(code_b)).json()
    assert cfg_b["config"] is None
    assert cb.get("/api/m3u/snapshot?kind=movie",
                  headers=_host(code_b)).status_code == 404

    # Log do painel A sem credencial das fontes.
    with models.session() as s:
        logs = " ".join(
            row.message for row in s.query(models.PanelLog)
            .filter_by(panel_id=panel_a["id"]).all())
    assert "password=pa" not in logs and "password=pb" not in logs
    assert "Fonte 2" in logs


def test_previa_series_api_catalogo(monkeypatch):
    import app.panel.xtream as xtream

    def fake_api_get(session, base, user, pw, action, extra=None,
                     timeout=30):
        if action == "get_series_categories":
            return [{"category_id": "1", "category_name": "Séries"}]
        return [{"name": "Série X", "category_id": "1"},
                {"name": "Série Y", "category_id": "1"}]

    monkeypatch.setattr(xtream, "_api_get", fake_api_get)
    lst = xtream.fetch_api_catalog_items(
        "http://prov/get.php?username=u&password=p", "series")
    assert [i.series for i in lst.items] == ["Série X", "Série Y"]
    assert all(i.season == 0 and i.episode == 0 for i in lst.items)


# ---------------- tela e novidade ----------------
def test_tela_fontes_e_novidade():
    js = Path("app/static/panel/app.js").read_text(encoding="utf-8")
    html = Path("app/static/panel/index.html").read_text(
        encoding="utf-8")
    # Fontes com prioridade visível, adicionar/remover/reordenar e
    # método por fonte — só Filmes/Séries (multiSource).
    assert "const multiSource = kind !== 'channel';" in js
    assert 'id="sync-sources"' in js and 'id="source-add"' in js
    assert "principal (prioridade total)" in js
    assert "complemento (só adiciona o que falta)" in js
    assert "Subir prioridade" in js and "Remover fonte" in js
    assert "Prévia da mesclagem de fontes" in js
    assert "sourcesPreviewHtml" in js
    # Critério claro na tela, incluindo qualidade e falha de fonte.
    assert "Full HD, 4K ou cinema conta como o mesmo item" in js
    assert "nada é apagado" in js
    # Payloads levam as fontes; logo nas capas não regrediu.
    assert "sources, url: sources[0].url" in js
    assert "coverLogoHtml(kind)" in js
    assert "Logo nas capas" in js
    # Assets versionados para esta função.
    assert "app.js?v=20261214-banner-video-novidades" in html
    assert "style.css?v=20261214-banner-video-novidades" in html
    # Mexer numa fonte depois de ler trava o Iniciar até ler de novo.
    assert "markSourcesChanged" in js
    assert "As fontes mudaram depois da leitura" in js
    # Novidade cadastrada, em linguagem simples.
    from app.models import _SEED_RELEASE_NOTES
    nota = [n for n in _SEED_RELEASE_NOTES
            if n[0] == "mesclagem-fontes-20261214"]
    assert nota and "Fonte 1 é a principal" in nota[0][2]
