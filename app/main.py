"""AlpSync SaaS — um único app FastAPI, roteado pelo Host.

  alpsync.xyz                  site de vendas + área do cliente
  admin.alpsync.xyz            administrador do sistema
  <código>.alpsync.xyz         painel daquele cliente (isolado)

Em desenvolvimento, <código>.localhost e admin.localhost funcionam
sem DNS; com ALPSYNC_ALLOW_HOST_OVERRIDE=1 o header X-Alpsync-Host
simula o Host (testes automatizados). Código desconhecido mostra
página de endereço não encontrado, sem expor dados.
"""
import os

from fastapi import FastAPI, Request
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from starlette.middleware.base import BaseHTTPMiddleware

from . import config, models, panel_api, saas_api, scheduler, services
from .tenant_db import CURRENT_PANEL_CODE, CURRENT_PANEL_ID

STATIC_DIR = os.path.join(os.path.dirname(__file__), "static")
SCRIPTS_DIR = os.path.join(os.path.dirname(__file__), "..", "scripts")

from contextlib import asynccontextmanager


@asynccontextmanager
async def lifespan(_app):
    models.init_db()
    services.ensure_admin()
    if config.SCHEDULER_ENABLED:
        scheduler.start_scheduler()
    yield


app = FastAPI(title="AlpSync SaaS", version="1.0.0", lifespan=lifespan)


def resolve_front(host: str):
    """Devolve (frente, código): site | admin | panel | unknown."""
    host = (host or "").split(":")[0].strip().lower().rstrip(".")
    if host in ("", "localhost", "127.0.0.1", config.DOMAIN,
                f"www.{config.DOMAIN}"):
        return "site", None
    for suffix in (f".{config.DOMAIN}", ".localhost"):
        if host.endswith(suffix):
            label = host[: -len(suffix)]
            if "." in label or not label:
                return "unknown", None
            if label == "admin":
                return "admin", None
            if label == "www":
                return "site", None
            return "panel", label
    return "site", None  # host de desenvolvimento qualquer


def _page(name: str, status: int = 200) -> HTMLResponse:
    path = os.path.join(STATIC_DIR, name)
    with open(path, encoding="utf-8") as f:
        # HTML nunca em cache: sem isto o navegador pode segurar um
        # index antigo apontando para assets antigos e a tela nova
        # "não aparece" mesmo com o deploy aplicado.
        return HTMLResponse(
            f.read(), status_code=status,
            headers={"Cache-Control": "no-store, no-cache, "
                     "must-revalidate"})


class HostRoutingMiddleware(BaseHTTPMiddleware):
    async def dispatch(self, request: Request, call_next):
        host = request.headers.get("host", "")
        if config.ALLOW_HOST_OVERRIDE:
            host = request.headers.get("x-alpsync-host", host)
        front, code = resolve_front(host)
        request.state.front = front
        request.state.panel_code = code
        # Isolamento entre painéis: o painel da requisição vive só
        # nesta requisição. Os tokens são restaurados no fim (finally
        # abaixo) para nenhum resíduo vazar para a próxima requisição
        # atendida pelo mesmo worker.
        _tok_id = CURRENT_PANEL_ID.set(None)
        _tok_code = CURRENT_PANEL_CODE.set(None)
        try:
            return await self._dispatch(request, call_next, front, code)
        finally:
            CURRENT_PANEL_ID.reset(_tok_id)
            CURRENT_PANEL_CODE.reset(_tok_code)

    async def _dispatch(self, request: Request, call_next, front, code):
        if front == "panel":
            with models.session() as s:
                panel = (s.query(models.Panel)
                         .filter_by(code=code).first())
                if panel:
                    request.state.panel_id = panel.id
                    request.state.panel_usable = services.panel_is_usable(panel)
                    CURRENT_PANEL_ID.set(panel.id)
                    CURRENT_PANEL_CODE.set(code)
                else:
                    front = "unknown"
                    request.state.front = front

        path = request.url.path
        # Regras de frente: cada API só responde no seu endereço.
        if path.startswith("/webhooks/") and front != "site":
            return JSONResponse({"detail": "Não encontrado."}, status_code=404)
        if path.startswith(("/api/site/", "/api/account/")) and front != "site":
            return JSONResponse({"detail": "Não encontrado."}, status_code=404)
        if path.startswith("/api/admin/") and front != "admin":
            return JSONResponse({"detail": "Não encontrado."}, status_code=404)
        if (path.startswith("/api/")
                and not path.startswith(("/api/site/", "/api/account/",
                                         "/api/admin/",
                                         "/api/connection/code/redeem",
                                         "/api/connection/code/public-key"))
                and front != "panel"):
            return JSONResponse({"detail": "Não encontrado."}, status_code=404)
        if path.startswith("/static/panel/") and front != "panel":
            return JSONResponse({"detail": "Não encontrado."}, status_code=404)
        if path.startswith("/static/site/") and front != "site":
            return JSONResponse({"detail": "Não encontrado."}, status_code=404)
        if path.startswith("/static/admin/") and front != "admin":
            return JSONResponse({"detail": "Não encontrado."}, status_code=404)
        return await call_next(request)


app.add_middleware(HostRoutingMiddleware)
app.include_router(saas_api.site_router)
app.include_router(saas_api.admin_router)
app.include_router(panel_api.router)
app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")


@app.get("/healthz")
def healthz():
    return {"ok": True, "service": "alpsync-saas"}


# PWA do painel do cliente: manifest e service worker na raiz do
# subdomínio do painel (o SW precisa de escopo "/" para controlar a
# página inicial; servido de /static/ ele só controlaria /static/).
# Só na frente "panel"; site e admin não ganham PWA nesta entrega.
@app.get("/manifest.webmanifest")
def panel_manifest(request: Request):
    if getattr(request.state, "front", "") != "panel":
        return JSONResponse({"detail": "Não encontrado."}, status_code=404)
    return FileResponse(
        os.path.join(STATIC_DIR, "panel", "manifest.webmanifest"),
        media_type="application/manifest+json",
        headers={"Cache-Control": "no-cache"})


@app.get("/sw.js")
def panel_service_worker(request: Request):
    if getattr(request.state, "front", "") != "panel":
        return JSONResponse({"detail": "Não encontrado."}, status_code=404)
    return FileResponse(
        os.path.join(STATIC_DIR, "panel", "sw.js"),
        media_type="application/javascript",
        headers={"Cache-Control": "no-cache",
                 "Service-Worker-Allowed": "/"})


@app.get("/scripts/xui-connect.sh")
def xui_connect_script():
    return FileResponse(os.path.join(SCRIPTS_DIR, "xui-connect.sh"),
                        media_type="text/plain")


@app.get("/")
def index(request: Request):
    front = getattr(request.state, "front", "site")
    if front == "admin":
        return _page("admin/index.html")
    if front == "panel":
        if not getattr(request.state, "panel_usable", False):
            return _page("panel/expired.html")
        return _page("panel/index.html")
    if front == "unknown":
        return _page("notfound.html", status=404)
    return _page("site/index.html")

