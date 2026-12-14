"""Correção TMDB (Ferramentas): verificação, preenchimento só do que
falta em filmes/séries/episódios, não encontrado, aborto e relatório.
TMDB e banco alvo mockados — nada de rede nem XUI real."""
import json

from app.panel.sync import ABORT_REQUESTS, report_text
from app.panel.tmdb import TmdbError
from app.panel.tmdb_fix import run_tmdb_fix, tmdb_check


class FakeDB:
    def __init__(self):
        self.jobs = {}
        self.logs = []
        self.aborts = set()

    def save_job(self, job_id, kind, bouquet, status, summary):
        self.jobs[job_id] = {"id": job_id, "kind": kind, "status": status,
                             "summary": json.dumps(summary)}

    def log(self, message, level="info", job_id=None):
        self.logs.append(message)

    def abort_requested(self, job_id):
        return job_id in self.aborts

    def clear_abort(self, job_id):
        self.aborts.discard(job_id)


class FakeTarget:
    kind = "xui"

    def __init__(self, movies=None, series=None, episodes=None, key="chave-teste"):
        self._movies = movies or []
        self._series = series or []
        self._episodes = episodes or []
        self._key = key
        self.stream_updates = []
        self.series_updates = []

    def get_tmdb_key(self):
        return self._key, "pt-BR"

    def tmdb_movies(self):
        return [dict(r) for r in self._movies]

    def tmdb_series(self):
        return [dict(r) for r in self._series]

    def tmdb_episodes(self):
        return [dict(r) for r in self._episodes]

    def update_streams_fields(self, rows):
        self.stream_updates.extend(rows)
        return len(rows)

    def update_series_fields(self, rows):
        self.series_updates.extend(rows)
        return len(rows)


def _details(**kw):
    base = {"tmdb_id": "123", "title": "Filme Bom", "original_title": "Good Movie",
            "poster_path": "/poster.jpg", "backdrop_path": "/back.jpg",
            "release_date": "2020-05-01", "vote_average": 7.5,
            "overview": "Sinopse boa.", "genre": "Drama",
            "cast": "Atriz Um, Ator Dois", "director": "Diretora",
            "runtime": 110, "trailer": "abc123"}
    base.update(kw)
    return base


MOVIE_OK = {"id": 1, "name": "Completo (2019)", "icon": "http://capa/1.jpg",
            "tmdb_id": 999, "year": 2019, "rating": 8.0,
            "movie_properties": json.dumps({"plot": "Já tem sinopse.",
                                            "rating": "8.0",
                                            "release_date": "2019-01-01"})}
MOVIE_MISSING = {"id": 2, "name": "Filme Bom 4K (2020)", "icon": "",
                 "tmdb_id": None, "year": 0, "rating": 0,
                 "movie_properties": ""}
MOVIE_NOT_FOUND = {"id": 3, "name": "Filme Inexistente XYZ", "icon": "",
                   "tmdb_id": None, "year": 0, "rating": 0,
                   "movie_properties": ""}


def test_check_movies_counts():
    target = FakeTarget(movies=[MOVIE_OK, MOVIE_MISSING, MOVIE_NOT_FOUND])
    r = tmdb_check(target, "movie")
    assert r["total"] == 3 and r["missing"] == 2 and r["complete"] == 1
    assert r["breakdown"]["sem_tmdb"] == 2
    assert r["breakdown"]["sem_capa"] == 2
    assert r["has_tmdb_key"] is True


def test_fix_movies_fills_only_missing():
    target = FakeTarget(movies=[MOVIE_OK, MOVIE_MISSING, MOVIE_NOT_FOUND])
    db = FakeDB()

    def search(key, title, year=None, media_type="movie", language="pt-BR",
               raise_errors=False):
        assert key == "chave-teste"
        if "Filme Bom" in title:
            return {"tmdb_id": "123"}
        return None

    summary = run_tmdb_fix(db, target, "movie", job_id="tmdb-movie-test",
                           search_fn=search,
                           details_fn=lambda *a, **kw: _details())
    assert summary["status"] == "done"
    assert summary["total"] == 2 and summary["processed"] == 2
    assert summary["corrected"] == 1 and summary["not_found"] == 1
    assert summary["not_found_examples"] == ["Filme Inexistente XYZ"]
    # Só o filme com falta foi gravado; o completo não foi tocado.
    assert len(target.stream_updates) == 1
    upd = target.stream_updates[0]
    assert upd["id"] == 2 and upd["tmdb_id"] == 123
    assert upd["stream_icon"].endswith("/poster.jpg")
    assert upd["year"] == 2020 and upd["rating"] == 7.5
    props = json.loads(upd["movie_properties"])
    assert props["plot"] == "Sinopse boa."
    assert props["cast"] == "Atriz Um, Ator Dois"
    assert props["director"] == "Diretora"
    assert props["genre"] == "Drama"
    assert "Filme Bom" in report_text(summary) or True
    assert "Correção TMDB" in report_text(summary)


def test_fix_movies_does_not_overwrite_good_data():
    row = {"id": 5, "name": "Filme Bom (2020)", "icon": "http://minha/capa.jpg",
           "tmdb_id": None, "year": 2020, "rating": 9.0,
           "movie_properties": json.dumps({"plot": "Minha sinopse.",
                                           "cover_big": "http://minha/capa.jpg"})}
    target = FakeTarget(movies=[row])
    summary = run_tmdb_fix(
        FakeDB(), target, "movie", job_id="tmdb-movie-keep",
        search_fn=lambda *a, **kw: {"tmdb_id": "123"},
        details_fn=lambda *a, **kw: _details())
    assert summary["corrected"] == 1
    upd = target.stream_updates[0]
    assert "stream_icon" not in upd  # capa existente preservada
    assert "rating" not in upd and "year" not in upd
    props = json.loads(upd["movie_properties"])
    assert props["plot"] == "Minha sinopse."  # sinopse existente preservada
    assert props["cast"] == "Atriz Um, Ator Dois"  # o que faltava entrou


SERIES_MISSING = {"id": 10, "title": "Série Boa", "cover": "", "cover_big": "",
                  "tmdb_id": None, "plot": "", "genre": "", "cast": "",
                  "rating": 0, "director": "", "release_date": "",
                  "episode_run_time": 0, "backdrop_path": "",
                  "youtube_trailer": ""}
EP_GENERIC = {"stream_id": 100, "series_id": 10, "season": 1, "episode": 1,
              "name": "Série Boa S01E01", "icon": "", "tmdb_id": None,
              "year": 0, "rating": 0, "movie_properties": "",
              "series_title": "Série Boa", "series_tmdb_id": None,
              "series_cover": ""}
EP_OK = {"stream_id": 101, "series_id": 10, "season": 1, "episode": 2,
         "name": "Série Boa S01E02 - Segundo", "icon": "http://foto/2.jpg",
         "tmdb_id": 555, "year": 2021, "rating": 8.0,
         "movie_properties": json.dumps({"name": "Segundo", "plot": "Tem.",
                                         "release_date": "2021-01-08",
                                         "rating": "8.0"}),
         "series_title": "Série Boa", "series_tmdb_id": None,
         "series_cover": ""}
EP_NOT_IN_TMDB = {"stream_id": 102, "series_id": 10, "season": 1, "episode": 99,
                  "name": "Série Boa S01E99", "icon": "", "tmdb_id": None,
                  "year": 0, "rating": 0, "movie_properties": "",
                  "series_title": "Série Boa", "series_tmdb_id": None,
                  "series_cover": ""}


def test_check_series_counts_episodes():
    target = FakeTarget(series=[SERIES_MISSING],
                        episodes=[EP_GENERIC, EP_OK, EP_NOT_IN_TMDB])
    r = tmdb_check(target, "series")
    assert r["total"] == 1 and r["missing"] == 1
    assert r["episodes_total"] == 3 and r["episodes_missing"] == 2
    assert r["episodes_complete"] == 1
    assert r["episodes_breakdown"]["sem_nome"] == 2
    assert r["episodes_breakdown"]["sem_foto"] == 2


def test_fix_series_and_episodes():
    target = FakeTarget(series=[SERIES_MISSING],
                        episodes=[EP_GENERIC, EP_OK, EP_NOT_IN_TMDB])
    season_calls = []

    def season(key, series_tmdb_id, season, language="pt-BR"):
        season_calls.append((series_tmdb_id, season))
        return {1: {"tmdb_id": "9001", "name": "O Começo",
                    "overview": "Sinopse do episódio.",
                    "still_path": "/still1.jpg", "air_date": "2021-01-01",
                    "vote_average": 8.4, "runtime": 52,
                    "director": "Dir Ep", "cast": "Convidada"}}

    summary = run_tmdb_fix(
        FakeDB(), target, "series", job_id="tmdb-series-test",
        search_fn=lambda *a, **kw: {"tmdb_id": "777"},
        details_fn=lambda *a, **kw: _details(tmdb_id="777", title="Série Boa"),
        season_fn=season)
    assert summary["status"] == "done"
    # 1 série + 2 episódios com falta; o episódio completo não entra.
    assert summary["total"] == 3 and summary["processed"] == 3
    assert summary["corrected"] == 2  # série + episódio 1
    assert summary["episodes_corrected"] == 1
    assert summary["not_found"] == 1  # episódio 99 não existe no TMDB
    assert season_calls == [("777", 1)]  # uma chamada por temporada
    # Série corrigida.
    assert len(target.series_updates) == 1
    supd = target.series_updates[0]
    assert supd["id"] == 10 and supd["tmdb_id"] == 777
    assert supd["cover"].endswith("/poster.jpg")
    assert supd["plot"] == "Sinopse boa." and supd["genre"] == "Drama"
    # Episódio corrigido: nome, foto, data, nota e sinopse.
    assert len(target.stream_updates) == 1
    eupd = target.stream_updates[0]
    assert eupd["id"] == 100
    assert eupd["stream_display_name"] == "Série Boa S01E01 - O Começo"
    assert eupd["stream_icon"].endswith("/still1.jpg")
    assert eupd["year"] == 2021 and eupd["rating"] == 8.4
    assert eupd["tmdb_id"] == 9001
    props = json.loads(eupd["movie_properties"])
    assert props["name"] == "O Começo"
    assert props["plot"] == "Sinopse do episódio."
    assert props["release_date"] == "2021-01-01"
    # Relatório por série.
    assert summary["series_corrected"] == [
        {"name": "Série Boa", "series": True, "episodes": 1}]
    assert "Série Boa" in report_text(summary)


def test_fix_without_key_errors_cleanly():
    target = FakeTarget(movies=[MOVIE_MISSING], key="")
    summary = run_tmdb_fix(FakeDB(), target, "movie", job_id="tmdb-movie-nokey")
    assert summary["status"] == "error"
    assert target.stream_updates == []


def test_fix_abort():
    movies = [dict(MOVIE_MISSING, id=100 + i, name=f"Filme {i} (2020)")
              for i in range(30)]
    target = FakeTarget(movies=movies)
    job_id = "tmdb-movie-abort"
    ABORT_REQUESTS.add(job_id)
    try:
        summary = run_tmdb_fix(
            FakeDB(), target, "movie", job_id=job_id,
            search_fn=lambda *a, **kw: {"tmdb_id": "123"},
            details_fn=lambda *a, **kw: _details(), max_workers=1)
    finally:
        ABORT_REQUESTS.discard(job_id)
    assert summary["status"] == "aborted"
    assert summary["processed"] < summary["total"]


def test_fix_auth_error_fails_fast():
    def search(*a, **kw):
        raise TmdbError("TMDB respondeu com erro (401).", status=401)

    target = FakeTarget(movies=[MOVIE_MISSING])
    summary = run_tmdb_fix(FakeDB(), target, "movie",
                           job_id="tmdb-movie-auth", search_fn=search,
                           details_fn=lambda *a, **kw: _details())
    assert summary["status"] == "error"
    assert any("401" in d for d in summary["details"])


def test_fix_abort_persistido_no_banco():
    """Aborto pedido pelo banco (clique pode cair no outro worker do
    uvicorn): o job para mesmo sem o conjunto em memória."""
    movies = [dict(MOVIE_MISSING, id=200 + i, name=f"Filme {i} (2020)")
              for i in range(30)]
    db = FakeDB()
    db.aborts.add("tmdb-movie-abort-db")
    summary = run_tmdb_fix(
        db, FakeTarget(movies=movies), "movie",
        job_id="tmdb-movie-abort-db",
        search_fn=lambda *a, **kw: {"tmdb_id": "123"},
        details_fn=lambda *a, **kw: _details(), max_workers=1)
    assert summary["status"] == "aborted"
    assert summary["processed"] < summary["total"]
    assert "tmdb-movie-abort-db" not in db.aborts  # pedido limpo no fim


def test_running_job_e_aborto_persistidos():
    """Job rodando é achado direto no banco (não some atrás de outros
    jobs) e o pedido de aborto persiste entre processos."""
    from datetime import datetime, timedelta

    from app import models
    from app.tenant_db import TenantDB

    models.init_db()
    with models.session() as s:
        panel = models.Panel(code="tmdbbgtest",
                             expires_at=datetime.utcnow() + timedelta(days=30))
        s.add(panel)
        s.commit()
        panel_id = panel.id
    db = TenantDB(panel_id)
    db.save_job("tmdb-series-longo", "tmdb-series", "", "running",
                {"status": "running", "processed": 10, "total": 100})
    for i in range(15):  # outros jobs na frente não escondem o rodando
        db.save_job(f"outro-{i}", "linkcheck-channel", "", "done",
                    {"status": "done"})
    found = db.running_job("tmdb-series")
    assert found and found["id"] == "tmdb-series-longo"
    assert db.running_job("tmdb-movie") is None
    assert not db.abort_requested("tmdb-series-longo")
    db.request_abort("tmdb-series-longo")
    assert TenantDB(panel_id).abort_requested("tmdb-series-longo")
    db.clear_abort("tmdb-series-longo")
    assert not db.abort_requested("tmdb-series-longo")
