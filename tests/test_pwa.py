"""PWA do painel do cliente: manifest, service worker, ícones e
layout de aplicativo (hambúrguer/gaveta/barra inferior)."""
import json
import os

from fastapi.testclient import TestClient

from app.main import app

ROOT = {"X-Alpsync-Host": "alpsync.xyz"}
ADMIN = {"X-Alpsync-Host": "admin.alpsync.xyz"}
STATIC = os.path.join(os.path.dirname(__file__), "..", "app", "static")


def _panel_client():
    # Painel precisa existir para a frente "panel" responder; cria um
    # código próprio deste teste se ainda não existir.
    from datetime import datetime, timedelta

    from app import models
    models.init_db()
    with models.session() as s:
        if not s.query(models.Panel).filter_by(code="pwateste").first():
            s.add(models.Panel(
                code="pwateste", status="active",
                expires_at=datetime.utcnow() + timedelta(days=365)))
            s.commit()
    return TestClient(app), {"X-Alpsync-Host": "pwateste.alpsync.xyz"}


def test_manifest_valido_no_painel():
    c, panel = _panel_client()
    r = c.get("/manifest.webmanifest", headers=panel)
    assert r.status_code == 200
    assert "manifest" in r.headers["content-type"]
    m = json.loads(r.text)
    assert m["name"] == "AlpSync" and m["short_name"] == "AlpSync"
    assert m["start_url"] == "/" and m["scope"] == "/"
    assert m["display"] == "standalone"
    sizes = {i["sizes"] for i in m["icons"]}
    assert {"192x192", "512x512"} <= sizes
    assert any(i.get("purpose") == "maskable" for i in m["icons"])
    for icon in m["icons"]:
        assert c.get(icon["src"], headers=panel).status_code == 200


def test_manifest_e_sw_fora_do_painel_404():
    c, _ = _panel_client()
    for headers in (ROOT, ADMIN):
        assert c.get("/manifest.webmanifest",
                     headers=headers).status_code == 404
        assert c.get("/sw.js", headers=headers).status_code == 404


def test_service_worker_escopo_e_sem_cache_de_api():
    c, panel = _panel_client()
    r = c.get("/sw.js", headers=panel)
    assert r.status_code == 200
    assert r.headers.get("service-worker-allowed") == "/"
    sw = r.text
    # API/webhook nunca interceptados nem cacheados.
    assert '"/api/"' in sw and '"/webhooks/"' in sw
    assert "offline.html" in sw
    # Página em network-first com reserva offline.
    assert 'req.mode === "navigate"' in sw


def test_index_tem_metas_e_layout_de_aplicativo():
    c, panel = _panel_client()
    html = c.get("/", headers=panel).text
    assert 'rel="manifest"' in html
    assert "apple-mobile-web-app-capable" in html
    assert "apple-touch-icon" in html
    assert 'id="app-topbar"' in html and 'id="drawer-btn"' in html
    assert 'id="sidebar"' in html and 'id="drawer-backdrop"' in html
    assert 'id="bottom-nav"' in html and 'id="install-btn"' in html
    assert "pwa.js" in html


def test_css_gaveta_so_no_celular():
    with open(os.path.join(STATIC, "panel", "style.css"),
              encoding="utf-8") as f:
        css = f.read()
    assert "#app-topbar,#bottom-nav,#drawer-backdrop,#drawer-close" \
           "{display:none}" in css
    assert "max-width:860px" in css
    assert "body.drawer-open #sidebar{transform:translateX(0)}" in css
    assert "translateX(-106%)" in css


def test_pwa_js_registra_sw_e_gaveta():
    with open(os.path.join(STATIC, "panel", "pwa.js"),
              encoding="utf-8") as f:
        js = f.read()
    assert 'serviceWorker.register("/sw.js"' in js
    assert "beforeinstallprompt" in js
    assert "drawer-open" in js and "bottom-nav" in js
