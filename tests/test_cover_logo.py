"""Logo nas capas de filmes e séries (sincronia).

Cobre: composição (canto/tamanho/fundo, 600x900), validação do
upload (PNG transparente), cache por capa+logo+configuração (não
baixa de novo), refazer em segundo plano com registro da original,
já-estava pula, restaurar originais, aborto, fila dos novos da
sincronia, isolamento entre painéis, endpoint sem login 401 e a
configuração SEPARADA por tipo (filmes x séries independentes,
com migração da configuração antiga compartilhada sem perda).
Nada aqui toca XUI real: alvo falso/local e download injetado.
"""
import base64
import io
import secrets
from datetime import datetime, timedelta

import pytest
from fastapi.testclient import TestClient
from PIL import Image

from app import config, models, services
from app.main import app
from app.panel import cover_logo
from app.panel.m3u import M3UItem, M3UList
from app.panel.sync import run_sync
from app.panel.target import LocalTarget
from app.tenant_db import TenantDB, utcnow_dt


def _png_bytes(img):
    out = io.BytesIO()
    img.save(out, "PNG")
    return out.getvalue()


def _logo_img(color=(255, 0, 0, 255), size=(200, 100)):
    img = Image.new("RGBA", size, (0, 0, 0, 0))
    for x in range(50, 150):
        for y in range(25, 75):
            img.putpixel((x, y), color)
    return img


def _cover_bytes(color=(0, 0, 255)):
    out = io.BytesIO()
    Image.new("RGB", (400, 600), color).save(out, "JPEG")
    return out.getvalue()


@pytest.fixture()
def panel():
    models.init_db()
    with models.session() as s:
        p = models.Panel(code="logo-" + secrets.token_hex(4),
                         status="active",
                         expires_at=datetime(2030, 1, 1))
        s.add(p)
        s.commit()
        return p.id, p.code


def _store_logo(panel_id, color=(255, 0, 0, 255)):
    png, w, h, logo_hash = cover_logo.validate_logo_bytes(
        _png_bytes(_logo_img(color)))
    cover_logo.store_logo(config.DATA_DIR, panel_id, png, logo_hash)
    return {"logo_hash": logo_hash, "logo_width": w, "logo_height": h}


def _setup_logo(panel_id, movie_over=None, series_over=None):
    """Mesma logo ligada nos dois tipos (ponto de partida dos
    testes antigos); cada tipo pode receber ajustes próprios."""
    db = TenantDB(panel_id)
    logo = _store_logo(panel_id)
    cfg = cover_logo.load_config(db)
    for kind, over in (("movie", movie_over), ("series", series_over)):
        cfg[kind].update({"enabled": True, **logo, **(over or {})})
    return db, cover_logo.save_config(db, cfg)


class FakeStorage:
    """Máquina do cliente simulada: pasta já servida pelo Nginx
    dele, no domínio dele. Nada fica na nossa máquina."""

    def __init__(self, base="http://servidor.cliente:8080/alpsync-capas/painel-token"):
        self.base_url = base
        self.files = {}
        self.puts = 0
        self.ready_calls = 0
        import threading
        self._lock = threading.Lock()

    def url_for(self, key):
        return f"{self.base_url}/{key}.jpg"

    def ensure_ready(self):
        self.ready_calls += 1
        return {"root": "/home/xui/www",
                "remote_dir": "/home/xui/www/alpsync-capas/painel-token",
                "base_url": self.base_url}

    def exists(self, key):
        with self._lock:
            return bool(self.files.get(key))

    def put(self, key, data):
        with self._lock:
            self.files[key] = data
            self.puts += 1
        return self.url_for(key)

    def close(self):
        pass


# ---------------- composição ----------------
def test_composicao_cantos_tamanho_e_fundo():
    logo = _logo_img()
    original = Image.new("RGB", (400, 600), (0, 0, 255))
    base = {"position": "bottom-right", "size_percent": 25,
            "bg_enabled": False, "bg_color": "#000000",
            "bg_opacity": 85}
    img = cover_logo.compose_cover(original, logo, base)
    assert img.size == (600, 900)
    # Logo (sem bordas transparentes: 100x50) a 25% de 600 = 150px de
    # largura, canto inferior direito com margem de 18.
    assert img.getpixel((600 - 18 - 75, 900 - 18 - 37)) == (255, 0, 0)
    assert img.getpixel((30, 30)) == (0, 0, 255)
    # Canto superior esquerdo.
    img2 = cover_logo.compose_cover(
        original, logo, {**base, "position": "top-left"})
    assert img2.getpixel((18 + 75, 18 + 37)) == (255, 0, 0)
    assert img2.getpixel((570, 870)) == (0, 0, 255)
    # Fundo colorido atrás da logo (pixel do fundo, fora da logo).
    img3 = cover_logo.compose_cover(
        original, logo,
        {**base, "bg_enabled": True, "bg_color": "#00ff00",
         "bg_opacity": 100})
    assert img3.getpixel((600 - 18 - 150 - 5, 900 - 18 - 37)) == (0, 255, 0)
    # Tamanho maior = logo maior (50% cobre o centro inferior).
    img4 = cover_logo.compose_cover(
        original, logo, {**base, "size_percent": 50})
    assert img4.getpixel((600 - 18 - 290, 900 - 18 - 70)) == (255, 0, 0)


def test_upload_invalido_recusado():
    with pytest.raises(ValueError, match="PNG"):
        cover_logo.validate_logo_bytes(b"\xff\xd8\xff jpeg falso")
    with pytest.raises(ValueError, match="transparente"):
        cover_logo.validate_logo_bytes(
            _png_bytes(Image.new("RGB", (100, 100), (255, 255, 255))))
    with pytest.raises(ValueError, match="transparente"):
        cover_logo.validate_logo_bytes(
            _png_bytes(Image.new("RGBA", (100, 100), (255, 0, 0, 255))))
    with pytest.raises(ValueError, match="pequena"):
        cover_logo.validate_logo_bytes(
            _png_bytes(Image.new("RGBA", (8, 8), (0, 0, 0, 0))))
    with pytest.raises(ValueError, match="2 MB"):
        cover_logo.validate_logo_bytes(
            b"\x89PNG\r\n\x1a\n" + b"0" * (2 * 1024 * 1024))
    with pytest.raises(ValueError, match="ler esse PNG"):
        cover_logo.validate_logo_bytes(b"\x89PNG\r\n\x1a\nlixo")
    png, w, h, logo_hash = cover_logo.validate_logo_bytes(
        _png_bytes(_logo_img()))
    assert (w, h) == (200, 100) and logo_hash


# ---------------- cache ----------------
def test_cache_nao_baixa_de_novo(panel):
    panel_id, code = panel
    _db, cfg_all = _setup_logo(panel_id)
    cfg = cover_logo.kind_config(cfg_all, "movie")
    storage = FakeStorage()
    calls = []

    def fetcher(url):
        calls.append(url)
        return _cover_bytes()

    url1, key1, cached1 = cover_logo.ensure_generated(
        storage, config.DATA_DIR, panel_id, cfg,
        "https://img.exemplo.com/a.jpg", fetcher=fetcher)
    url2, key2, cached2 = cover_logo.ensure_generated(
        storage, config.DATA_DIR, panel_id, cfg,
        "https://img.exemplo.com/a.jpg", fetcher=fetcher)
    assert url1 == url2 and key1 == key2
    assert cached1 is False and cached2 is True
    assert calls == ["https://img.exemplo.com/a.jpg"]
    assert url1.startswith("http://servidor.cliente:8080/alpsync-capas/")
    assert url1.endswith(".jpg") and storage.puts == 1
    # Mudou a configuração: chave nova, gera de novo.
    cfg2 = {**cfg, "position": "top-left"}
    _url3, key3, cached3 = cover_logo.ensure_generated(
        storage, config.DATA_DIR, panel_id, cfg2,
        "https://img.exemplo.com/a.jpg", fetcher=fetcher)
    assert key3 != key1 and cached3 is False and len(calls) == 2


# ---------------- refazer / restaurar / abortar ----------------
class FakeTarget:
    kind = "xui"

    def __init__(self):
        self.movies = [
            {"id": 1, "name": "Filme A",
             "cover": "https://img.exemplo.com/a.jpg", "episode_ids": []},
            {"id": 2, "name": "Filme B",
             "cover": "https://img.exemplo.com/a.jpg", "episode_ids": []},
            {"id": 3, "name": "Sem Capa", "cover": "", "episode_ids": []},
            {"id": 4, "name": "Quebrada",
             "cover": "https://img.exemplo.com/404.jpg",
             "episode_ids": []},
        ]
        self.series = [
            {"id": 10, "name": "Série X",
             "cover": "https://img.exemplo.com/x.jpg",
             "episode_ids": []},
        ]
        self.stream_updates = []
        self.series_updates = []

    def cover_items(self, kind):
        return [dict(it) for it in
                (self.movies if kind == "movie" else self.series)]

    def movie_properties_for(self, ids):
        return {i: '{"cover_big": "velha", "plot": "sinopse"}'
                for i in ids}

    def update_stream_covers(self, rows):
        self.stream_updates.extend(dict(r) for r in rows)
        return len(rows)

    def update_series_covers(self, rows):
        self.series_updates.extend(dict(r) for r in rows)
        return len(rows)


def test_refazer_registra_original_e_segunda_vez_pula(panel):
    panel_id, code = panel
    db, _cfg = _setup_logo(panel_id)
    target = FakeTarget()
    calls = []

    def fetcher(url):
        calls.append(url)
        if "404" in url:
            raise ValueError("capa original não é uma imagem válida")
        return _cover_bytes()

    progress = []
    storage = FakeStorage()
    result = cover_logo.run_cover_job(
        db, target, config.DATA_DIR, panel_id, code, "redo",
        ["movie", "series"], progress_cb=lambda s: progress.append(
            s["processed"]), fetcher=fetcher, storage=storage)
    assert result["status"] == "done"
    # Filmes A e B dividem a mesma capa: 1 download para os dois.
    assert calls.count("https://img.exemplo.com/a.jpg") == 1
    assert result["generated"] == 3          # A, B, Série X
    assert result["skipped"] == 1            # sem capa
    assert result["failed"] == 1             # capa quebrada
    assert progress and progress[-1] == result["processed"]
    # Capas trocadas no alvo, movie_properties acompanhando.
    icons = {r["id"]: r["icon"] for r in target.stream_updates}
    assert icons[1] == icons[2]
    assert icons[1].startswith(
        "http://servidor.cliente:8080/alpsync-capas/")
    props = [r["movie_properties"] for r in target.stream_updates
             if r.get("movie_properties")]
    assert props and all(icons[1] in p and "sinopse" in p
                         for p in props)
    assert target.series_updates[0]["id"] == 10
    # Original registrada (para poder voltar), quebrada não.
    originals = cover_logo.originals_map(panel_id)
    assert originals[("movie", 1)]["original_url"].endswith("/a.jpg")
    assert ("movie", 4) not in originals

    # Segunda vez: quem já está com a logo atual pula, sem baixar.
    calls.clear()
    target2 = FakeTarget()
    for it in target2.movies:
        if it["id"] in (1, 2):
            it["cover"] = icons[it["id"]]
    target2.series[0]["cover"] = target.series_updates[0]["cover"]
    result2 = cover_logo.run_cover_job(
        db, target2, config.DATA_DIR, panel_id, code, "redo",
        ["movie", "series"], fetcher=fetcher, storage=storage)
    assert result2["already"] == 3 and result2["generated"] == 0
    assert "https://img.exemplo.com/a.jpg" not in calls

    # Voltar capas originais restaura e limpa o registro.
    target3 = FakeTarget()
    result3 = cover_logo.run_cover_job(
        db, target3, config.DATA_DIR, panel_id, code, "restore",
        ["movie", "series"], fetcher=fetcher)
    assert result3["restored"] == 3
    restored = {r["id"]: r["icon"] for r in target3.stream_updates}
    assert restored[1].endswith("/a.jpg")
    assert target3.series_updates[0]["cover"].endswith("/x.jpg")
    assert cover_logo.originals_map(panel_id) == {}


def test_refazer_abortado_nao_troca_nada(panel):
    panel_id, code = panel
    db, _cfg = _setup_logo(panel_id)
    target = FakeTarget()
    result = cover_logo.run_cover_job(
        db, target, config.DATA_DIR, panel_id, code, "redo",
        ["movie"], abort_cb=lambda: True,
        fetcher=lambda url: _cover_bytes(), storage=FakeStorage())
    assert result["status"] == "aborted"
    assert target.stream_updates == []


def test_fila_dos_novos_aplica_e_limpa(panel):
    panel_id, code = panel
    db, _cfg = _setup_logo(panel_id)
    queued = cover_logo.enqueue_pending(panel_id, [
        {"kind": "movie", "id": 77, "name": "Novo",
         "original_url": "https://img.exemplo.com/novo.jpg",
         "episode_ids": []},
        {"kind": "movie", "id": 77, "name": "Novo (dup)",
         "original_url": "https://img.exemplo.com/novo.jpg",
         "episode_ids": []},
    ])
    assert queued == 1
    target = FakeTarget()
    result = cover_logo.run_cover_job(
        db, target, config.DATA_DIR, panel_id, code, "pending",
        ["movie"], fetcher=lambda url: _cover_bytes(),
        storage=FakeStorage())
    assert result["generated"] == 1
    assert cover_logo.pending_count(panel_id) == 0
    assert target.stream_updates[0]["id"] == 77


# ---------------- coletor da sincronia ----------------
def test_sincronia_anota_filme_e_serie_novos(panel):
    panel_id, _code = panel
    db = TenantDB(panel_id)
    target = LocalTarget(db)
    movies = M3UList([
        M3UItem(name="Filme Novo", url="http://x/m/1.mp4",
                group="Filmes", kind="movie",
                tvg_logo="https://img.exemplo.com/m1.jpg"),
        M3UItem(name="Filme Dois", url="http://x/m/2.mp4",
                group="Filmes", kind="movie",
                tvg_logo="https://img.exemplo.com/m2.jpg"),
    ])
    collector = []
    summary = run_sync(db, target, movies, "movie", "",
                       cover_collector=collector)
    assert summary["inserted"] == 2
    assert [(c["kind"], c["original_url"]) for c in collector] == [
        ("movie", "https://img.exemplo.com/m1.jpg"),
        ("movie", "https://img.exemplo.com/m2.jpg")]

    series = M3UList([
        M3UItem(name="Série Nova S01E01", url="http://x/s/1.mp4",
                group="Séries", kind="series", series="Série Nova",
                season=1, episode=1,
                tvg_logo="https://img.exemplo.com/s1.jpg"),
        M3UItem(name="Série Nova S01E02", url="http://x/s/2.mp4",
                group="Séries", kind="series", series="Série Nova",
                season=1, episode=2,
                tvg_logo="https://img.exemplo.com/s1.jpg"),
    ])
    collector2 = []
    summary2 = run_sync(db, target, series, "series", "",
                        cover_collector=collector2)
    assert summary2["inserted"] == 2
    assert len(collector2) == 1
    assert collector2[0]["kind"] == "series"
    assert collector2[0]["original_url"].endswith("/s1.jpg")
    assert len(collector2[0]["episode_ids"]) == 2


# ---------------- endpoints: isolamento + 401 ----------------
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


def test_endpoints_isolamento_e_sem_login_401():
    models.init_db()
    code_a = "logo-a-" + secrets.token_hex(3)
    code_b = "logo-b-" + secrets.token_hex(3)
    panel_a, ca = _make_panel(code_a)
    panel_b, cb = _make_panel(code_b)

    # Sem login: 401 em tudo que é do painel.
    anon = TestClient(app)
    for method, path in [
            ("GET", "/api/sync/cover-logo"),
            ("POST", "/api/sync/cover-logo/config"),
            ("POST", "/api/sync/cover-logo/logo"),
            ("POST", "/api/sync/cover-logo/preview"),
            ("POST", "/api/sync/cover-logo/start"),
            ("GET", "/api/sync/cover-logo/logo.png")]:
        r = anon.request(method, path, headers=_host(code_a), json={})
        assert r.status_code == 401, (method, path, r.status_code)

    # Upload inválido recusado; válido entra só no painel A e só
    # no tipo enviado (filmes); séries continuam sem logo.
    r = ca.post("/api/sync/cover-logo/logo", headers=_host(code_a),
                json={"kind": "movie",
                      "data_base64": base64.b64encode(
                          b"nao e png").decode()})
    assert r.status_code == 400
    # Sem tipo, não salva nada (não adivinha o tipo).
    r = ca.post("/api/sync/cover-logo/config", headers=_host(code_a),
                json={"enabled": True})
    assert r.status_code == 400
    logo_b64 = base64.b64encode(_png_bytes(_logo_img())).decode()
    r = ca.post("/api/sync/cover-logo/logo", headers=_host(code_a),
                json={"kind": "movie",
                      "data_base64": "data:image/png;base64," + logo_b64})
    assert r.status_code == 200, r.text
    assert r.json()["config"]["has_logo"] is True
    assert "token" not in r.json()["config"]
    st_series = ca.get("/api/sync/cover-logo?kind=series",
                       headers=_host(code_a)).json()
    assert st_series["config"]["has_logo"] is False
    r = ca.post("/api/sync/cover-logo/config", headers=_host(code_a),
                json={"kind": "movie", "enabled": True,
                      "position": "top-left", "size_percent": 30,
                      "bg_enabled": True, "bg_color": "#112233",
                      "bg_opacity": 90})
    assert r.status_code == 200, r.text

    # Painel B não vê logo nem configuração do A.
    st_b = cb.get("/api/sync/cover-logo?kind=movie",
                  headers=_host(code_b)).json()
    assert st_b["config"]["has_logo"] is False
    assert st_b["config"]["enabled"] is False
    assert cb.get("/api/sync/cover-logo/logo.png?kind=movie",
                  headers=_host(code_b)).status_code == 404
    # Ligar sem logo no B é recusado com explicação.
    r = cb.post("/api/sync/cover-logo/config", headers=_host(code_b),
                json={"kind": "movie", "enabled": True})
    assert r.status_code == 400

    # Prévia do A sai como JPEG 600x900 com a logo real.
    r = ca.post("/api/sync/cover-logo/preview", headers=_host(code_a),
                json={"kind": "movie", "position": "top-left",
                      "size_percent": 30})
    assert r.status_code == 200
    assert Image.open(io.BytesIO(r.content)).size == (600, 900)

    # Sem SSH/domínio, Refazer é recusado com explicação (a
    # sincronia segue normal; nada é aplicado até configurar).
    r = ca.post("/api/sync/cover-logo/start", headers=_host(code_a),
                json={"kind": "movie", "mode": "redo"})
    assert r.status_code == 400
    assert "SSH" in r.json()["detail"]
    st_a = ca.get("/api/sync/cover-logo?kind=movie",
                  headers=_host(code_a)).json()
    assert st_a["ssh_configured"] is False

    # LEGADO: capa gerada na nossa máquina pela versão anterior
    # continua servida (só com código+token do próprio painel)
    # para nenhuma capa quebrar até migrar no próximo Refazer.
    import os as _os
    db_a = TenantDB(panel_a["id"])
    cfg_a = cover_logo.kind_config(cover_logo.load_config(db_a),
                                   "movie")
    key = "a" * 32
    legacy_path = cover_logo.cover_file_path(
        config.DATA_DIR, panel_a["id"], key)
    _os.makedirs(_os.path.dirname(legacy_path), exist_ok=True)
    with open(legacy_path, "wb") as f:
        f.write(_cover_bytes())
    r = anon.get(f"/capas/{code_a}/{cfg_a['token']}/{key}.jpg")
    assert r.status_code == 200 and r.headers["content-type"] \
        .startswith("image/jpeg")
    cfg_b = cover_logo.load_config(TenantDB(panel_b["id"]))
    assert anon.get(
        f"/capas/{code_a}/{cfg_b['token']}/{key}.jpg").status_code == 404
    assert anon.get(
        f"/capas/{code_b}/{cfg_a['token']}/{key}.jpg").status_code == 404
    assert anon.get(
        f"/capas/{code_a}/{cfg_a['token']}/{'0' * 32}.jpg"
    ).status_code == 404


# ---------------- configuração separada por tipo ----------------
def test_migracao_config_compartilhada_sem_perda(panel):
    """Configuração antiga (compartilhada) vira a base dos dois
    tipos: logo/canto/tamanho/fundo/token preservados, cada tipo
    com o seu liga/desliga antigo. Salvar um tipo depois não
    mexe no outro."""
    import json as _json
    panel_id, _code = panel
    db = TenantDB(panel_id)
    logo = _store_logo(panel_id)
    token = "token-antigo-1234567890abcd"
    db.set_setting(cover_logo.SETTING_KEY, _json.dumps({
        "enabled_movie": True, "enabled_series": False,
        "position": "top-left", "size_percent": 33,
        "bg_enabled": True, "bg_color": "#112233", "bg_opacity": 70,
        "token": token, **logo}))
    cfg = cover_logo.load_config(db)
    assert cfg["token"] == token
    for kind, enabled in (("movie", True), ("series", False)):
        one = cfg[kind]
        assert one["enabled"] is enabled
        assert one["logo_hash"] == logo["logo_hash"]
        assert one["position"] == "top-left"
        assert one["size_percent"] == 33
        assert one["bg_enabled"] is True
        assert one["bg_color"] == "#112233"
        assert one["bg_opacity"] == 70
    # Salva filmes diferente: séries ficam como migraram.
    cfg["movie"].update({"position": "bottom-left",
                         "size_percent": 10, "enabled": False})
    cover_logo.save_config(db, cfg)
    again = cover_logo.load_config(db)
    assert again["movie"]["position"] == "bottom-left"
    assert again["series"]["position"] == "top-left"
    assert again["series"]["size_percent"] == 33
    assert again["token"] == token


def test_independencia_entre_filmes_e_series(panel):
    """Salvar logo/canto/tamanho/fundo/ligado em filmes não altera
    séries, e o contrário (via endpoints, como as telas fazem)."""
    models.init_db()
    code = "logo-sep-" + secrets.token_hex(3)
    _panel, c = _make_panel(code)
    logo_movie = base64.b64encode(
        _png_bytes(_logo_img((255, 0, 0, 255)))).decode()
    logo_series = base64.b64encode(
        _png_bytes(_logo_img((0, 255, 0, 255)))).decode()

    def status(kind):
        return c.get(f"/api/sync/cover-logo?kind={kind}",
                     headers=_host(code)).json()["config"]

    # Configura filmes por completo.
    r = c.post("/api/sync/cover-logo/logo", headers=_host(code),
               json={"kind": "movie", "data_base64": logo_movie})
    assert r.status_code == 200, r.text
    r = c.post("/api/sync/cover-logo/config", headers=_host(code),
               json={"kind": "movie", "enabled": True,
                     "position": "top-left", "size_percent": 40,
                     "bg_enabled": True, "bg_color": "#aa0000",
                     "bg_opacity": 60,
                     "server_url": "http://filmes.cliente:8080"})
    assert r.status_code == 200, r.text
    movie_before = status("movie")
    series = status("series")
    assert series["has_logo"] is False and series["enabled"] is False
    assert series["position"] == "bottom-right"
    assert series["size_percent"] == 25
    assert series["server_url"] == ""

    # Configura séries diferente: filmes não mudam nada.
    r = c.post("/api/sync/cover-logo/logo", headers=_host(code),
               json={"kind": "series", "data_base64": logo_series})
    assert r.status_code == 200, r.text
    r = c.post("/api/sync/cover-logo/config", headers=_host(code),
               json={"kind": "series", "enabled": True,
                     "position": "bottom-left", "size_percent": 15,
                     "bg_enabled": False, "bg_color": "#00aa00",
                     "bg_opacity": 95,
                     "server_url": "https://series.cliente"})
    assert r.status_code == 200, r.text
    assert status("movie") == movie_before
    series = status("series")
    assert series["logo_hash"] != movie_before["logo_hash"]
    assert series["position"] == "bottom-left"
    assert series["size_percent"] == 15
    assert series["bg_enabled"] is False
    assert series["server_url"] == "https://series.cliente"
    assert movie_before["server_url"] == "http://filmes.cliente:8080"
    # Domínio inválido é recusado sem salvar.
    r = c.post("/api/sync/cover-logo/config", headers=_host(code),
               json={"kind": "movie",
                     "server_url": "http://x.com/caminho"})
    assert r.status_code == 400

    # Desligar/remover a logo de filmes não toca nas séries.
    series_before = status("series")
    r = c.post("/api/sync/cover-logo/logo/remove",
               headers=_host(code), json={"kind": "movie"})
    assert r.status_code == 200, r.text
    assert status("movie")["has_logo"] is False
    assert status("movie")["enabled"] is False
    assert status("series") == series_before
    # Logo servida é a do tipo pedido.
    assert c.get("/api/sync/cover-logo/logo.png?kind=series",
                 headers=_host(code)).status_code == 200
    assert c.get("/api/sync/cover-logo/logo.png?kind=movie",
                 headers=_host(code)).status_code == 404


def test_refazer_e_voltar_de_um_tipo_nao_toca_o_outro(panel):
    """Refazer de filmes usa a config de filmes e não toca nas
    séries; o de séries usa a config dela; voltar originais de um
    tipo mantém o registro do outro. Fila idem."""
    panel_id, code = panel
    db = TenantDB(panel_id)
    cfg = cover_logo.load_config(db)
    cfg["movie"].update({"enabled": True, "position": "top-left",
                         "size_percent": 40,
                         **_store_logo(panel_id, (255, 0, 0, 255))})
    cfg["series"].update({"enabled": True,
                          "position": "bottom-left",
                          "size_percent": 15,
                          **_store_logo(panel_id, (0, 255, 0, 255))})
    cover_logo.save_config(db, cfg)
    fetcher = lambda url: _cover_bytes()  # noqa: E731
    storages = {
        "movie": FakeStorage(
            "http://filmes.cliente/alpsync-capas/p-token"),
        "series": FakeStorage(
            "https://series.cliente/alpsync-capas/p-token")}

    target = FakeTarget()
    result = cover_logo.run_cover_job(
        db, target, config.DATA_DIR, panel_id, code, "redo",
        ["movie"], fetcher=fetcher, storage=storages)
    assert result["status"] == "done" and result["generated"] == 3
    assert target.series_updates == []
    assert all(r["icon"].startswith("http://filmes.cliente/")
               for r in target.stream_updates)
    assert storages["series"].puts == 0
    originals = cover_logo.originals_map(panel_id)
    assert set(originals) == {("movie", 1), ("movie", 2), ("movie", 4)}

    result = cover_logo.run_cover_job(
        db, target, config.DATA_DIR, panel_id, code, "redo",
        ["series"], fetcher=fetcher, storage=storages)
    assert result["generated"] == 1
    assert len(target.series_updates) == 1
    assert target.series_updates[0]["cover"].startswith(
        "https://series.cliente/")
    # Configurações diferentes geram capas/assinaturas diferentes.
    originals = cover_logo.originals_map(panel_id)
    assert originals[("movie", 1)]["config_sig"] != \
        originals[("series", 10)]["config_sig"]

    # Fila: aplicar a de filmes não drena a de séries.
    cover_logo.enqueue_pending(panel_id, [
        {"kind": "movie", "id": 81, "name": "Novo Filme",
         "original_url": "https://img.exemplo.com/nf.jpg",
         "episode_ids": []},
        {"kind": "series", "id": 82, "name": "Nova Série",
         "original_url": "https://img.exemplo.com/ns.jpg",
         "episode_ids": []}])
    result = cover_logo.run_cover_job(
        db, FakeTarget(), config.DATA_DIR, panel_id, code,
        "pending", ["movie"], fetcher=fetcher, storage=storages)
    assert result["generated"] == 1
    assert cover_logo.pending_count(panel_id, "movie") == 0
    assert cover_logo.pending_count(panel_id, "series") == 1

    # Voltar originais de filmes mantém o registro das séries.
    target2 = FakeTarget()
    result = cover_logo.run_cover_job(
        db, target2, config.DATA_DIR, panel_id, code, "restore",
        ["movie"], fetcher=fetcher)
    assert result["restored"] == 4  # filmes 1, 2, 4 e o novo 81
    assert target2.series_updates == []
    originals = cover_logo.originals_map(panel_id)
    assert ("series", 10) in originals
    assert not [k for k in originals if k[0] == "movie"]


# ---------------- capas na máquina do cliente ----------------
_NGINX_T = """
user www-data;
http {
  server {
    listen 80 default_server;
    server_name _;
    root /var/www/html;
    location / { try_files $uri $uri/ =404; }
  }
  server {
    listen 8080;
    server_name servidor.cliente;
    root /home/xui/www;
    location / {
      try_files $uri $uri/ @php;
    }
    location ~* \\.(jpg|jpeg|png|gif)$ {
      root /home/xui/www;
      expires 30d;
    }
    location /images/ {
      alias /home/xui/www/images/;
    }
  }
  server {
    listen 443 ssl;
    server_name servidor.cliente;
    root /home/xui/www;
    location / { try_files $uri =404; }
  }
}
"""


def test_nginx_descoberta_somente_leitura():
    servers = cover_logo.parse_nginx_servers(_NGINX_T)
    assert len(servers) == 3
    roots = cover_logo.candidate_roots(
        servers, "http://servidor.cliente:8080")
    # O server do domínio/porta configurados vem primeiro.
    assert roots[0] == "/home/xui/www"
    assert "/var/www/html" in roots
    # Root inseguro/raiz nunca é candidato.
    assert cover_logo.candidate_roots(
        cover_logo.parse_nginx_servers(
            "http { server { listen 80; root /; } }"),
        "http://x.com") == []
    assert cover_logo.clean_server_url("servidor.com:8080/") == \
        "http://servidor.com:8080"
    assert cover_logo.clean_server_url("http://x.com/caminho") == ""
    assert cover_logo.clean_server_url("ftp://x.com") == ""


class _FakeSftpFile:
    def __init__(self, store, path):
        self.store, self.path, self.buf = store, path, b""

    def write(self, data):
        self.buf += data

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.store.files[self.path] = self.buf


class _FakeSftp:
    def __init__(self, deny=False):
        self.files = {}
        self.dirs = {"/home", "/home/xui", "/home/xui/www",
                     "/var", "/var/www", "/var/www/html"}
        self.deny = deny

    def stat(self, path):
        if path in self.dirs:
            return type("S", (), {"st_size": 0})()
        if path in self.files:
            return type("S", (), {"st_size": len(self.files[path])})()
        raise FileNotFoundError(path)

    def mkdir(self, path):
        if self.deny:
            raise PermissionError("Permission denied")
        self.dirs.add(path)

    def chmod(self, path, mode):
        pass

    def open(self, path, mode):
        if self.deny:
            raise PermissionError("Permission denied")
        return _FakeSftpFile(self, path)

    def remove(self, path):
        self.files.pop(path, None)

    def rename(self, src, dst):
        self.files[dst] = self.files.pop(src)


class _FakeSshClient:
    """SSH simulado: ps + nginx -T (somente leitura) e SFTP."""

    def __init__(self, sftp=None, fail_connect=False):
        self.sftp = sftp or _FakeSftp()
        self.fail_connect = fail_connect
        self.commands = []

    def connect(self, *a, **kw):
        if self.fail_connect:
            raise OSError("Connection refused")

    def exec_command(self, command, timeout=None):
        self.commands.append(command)
        if command.startswith("ps "):
            out = ("nginx: master process /home/xui/bin/nginx/sbin/"
                   "nginx -c /home/xui/bin/nginx/conf/nginx.conf\n")
        elif " -T" in command:
            out = _NGINX_T
        else:
            out = ""
        chan = type("C", (), {"recv_exit_status": lambda self: 0})()
        import io as _io
        return (None,
                type("O", (), {"read": lambda self: out.encode(),
                               "channel": chan})(),
                type("E", (), {"read": lambda self: b""})())

    def open_sftp(self):
        return self.sftp

    def close(self):
        pass


def _ssh_storage(client, probe=None, server_url="http://servidor.cliente:8080"):
    return cover_logo.SshCoverStorage(
        "servidor.cliente", 22, "root", "senha-teste", server_url,
        "painel1", "t" * 24, probe_fetcher=probe,
        client_factory=lambda: client)


def test_storage_prova_pasta_servida_sem_mexer_no_nginx():
    client = _FakeSshClient()
    served = {}

    def probe(url):
        # Simula o Nginx do cliente servindo a pasta descoberta.
        path = "/home/xui/www/" + url.split(
            "servidor.cliente:8080/")[1]
        return client.sftp.files[path]

    storage = _ssh_storage(client, probe=probe)
    info = storage.ensure_ready()
    assert info["root"] == "/home/xui/www"
    assert info["remote_dir"].startswith(
        "/home/xui/www/alpsync-capas/painel1-")
    assert info["base_url"].startswith(
        "http://servidor.cliente:8080/alpsync-capas/painel1-")
    # Só comandos de leitura foram executados no cliente.
    assert all(c.startswith("ps ") or " -T" in c
               for c in client.commands)
    assert not any("restart" in c or "reload" in c
                   for c in client.commands)
    # Arquivo de prova foi removido; put/exists funcionam lá.
    assert client.sftp.files == {}
    url = storage.put("b" * 32, _cover_bytes())
    assert url.endswith("/" + "b" * 32 + ".jpg")
    assert storage.exists("b" * 32) is True
    assert storage.exists("c" * 32) is False


class _FakeSshClientNginxQuebrado(_FakeSshClient):
    """XUI real (2026-12-14): o binário do Nginx quebra com
    segfault no -T/-t e a configuração mora em
    conf/nginx.conf com includes (ports/*.conf, codes/*.conf).
    A descoberta tem que ler os arquivos, somente leitura."""

    FILES = {
        "/home/xui/bin/nginx/conf/nginx.conf": """
http {
    include mime.types;
    include balance.conf;
    server {
        include ports/*.conf;
        include codes/*.conf;
        root /home/xui/www/;
        location /images/ { alias /home/xui/www/images/; }
        location ~ \\.php$ { include fastcgi_params; }
    }
}
""",
        "/home/xui/bin/nginx/conf/ports/http.conf":
            "listen 80; listen 8080;\n",
        "/home/xui/bin/nginx/conf/ports/https.conf":
            "listen 443 ssl; listen 8443 ssl;\n",
        "/home/xui/bin/nginx/conf/codes/cliente.conf":
            "location /cliente/ { alias /home/xui/admin; }\n",
        "/home/xui/bin/nginx/conf/balance.conf": "",
    }

    def exec_command(self, command, timeout=None):
        self.commands.append(command)
        code, out = 0, ""
        if command.startswith("ps "):
            out = ("nginx: master process /home/xui/bin/nginx/sbin/"
                   "nginx\n"
                   "nginx: master process /home/xui/bin/nginx_rtmp/"
                   "sbin/nginx_rtmp\n")
        elif " -V" in command:
            out = "configure arguments: --prefix=/home/xui/bin/nginx"
        elif " -T" in command:
            code, out = 139, ""      # segfault, como no XUI real
        elif command.startswith("head -c "):
            path = command.split("-- ", 1)[1].split(" ")[0]
            if path in self.FILES:
                out = self.FILES[path]
            else:
                code = 1
        elif command.startswith("ls -1 -- "):
            import fnmatch
            pattern = command[len("ls -1 -- "):].split(" ")[0]
            out = "\n".join(sorted(
                p for p in self.FILES if fnmatch.fnmatch(p, pattern)))
            if not out:
                code = 2
        chan = type("C", (), {"recv_exit_status":
                              lambda self, c=code: c})()
        return (None,
                type("O", (), {"read": lambda self: out.encode(),
                               "channel": chan})(),
                type("E", (), {"read": lambda self: b""})())


def test_storage_teste_mantem_capa_exemplo_e_link_direto():
    """Teste de publicação: a capa de exemplo fica mantida na
    pasta do painel com nome fixo e o retorno traz o link
    direto da imagem (.jpg), para o cliente abrir e ver a logo
    dele — abrir a pasta sozinha dá 403, o que é normal."""
    client = _FakeSshClient()
    storage = _ssh_storage(
        client,
        probe=lambda url: client.sftp.files[
            "/home/xui/www/" + url.split("servidor.cliente:8080/")[1]])
    example = _cover_bytes()
    info = storage.ensure_ready(example_jpeg=example)
    assert info["example_url"].endswith("/exemplo.jpg")
    assert "/alpsync-capas/painel1-" in info["example_url"]
    kept = [path for path in client.sftp.files
            if path.endswith("/exemplo.jpg")]
    assert len(kept) == 1
    assert client.sftp.files[kept[0]] == example
    # Rodar o teste de novo regrava o mesmo exemplo, sem duplicar.
    info2 = storage.ensure_ready(example_jpeg=example)
    assert info2["example_url"] == info["example_url"]
    assert [path for path in client.sftp.files
            if path.endswith("/exemplo.jpg")] == kept


def test_storage_nginx_quebra_no_T_le_arquivos_de_conf():
    client = _FakeSshClientNginxQuebrado()
    storage = _ssh_storage(
        client,
        probe=lambda url: client.sftp.files[
            "/home/xui/www/" + url.split("servidor.cliente:8080/")[1]])
    info = storage.ensure_ready()
    assert info["root"] == "/home/xui/www"
    assert info["remote_dir"].startswith(
        "/home/xui/www/alpsync-capas/painel1-")
    # Somente leitura: ps, -V, -T, head e ls. Nada de restart,
    # reload ou escrita em arquivo de configuração.
    assert all(c.startswith(("ps ", "head -c ", "ls -1 -- "))
               or " -V" in c or " -T" in c for c in client.commands)
    assert not any("restart" in c or "reload" in c
                   or " > " in c.replace("2>/dev/null", "")
                   for c in client.commands)


def test_refazer_so_troca_capa_nao_recria_item(panel):
    """Garantia pedida pelo Alan: Refazer capas só troca a URL da
    capa dos itens já cadastrados — mesmo ID, sem recriar
    filme/série, sem mexer em link/categoria/buquê. O alvo só
    recebe update de capa por ID; qualquer método de
    inserir/apagar/mover estoura o teste."""
    panel_id, code = panel
    db, _cfg = _setup_logo(panel_id)

    class GuardTarget(FakeTarget):
        def __getattr__(self, name):
            raise AssertionError(
                f"Refazer chamou {name}: só pode trocar capa")

    target = GuardTarget()
    ids_before = [it["id"] for it in target.movies + target.series]
    result = cover_logo.run_cover_job(
        db, target, config.DATA_DIR, panel_id, code, "redo",
        ["movie", "series"], fetcher=lambda url: _cover_bytes(),
        storage=FakeStorage())
    assert result["status"] == "done"
    assert [it["id"] for it in target.movies + target.series] \
        == ids_before
    # Só linhas {id, icon[, movie_properties]} e {id, cover}:
    # nenhum campo de link/categoria/buquê viaja na troca.
    for row in target.stream_updates:
        assert set(row) <= {"id", "icon", "movie_properties"}
    for row in target.series_updates:
        assert set(row) <= {"id", "cover", "cover_big",
                            "episode_ids"}


def test_storage_dominio_errado_e_sem_permissao_e_ssh_fora():
    # Domínio errado: a prova não volta igual -> erro claro,
    # nenhuma pasta é aceita.
    client = _FakeSshClient()
    storage = _ssh_storage(client, probe=lambda url: b"outra coisa")
    with pytest.raises(cover_logo.CoverStorageError,
                       match="não consegui provar"):
        storage.ensure_ready()
    assert storage.remote_dir is None

    # Pasta sem permissão de escrita.
    client2 = _FakeSshClient(sftp=_FakeSftp(deny=True))
    storage2 = _ssh_storage(client2, probe=lambda url: b"")
    with pytest.raises(cover_logo.CoverStorageError,
                       match="não consegui provar"):
        storage2.ensure_ready()

    # SSH fora do ar / senha errada.
    storage3 = _ssh_storage(_FakeSshClient(fail_connect=True))
    with pytest.raises(cover_logo.CoverStorageError, match="SSH"):
        storage3.ensure_ready()

    # Sem SSH/domínio configurados: explicação, sem tentar nada.
    storage4 = cover_logo.SshCoverStorage(
        "", 22, "root", "", "", "painel1", "t" * 24)
    with pytest.raises(cover_logo.CoverStorageError,
                       match="conexão automática"):
        storage4.ensure_ready()


def test_sem_storage_trabalho_para_sem_trocar_capa(panel):
    panel_id, code = panel
    db, _cfg = _setup_logo(panel_id)
    target = FakeTarget()
    with pytest.raises(cover_logo.CoverStorageError,
                       match="conexão automática"):
        cover_logo.run_cover_job(
            db, target, config.DATA_DIR, panel_id, code, "redo",
            ["movie"], fetcher=lambda url: _cover_bytes(),
            storage=None)
    assert target.stream_updates == []
    assert cover_logo.originals_map(panel_id) == {}
    # Voltar originais não precisa de SSH/storage.
    cover_logo.register_originals(panel_id, [{
        "kind": "movie", "item_id": 1, "name": "Filme A",
        "original_url": "https://img.exemplo.com/a.jpg",
        "generated_url": "http://servidor.cliente/alpsync-capas/"
                         "p-t/" + "d" * 32 + ".jpg",
        "config_sig": "x", "episode_ids": []}])
    result = cover_logo.run_cover_job(
        db, target, config.DATA_DIR, panel_id, code, "restore",
        ["movie"], storage=None)
    assert result["restored"] == 1
    assert target.stream_updates[0]["icon"].endswith("/a.jpg")


def test_legado_migra_no_refazer_sem_quebrar(panel):
    """Item com capa no endereço antigo (nossa máquina) e mesma
    configuração NÃO pula: migra para o servidor do cliente no
    Refazer, mantendo o registro da original."""
    panel_id, code = panel
    db, cfg_all = _setup_logo(panel_id)
    cfg = cover_logo.kind_config(cfg_all, "movie")
    original = "https://img.exemplo.com/a.jpg"
    key = cover_logo.cache_key(original, cfg)
    legacy_url = (f"https://alpsync.xyz/capas/{code}/"
                  f"{cfg['token']}/{key}.jpg")
    cover_logo.register_originals(panel_id, [{
        "kind": "movie", "item_id": 1, "name": "Filme A",
        "original_url": original, "generated_url": legacy_url,
        "config_sig": cover_logo.config_signature(cfg),
        "episode_ids": []}])
    target = FakeTarget()
    target.movies = [{"id": 1, "name": "Filme A",
                      "cover": legacy_url, "episode_ids": []}]
    storage = FakeStorage()
    result = cover_logo.run_cover_job(
        db, target, config.DATA_DIR, panel_id, code, "redo",
        ["movie"], fetcher=lambda url: _cover_bytes(),
        storage=storage)
    assert result["generated"] == 1 and result["already"] == 0
    assert target.stream_updates[0]["icon"].startswith(
        "http://servidor.cliente:8080/alpsync-capas/")
    reg = cover_logo.originals_map(panel_id)[("movie", 1)]
    assert reg["original_url"] == original
    assert "/alpsync-capas/" in reg["generated_url"]


def test_escala_muitas_capas_poucos_envios(panel):
    """500 itens, 10 capas únicas: 500 trocas, só 10 envios para
    a máquina do cliente (agrupamento + cache)."""
    panel_id, code = panel
    db, _cfg = _setup_logo(panel_id)
    target = FakeTarget()
    target.movies = [
        {"id": i, "name": f"Filme {i}",
         "cover": f"https://img.exemplo.com/{i % 10}.jpg",
         "episode_ids": []} for i in range(1, 501)]
    storage = FakeStorage()
    result = cover_logo.run_cover_job(
        db, target, config.DATA_DIR, panel_id, code, "redo",
        ["movie"], fetcher=lambda url: _cover_bytes(),
        storage=storage)
    assert result["status"] == "done"
    assert result["generated"] == 500
    assert storage.puts == 10
    assert len(target.stream_updates) == 500
