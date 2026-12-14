"""Banner e vídeo das novidades (sincronia Filmes/Séries).

Cobre: geração só com novidade (sem novidade nada é gerado),
banner e vídeo válidos, limite de capas (primeiras que
entraram, contagem total no material), adulto fora,
independência por tipo (banner/vídeo de filmes não mexem nos
de séries), capa que falha vira capa desenhada, logo do
cliente daquele tipo no material, retenção das últimas
gerações por tipo, isolamento entre painéis, download
autenticado, 401 sem login, disparo ao fim da sincronia
manual e automática, falha de geração sem quebrar a
sincronia e registro no relatório. Nada aqui toca XUI real:
capas falsas injetadas e alvo local/falso.
"""
import io
import json
import os
import secrets
import time
from datetime import timedelta

import pytest
from fastapi.testclient import TestClient
from PIL import Image

from app import config, models, panel_api, services
from app.main import app
from app.panel import promo_news
from app.panel.m3u import M3UItem, M3UList
from app.panel.sync import report_text, run_sync
from app.panel.target import LocalTarget
from app.tenant_db import TenantDB, utcnow_dt


def _cover_bytes(color=(30, 90, 140)):
    buf = io.BytesIO()
    Image.new("RGB", (400, 600), color).save(buf, "JPEG")
    return buf.getvalue()


def _items(n, kind="movie"):
    return [{"name": f"Novidade {i}",
             "cover": f"https://img.exemplo.com/{i}.jpg",
             "category": "FILMES | AÇÃO" if kind == "movie"
             else "SÉRIES | DRAMA"}
            for i in range(1, n + 1)]


class FakeSettingsDB:
    def __init__(self):
        self.settings = {}

    def get_setting(self, key, default=None):
        return self.settings.get(key, default)

    def set_setting(self, key, value):
        self.settings[key] = value


# ---------------- seleção e configuração ----------------
def test_selecao_limite_adulto_e_sem_repetir():
    items = _items(30)
    items.insert(0, {"name": "Adulto X", "cover": "x",
                     "adult": True})
    items.insert(1, {"name": "Novidade 1", "cover": "dup"})
    selected = promo_news.select_items(items)
    assert len(selected) == promo_news.MAX_SHOWN == 12
    assert [s["name"] for s in selected] == [
        f"Novidade {i}" for i in range(1, 13)]


def test_config_independente_por_tipo():
    db = FakeSettingsDB()
    cfg = promo_news.load_config(db)
    assert promo_news.enabled_for(cfg, "movie") == (False, False)
    cfg["movie"]["banner_enabled"] = True
    cfg["series"]["video_enabled"] = True
    promo_news.save_config(db, cfg)
    cfg = promo_news.load_config(db)
    assert promo_news.enabled_for(cfg, "movie") == (True, False)
    assert promo_news.enabled_for(cfg, "series") == (False, True)
    # Salvar um tipo não apaga o histórico do outro.
    cfg["movie"]["history"] = [{
        "id": "a" * 16, "created_at": "14/12/2026 03:00",
        "date_label": "14/12/2026", "new_count": 3,
        "shown_count": 3, "titles": ["A"],
        "banner": {"file": "a" * 16 + "-banner.jpg", "size": 10},
        "video": None}]
    promo_news.save_config(db, cfg)
    cfg = promo_news.load_config(db)
    cfg["series"]["banner_enabled"] = True
    promo_news.save_config(db, cfg)
    cfg = promo_news.load_config(db)
    assert len(cfg["movie"]["history"]) == 1
    assert promo_news.enabled_for(cfg, "movie") == (True, False)


# ---------------- geração ----------------
def test_gera_banner_e_video_validos(tmp_path):
    entry = promo_news.generate_files(
        str(tmp_path), 7, "movie", _items(3), 3, True, True,
        download_fn=lambda url: _cover_bytes())
    assert entry["shown_count"] == 3 and entry["new_count"] == 3
    banner = promo_news.file_path(
        str(tmp_path), 7, "movie", entry["banner"]["file"])
    with Image.open(banner) as img:
        assert img.format == "JPEG"
        assert img.size == (1080, 1080)
    video = promo_news.file_path(
        str(tmp_path), 7, "movie", entry["video"]["file"])
    with open(video, "rb") as f:
        header = f.read(12)
    assert header[4:8] == b"ftyp"  # MP4 válido
    assert os.path.getsize(video) > 10000
    assert entry["video"]["duration"] == pytest.approx(
        promo_news.INTRO_SECONDS + 3 * promo_news.COVER_SECONDS
        + promo_news.OUTRO_SECONDS, abs=0.1)


def test_limite_de_capas_com_centenas_de_novos(tmp_path):
    entry = promo_news.generate_files(
        str(tmp_path), 7, "series", _items(300, "series"), 300,
        True, False, download_fn=lambda url: _cover_bytes())
    assert entry["shown_count"] == 12
    assert entry["new_count"] == 300
    assert entry["video"] is None and entry["banner"]
    assert entry["titles"] == [f"Novidade {i}"
                                for i in range(1, 13)]


def test_sem_novidade_nao_gera_nada(tmp_path):
    with pytest.raises(promo_news.PromoError, match="Sem novidade"):
        promo_news.generate_files(
            str(tmp_path), 7, "movie", [], 0, True, True,
            download_fn=lambda url: _cover_bytes())
    with pytest.raises(promo_news.PromoError, match="desligados"):
        promo_news.generate_files(
            str(tmp_path), 7, "movie", _items(2), 2, False, False,
            download_fn=lambda url: _cover_bytes())
    assert not os.path.exists(
        promo_news.kind_dir(str(tmp_path), 7, "movie")) \
        or os.listdir(
            promo_news.kind_dir(str(tmp_path), 7, "movie")) == []


def test_capa_que_falha_e_logo_do_cliente(tmp_path):
    logo = Image.new("RGBA", (200, 100), (0, 0, 0, 0))
    draw_img = Image.new("RGBA", (120, 60), (20, 184, 166, 255))
    logo.alpha_composite(draw_img, (40, 20))

    def download(url):
        if url.endswith("/2.jpg"):
            raise ValueError("capa quebrada")
        return _cover_bytes()

    entry = promo_news.generate_files(
        str(tmp_path), 9, "series", _items(2, "series"), 2,
        True, False, logo_img=logo, download_fn=download)
    assert entry["banner"]
    assert "1 capa(s) não puderam ser baixadas" \
        in entry["warning"]


def test_retencao_ultimas_geracoes_por_tipo(tmp_path):
    db = FakeSettingsDB()
    data_dir = str(tmp_path)
    for kind in ("movie", "series"):
        folder = promo_news.kind_dir(data_dir, 5, kind)
        os.makedirs(folder, exist_ok=True)
    for i in range(7):
        gen = f"{i:016x}"
        name = f"{gen}-banner.jpg"
        with open(os.path.join(
                promo_news.kind_dir(data_dir, 5, "movie"), name),
                "wb") as f:
            f.write(b"banner")
        promo_news.record_generation(db, data_dir, 5, "movie", {
            "id": gen, "created_at": "14/12/2026 03:00",
            "date_label": "14/12/2026", "sync_job_id": "",
            "new_count": 1, "shown_count": 1, "titles": ["A"],
            "banner": {"file": name, "size": 6}, "video": None,
            "warning": ""})
    cfg = promo_news.load_config(db)
    assert len(cfg["movie"]["history"]) == promo_news.MAX_HISTORY
    files = sorted(os.listdir(
        promo_news.kind_dir(data_dir, 5, "movie")))
    assert len(files) == promo_news.MAX_HISTORY
    # As mais antigas saíram; as últimas ficaram.
    assert f"{0:016x}-banner.jpg" not in files
    assert f"{6:016x}-banner.jpg" in files
    # O outro tipo não foi tocado.
    assert cfg["series"]["history"] == []


# ---------------- coletor da sincronia ----------------
def _make_panel(code):
    data = services.create_standalone_panel(
        "admin", None, code, utcnow_dt() + timedelta(days=30))
    client = TestClient(app)
    r = client.post("/api/auth/login", headers=_host(code), json={
        "username": "admin",
        "password": data["panel_temp_password"]})
    assert r.status_code == 200, r.text
    return data["panel"], client


def _host(code):
    return {"X-Alpsync-Host": f"{code}.alpsync.xyz"}


def test_coletor_filme_novo_sem_adulto_e_serie_atualizada():
    models.init_db()
    code = "promo-col-" + secrets.token_hex(3)
    panel, _client = _make_panel(code)
    db = TenantDB(panel["id"])
    target = LocalTarget(db)
    movies = M3UList([
        M3UItem(name="Filme Novo", url="http://x/m/1.mp4",
                group="Filmes", kind="movie",
                tvg_logo="https://img.exemplo.com/m1.jpg"),
        M3UItem(name="Filme Adulto", url="http://x/m/2.mp4",
                group="Adultos", kind="movie",
                tvg_logo="https://img.exemplo.com/m2.jpg"),
    ])
    collector = []
    summary = run_sync(db, target, movies, "movie", "",
                       adult_map={"Adultos": True},
                       new_items_collector=collector)
    assert summary["inserted"] == 2
    assert [c["name"] for c in collector] == ["Filme Novo"]
    assert collector[0]["cover"].endswith("/m1.jpg")

    def ep(series, n):
        return M3UItem(
            name=f"{series} S01E{n:02d}",
            url=f"http://x/s/{series}/{n}.mp4", group="Séries",
            kind="series", series=series, season=1, episode=n,
            tvg_logo=f"https://img.exemplo.com/{series}.jpg")

    collector2 = []
    run_sync(db, target, M3UList([ep("Serie A", 1),
                                  ep("Serie B", 1)]),
             "series", "", new_items_collector=collector2)
    assert [c["name"] for c in collector2] == ["Serie A",
                                               "Serie B"]
    # Segunda sincronia: A ganha episódio novo, B igual, C nova.
    collector3 = []
    summary3 = run_sync(
        db, target,
        M3UList([ep("Serie A", 1), ep("Serie A", 2),
                 ep("Serie B", 1), ep("Serie C", 1)]),
        "series", "", new_items_collector=collector3)
    assert summary3["series_new_count"] == 1
    assert summary3["series_updated_count"] == 1
    assert [c["name"] for c in collector3] == ["Serie A",
                                               "Serie C"]


# ---------------- endpoints: isolamento + 401 ----------------
def test_endpoints_isolamento_download_e_401():
    models.init_db()
    code_a = "promo-a-" + secrets.token_hex(3)
    code_b = "promo-b-" + secrets.token_hex(3)
    panel_a, ca = _make_panel(code_a)
    _panel_b, cb = _make_panel(code_b)

    anon = TestClient(app)
    for method, path in [
            ("GET", "/api/sync/promo?kind=movie"),
            ("POST", "/api/sync/promo/config"),
            ("GET", "/api/sync/promo/download?kind=movie"
                    "&gen=" + "a" * 16 + "&file=banner")]:
        r = anon.request(method, path, headers=_host(code_a),
                         json={"kind": "movie"})
        assert r.status_code == 401, (method, path, r.status_code)

    # Ligar banner de filmes no A não mexe em séries nem no B.
    r = ca.post("/api/sync/promo/config", headers=_host(code_a),
                json={"kind": "movie", "banner_enabled": True,
                      "video_enabled": False})
    assert r.status_code == 200, r.text
    assert r.json()["config"] == {
        "banner_enabled": True, "video_enabled": False,
        "last_error": ""}
    st = ca.get("/api/sync/promo?kind=series",
                headers=_host(code_a)).json()
    assert st["config"]["banner_enabled"] is False
    st_b = cb.get("/api/sync/promo?kind=movie",
                  headers=_host(code_b)).json()
    assert st_b["config"]["banner_enabled"] is False
    assert st_b["history"] == [] and st_b["latest"] is None
    r = ca.post("/api/sync/promo/config", headers=_host(code_a),
                json={"kind": "channel", "banner_enabled": True})
    assert r.status_code == 400

    # Geração registrada no A: baixa no A, não abre no B.
    db_a = TenantDB(panel_a["id"])
    gen = secrets.token_hex(8)
    folder = promo_news.kind_dir(config.DATA_DIR, panel_a["id"],
                                 "movie")
    os.makedirs(folder, exist_ok=True)
    name = f"{gen}-banner.jpg"
    with open(os.path.join(folder, name), "wb") as f:
        f.write(_cover_bytes())
    promo_news.record_generation(
        db_a, config.DATA_DIR, panel_a["id"], "movie", {
            "id": gen, "created_at": "14/12/2026 03:00",
            "date_label": "14/12/2026", "sync_job_id": "sync-1",
            "new_count": 4, "shown_count": 4,
            "titles": ["Filme Novo"],
            "banner": {"file": name, "size": 100},
            "video": None, "warning": ""})
    st = ca.get("/api/sync/promo?kind=movie",
                headers=_host(code_a)).json()
    assert st["latest"]["id"] == gen
    assert st["latest"]["banner"]["download_url"].startswith(
        "/api/sync/promo/download?")
    url = st["latest"]["banner"]["download_url"]
    r = ca.get(url, headers=_host(code_a))
    assert r.status_code == 200
    assert r.headers["content-type"].startswith("image/jpeg")
    assert "novidades-filmes-14-12-2026.jpg" \
        in r.headers.get("content-disposition", "")
    r = ca.get(url + "&inline=1", headers=_host(code_a))
    assert r.status_code == 200
    # Isolamento: o painel B não baixa a geração do A.
    r = cb.get(url, headers=_host(code_b))
    assert r.status_code == 404
    # Nome de arquivo inventado também não abre.
    r = ca.get("/api/sync/promo/download?kind=movie&gen="
               + "b" * 16 + "&file=banner", headers=_host(code_a))
    assert r.status_code == 404


# ---------------- disparo ao fim da sincronia ----------------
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
                "bouquet": job[1],
                "summary": json.dumps(job[3]),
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


def _sync_com_promo(monkeypatch, *, enabled, automatic,
                    inserted=2, status="done", starter=None):
    db = FakePanelDB()
    if enabled:
        cfg = promo_news.load_config(db)
        cfg["movie"]["banner_enabled"] = True
        cfg["movie"]["video_enabled"] = True
        promo_news.save_config(db, cfg)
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
        collector = kw.get("new_items_collector")
        if collector is not None and inserted:
            collector.extend(_items(inserted))
        summary = {"job_id": kw["job_id"], "kind": kind,
                   "status": status, "inserted": inserted,
                   "updated": 0, "skipped": 1,
                   "series_new_count": 0,
                   "series_updated_count": 0}
        db_.save_job(kw["job_id"], kind, bouquet, status, summary)
        return summary

    monkeypatch.setattr(panel_api, "run_sync", fake_run_sync)
    monkeypatch.setattr(
        panel_api, "_start_promo_job",
        starter or (lambda kind, items, new_count, sync_job_id="",
                    automatic=False:
                    calls.append((kind, len(items), new_count,
                                  automatic)) or "job-promo"))
    job_id = panel_api._start_sync_job(
        "movie", "FILMES", {}, None, source="m3u",
        url="http://prov/lista.m3u", automatic=automatic)
    end = time.time() + 10
    while time.time() < end and not finished:
        time.sleep(0.02)
    assert finished, "worker da sincronia não terminou"
    return db, job_id, calls


def test_dispara_apos_sincronia_manual_e_automatica(monkeypatch):
    for automatic in (False, True):
        db, job_id, calls = _sync_com_promo(
            monkeypatch, enabled=True, automatic=automatic)
        assert calls == [("movie", 2, 2, automatic)]
        summary = db.jobs[job_id][3]
        assert summary["promo"]["job_id"] == "job-promo"
        assert summary["promo"]["new_count"] == 2


def test_sem_novidade_desligado_ou_erro_nao_dispara(monkeypatch):
    _db, _job, calls = _sync_com_promo(
        monkeypatch, enabled=False, automatic=False)
    assert calls == []
    db, job_id, calls = _sync_com_promo(
        monkeypatch, enabled=True, automatic=False, inserted=0)
    assert calls == []
    assert "não entrou novidade" \
        in db.jobs[job_id][3]["promo"]["skipped"]
    _db, _job, calls = _sync_com_promo(
        monkeypatch, enabled=True, automatic=False,
        status="error")
    assert calls == []


def test_falha_ao_disparar_nao_quebra_sincronia(monkeypatch):
    def starter(kind, items, new_count, sync_job_id="",
                automatic=False):
        raise RuntimeError("falha simulada")

    db, job_id, _calls = _sync_com_promo(
        monkeypatch, enabled=True, automatic=False,
        starter=starter)
    assert db.jobs[job_id][2] == "done"
    msgs = " ".join(m for _, m, _ in db.logs)
    assert "A sincronia não foi afetada" in msgs


# ---------------- job de geração ----------------
def _wait_job(db, job_id, timeout=30):
    end = time.time() + timeout
    job = None
    while time.time() < end:
        job = db.get_job(job_id)
        if job and job["status"] in ("done", "error", "aborted"):
            return job
        time.sleep(0.05)
    raise AssertionError(f"job não terminou: {job}")


def test_job_gera_registra_historico_e_relatorio(monkeypatch):
    models.init_db()
    code = "promo-job-" + secrets.token_hex(3)
    panel, _client = _make_panel(code)
    db = TenantDB(panel["id"])
    cfg = promo_news.load_config(db)
    cfg["movie"]["banner_enabled"] = True
    cfg["movie"]["video_enabled"] = True
    promo_news.save_config(db, cfg)
    monkeypatch.setattr(panel_api, "db", db)
    monkeypatch.setattr(promo_news, "_download_cover",
                        lambda url: _cover_bytes())
    sync_job = "sync-movie-teste1"
    db.save_job(sync_job, "movie", "FILMES", "done", {
        "job_id": sync_job, "kind": "movie", "bouquet": "FILMES",
        "status": "done", "m3u_qty": 2, "target_qty_before": 0,
        "inserted": 2, "updated": 0, "skipped": 0,
        "categories_reused": 0, "categories_created": 0,
        "blocked_by_quantity_gate": False, "details": [],
        "log": [], "added_by_cat": {}, "added_counts": {},
        "promo": {"job_id": "x", "new_count": 2}})
    from app.tenant_db import CURRENT_PANEL_ID
    token = CURRENT_PANEL_ID.set(panel["id"])
    try:
        job_id = panel_api._start_promo_job(
            "movie", _items(2), 2, sync_job_id=sync_job)
        assert job_id
        job = _wait_job(db, job_id)
    finally:
        CURRENT_PANEL_ID.reset(token)
    assert job["status"] == "done", job
    summary = json.loads(job["summary"])
    assert summary["banner"] and summary["video"]
    assert summary["percent"] == 100
    history = promo_news.load_config(db)["movie"]["history"]
    assert len(history) == 1
    entry = history[0]
    for key in ("banner", "video"):
        path = promo_news.file_path(
            config.DATA_DIR, panel["id"], "movie",
            entry[key]["file"])
        assert path and os.path.getsize(path) > 1000
    # O relatório da sincronia registra o que foi gerado.
    sync_summary = json.loads(db.get_job(sync_job)["summary"])
    assert sync_summary["promo"]["generated"] is True
    text = report_text(sync_summary)
    assert "banner e vídeo de apresentação gerado(s)" in text
    assert "baixe no bloco Banner e vídeo das novidades" in text


def test_falha_de_geracao_nao_apaga_nem_quebra(monkeypatch):
    models.init_db()
    code = "promo-err-" + secrets.token_hex(3)
    panel, _client = _make_panel(code)
    db = TenantDB(panel["id"])
    cfg = promo_news.load_config(db)
    cfg["series"]["banner_enabled"] = True
    promo_news.save_config(db, cfg)
    monkeypatch.setattr(panel_api, "db", db)

    def boom(*a, **k):
        raise promo_news.PromoError("falha simulada de geração")

    monkeypatch.setattr(promo_news, "generate_files", boom)
    from app.tenant_db import CURRENT_PANEL_ID
    token = CURRENT_PANEL_ID.set(panel["id"])
    try:
        job_id = panel_api._start_promo_job(
            "series", _items(1, "series"), 1)
        job = _wait_job(db, job_id)
    finally:
        CURRENT_PANEL_ID.reset(token)
    assert job["status"] == "error"
    summary = json.loads(job["summary"])
    assert "A sincronia não foi afetada" in summary["details"][0]
    one = promo_news.load_config(db)["series"]
    assert one["history"] == []
    assert "falha simulada" in one["last_error"]
    # Filmes seguem intocados.
    assert promo_news.load_config(db)["movie"]["last_error"] == ""


# ---------------- tela e novidade ----------------
def test_tela_banner_video_e_novidade():
    from pathlib import Path
    js = Path("app/static/panel/app.js").read_text(
        encoding="utf-8")
    html = Path("app/static/panel/index.html").read_text(
        encoding="utf-8")
    assert "Banner e vídeo das novidades de" in js
    assert "Gerar banner das novidades" in js
    assert "Gerar vídeo de apresentação das novidades" in js
    assert "Sem novidade, nada é gerado" in js
    assert "12 primeiras novidades que entraram" in js
    assert "últimas 5 gerações" in js
    assert "Baixar banner" in js and "Baixar vídeo" in js
    assert "/api/sync/promo/config" in js
    assert "promoHtml(kind)" in js and "initPromo(kind)" in js
    # Funções anteriores não regrediram na tela.
    assert "coverLogoHtml(kind)" in js
    assert "top10Html(kind)" in js
    assert "Como categorizar" in js
    # Assets versionados para esta função.
    assert "app.js?v=20261214-banner-video-novidades" in html
    assert "style.css?v=20261214-banner-video-novidades" in html
    from app.models import _SEED_RELEASE_NOTES
    nota = [n for n in _SEED_RELEASE_NOTES
            if n[0] == "banner-video-novidades-20261214"]
    assert nota and "banner pronto para divulgar" in nota[0][2]
    assert "últimas 5 gerações" in nota[0][2]
    # Linguagem simples, sem a frase proibida.
    assert "canal público" not in nota[0][2]
    assert "Telegram" not in nota[0][2]
