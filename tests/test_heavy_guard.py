"""Proteção entre funções pesadas do painel: iniciar uma função com
outra rodando no mesmo painel exige confirmação explícita do cliente
(aviso OK/Cancelar na tela); duplicado do mesmo tipo continua
recusado; outro painel não é afetado; automática espera a vez."""
import pytest
from fastapi import HTTPException

from app import panel_api


class FakeDB:
    def __init__(self, jobs=None):
        self.jobs = jobs or []
        self.logs = []

    def running_jobs(self):
        return [j for j in self.jobs if j["status"] == "running"]

    def get_job(self, job_id):
        return next((j for j in self.jobs if j["id"] == job_id), None)

    def log(self, message, level="info", job_id=None):
        self.logs.append(message)

    def save_job(self, job_id, kind, bouquet, status, summary):
        for j in self.jobs:
            if j["id"] == job_id:
                j.update(kind=kind, status=status)
                return
        self.jobs.append({"id": job_id, "kind": kind, "status": status,
                          "started_at": "2026-12-12T12:00:00"})


def _job(kind, job_id="job-1", started="2026-12-12T12:00:00"):
    return {"id": job_id, "kind": kind, "status": "running",
            "started_at": started}


@pytest.fixture
def fake_db(monkeypatch):
    db = FakeDB()
    monkeypatch.setattr(panel_api, "db", db)
    return db


def test_sem_nada_rodando_inicia_direto(fake_db):
    assert panel_api._guard_heavy({}, "sincronia de séries",
                                  hard_kinds=("series",)) == []


def test_outra_funcao_rodando_sem_confirmacao_avisa(fake_db):
    fake_db.jobs = [_job("movie")]
    with pytest.raises(HTTPException) as exc:
        panel_api._guard_heavy({}, "sincronia de séries",
                               hard_kinds=("series",))
    assert exc.value.status_code == 409
    detail = exc.value.detail
    assert detail["code"] == "heavy_running"
    assert detail["running"][0]["label"] == "sincronia de filmes"
    assert "sincronia de filmes" in detail["message"]


def test_com_ok_do_cliente_inicia_e_registra(fake_db):
    fake_db.jobs = [_job("tmdb-series")]
    others = panel_api._guard_heavy({"confirm_heavy": True},
                                    "sincronia de filmes",
                                    hard_kinds=("movie",))
    assert [j["kind"] for j in others] == ["tmdb-series"]
    assert any("confirmação do cliente" in m for m in fake_db.logs)


def test_duplicado_do_mesmo_tipo_recusado_mesmo_com_ok(fake_db):
    fake_db.jobs = [_job("series")]
    with pytest.raises(HTTPException) as exc:
        panel_api._guard_heavy({"confirm_heavy": True},
                               "sincronia de séries",
                               hard_kinds=("series",))
    assert exc.value.status_code == 409
    assert "sincronia de séries" in exc.value.detail


def test_outro_painel_nao_e_afetado(monkeypatch):
    # running_jobs é escopado por panel_id no TenantDB: painel sem job
    # rodando não enxerga o job do vizinho.
    db_a = FakeDB([_job("movie")])
    db_b = FakeDB([])
    monkeypatch.setattr(panel_api, "db", db_b)
    assert panel_api._guard_heavy({}, "backup pelo Telegram",
                                  hard_kinds=("backup-telegram",)) == []
    monkeypatch.setattr(panel_api, "db", db_a)
    with pytest.raises(HTTPException):
        panel_api._guard_heavy({}, "backup pelo Telegram",
                               hard_kinds=("backup-telegram",))


def test_operacao_sincrona_registra_job_enquanto_roda(fake_db):
    with panel_api._heavy_operation("epg-apply"):
        running = fake_db.running_jobs()
        assert [j["kind"] for j in running] == ["epg-apply"]
        # outra função esbarra na trava durante a operação
        with pytest.raises(HTTPException):
            panel_api._guard_heavy({}, "sincronia de filmes",
                                   hard_kinds=("movie",))
    assert fake_db.running_jobs() == []
    assert fake_db.jobs[0]["status"] == "done"


def test_automatica_espera_e_nao_trava_em_outra_automatica(fake_db,
                                                          monkeypatch):
    monkeypatch.setattr(panel_api.time, "sleep", lambda s: None)
    # job automático próprio começou antes: não espera o que veio depois
    fake_db.jobs = [
        _job("movie", "sync-auto", "2026-12-12T12:00:00"),
        _job("series", "sync-outra", "2026-12-12T12:01:00"),
    ]
    assert panel_api._wait_heavy_clear(exclude_job_id="sync-auto",
                                       label="sincronia automática")
    # mas espera o que já estava rodando antes dela
    fake_db.jobs = [
        _job("tmdb-series", "tmdb-1", "2026-12-12T11:00:00"),
        _job("movie", "sync-auto", "2026-12-12T12:00:00"),
    ]
    calls = {"n": 0}

    def fake_sleep(_s):
        calls["n"] += 1
        fake_db.jobs[0]["status"] = "done"

    monkeypatch.setattr(panel_api.time, "sleep", fake_sleep)
    assert panel_api._wait_heavy_clear(exclude_job_id="sync-auto",
                                       label="sincronia automática")
    assert calls["n"] == 1
    assert any("aguardando" in m for m in fake_db.logs)


def test_automaticas_no_mesmo_segundo_nao_travam_uma_na_outra(
        fake_db, monkeypatch):
    # started_at tem precisão de segundo: duas automáticas
    # nascidas no mesmo segundo (ex.: Top 10 de filmes e de
    # séries) não podem esperar uma à outra até o tempo máximo.
    # Com o desempate pelo id, uma roda e a outra espera a vez.
    monkeypatch.setattr(panel_api.time, "sleep", lambda s: None)
    fake_db.jobs = [
        _job("top10-movie", "top10-movie-aaaa"),
        _job("top10-series", "top10-series-bbbb"),
    ]
    # A de menor id não espera a outra do mesmo segundo.
    assert panel_api._wait_heavy_clear(
        exclude_job_id="top10-movie-aaaa",
        label="atualização automática do Top 10 de filmes")
    # A de maior id espera — e segue quando a primeira termina.
    def fake_sleep(_s):
        fake_db.jobs[0]["status"] = "done"

    monkeypatch.setattr(panel_api.time, "sleep", fake_sleep)
    assert panel_api._wait_heavy_clear(
        exclude_job_id="top10-series-bbbb",
        label="atualização automática do Top 10 de séries")
