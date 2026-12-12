"""Painel do cliente (multi-cliente): os mesmos endpoints e telas do
painel validado em laboratório, adaptados ao escopo por painel.

O painel aberto é resolvido pelo Host (<código>.<domínio>) no
roteamento (app/main.py), que define CURRENT_PANEL_ID. O objeto `db`
abaixo é um proxy para o TenantDB daquele painel: toda configuração,
job, log e snapshot é filtrado por panel_id. Os módulos de sincronia,
ferramentas, Jogos do dia e Telegram são os mesmos do painel atual
(app/panel/), sem reescrita.
"""
import fcntl
import json
import os
import re
import secrets
import threading
import time
from datetime import datetime, timedelta
from urllib.parse import urlparse, urlunparse
from zoneinfo import ZoneInfo

from fastapi import APIRouter, Cookie, Depends, HTTPException, Request
from fastapi.responses import JSONResponse, PlainTextResponse

from . import config, models
from .panel.jogos import (DEFAULT_SPORTS, SPORT_LABELS, clean_server_ids,
                          clean_sports, jogos_apply, jogos_clear,
                          jogos_preview, jogos_servers)
from .panel.m3u import fetch_m3u, parse_m3u  # noqa: F401
from .panel.normalize import normalize, normalize_channel
from .panel.sync import report_text, run_sync
from .panel.target import LocalTarget, XuiTarget
from .panel.telegram import notify_sync_finished
from .panel.telegram import save_config as tg_save_config
from .panel.telegram import send_test as tg_send_test
from .panel.telegram import status as tg_status
from .security import check_password, get_fernet
from .tenant_db import (CURRENT_PANEL_CODE, CURRENT_PANEL_ID, TenantDB,
                        _TenantDBProxy)

DATA_DIR = config.DATA_DIR
router = APIRouter()
db = _TenantDBProxy()

# Limite de sincronias simultâneas no sistema inteiro (fila): muitos
# clientes sincronizando ao mesmo tempo não travam a máquina; os jobs
# excedentes aguardam na fila com status "running".
SYNC_SEMAPHORE = threading.BoundedSemaphore(config.MAX_CONCURRENT_SYNCS)

# Bloqueio temporário de login por painel+usuário (5 erros = 30 s).
_LOGIN_FAILS = {}
_LOGIN_LOCK = threading.Lock()


def current_panel():
    panel_id = CURRENT_PANEL_ID.get()
    if panel_id is None:
        raise HTTPException(404, "Painel não encontrado.")
    with models.session() as s:
        panel = s.get(models.Panel, panel_id)
        if not panel:
            raise HTTPException(404, "Painel não encontrado.")
        s.expunge(panel)
        return panel


# Cache curto em processo (por worker) para leituras do XUI que mudam
# raramente (buquês, categorias, contagens). Cada abertura de tela
# reconectava ao MySQL do XUI (~150 ms de RTT por ida e volta) e refazia
# as mesmas consultas; o cache curto deixa a abertura rápida sem deixar
# os números velhos por muito tempo. Chave inclui host/banco p/ não
# servir dado de outra conexão.
_TTL = {}


def _ttl_get(key, ttl_s):
    ent = _TTL.get(key)
    if ent and (time.time() - ent[0]) < ttl_s:
        return ent[1]
    return None


def _ttl_set(key, value):
    _TTL[key] = (time.time(), value)


def _target_counts():
    """Contagens do alvo (canais/filmes/séries/episódios), cache de 30 s.
    Só para exibição (Conexão e abertura da sincronia); a sincronia em
    si lê as contagens direto do banco, sem cache."""
    target, kind = get_target()
    conn = db.get_connection() or {}
    key = ("counts", CURRENT_PANEL_ID.get(), kind, conn.get("host"), conn.get("database"))
    v = _ttl_get(key, 30)
    if v is None:
        v = target.counts()
        _ttl_set(key, v)
    return v


def _all_categories():
    """Lista completa de categorias do alvo, cache de 60 s."""
    target, kind = get_target()
    conn = db.get_connection() or {}
    key = ("categories", CURRENT_PANEL_ID.get(), kind, conn.get("host"), conn.get("database"))
    v = _ttl_get(key, 60)
    if v is None:
        v = target.categories()
        _ttl_set(key, v)
    return v


def get_target():
    conn = db.get_connection()
    if conn and conn.get("target") == "xui" and conn.get("host"):
        fernet = get_fernet(DATA_DIR)
        try:
            password = fernet.decrypt(conn["password_enc"].encode()).decode()
        except Exception:
            raise HTTPException(500, "Senha da conexão XUI não pôde ser descriptografada.")
        cfg = {"host": conn["host"], "port": conn["port"],
               "database": conn["database"], "username": conn["username"]}
        return XuiTarget(cfg, password), "xui"
    return LocalTarget(db), "local"


def _sanitize(text: str) -> str:
    """Tira senha de link M3U de mensagens de erro/log."""
    return re.sub(r"(password=)[^&\s]*", r"\1***", str(text))


def require_user(request: Request,
                 session: str | None = Cookie(default=None, alias="px1_session")):
    if not session:
        raise HTTPException(401, "Login necessário.")
    user = db.session_user(session)
    if not user:
        raise HTTPException(401, "Sessão expirada. Faça login novamente.")
    # Painel vencido/bloqueado: funções bloqueadas (402), mas login,
    # logout e /me continuam para a tela mostrar o aviso de renovação.
    if request.url.path not in ("/api/auth/me", "/api/auth/logout"):
        from .services import panel_effective_status, panel_is_usable
        panel = current_panel()
        if not panel_is_usable(panel):
            status = panel_effective_status(panel)
            raise HTTPException(
                402, "Painel vencido. Renove na área do cliente para voltar "
                     "a usar." if status == "expired" else
                     "Painel bloqueado. Fale com o suporte.")
    return dict(user)


@router.get("/api/health")
def health():
    return {"ok": True, "target": get_target()[1], "users": db.count_users()}


@router.post("/api/auth/login")
async def login(req: Request):
    body = await req.json()
    username = body.get("username", "")
    fail_key = (CURRENT_PANEL_ID.get(), username)
    with _LOGIN_LOCK:
        fails, blocked_until = _LOGIN_FAILS.get(fail_key, (0, 0))
    if blocked_until > time.time():
        raise HTTPException(429, "Muitas tentativas. Aguarde 30 segundos.")
    user = db.user_by_name(username)
    if not user or not check_password(body.get("password", ""),
                                      user["password_hash"]):
        with _LOGIN_LOCK:
            fails = _LOGIN_FAILS.get(fail_key, (0, 0))[0] + 1
            _LOGIN_FAILS[fail_key] = (fails,
                                      time.time() + 30 if fails >= 5 else 0)
        raise HTTPException(401, "Usuário ou senha inválidos.")
    with _LOGIN_LOCK:
        _LOGIN_FAILS.pop(fail_key, None)
    token = db.create_session(user["id"])
    db.log(f"Login: {user['username']}")
    resp = JSONResponse({"ok": True, "username": user["username"]})
    resp.set_cookie("px1_session", token, httponly=True, samesite="lax",
                    max_age=12 * 3600, path="/")
    return resp


@router.post("/api/auth/logout")
def logout(session: str | None = Cookie(default=None, alias="px1_session")):
    if session:
        db.delete_session(session)
    resp = JSONResponse({"ok": True})
    resp.delete_cookie("px1_session", path="/")
    return resp


@router.post("/api/auth/forgot-password")
async def forgot_password(req: Request):
    """'Esqueci minha senha' do painel: código de 6 dígitos no
    e-mail do dono. Resposta sempre genérica, sem revelar se o
    e-mail digitado é o do dono."""
    from . import services
    body = await req.json()
    panel = current_panel()
    return services.request_panel_password_recovery(
        panel.id, body.get("email") or "")


@router.post("/api/auth/reset-password")
async def reset_password(req: Request):
    """Código recebido por e-mail + nova senha: troca a senha do
    painel e derruba as sessões abertas dele."""
    from . import services
    body = await req.json()
    panel = current_panel()
    try:
        return services.reset_panel_password_with_code(
            panel.id, body.get("code") or "",
            body.get("password") or "",
            body.get("password_confirm") or "")
    except services.ServiceError as exc:
        raise HTTPException(400, str(exc))


@router.get("/api/auth/me")
def me(user=Depends(require_user)):
    from .services import panel_dict
    with models.session() as s:
        panel = s.get(models.Panel, CURRENT_PANEL_ID.get())
        info = panel_dict(s, panel) if panel else {}
    return {"username": user["username"], "panel": info}


@router.get("/api/status")
def status(user=Depends(require_user)):
    target, kind = get_target()
    conn = db.get_connection() or {}
    try:
        counts = _target_counts()
        connected = True
    except Exception as exc:  # noqa: BLE001
        counts, connected = {"channel": 0, "movie": 0, "series": 0, "episodes": 0}, False
        return {"target": kind, "connected": False, "error": str(exc), "counts": counts,
                "host": conn.get("host"), "database": conn.get("database")}
    return {"target": kind, "connected": connected, "counts": counts,
            "host": conn.get("host"), "database": conn.get("database"),
            "xui_configured": bool(conn.get("host"))}


# ---------------- Conexão ----------------
@router.get("/api/connection")
def get_connection(user=Depends(require_user)):
    conn = db.get_connection() or {}
    return {"name": conn.get("name"), "host": conn.get("host"),
            "port": conn.get("port"), "database": conn.get("database"),
            "username": conn.get("username"), "target": conn.get("target", "local"),
            "has_password": bool(conn.get("password_enc")),
            "ssh_host": db.get_setting("ssh_host", "") or "",
            "ssh_user": db.get_setting("ssh_user", "root") or "root",
            "ssh_port": int(db.get_setting("ssh_port", "22") or 22),
            "has_ssh_password": bool(db.get_setting("ssh_password_enc", ""))}


@router.post("/api/connection/test")
async def test_conn(req: Request, user=Depends(require_user)):
    from .panel.xui import test_connection
    body = await req.json()
    _pw = body.get("password", "")
    if not _pw:
        # Testar sem digitar a senha usa a senha já guardada (ex.: automática)
        _stored = db.get_connection() or {}
        if _stored.get("password_enc") and _stored.get("username") == body.get("username"):
            _pw = get_fernet(DATA_DIR).decrypt(_stored["password_enc"].encode()).decode()
    try:
        result = test_connection(body, _pw)
    except Exception as exc:  # noqa: BLE001
        db.log(f"Teste de conexão XUI {body.get('host')}: FALHOU ({exc})", level="error")
        raise HTTPException(400, f"Não foi possível conectar ao banco XUI One: {exc}")
    db.log(f"Teste de conexão XUI {body.get('host')}: OK "
           f"({result['bouquets']} buquês, {result['servers']} servidores)")
    return result


@router.post("/api/connection/save")
async def save_conn(req: Request, user=Depends(require_user)):
    body = await req.json()
    fernet = get_fernet(DATA_DIR)
    # Se a senha vier em branco, mantém a senha já guardada (ex.: da
    # conexão automática). Antes, salvar em branco apagava a senha.
    _pw = body.get("password", "")
    if _pw:
        _pw_enc = fernet.encrypt(_pw.encode()).decode()
    else:
        _existing = db.get_connection() or {}
        _pw_enc = _existing.get("password_enc", "")
    data = {"name": body.get("name", "XUI One"), "host": body.get("host"),
            "port": int(body.get("port") or 3306),
            "database": body.get("database") or "xui",
            "username": body.get("username"),
            "password_enc": _pw_enc,
            "target": "xui"}
    db.save_connection(data)
    db.log(f"Conexão salva: {data['host']} / {data['database']} (alvo: {data['target']})")
    return {"ok": True, "target": data["target"]}


@router.post("/api/connection/ssh")
async def save_ssh(req: Request, user=Depends(require_user)):
    """Acesso SSH usado só pelo botão Reiniciar de cada servidor.
    Senha guardada criptografada (Fernet); em branco, mantém a já salva."""
    body = await req.json()
    fernet = get_fernet(DATA_DIR)
    _pw = body.get("password", "")
    if _pw:
        db.set_setting("ssh_password_enc", fernet.encrypt(_pw.encode()).decode())
    db.set_setting("ssh_host", (body.get("host") or "").strip())
    db.set_setting("ssh_user", (body.get("user") or "root").strip() or "root")
    try:
        db.set_setting("ssh_port", str(int(body.get("port") or 22)))
    except (TypeError, ValueError):
        db.set_setting("ssh_port", "22")
    db.log("Acesso SSH para reinício de servidores salvo.")
    return {"ok": True}


@router.post("/api/connection/target")
async def set_target(req: Request, user=Depends(require_user)):
    body = await req.json()
    conn = db.get_connection() or {}
    conn["target"] = body.get("target", "local")
    db.save_connection(conn)
    db.log(f"Alvo alterado para: {conn['target']}")
    return {"ok": True, "target": conn["target"]}


@router.post("/api/connection/code/generate")
def gen_code(user=Depends(require_user)):
    from datetime import datetime, timezone
    code = secrets.token_hex(6).upper()
    exp = (datetime.now(timezone.utc) + timedelta(minutes=10)).isoformat(timespec="seconds")
    db.create_code(code, exp)
    db.log(f"Código de conexão automática gerado (válido 10 min): {code}")
    host = f"{CURRENT_PANEL_CODE.get()}.{config.DOMAIN}"
    return {"code": code, "expires_at": exp,
            "command": f"curl -fsSL -o /tmp/xui-connect.sh https://{host}/scripts/xui-connect.sh && PANEL_URL=https://{host} bash /tmp/xui-connect.sh {code}"}


@router.post("/api/connection/code/redeem")
async def redeem_code(req: Request):
    body = await req.json()
    panel_id = TenantDB(0).redeem_code(body.get("code", ""))
    if not panel_id:
        raise HTTPException(400, "Código inválido, expirado ou já usado.")
    CURRENT_PANEL_ID.set(panel_id)
    fernet = get_fernet(DATA_DIR)
    data = {"name": "XUI One (auto)", "host": body.get("host"),
            "port": int(body.get("port") or 3306),
            "database": body.get("database") or "xui",
            "username": body.get("username"),
            "password_enc": fernet.encrypt(body.get("password", "").encode()).decode(),
            "target": "xui"}
    db.save_connection(data)
    db.log(f"Conexão automática ativada via código: {data['host']} / {data['database']}")
    return {"ok": True}


# ---------------- Servidores / catálogos ----------------
@router.get("/api/servers")
def servers(user=Depends(require_user)):
    target, kind = get_target()
    if kind == "xui":
        conn = db.get_connection()
        fernet = get_fernet(DATA_DIR)
        password = fernet.decrypt(conn["password_enc"].encode()).decode()
        from .panel.xui import read_overview
        cfg = {"host": conn["host"], "port": conn["port"],
               "database": conn["database"], "username": conn["username"]}
        try:
            return {"target": "xui", **read_overview(cfg, password)}
        except Exception as exc:  # noqa: BLE001
            raise HTTPException(400, f"Não foi possível ler os servidores do XUI One: {exc}")
    return {"target": "local", "servers": [],
            "live_clients": 0, "enabled_lines": 0,
            "streams_servers_by_status": {}, "live_channels": target.counts()["channel"],
            "running_channels": 0,
            "note": "Sem XUI One conectado — configure a conexão para ler os servidores reais."}


def _ssh_host_for(srv: dict, cfg_host: str, db_host: str) -> str:
    """Host SSH do reinício: o host configurado vale para o servidor
    principal e para IPs privados; os demais usam o IP do próprio servidor."""
    import ipaddress
    ip = (srv.get("server_ip") or "").strip()
    if cfg_host and (srv.get("is_main") or not ip):
        return cfg_host
    if cfg_host and ip:
        try:
            if ipaddress.ip_address(ip).is_private:
                return cfg_host
        except ValueError:
            pass
    return ip or cfg_host or db_host or ""


@router.post("/api/servers/{server_id}/restart")
def restart_server(server_id: int, user=Depends(require_user)):
    """Reinicia um servidor XUI One via SSH (service xuione restart).
    Só executa quando o operador confirmou na tela. Nada é reiniciado
    em testes — este endpoint só roda sob confirmação explícita."""
    target, kind = get_target()
    if kind != "xui":
        raise HTTPException(400, "Conecte o painel a um XUI One antes de reiniciar um servidor.")
    conn = db.get_connection()
    fernet = get_fernet(DATA_DIR)
    password = fernet.decrypt(conn["password_enc"].encode()).decode()
    from .panel.xui import read_overview
    cfg = {"host": conn["host"], "port": conn["port"],
           "database": conn["database"], "username": conn["username"]}
    try:
        ov = read_overview(cfg, password)
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(400, f"Não foi possível ler os servidores do XUI One: {exc}")
    srv = next((s for s in ov["servers"] if int(s["id"]) == server_id), None)
    if not srv:
        raise HTTPException(404, "Servidor não encontrado.")
    ssh_host_cfg = (db.get_setting("ssh_host", "") or "").strip()
    ssh_user = (db.get_setting("ssh_user", "root") or "root").strip()
    try:
        ssh_port = int(db.get_setting("ssh_port", "22") or 22)
    except ValueError:
        ssh_port = 22
    ssh_pw_enc = db.get_setting("ssh_password_enc", "")
    if not ssh_pw_enc:
        raise HTTPException(400, "Acesso SSH não configurado. Preencha o usuário e a senha SSH na tela Conexão, na seção 'Acesso SSH', para poder reiniciar servidores.")
    ssh_password = fernet.decrypt(ssh_pw_enc.encode()).decode()
    host = _ssh_host_for(srv, ssh_host_cfg, conn.get("host") or "")
    if not host:
        raise HTTPException(400, "Não foi possível determinar o host SSH deste servidor. Preencha o host SSH na tela Conexão.")
    try:
        import paramiko
    except ImportError:
        raise HTTPException(500, "Biblioteca SSH (paramiko) não instalada no painel.")
    client = paramiko.SSHClient()
    client.set_missing_host_key_policy(paramiko.AutoAddPolicy())
    try:
        client.connect(host, port=ssh_port, username=ssh_user, password=ssh_password,
                       timeout=15, banner_timeout=15, auth_timeout=15)
        _stdin, stdout, stderr = client.exec_command("service xuione restart", timeout=60)
        out = stdout.read().decode(errors="replace")[-2000:]
        err = stderr.read().decode(errors="replace")[-2000:]
        code = stdout.channel.recv_exit_status()
    except Exception as exc:  # noqa: BLE001
        db.log(f"Reinício de {srv['server_name']} ({host}): FALHOU ({exc})", level="error")
        raise HTTPException(400, f"Não foi possível reiniciar {srv['server_name']} via SSH ({host}): {exc}")
    finally:
        client.close()
    if code != 0:
        msg = (err or out or f"código {code}").strip()[-500:]
        db.log(f"Reinício de {srv['server_name']} ({host}): FALHOU (código {code}: {msg})", level="error")
        raise HTTPException(400, f"O comando de reinício falhou em {srv['server_name']} ({host}): {msg}")
    db.log(f"Reinício de {srv['server_name']} ({host}) executado pelo painel.")
    return {"ok": True, "server": srv["server_name"], "host": host, "exit_code": code}


@router.get("/api/bouquets")
def bouquets(user=Depends(require_user)):
    target, kind = get_target()
    if kind == "xui":
        conn = db.get_connection()
        key = ("bouquets", CURRENT_PANEL_ID.get(), conn.get("host"), conn.get("database"), conn.get("username"))
        cached = _ttl_get(key, 60)
        if cached is not None:
            return {"bouquets": cached}
        fernet = get_fernet(DATA_DIR)
        password = fernet.decrypt(conn["password_enc"].encode()).decode()
        from .panel.xui import test_connection
        cfg = {"host": conn["host"], "port": conn["port"],
               "database": conn["database"], "username": conn["username"]}
        try:
            out = {"bouquets": test_connection(cfg, password)["bouquet_names"]}
            _ttl_set(key, out["bouquets"])
            return out
        except Exception as exc:  # noqa: BLE001
            raise HTTPException(502, f"Não foi possível ler os buquês do XUI One: {exc}")
    return {"bouquets": ["FILMES", "SERIES", "CANAIS", "FILMES +18", "CANAIS +18"]}


@router.get("/api/categories")
def categories(user=Depends(require_user)):
    return {"categories": _all_categories()}


@router.get("/api/items")
def items(kind: str | None = None, category: str | None = None,
          limit: int = 200, user=Depends(require_user)):
    target, _ = get_target()
    return {"items": target.list_items(kind, category, limit)}


# ---------------- M3U / Sincronia ----------------
XUI_KIND_MAP = {"live": "channel", "movie": "movie", "series": "series"}


def _xui_categories_for(target, kind):
    """Categorias do alvo filtradas pelo tipo (movie/series/channel).
    Usa a lista com cache curto (_all_categories); o `target` fica
    só para compatibilidade com quem chama."""
    out = []
    for c in _all_categories():
        ck = XUI_KIND_MAP.get(str(c.get("kind", "")), c.get("kind"))
        if ck == kind:
            out.append({"name": c["name"], "kind": ck, "is_adult": bool(c.get("is_adult"))})
    return out


@router.get("/api/sync/config")
def get_sync_config(kind: str, url: str | None = None, user=Depends(require_user)):
    if kind not in ("movie", "series", "channel"):
        raise HTTPException(400, "Tipo inválido.")
    raw = db.get_setting(f"sync_config_{kind}")
    if not raw:
        return {"config": None}
    try:
        cfg = json.loads(raw)
    except Exception:
        return {"config": None}
    if url and cfg.get("url") != url:
        # O link mudou: a config antiga não vale mais.
        return {"config": None, "url_changed": True}
    return {"config": cfg}


@router.post("/api/sync/config")
async def save_sync_config(req: Request, user=Depends(require_user)):
    body = await req.json()
    kind = body.get("kind")
    if kind not in ("movie", "series", "channel"):
        raise HTTPException(400, "Tipo inválido.")
    cfg = {"kind": kind, "url": (body.get("url") or "").strip(),
           "bouquet": body.get("bouquet", ""),
           "adult_bouquet": body.get("adult_bouquet", ""),
           "mappings": body.get("mappings") or {},
           "adult": body.get("adult") or {},
           "selected": body.get("selected") or [],
           "mode": body.get("mode") if body.get("mode") in ("update", "fresh") else "update",
           "source": body.get("source") if body.get("source") in ("m3u", "api") else "m3u"}
    db.set_setting(f"sync_config_{kind}", json.dumps(cfg, ensure_ascii=False))
    db.log(f"Configuração de sincronia salva ({kind}): buquê {cfg['bouquet']}, "
           f"{len(cfg['selected'])} categorias marcadas")
    return {"ok": True, "config": cfg}


@router.post("/api/m3u/read")
async def m3u_read(req: Request, user=Depends(require_user)):
    body = await req.json()
    url = (body.get("url") or "").strip()
    kind = body.get("kind") if body.get("kind") in ("movie", "series", "channel") else None
    if not url.startswith(("http://", "https://")):
        raise HTTPException(400, "Informe um link M3U válido (http:// ou https://).")
    source = body.get("source") if body.get("source") in ("m3u", "api") else "m3u"
    episodes_pending = False
    if source == "api":
        from .panel.xtream import fetch_api_catalog, fetch_api_items
        try:
            if kind == "series":
                counts, category_counts, _ = fetch_api_catalog(url, kind)
                # Séries via API: a leitura traz só o catálogo (nomes/categorias);
                # os episódios são buscados na hora da sincronia, em segundo plano.
                episodes_pending = True
                db.save_snapshot(url, counts, [])
            else:
                lst = fetch_api_items(url, kind)
                counts = lst.counts()
                db.save_snapshot(url, counts, [
                    {"name": i.name, "url": i.url, "group": i.group, "kind": i.kind,
                     "series": i.series, "season": i.season, "episode": i.episode,
                     "tvg_id": i.tvg_id, "tvg_logo": i.tvg_logo, "cover": i.cover,
                     "tmdb_id": i.tmdb_id, "year": i.year, "rating": i.rating,
                     "plot": i.plot, "cast": i.cast, "director": i.director,
                     "genre": i.genre, "release_date": i.release_date,
                     "trailer": i.trailer, "runtime": i.runtime}
                    for i in lst.items])
                category_counts = None
        except Exception as exc:  # noqa: BLE001
            db.log(f"Falha ao ler via API: {_sanitize(exc)}", level="error")
            raise HTTPException(400, f"Não foi possível ler pela API do provedor ({_sanitize(exc)}). Confira o link, o usuário e a senha da lista com o fornecedor.")
        if kind == "series":
            out_counts = counts
        else:
            out_counts = counts
    else:
        try:
            lst = fetch_m3u(url)
        except Exception as exc:  # noqa: BLE001
            db.log(f"Falha ao ler M3U: {_sanitize(exc)}", level="error")
            raise HTTPException(400, f"Não foi possível ler o link M3U ({_sanitize(exc)}). Confira o link, o usuário e a senha da lista com o fornecedor.")
        counts = lst.counts()
        db.save_snapshot(url, counts, [
            {"name": i.name, "url": i.url, "group": i.group, "kind": i.kind,
             "series": i.series, "season": i.season, "episode": i.episode,
             "tvg_id": i.tvg_id, "tvg_logo": i.tvg_logo}
            for i in lst.items])
        category_counts = None
        out_counts = counts
    from .panel.m3u import M3UList as _M3UList
    if source == "api" and kind == "series":
        lst = _M3UList([])
    _host = urlparse(url).hostname or ""
    db.log(f"Lista lida ({source}) em {_host}: {counts['movies']} filmes, {counts['series']} séries "
           f"({counts['episodes']} episódios), {counts['channels']} canais")
    target, _ = get_target()
    # Contagem por categoria da lista (por tipo), para a tabela de mapeamento.
    if category_counts is None:
        cat_counts: dict[tuple[str, str], int] = {}
        for i in lst.items:
            key = (i.group or "Sem categoria", i.kind)
            cat_counts[key] = cat_counts.get(key, 0) + 1
        category_counts = [{"name": k[0], "kind": k[1], "count": v}
                           for k, v in sorted(cat_counts.items())]
    saved = None
    raw = db.get_setting(f"sync_config_{kind}") if kind else None
    if raw:
        try:
            cfg = json.loads(raw)
            if cfg.get("url") == url:
                saved = cfg
        except Exception:
            pass
    out = {"counts": out_counts, "target_counts": target.counts(),
           "categories": lst.categories or [c["name"] for c in category_counts],
           "series": lst.series_names[:50],
           "category_counts": category_counts,
           "sample": [{"name": i.name, "group": i.group, "kind": i.kind}
                      for i in lst.items[:20]],
           "saved_config": saved, "source": source,
           "episodes_pending": episodes_pending}
    # Resumo pré-calculado da lista, guardado para a abertura da tela de
    # sincronia não precisar reprocessar os ~288 mil itens do snapshot
    # (~10 s a cada abertura). Só releia/reprocesse ao clicar Ler link.
    try:
        db.set_setting("m3u_summary", json.dumps({
            "url": url, "counts": out_counts, "category_counts": category_counts,
            "series": (lst.series_names or [])[:50],
            "sample": [{"name": i.name, "group": i.group, "kind": i.kind}
                       for i in lst.items[:20]],
            "item_count": len(lst.items)}, ensure_ascii=False))
    except Exception:
        pass
    if kind:
        out["xui_categories"] = _xui_categories_for(target, kind)
    return out


@router.get("/api/m3u/snapshot")
def m3u_snapshot(kind: str, user=Depends(require_user)):
    """Reconstrói a resposta de /api/m3u/read a partir do último snapshot
    guardado, SEM baixar o link de novo. Usado ao abrir a tela de sincronia
    para a configuração (buquê + categorias/mapeamento) já vir preenchida
    como estava. "Ler link" continua existindo para atualizar a lista."""
    if kind not in ("movie", "series", "channel"):
        raise HTTPException(400, "Tipo inválido (movie, series ou channel).")
    snap = db.latest_snapshot()
    if not snap:
        raise HTTPException(404, "Nenhuma lista lida ainda. Leia o link primeiro.")
    # Resumo pré-calculado (guardado ao ler o link, em "m3u_summary"):
    # a tela abre servindo contagens/categorias já calculadas, SEM
    # reprocessar os ~288 mil itens do snapshot (~10 s a cada abertura).
    # Só o Ler link reprocessa a lista completa. As contagens do banco
    # (target_counts) e as categorias do XUI continuam frescas, com
    # cache curto de 30/60 s.
    summary = None
    try:
        raw_sum = db.get_setting("m3u_summary")
        if raw_sum:
            summary = json.loads(raw_sum)
            if summary.get("url") != snap.get("url"):
                summary = None
    except Exception:
        summary = None
    if summary is not None:
        counts = summary["counts"]
        category_counts = summary["category_counts"]
        series_names = list(summary.get("series") or [])
        sample = summary.get("sample") or []
        item_count = int(summary.get("item_count") or 0)
    else:
        # Snapshot antigo, sem resumo guardado: calcula uma vez e guarda,
        # para as próximas aberturas já virem do resumo.
        try:
            counts = json.loads(snap["counts"])
            items = json.loads(snap["items_json"] or "[]")
        except Exception:
            raise HTTPException(400, "Snapshot guardado inválido. Leia o link de novo.")
        cat_counts: dict[tuple[str, str], int] = {}
        for i in items:
            key = (i.get("group") or "Sem categoria", i.get("kind") or "")
            cat_counts[key] = cat_counts.get(key, 0) + 1
        category_counts = [{"name": k[0], "kind": k[1], "count": v}
                           for k, v in sorted(cat_counts.items())]
        series_names = []
        for i in items:
            if i.get("kind") == "series" and i.get("series") and i["series"] not in series_names:
                series_names.append(i["series"])
        sample = [{"name": i.get("name"), "group": i.get("group"), "kind": i.get("kind")}
                  for i in items[:20]]
        item_count = len(items)
        try:
            db.set_setting("m3u_summary", json.dumps({
                "url": snap.get("url"), "counts": counts,
                "category_counts": category_counts, "series": series_names[:50],
                "sample": sample, "item_count": item_count}, ensure_ascii=False))
        except Exception:
            pass
    saved = None
    raw = db.get_setting(f"sync_config_{kind}")
    if raw:
        try:
            cfg = json.loads(raw)
            if cfg.get("url") == snap.get("url"):
                saved = cfg
        except Exception:
            pass
    target, _ = get_target()
    return {"counts": counts, "target_counts": _target_counts(),
            "categories": [c["name"] for c in category_counts],
            "series": series_names[:50],
            "category_counts": category_counts,
            "sample": sample,
            "saved_config": saved,
            "source": (saved or {}).get("source", "m3u"),
            "episodes_pending": bool(saved and saved.get("source") == "api"
                                    and kind == "series" and not item_count),
            "xui_categories": _xui_categories_for(target, kind),
            "from_snapshot": True}


@router.post("/api/sync/{kind}")
async def sync_kind(kind: str, req: Request, user=Depends(require_user)):
    if kind not in ("movie", "series", "channel"):
        raise HTTPException(400, "Tipo inválido (movie, series ou channel).")
    body = await req.json()
    mappings = body.get("mappings") or {}
    selected = body.get("selected")
    bouquet = body.get("bouquet", "")
    adult = body.get("adult") or {}
    adult_bouquet = body.get("adult_bouquet", "")
    # Modo da sincronia: "update" (padrão) ou "fresh" (do zero — apaga
    # tudo do tipo e refaz). Canais não têm modo do zero.
    mode = body.get("mode") if body.get("mode") in ("update", "fresh") else "update"
    if kind == "channel":
        mode = "update"
    source = body.get("source") if body.get("source") in ("m3u", "api") else "m3u"
    url = (body.get("url") or "").strip()
    if source == "api" and kind == "series":
        # Séries via API: os episódios são buscados dentro do worker.
        if not url:
            raise HTTPException(400, "Informe o link da lista para sincronizar via API.")
        job_id = _start_sync_job(kind, bouquet, mappings, selected, source="api", url=url,
                                 adult_map=adult, adult_bouquet=adult_bouquet, mode=mode)
        if not job_id:
            raise HTTPException(409, f"Já existe uma sincronia de {kind} em andamento. "
                                     "Aguarde terminar ou aborte a atual antes de iniciar outra.")
        return {"job_id": job_id, "status": "running", "kind": kind,
                "bouquet": bouquet, "total": 0, "target": get_target()[1]}
    snap = db.latest_snapshot()
    if not snap:
        raise HTTPException(400, "Leia primeiro um link M3U (Ler link) antes de sincronizar.")
    items = json.loads(snap["items_json"])
    from .panel.m3u import M3UItem, M3UList
    lst = M3UList([M3UItem(**it) for it in items])
    # Trava de quantidade: checada de forma síncrona (rápida) antes de
    # rodar em segundo plano, para não devolver "running" quando bloqueado.
    # No modo do zero ela não se aplica: o alvo será apagado e virará 0.
    from .panel.sync import KIND_ITEMS
    all_items = getattr(lst, KIND_ITEMS[kind])
    sel_items = [i for i in all_items if selected is None or (i.group or "Sem categoria") in set(selected)]
    if kind == "series":
        m3u_qty = len({i.series or i.name for i in sel_items})
    else:
        m3u_qty = len(sel_items)
    target, tkind = get_target()
    target_qty = target.counts()[{"movie": "movie", "series": "series", "channel": "channel"}[kind]]
    if mode != "fresh" and m3u_qty == target_qty:
        job_id = f"sync-{kind}-{secrets.token_hex(4)}"
        summary = {"job_id": job_id, "kind": kind, "bouquet": bouquet,
                   "m3u_qty": m3u_qty, "target_qty_before": target_qty,
                   "total": len(sel_items), "processed": 0,
                   "inserted": 0, "updated": 0, "skipped": 0,
                   "not_selected": len(all_items) - len(sel_items),
                   "categories_reused": 0, "categories_created": 0,
                   "blocked_by_quantity_gate": True, "status": "blocked",
                   "details": [f"Trava de quantidade: lista e alvo têm a mesma quantidade "
                               f"de {kind} ({m3u_qty}). Sincronia não executada."]}
        db.save_job(job_id, kind, bouquet, "blocked", summary)
        db.log(summary["details"][0], level="warning", job_id=job_id)
        # Aviso curto no Telegram (se configurado): não atrasa a resposta.
        notify_sync_finished(db, DATA_DIR, summary, background=True)
        return {**summary, "target": tkind}

    job_id = _start_sync_job(kind, bouquet, mappings, selected, source=source, url=url,
                             adult_map=adult, adult_bouquet=adult_bouquet, mode=mode)
    if not job_id:
        raise HTTPException(409, f"Já existe uma sincronia de {kind} em andamento. "
                                 "Aguarde terminar ou aborte a atual antes de iniciar outra.")
    return {"job_id": job_id, "status": "running", "kind": kind,
            "bouquet": bouquet, "total": len(sel_items), "target": tkind}


# ---------------- Sincronia: job em segundo plano + automática ----------------
_sync_lock = threading.Lock()


def _running_job(kind):
    """Job em andamento desse tipo, se houver (evita duas sincronias do
    mesmo tipo ao mesmo tempo)."""
    try:
        for _j in db.latest_jobs(10):
            if _j["kind"] == kind and _j["status"] == "running":
                return _j["id"]
    except Exception:
        pass
    return None


def _start_sync_job(kind, bouquet, mappings, selected, source="m3u", url="",
                    adult_map=None, adult_bouquet=None, mode="update"):
    """Inicia uma sincronia em segundo plano e devolve o job_id.
    source="m3u": usa o snapshot da última leitura. source="api": busca
    os itens na API do provedor dentro do worker (séries: episódios).
    Devolve None se já houver uma sincronia desse tipo em andamento.
    O job é criado no banco ANTES da thread, para a tela nunca dar
    "Relatório não encontrado" enquanto o worker ainda está carregando
    a lista (o que leva segundos numa lista grande)."""
    if _running_job(kind):
        db.log(f"Sincronia {kind} não iniciada: já existe uma em andamento.",
               level="warning")
        return None
    job_id = f"sync-{kind}-{secrets.token_hex(4)}"
    db.save_job(job_id, kind, bouquet, "running",
                {"job_id": job_id, "kind": kind, "bouquet": bouquet,
                 "status": "running", "total": 0, "processed": 0,
                 "inserted": 0, "updated": 0, "skipped": 0,
                 "log": [], "details": []})

    panel_id = CURRENT_PANEL_ID.get()

    def _worker():
        CURRENT_PANEL_ID.set(panel_id)
        summary = None
        SYNC_SEMAPHORE.acquire()
        try:
            if source == "api":
                from .panel.xtream import fetch_api_items
                lst = fetch_api_items(url, kind)
            else:
                snap = db.latest_snapshot()
                if not snap:
                    raise ValueError("Leia primeiro um link M3U (Ler link) antes de sincronizar.")
                items = json.loads(snap["items_json"])
                from .panel.m3u import M3UItem, M3UList
                lst = M3UList([M3UItem(**it) for it in items])
            tgt, _ = get_target()
            summary = run_sync(db, tgt, lst, kind, bouquet, mappings=mappings,
                               selected=selected, job_id=job_id, url=url,
                               adult_map=adult_map, adult_bouquet=adult_bouquet, mode=mode)
        except Exception as exc:  # noqa: BLE001
            db.log(f"Sincronia {kind} ERRO: {_sanitize(exc)}", level="error", job_id=job_id)
            try:
                summary = {"job_id": job_id, "kind": kind, "bouquet": bouquet,
                           "status": "error", "total": 0, "processed": 0,
                           "inserted": 0, "updated": 0, "skipped": 0,
                           "details": [f"Erro na sincronia: {_sanitize(exc)}"]}
                db.save_job(job_id, kind, bouquet, "error", summary)
            except Exception:
                pass
        # Fim do job (manual ou automática): avisa no Telegram se o bot
        # estiver configurado e ligado para esse tipo. O envio nunca
        # quebra a sincronia — qualquer falha vira só um log.
        finally:
            SYNC_SEMAPHORE.release()
        if summary:
            notify_sync_finished(db, DATA_DIR, summary)

    threading.Thread(target=_worker, daemon=True).start()
    return job_id


@router.get("/api/auto-sync")
def get_auto_sync(kind: str, user=Depends(require_user)):
    if kind not in ("movie", "series", "channel"):
        raise HTTPException(400, "Tipo inválido.")
    raw = db.get_setting(f"auto_sync_{kind}")
    try:
        cfg = json.loads(raw) if raw else {"enabled": False, "time": "03:00"}
    except Exception:
        cfg = {"enabled": False, "time": "03:00"}
    return {"config": cfg}


@router.post("/api/auto-sync")
async def save_auto_sync(req: Request, user=Depends(require_user)):
    body = await req.json()
    kind = body.get("kind")
    if kind not in ("movie", "series", "channel"):
        raise HTTPException(400, "Tipo inválido.")
    time = (body.get("time") or "03:00").strip()
    import re as _re
    if not _re.match(r"^([01]\d|2[0-3]):[0-5]\d$", time):
        raise HTTPException(400, "Horário inválido. Use HH:MM (ex.: 03:00).")
    cfg = {"enabled": bool(body.get("enabled")), "time": time}
    db.set_setting(f"auto_sync_{kind}", json.dumps(cfg))
    db.log(f"Sincronia automática ({kind}): {'ligada às ' + time if cfg['enabled'] else 'desligada'}")
    return {"ok": True, "config": cfg}


# ---------------- Telegram: aviso ao fim da sincronia ----------------
@router.get("/api/telegram")
def get_telegram(user=Depends(require_user)):
    return tg_status(db, DATA_DIR)


@router.post("/api/telegram")
async def save_telegram(req: Request, user=Depends(require_user)):
    body = await req.json()
    enabled = body.get("enabled")
    if enabled is not None and not isinstance(enabled, dict):
        raise HTTPException(400, "enabled deve ser um objeto {movie, series, channel}.")
    st = tg_save_config(db, DATA_DIR,
                        token=body.get("token") or None,
                        chat_id=body.get("chat_id"),
                        enabled=enabled)
    db.log("Bot do Telegram configurado "
           f"(chat {st['chat_id'] or '—'}, avisos: "
           + ", ".join(k for k, v in st["enabled"].items() if v) + ").")
    return {"ok": True, "status": st}


@router.post("/api/telegram/test")
async def test_telegram(req: Request, user=Depends(require_user)):
    body = await req.json()
    ok, msg = tg_send_test(db, DATA_DIR,
                           token=body.get("token") or None,
                           chat_id=body.get("chat_id") or None)
    if not ok:
        raise HTTPException(400, msg)
    db.log("Telegram: mensagem de teste enviada.")
    return {"ok": True, "message": msg}


# ---------------- Ferramentas ----------------
@router.post("/api/tools/epg/check")
async def tool_epg_check(user=Depends(require_user)):
    """Passo 1 — Verificar EPG: lê todos os canais ao vivo e verifica
    qual não tem EPG, usando só o EPG que já está no SQL do XUI."""
    target, kind = get_target()
    if kind != "xui":
        raise HTTPException(400, "Conecte o painel ao XUI One para verificar o EPG.")
    return target.epg_check()


@router.post("/api/tools/epg/apply")
async def tool_epg_apply(req: Request, user=Depends(require_user)):
    """Passo 2 — Aplicar EPG: grava o guia nos canais sem EPG que têm
    guia correspondente. Canais sem guia não são alterados."""
    try:
        body = await req.json()
    except Exception:
        body = {}
    target, kind = get_target()
    if kind != "xui":
        raise HTTPException(400, "Conecte o painel ao XUI One para aplicar o EPG.")
    result = target.epg_apply(ids=body.get("ids"), dry_run=bool(body.get("dry_run")))
    if not result.get("dry_run"):
        db.log(f"EPG aplicado em {result['applied']} canais "
               f"({result['without_guide']} sem guia correspondente)")
    return result


@router.post("/api/tools/links")
async def tool_links(req: Request, user=Depends(require_user)):
    body = await req.json()
    target, _ = get_target()
    links = [l for l in body.get("links", []) if l]
    target.update_source(int(body["id"]), links)
    db.log(f"Links atualizados: item {body['id']} ({len(links)} link(s), 1º = principal)")
    return {"ok": True}


@router.post("/api/tools/links/bulk-domain")
async def tool_bulk_domain(req: Request, user=Depends(require_user)):
    body = await req.json()
    frm, to = body.get("from_domain", ""), body.get("to_domain", "")
    target, _ = get_target()
    changed = 0
    for item in target.list_items(limit=100000):
        new_links = [l.replace(frm, to) for l in item["source"]]
        if new_links != item["source"]:
            target.update_source(item["id"], new_links)
            changed += 1
    db.log(f"Troca de domínio em massa: {frm} -> {to} ({changed} itens alterados)")
    return {"ok": True, "changed": changed}


@router.post("/api/tools/credentials")
async def tool_credentials(req: Request, user=Depends(require_user)):
    body = await req.json()
    old_u, old_p = body.get("old_user", ""), body.get("old_password", "")
    new_u, new_p = body.get("new_user", ""), body.get("new_password", "")
    target, _ = get_target()
    changed = 0
    for item in target.list_items(limit=100000):
        new_links = []
        for link in item["source"]:
            p = urlparse(link)
            if p.username == old_u and (p.password or "") == old_p:
                netloc = f"{new_u}:{new_p}@{p.hostname}"
                if p.port:
                    netloc += f":{p.port}"
                new_links.append(urlunparse((p.scheme, netloc, p.path, p.params, p.query, p.fragment)))
            else:
                new_links.append(link)
        if new_links != item["source"]:
            target.update_source(item["id"], new_links)
            changed += 1
    db.log(f"Troca de usuário/senha das fontes: {changed} itens alterados (senha não registrada no log)")
    return {"ok": True, "changed": changed}


@router.post("/api/tools/rename/preview")
async def tool_rename_preview(req: Request, user=Depends(require_user)):
    body = await req.json()
    find, replace = body.get("find", ""), body.get("replace", "")
    position = body.get("position", "start")
    target, _ = get_target()
    out = []
    for item in target.list_items(limit=100000):
        name = item["name"]
        if position == "start" and name.startswith(find):
            new = replace + name[len(find):]
        elif position == "any" and find in name:
            new = name.replace(find, replace)
        else:
            continue
        out.append({"id": item["id"], "old": name, "new": new})
    return {"preview": out}


@router.post("/api/tools/rename/apply")
async def tool_rename_apply(req: Request, user=Depends(require_user)):
    body = await req.json()
    target, _ = get_target()
    applied, undo = [], []
    for it in body.get("items", []):
        cur = target.get(int(it["id"]))
        if cur:
            undo.append({"id": cur["id"], "name": cur["name"]})
            target.update_name(cur["id"], it["new"])
            applied.append(it)
    db.log(f"Renomeação em massa: {len(applied)} nomes alterados")
    return {"ok": True, "applied": len(applied), "undo": undo}


@router.post("/api/tools/covers/apply")
async def tool_covers(req: Request, user=Depends(require_user)):
    body = await req.json()
    icon = body.get("icon", "").strip()
    if not icon.startswith(("http://", "https://")):
        raise HTTPException(400, "Informe um link de capa válido.")
    target, _ = get_target()
    for item_id in body.get("ids", []):
        target.update_icon(int(item_id), icon)
    db.log(f"Trocar capas: {len(body.get('ids', []))} canais com nova capa")
    return {"ok": True, "changed": len(body.get("ids", []))}


@router.get("/api/tools/categories")
def tool_categories(kind: str, user=Depends(require_user)):
    """Organizar categorias: lista as categorias de um tipo, na ordem
    do XUI (cat_order), com a quantidade de itens de cada uma.
    kind: channel|movie|series."""
    if kind not in ("channel", "movie", "series"):
        raise HTTPException(400, "Tipo inválido (channel, movie ou series).")
    target, _ = get_target()
    return {"categories": target.categories_with_counts(kind)}


@router.post("/api/tools/categories/order")
async def tool_categories_order(req: Request, user=Depends(require_user)):
    """Organizar categorias: grava a ordem nova em
    streams_categories.cat_order. body: {kind, ids: [id, id, ...]}."""
    body = await req.json()
    kind = body.get("kind")
    if kind not in ("channel", "movie", "series"):
        raise HTTPException(400, "Tipo inválido (channel, movie ou series).")
    try:
        ids = [int(i) for i in body.get("ids", [])]
    except Exception:
        raise HTTPException(400, "Lista de ids inválida.")
    target, _ = get_target()
    result = target.set_category_order(kind, ids)
    db.log(f"Organizar categorias ({kind}): ordem salva em {result['updated']} categorias")
    return {"ok": True, **result}


# ---------------- Jogos do dia ----------------
_JOGOS_KEEP = object()
_JOGOS_AUTO_THREAD_LOCK = threading.Lock()
_JOGOS_AUTO_THREADS = {}


def _jogos_valid_time(value, default="06:00"):
    value = str(value or "").strip()
    return value if re.match(r"^([01]\d|2[0-3]):[0-5]\d$", value) else default


def _jogos_last_auto(value):
    if not isinstance(value, dict):
        return None
    date = str(value.get("date") or "")
    if not re.match(r"^\d{4}-\d{2}-\d{2}$", date):
        return None
    try:
        created = int(value.get("created") or 0)
    except Exception:
        created = 0
    try:
        removed = int(value.get("removed_previous") or 0)
    except Exception:
        removed = 0
    status = value.get("status") if value.get("status") in (
        "running", "done", "error") else "done"
    return {"date": date,
            "time": _jogos_valid_time(value.get("time"), "00:00"),
            "created": created,
            "removed_previous": removed,
            "status": status,
            "message": str(value.get("message") or "")[:300]}


def _jogos_config():
    raw = db.get_setting("jogos_do_dia_config")
    try:
        cfg = json.loads(raw) if raw else {}
    except Exception:
        cfg = {}
    if not isinstance(cfg, dict):
        cfg = {}
    return {"bouquet": cfg.get("bouquet") or "",
            "cover_url": cfg.get("cover_url") or "",
            "sports": clean_sports(cfg.get("sports")) if cfg.get("sports")
                      else list(DEFAULT_SPORTS),
            "servers": clean_server_ids(cfg.get("servers")),
            "auto_enabled": bool(cfg.get("auto_enabled")),
            "auto_time": _jogos_valid_time(cfg.get("auto_time")),
            "last_auto": _jogos_last_auto(cfg.get("last_auto"))}


def _jogos_save_cfg(bouquet, cover, sports, auto_enabled=None,
                    auto_time=None, last_auto=_JOGOS_KEEP,
                    servers=_JOGOS_KEEP):
    """Salva a configuração inteira sem apagar os campos que não foram
    informados — em especial o automático, a última execução e os
    servidores escolhidos, que a aplicação manual não deve zerar."""
    current = _jogos_config()
    cfg = {"bouquet": bouquet, "cover_url": cover,
           "sports": clean_sports(sports),
           "servers": (current["servers"] if servers is _JOGOS_KEEP
                       else clean_server_ids(servers)),
           "auto_enabled": (current["auto_enabled"] if auto_enabled is None
                            else bool(auto_enabled)),
           "auto_time": (current["auto_time"] if auto_time is None
                         else _jogos_valid_time(auto_time)),
           "last_auto": (current["last_auto"] if last_auto is _JOGOS_KEEP
                         else _jogos_last_auto(last_auto))}
    db.set_setting("jogos_do_dia_config", json.dumps(cfg, ensure_ascii=False))
    return cfg


def _jogos_target():
    target, kind = get_target()
    if kind != "xui":
        raise HTTPException(400, "Conecte o painel ao XUI One para usar Jogos do dia.")
    return target


@router.get("/api/tools/jogos/config")
def tool_jogos_config(user=Depends(require_user)):
    return {"config": _jogos_config()}


@router.get("/api/tools/jogos/servers")
def tool_jogos_servers(user=Depends(require_user)):
    """Servidores do XUI conectado para o seletor da tela (principal e
    balanceamentos), com a escolha salva."""
    target = _jogos_target()
    try:
        servers = jogos_servers(target)
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(400, f"Não foi possível ler os servidores do XUI: {exc}")
    return {"servers": servers, "selected": _jogos_config()["servers"]}


@router.post("/api/tools/jogos/config")
async def tool_jogos_save_config(req: Request, user=Depends(require_user)):
    body = await req.json()
    cover = (body.get("cover_url") or "").strip()
    if cover and not cover.startswith(("http://", "https://")):
        raise HTTPException(400, "Informe um link de capa válido (http ou https), ou deixe vazio.")
    bouquet = (body.get("bouquet") or "").strip()
    auto_enabled = body.get("auto_enabled")
    auto_time = body.get("auto_time")
    if auto_time is not None and _jogos_valid_time(auto_time, "") == "":
        raise HTTPException(400, "Horário inválido. Use HH:MM (ex.: 06:00).")
    if auto_enabled:
        if not bouquet:
            raise HTTPException(400, "Escolha o buquê antes de ligar o automático.")
        if not body.get("sports"):
            raise HTTPException(400, "Marque ao menos um esporte antes de ligar o automático.")
    before = _jogos_config()
    cfg = _jogos_save_cfg(bouquet, cover, body.get("sports"),
                          auto_enabled=auto_enabled, auto_time=auto_time,
                          servers=(body.get("servers")
                                   if "servers" in body else _JOGOS_KEEP))
    if (cfg["auto_enabled"], cfg["auto_time"]) != (
            before["auto_enabled"], before["auto_time"]):
        db.log("Jogos do dia automático: "
               + (f"ligado — todo dia às {cfg['auto_time']} (Brasília)."
                  if cfg["auto_enabled"] else "desligado."))
    return {"ok": True, "config": cfg}


@router.post("/api/tools/jogos/preview")
async def tool_jogos_preview(req: Request, user=Depends(require_user)):
    """Prévia somente leitura dos jogos de hoje detectados no EPG,
    só dos esportes selecionados. body: {sports: [...]} (opcional;
    sem body usa a seleção salva, padrão só futebol)."""
    try:
        body = await req.json()
    except Exception:
        body = {}
    sports = body.get("sports") or _jogos_config()["sports"]
    server_ids = (body.get("servers") if "servers" in body
                  else _jogos_config()["servers"])
    target = _jogos_target()
    try:
        result = jogos_preview(target, sports=sports, server_ids=server_ids)
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(400, f"Não foi possível buscar os jogos do dia: {exc}")
    return {**result, "config": _jogos_config()}


@router.post("/api/tools/jogos/apply")
async def tool_jogos_apply(req: Request, user=Depends(require_user)):
    """Cria a categoria de jogos do dia com cópias renomeadas dos canais
    e coloca as cópias no buquê escolhido. body: {bouquet, cover_url}."""
    body = await req.json()
    bouquet = (body.get("bouquet") or "").strip()
    cover = (body.get("cover_url") or "").strip()
    if not bouquet:
        raise HTTPException(400, "Escolha o buquê onde a categoria de jogos vai entrar.")
    if cover and not cover.startswith(("http://", "https://")):
        raise HTTPException(400, "Informe um link de capa válido (http ou https), ou deixe vazio.")
    target = _jogos_target()
    limit = body.get("limit")
    sports = body.get("sports") or _jogos_config()["sports"]
    server_ids = (body.get("servers") if "servers" in body
                  else _jogos_config()["servers"])
    try:
        result = jogos_apply(target, bouquet, cover_url=cover,
                             limit=int(limit) if limit else None,
                             sports=sports, server_ids=server_ids)
    except ValueError as exc:
        raise HTTPException(400, str(exc))
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(400, f"Não foi possível criar os jogos do dia: {exc}")
    _jogos_save_cfg(bouquet, cover, sports, servers=server_ids)
    server_names = ", ".join(s["name"] for s in result.get("servers", []))
    db.log(f"Jogos do dia: {result['created']} jogos criados na categoria "
           f"{result['category_name']} (buquê {bouquet}, esportes: "
           f"{', '.join(SPORT_LABELS[s] for s in result['sports'])}, "
           f"servidores: {server_names or 'principal'}, "
           f"{result['removed_previous']} cópias anteriores removidas"
           f"{', capa personalizada' if cover else ''})")
    return {"ok": True, **result}


@router.post("/api/tools/jogos/clear")
async def tool_jogos_clear(user=Depends(require_user)):
    """Remove só as cópias criadas pela ferramenta Jogos do dia."""
    target = _jogos_target()
    try:
        result = jogos_clear(target)
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(400, f"Não foi possível limpar os jogos do dia: {exc}")
    db.log(f"Jogos do dia: {result['removed']} cópias removidas")
    return {"ok": True, **result}


def _run_jogos_auto(now=None, force=False):
    """Execução diária dos Jogos do dia.

    Apaga só as cópias marcadas da ferramenta e recria a lista do dia
    com buquê, esportes e capa salvos. O arquivo de trava evita que os
    dois workers do painel executem a mesma rotina ao mesmo tempo; a
    data gravada em last_auto evita repetir no mesmo dia. force=True é
    usado só para testar pelo mesmo caminho do agendador."""
    now = now or datetime.now(ZoneInfo("America/Sao_Paulo"))
    today = now.strftime("%Y-%m-%d")
    hhmm = now.strftime("%H:%M")
    os.makedirs(DATA_DIR, exist_ok=True)
    lock_path = os.path.join(DATA_DIR, f"jogos-auto-{CURRENT_PANEL_ID.get()}.lock")
    with open(lock_path, "a+") as lock_file:
        try:
            fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return {"ok": False, "status": "skipped",
                    "message": "Jogos do dia automático já está em execução."}
        cfg = _jogos_config()
        if not force:
            last = cfg.get("last_auto") or {}
            if (not cfg["auto_enabled"] or cfg["auto_time"] != hhmm
                    or last.get("date") == today):
                return {"ok": False, "status": "skipped",
                        "message": "Fora do horário ou já executado hoje."}
        _jogos_save_cfg(
            cfg["bouquet"], cfg["cover_url"], cfg["sports"],
            last_auto={"date": today, "time": hhmm, "created": 0,
                       "removed_previous": 0, "status": "running"})
        db.log(f"Jogos do dia automático iniciado às {hhmm} "
               "(horário de Brasília).")
        try:
            if not cfg["bouquet"]:
                raise ValueError("Buquê não configurado para o automático.")
            target = _jogos_target()
            result = jogos_apply(target, cfg["bouquet"],
                                 cover_url=cfg["cover_url"],
                                 sports=cfg["sports"], allow_empty=True,
                                 server_ids=cfg["servers"])
        except Exception as exc:  # noqa: BLE001
            message = _sanitize(getattr(exc, "detail", exc))
            _jogos_save_cfg(
                cfg["bouquet"], cfg["cover_url"], cfg["sports"],
                last_auto={"date": today, "time": hhmm, "created": 0,
                           "removed_previous": 0, "status": "error",
                           "message": message})
            db.log(f"Jogos do dia automático ERRO: {message}", level="error")
            return {"ok": False, "status": "error", "created": 0,
                    "message": message}
        _jogos_save_cfg(
            cfg["bouquet"], cfg["cover_url"], cfg["sports"],
            last_auto={"date": today, "time": hhmm,
                       "created": result["created"],
                       "removed_previous": result["removed_previous"],
                       "status": "done"})
        db.log(f"Jogos do dia automático: {result['created']} jogos criados "
               f"na categoria {result['category_name']} "
               f"(buquê {cfg['bouquet']}, esportes: "
               f"{', '.join(SPORT_LABELS[s] for s in result['sports'])}, "
               f"{result['removed_previous']} cópias anteriores removidas"
               f"{', capa personalizada' if cfg['cover_url'] else ''}).")
        return {"ok": True, "status": "done", **result}


def _maybe_start_jogos_auto(now=None):
    """Chamado pelo agendador (por painel). Se chegou o horário e ainda
    não rodou hoje, dispara a rotina numa thread própria do painel."""
    global _JOGOS_AUTO_THREADS
    now = now or datetime.now(ZoneInfo("America/Sao_Paulo"))
    cfg = _jogos_config()
    last = cfg.get("last_auto") or {}
    if (not cfg["auto_enabled"]
            or cfg["auto_time"] != now.strftime("%H:%M")
            or last.get("date") == now.strftime("%Y-%m-%d")):
        return False
    panel_id = CURRENT_PANEL_ID.get()
    with _JOGOS_AUTO_THREAD_LOCK:
        thread = _JOGOS_AUTO_THREADS.get(panel_id)
        if thread is not None and thread.is_alive():
            return False

        def _run():
            CURRENT_PANEL_ID.set(panel_id)
            _run_jogos_auto(now)

        thread = threading.Thread(target=_run, daemon=True)
        _JOGOS_AUTO_THREADS[panel_id] = thread
        thread.start()
    return True


@router.post("/api/tools/montar")
async def tool_montar(req: Request, user=Depends(require_user)):
    body = await req.json()
    sources = [s for s in body.get("sources", []) if s]
    if len(sources) < 2:
        raise HTTPException(400, "Informe ao menos 2 listas-fonte para montar canais.")
    mounted = {}
    for idx, url in enumerate(sources):
        try:
            lst = fetch_m3u(url)
        except Exception as exc:  # noqa: BLE001
            raise HTTPException(502, f"Falha ao ler fonte {idx + 1}: {exc}")
        for item in lst.channels:
            key = normalize_channel(item.name)
            if key not in mounted:
                mounted[key] = {"name": item.name, "category": item.group,
                                "main": item.url, "backups": [], "sources": [idx + 1]}
            elif item.url not in ([mounted[key]["main"]] + mounted[key]["backups"]):
                mounted[key]["backups"].append(item.url)
                mounted[key]["sources"].append(idx + 1)
    result = list(mounted.values())
    db.log(f"Montar canais: {len(result)} canais montados de {len(sources)} fontes, "
           f"{sum(1 for m in result if m['backups'])} com backup")
    return {"mounted": result}


@router.post("/api/tools/montar/apply")
async def tool_montar_apply(req: Request, user=Depends(require_user)):
    body = await req.json()
    target, _ = get_target()
    from .panel.m3u import M3UItem
    inserted = updated = 0
    for m in body.get("mounted", []):
        links = [m["main"]] + m.get("backups", [])
        existing = target.find_by_name("channel", m["name"])
        if existing is None:
            target.insert(M3UItem(name=m["name"], url=m["main"],
                                  group=m.get("category", ""), kind="channel"))
            item = target.find_by_name("channel", m["name"])
            if item:
                target.update_source(item["id"], links)
            inserted += 1
        else:
            target.update_source(existing["id"], links)
            updated += 1
    db.log(f"Montar canais aplicado: {inserted} novos, {updated} atualizados")
    return {"ok": True, "inserted": inserted, "updated": updated}


@router.post("/api/tools/backup")
async def tool_backup(req: Request, user=Depends(require_user)):
    body = await req.json()
    url = (body.get("url") or "").strip()
    try:
        lst = fetch_m3u(url)
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(502, f"Não foi possível ler a lista nova: {exc}")
    target, _ = get_target()
    matches, no_match = [], []
    for item in lst.channels:
        existing = target.find_by_name("channel", item.name)
        if existing and item.url not in (existing.get("source") or []):
            matches.append({"id": existing["id"], "name": existing["name"],
                            "current_main": (existing["source"] or [None])[0],
                            "new_backup": item.url})
        elif not existing:
            no_match.append(item.name)
    db.log(f"Backup de canal: {len(matches)} canais com correspondência, "
           f"{len(no_match)} sem correspondência (não criados)")
    return {"matches": matches, "no_match": no_match}


@router.post("/api/tools/backup/apply")
async def tool_backup_apply(req: Request, user=Depends(require_user)):
    body = await req.json()
    target, _ = get_target()
    applied = 0
    for m in body.get("matches", []):
        cur = target.get(int(m["id"]))
        if not cur:
            continue
        links = list(cur["source"] or [])
        if m["new_backup"] not in links:
            links.append(m["new_backup"])
            target.update_source(cur["id"], links)
            applied += 1
    db.log(f"Backup de canal aplicado: {applied} canais ganharam link de backup")
    return {"ok": True, "applied": applied}


# ---------------- Log / Relatório ----------------
@router.get("/api/logs")
def get_logs(limit: int = 200, job_id: str | None = None, user=Depends(require_user)):
    return {"logs": db.logs(limit, job_id)}


@router.get("/api/jobs")
def get_jobs(user=Depends(require_user)):
    return {"jobs": db.latest_jobs()}


@router.post("/api/jobs/{job_id}/abort")
def abort_job(job_id: str, user=Depends(require_user)):
    """Pede o aborto de uma sincronia em andamento. O worker verifica o
    pedido a cada item e para, marcando o job como abortado."""
    from .panel.sync import ABORT_REQUESTS
    ABORT_REQUESTS.add(job_id)
    db.log(f"Abortar sincronia solicitado (job {job_id})", job_id=job_id)
    return {"ok": True, "job_id": job_id}


@router.get("/api/jobs/{job_id}")
def get_job(job_id: str, user=Depends(require_user)):
    job = db.get_job(job_id)
    if not job:
        raise HTTPException(404, "Relatório não encontrado.")
    return job


@router.get("/api/jobs/{job_id}/report.txt")
def get_report(job_id: str, user=Depends(require_user)):
    job = db.get_job(job_id)
    if not job:
        raise HTTPException(404, "Relatório não encontrado.")
    summary = json.loads(job["summary"])
    return PlainTextResponse(report_text(summary), media_type="text/plain")
