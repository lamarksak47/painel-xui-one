"""Sincronia baixa a lista NOVA antes de sincronizar (pedido do Alan
em 13/12/2026): manual e automática nunca usam o snapshot antigo.
Se o download falhar, não sincroniza com a lista velha."""
import time

import pytest

from app import panel_api
from app.panel.m3u import M3UItem, M3UList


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


def _list(n_movies):
    return M3UList([M3UItem(name=f"Filme {i}", url=f"http://x/movie/{i}.mp4",
                            group="Filmes", kind="movie")
                    for i in range(n_movies)])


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


def test_manual_baixa_lista_nova_e_compara_com_ela(fake, monkeypatch):
    # Snapshot antigo com 1 filme; a lista nova tem 3.
    fake.save_snapshot("http://prov/lista.m3u", {"movies": 1}, [])
    baixadas = []
    monkeypatch.setattr(panel_api, "fetch_m3u",
                        lambda url: baixadas.append(url) or _list(3))
    visto = {}

    def fake_run_sync(db, tgt, lst, kind, bouquet, **kw):
        visto["qty"] = len(lst.movies)
        summary = {"job_id": kw["job_id"], "kind": kind, "status": "done",
                   "inserted": 2, "updated": 0, "skipped": 1}
        db.save_job(kw["job_id"], kind, bouquet, "done", summary)
        return summary

    monkeypatch.setattr(panel_api, "run_sync", fake_run_sync)
    job_id = panel_api._start_sync_job(
        "movie", "FILMES", {}, None, source="m3u",
        url="http://prov/lista.m3u")
    _wait_job(fake, job_id)
    assert baixadas == ["http://prov/lista.m3u"]
    assert visto["qty"] == 3  # contagem da lista nova, não do snapshot
    # Snapshot atualizado com a leitura nova.
    assert fake.snapshots[-1]["counts"]["movies"] == 3
    msgs = " ".join(m for _, m, _ in fake.logs)
    assert "Baixando a lista M3U nova" in msgs
    assert "Lista nova baixada" in msgs


def test_automatica_baixa_lista_nova(fake, monkeypatch):
    baixadas = []
    monkeypatch.setattr(panel_api, "fetch_m3u",
                        lambda url: baixadas.append(url) or _list(2))
    monkeypatch.setattr(panel_api, "_wait_heavy_clear",
                        lambda **kw: True)
    def fake_run(db, tgt, lst, kind, bouquet, **kw):
        summary = {"job_id": kw["job_id"], "kind": kind, "status": "done",
                   "inserted": 0, "updated": 0, "skipped": 2}
        db.save_job(kw["job_id"], kind, bouquet, "done", summary)
        return summary

    monkeypatch.setattr(panel_api, "run_sync", fake_run)
    job_id = panel_api._start_sync_job(
        "movie", "FILMES", {}, None, source="m3u",
        url="http://prov/lista.m3u", mode="update", automatic=True)
    _wait_job(fake, job_id)
    assert baixadas == ["http://prov/lista.m3u"]


def test_falha_no_download_nao_sincroniza_com_lista_antiga(fake, monkeypatch):
    fake.save_snapshot("http://prov/lista.m3u", {"movies": 1}, [])

    def falha(url):
        raise RuntimeError("HTTP 404")

    monkeypatch.setattr(panel_api, "fetch_m3u", falha)
    chamado = []
    monkeypatch.setattr(panel_api, "run_sync",
                        lambda *a, **k: chamado.append(1))
    job_id = panel_api._start_sync_job(
        "movie", "FILMES", {}, None, source="m3u",
        url="http://prov/lista.m3u")
    job = _wait_job(fake, job_id)
    assert chamado == []  # não sincronizou com o snapshot antigo
    assert job[2] == "error"
    assert "Não foi possível baixar a lista M3U nova" in \
        job[3]["details"][0]


def test_api_busca_dados_novos(fake, monkeypatch):
    import app.panel.xtream as xtream
    buscadas = []
    monkeypatch.setattr(xtream, "fetch_api_items",
                        lambda url, kind: buscadas.append((url, kind))
                        or _list(4))
    lst = panel_api._fetch_fresh_list("movie", "api",
                                      "http://prov/get.php?x=1",
                                      job_id="j1")
    assert buscadas and len(lst.movies) == 4
    assert fake.snapshots[-1]["counts"]["movies"] == 4


def test_tela_de_log_zerada_a_cada_sincronia():
    from pathlib import Path
    js = Path("app/static/panel/app.js").read_text(encoding="utf-8")
    # Helper limpa os dois lados: log geral e adicionados/atualizados.
    assert "function resetSyncLog()" in js
    assert "$('#sync-log')" in js and "$('#sync-added-text')" in js
    # Zerado ao clicar Iniciar e ao começar a acompanhar o job.
    assert js.count("resetSyncLog();") >= 2
    # Abertura da tela não ressuscita log/resultado da sincronia
    # anterior (histórico fica nos relatórios/jobs).
    assert "const last = mine[0];" not in js


def test_snapshot_carrega_configuracao_salva(fake, monkeypatch):
    # Regressão 13/12: o endpoint /api/m3u/snapshot sumiu numa edição e
    # a tela abria sem a configuração das categorias, mesmo salva.
    import json as _json
    cfg = {"kind": "movie", "url": "http://prov/lista.m3u",
           "bouquet": "FILMES", "adult_bouquet": "",
           "mappings": {"Filmes": "FILMES"}, "adult": {},
           "selected": ["Filmes"], "mode": "update", "source": "m3u"}
    fake.settings["sync_config_movie"] = _json.dumps(cfg)
    fake.settings["m3u_summary"] = _json.dumps({
        "url": "http://prov/lista.m3u",
        "counts": {"movies": 3, "series": 0, "episodes": 0, "channels": 0},
        "category_counts": [{"name": "Filmes", "kind": "movie", "count": 3},
                            {"name": "Nova", "kind": "movie", "count": 1}],
        "series": [], "sample": [], "item_count": 4})
    fake.save_snapshot("http://prov/lista.m3u", {"movies": 3}, [])
    monkeypatch.setattr(panel_api, "_target_counts",
                        lambda: {"movie": 1, "series": 0, "episodes": 0,
                                 "channel": 0})
    monkeypatch.setattr(panel_api, "_xui_categories_for",
                        lambda target, kind: [{"name": "FILMES",
                                               "kind": "movie",
                                               "is_adult": False}])
    out = panel_api.m3u_snapshot("movie", user=object())
    assert out["saved_config"]["selected"] == ["Filmes"]
    assert out["saved_config"]["mappings"] == {"Filmes": "FILMES"}
    assert out["saved_config"]["bouquet"] == "FILMES"
    assert [c["name"] for c in out["category_counts"]] == ["Filmes", "Nova"]


def test_baixar_lista_nova_preserva_configuracao(fake, monkeypatch):
    import json as _json
    cfg = {"kind": "movie", "url": "http://prov/lista.m3u",
           "selected": ["Filmes"], "mappings": {"Filmes": "FILMES"}}
    fake.settings["sync_config_movie"] = _json.dumps(cfg)
    monkeypatch.setattr(panel_api, "fetch_m3u", lambda url: _list(5))
    panel_api._fetch_fresh_list("movie", "m3u", "http://prov/lista.m3u",
                                job_id="j2")
    assert _json.loads(fake.settings["sync_config_movie"]) == cfg


def test_categoria_nova_entra_desmarcada_sem_desfazer_salvas():
    from pathlib import Path
    js = Path("app/static/panel/app.js").read_text(encoding="utf-8")
    # Com configuração salva, só marca quem estava salvo; categoria
    # nova da lista entra desmarcada para o cliente decidir.
    assert "const checked = saved ? S.selected.has(c.name) : true;" in js
    # A tela abre carregando a configuração salva pelo snapshot.
    assert "/api/m3u/snapshot?kind=" in js
