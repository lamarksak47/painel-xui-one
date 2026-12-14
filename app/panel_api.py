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
from fastapi.responses import FileResponse, JSONResponse, PlainTextResponse

from . import config, models, premiere_epg, services, telegram_bot
from .panel import backup_telegram as backup_tg
from .panel import canal_jogos as canal_jg
from .panel.jogos import (DEFAULT_SPORTS, LEAGUES, SPORT_LABELS,
                          clean_leagues, clean_server_ids, clean_sports,
                          jogos_apply, jogos_clear, jogos_preview,
                          jogos_servers)
from .panel import audience as channel_audience
from .panel import monitor as channel_monitor
from .panel import server_alerts
from .panel import catalog_cleanup
from .panel import source_quality
from .panel.linkcheck import domain_delete, domain_preview, run_link_check
from .panel.lines_cleanup import (lines_preview, lines_stats,
                                  run_lines_cleanup)
from .panel.move_channels import (move_overview, move_preview,
                                  run_move_channels)
from .panel.resellers_cleanup import (resellers_preview, resellers_stats,
                                      run_resellers_cleanup)
from .panel.m3u import fetch_m3u, parse_m3u  # noqa: F401
from .panel.normalize import normalize, normalize_channel
from .panel.sync import report_text, run_sync
from .panel.target import LocalTarget, XuiTarget
from .panel.telegram import save_config as tg_save_config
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

# ---- Proteção entre funções pesadas do mesmo painel ----
# Sincronia, TMDB, EPG, links, backup, Jogos do dia etc. fazem muitas
# requisições ao XUI do cliente; rodar duas ao mesmo tempo sobrecarrega
# a nossa máquina e o servidor dele (pode derrubar o Nginx dele). Ao
# iniciar uma função pesada com outra rodando NESTE painel, a tela
# mostra um aviso e o cliente escolhe: OK, continuar mesmo assim, ou
# Cancelar (nada inicia). Sem confirmação explícita no corpo
# (confirm_heavy=true), o backend responde 409 estruturado dizendo
# qual função está rodando. Duplicado do mesmo tipo continua recusado
# direto, como sempre foi. Navegação/leitura nunca é bloqueada.
_HEAVY_LABELS = {
    "movie": "sincronia de filmes",
    "series": "sincronia de séries",
    "channel": "sincronia de canais",
    "tmdb-movie": "correção TMDB de filmes",
    "tmdb-series": "correção TMDB de séries",
    "linkcheck-channel": "verificação de links de canais",
    "linkcheck-movie": "verificação de links de filmes",
    "linkcheck-series": "verificação de links de séries",
    "backup-telegram": "backup pelo Telegram",
    "epg-apply": "aplicação de EPG",
    "epg-import": "importação de EPG",
    "jogos-apply": "criação dos Jogos do dia",
    "jogos-clear": "limpeza dos Jogos do dia",
    "canal-jogos": "geração do canal de jogos",
    "montar-preview": "leitura das listas para montar canais",
    "montar-apply": "montagem de canais",
    "backup-canal-preview": "leitura da lista de backup de canal",
    "backup-canal-apply": "aplicação de backup de canal",
    "domain-delete": "apagar por domínio",
    "bulk-domain": "troca de domínio em massa",
    "credentials": "troca de usuário/senha das fontes",
    "rename-apply": "renomeação em massa",
    "covers-apply": "troca de capas",
    "categories-order": "organização de categorias",
    "m3u-read": "leitura da lista M3U",
    "lines-cleanup": "limpeza de linhas",
    "resellers-cleanup": "limpeza de revendas",
    "move-channels": "mover canais de servidor",
    "channel-monitor": "monitor de canais",
    "server-alerts": "alertas de servidor",
    "catalog-cleanup": "faxina do catálogo",
}


def _heavy_label(kind):
    return _HEAVY_LABELS.get(kind, f"função pesada ({kind})")


def _running_heavy_jobs():
    try:
        return db.running_jobs()
    except Exception:
        return []


def _guard_heavy(body, starting_label, hard_kinds=(), hard_message=None):
    """Trava entre funções pesadas do painel.

    hard_kinds: tipos que continuam recusados direto (duplicado do
    mesmo tipo). Outra função rodando: sem confirm_heavy no corpo,
    409 estruturado para a tela mostrar o aviso OK/Cancelar; com a
    confirmação do cliente, registra no log e deixa iniciar."""
    running = _running_heavy_jobs()
    hard = [j for j in running if j["kind"] in hard_kinds]
    if hard:
        raise HTTPException(
            409, hard_message or
            f"Já existe {_heavy_label(hard[0]['kind'])} em andamento. "
            "Aguarde terminar ou aborte a atual antes de iniciar outra.")
    others = [j for j in running if j["kind"] not in hard_kinds]
    if not others:
        return []
    labels = []
    for j in others:
        label = _heavy_label(j["kind"])
        if label not in labels:
            labels.append(label)
    if not (body or {}).get("confirm_heavy"):
        raise HTTPException(409, {
            "code": "heavy_running",
            "message": (
                f"Já tem {labels[0]} em andamento neste painel. "
                "Não é ideal iniciar outra função pesada até ela "
                "terminar: duas ao mesmo tempo fazem muitas "
                "requisições e podem sobrecarregar o seu servidor "
                "XUI. Quer continuar mesmo assim?"),
            "running": [{"kind": j["kind"], "job_id": j["id"],
                         "label": _heavy_label(j["kind"])}
                        for j in others],
            "starting": starting_label,
        })
    db.log(f"{starting_label.capitalize()} iniciada com confirmação do "
           f"cliente mesmo com {', '.join(labels)} em andamento.")
    return others


from contextlib import contextmanager


@contextmanager
def _heavy_operation(kind):
    """Registra uma função pesada síncrona (EPG, Jogos, montar etc.)
    como job em andamento enquanto ela executa, para as outras
    funções enxergarem a trava — inclusive no outro worker."""
    job_id = f"{kind}-{secrets.token_hex(4)}"
    db.save_job(job_id, kind, "", "running",
                {"job_id": job_id, "kind": kind, "status": "running",
                 "total": 0, "processed": 0, "log": [], "details": []})
    try:
        yield job_id
    except Exception:
        try:
            db.save_job(job_id, kind, "", "error",
                        {"job_id": job_id, "kind": kind,
                         "status": "error", "total": 0, "processed": 0,
                         "log": [], "details": []})
        except Exception:
            pass
        raise
    db.save_job(job_id, kind, "", "done",
                {"job_id": job_id, "kind": kind, "status": "done",
                 "total": 0, "processed": 0, "log": [], "details": []})


def _wait_heavy_clear(exclude_job_id=None, label="função automática",
                      timeout_s=4 * 3600):
    """Automática que cai em cima de outra função pesada espera a vez
    (com registro no log), sem empilhar. Só espera jobs que começaram
    antes dela — duas automáticas ao mesmo tempo não travam uma na
    outra. Devolve False se estourar o tempo máximo de espera."""
    own_started = None
    if exclude_job_id:
        own = db.get_job(exclude_job_id)
        own_started = (own or {}).get("started_at")
    deadline = time.time() + timeout_s
    waited = False
    while True:
        others = [j for j in _running_heavy_jobs()
                  if j["id"] != exclude_job_id
                  and (not own_started
                       or (j.get("started_at") or "") <= own_started)]
        if not others:
            if waited:
                db.log(f"{label.capitalize()}: caminho livre, "
                       "começando agora.")
            return True
        if not waited:
            labels = ", ".join(sorted({_heavy_label(j["kind"])
                                       for j in others}))
            db.log(f"{label.capitalize()} aguardando {labels} "
                   "terminar para não sobrecarregar o servidor.",
                   level="warning")
            waited = True
        if time.time() >= deadline:
            db.log(f"{label.capitalize()} pulada: outra função pesada "
                   "não terminou a tempo.", level="warning")
            return False
        time.sleep(20)


def _heavy_endpoint(kind):
    """Decorator das funções pesadas síncronas (EPG, Jogos, montar,
    apagar por domínio etc.): aplica a trava entre funções e registra
    a execução como job em andamento enquanto ela roda."""
    from functools import wraps

    def deco(fn):
        @wraps(fn)
        async def wrapper(req, *args, **kwargs):
            try:
                body = await req.json()
            except Exception:
                body = {}
            _guard_heavy(body, _heavy_label(kind), hard_kinds=(kind,))
            with _heavy_operation(kind):
                return await fn(req, *args, **kwargs)
        return wrapper
    return deco


# ---- Conflito de horário das funções automáticas ----
# Regra abrangente do Alan: duas automáticas do mesmo painel
# precisam ficar a pelo menos 30 minutos de distância uma da
# outra. TODA função automática com horário
# entra na lista abaixo e chama _check_auto_conflict ao salvar —
# função automática nova só precisa ser registrada aqui para já
# nascer coberta pela regra (ver app/panel/auto_schedule.py).
_AUTO_SYNC_LABELS = {"movie": "a sincronia automática de filmes",
                     "series": "a sincronia automática de séries",
                     "channel": "a sincronia automática de canais"}


def _auto_schedule_entries():
    """Horários automáticos salvos deste painel (todas as funções)."""
    entries = []
    for kind, label in _AUTO_SYNC_LABELS.items():
        raw = db.get_setting(f"auto_sync_{kind}")
        try:
            cfg = json.loads(raw) if raw else {}
        except Exception:
            cfg = {}
        entries.append({"key": f"auto-sync-{kind}", "label": label,
                        "time": cfg.get("time") or "03:00",
                        "weekday": -1,
                        "enabled": bool(cfg.get("enabled"))})
    jogos = _jogos_config()
    entries.append({"key": "jogos-auto",
                    "label": "os Jogos do dia automáticos",
                    "time": jogos["auto_time"], "weekday": -1,
                    "enabled": jogos["auto_enabled"]})
    backup = backup_tg.load_config(db, DATA_DIR)
    entries.append({"key": "backup-telegram-auto",
                    "label": "o backup automático pelo Telegram",
                    "time": backup["auto_time"],
                    "weekday": backup["auto_weekday"],
                    "enabled": backup["auto_enabled"]})
    for canal in canal_jg.load_configs(db):
        entries.append({
            "key": f"canal-jogos-auto:{canal['id']}",
            "label": ("o canal de jogos automático "
                      f"({canal['channel_name']})"),
            "time": canal["auto_time"], "weekday": -1,
            "enabled": canal["auto_enabled"]})
    return entries


def _check_auto_conflict(key, label, time, weekday=-1, enabled=True):
    """Recusa salvar automática a menos de 30 minutos de outra
    função deste painel, nomeando a função vizinha e sugerindo o
    horário livre mais próximo. Desligada não ocupa nem exige
    distância; o próprio horário continua livre para a própria
    função."""
    if not enabled:
        return
    from .panel.auto_schedule import conflict_message
    message = conflict_message(_auto_schedule_entries(), key, label,
                               time, weekday)
    if message:
        raise HTTPException(400, message)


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


# ---------------- Sugestões ----------------
SUGGESTION_MAX_CHARS = 2000
SUGGESTION_MAX_PER_HOUR = 5


def _suggestion_dict(row):
    return {"id": row.id, "text": row.text, "status": row.status,
            "created_at": row.created_at.isoformat(timespec="seconds")
            if row.created_at else None}


@router.get("/api/suggestions")
def list_suggestions(user=Depends(require_user)):
    """Sugestões enviadas por ESTE painel (isolamento absoluto)."""
    panel = current_panel()
    with models.session() as s:
        rows = (s.query(models.Suggestion)
                .filter_by(panel_id=panel.id)
                .order_by(models.Suggestion.id.desc()).limit(20).all())
        return {"suggestions": [_suggestion_dict(r) for r in rows],
                "max_chars": SUGGESTION_MAX_CHARS}


@router.post("/api/suggestions")
async def create_suggestion(req: Request, user=Depends(require_user)):
    """Cliente manda uma sugestão de funcionalidade; ela chega na
    seção Sugestões do administrador, ligada a este painel."""
    body = await req.json()
    text = str(body.get("text") or "").strip()
    if len(text) < 3:
        raise HTTPException(400, "Escreva a sua sugestão antes de enviar.")
    if len(text) > SUGGESTION_MAX_CHARS:
        raise HTTPException(
            400, f"A sugestão pode ter no máximo {SUGGESTION_MAX_CHARS} "
                 "caracteres. Resuma um pouco e envie de novo.")
    panel = current_panel()
    with models.session() as s:
        since = models.utcnow() - timedelta(hours=1)
        recent = (s.query(models.Suggestion)
                  .filter(models.Suggestion.panel_id == panel.id,
                          models.Suggestion.created_at >= since).count())
        if recent >= SUGGESTION_MAX_PER_HOUR:
            raise HTTPException(
                429, "Você já enviou várias sugestões na última hora. "
                     "Aguarde um pouco para enviar outra.")
        row = models.Suggestion(panel_id=panel.id,
                                account_id=panel.account_id,
                                text=text, status="new")
        s.add(row)
        s.commit()
        return {"ok": True,
                "message": "Sugestão enviada. Obrigado! Ela já chegou "
                           "para a nossa equipe.",
                "suggestion": _suggestion_dict(row)}


# ---------------- Novidades ----------------
def _visible_release_notes(s, panel_id):
    from sqlalchemy import or_
    return (s.query(models.ReleaseNote)
            .filter(or_(models.ReleaseNote.audience == "all",
                        models.ReleaseNote.panel_id == panel_id))
            .order_by(models.ReleaseNote.published_at.desc(),
                      models.ReleaseNote.id.desc()).limit(50).all())


@router.get("/api/release-notes")
def list_release_notes(user=Depends(require_user)):
    """Novidades visíveis para ESTE painel (todas + teste dele),
    com o que ele já leu. Ler aqui nunca afeta outro painel."""
    panel = current_panel()
    with models.session() as s:
        rows = _visible_release_notes(s, panel.id)
        read_ids = {r.release_note_id for r in
                    s.query(models.ReleaseNoteRead)
                    .filter_by(panel_id=panel.id).all()}
        notes = [{"id": r.id, "title": r.title, "body": r.body,
                  "published_at": r.published_at.isoformat(
                      timespec="seconds") if r.published_at else None,
                  "read": r.id in read_ids} for r in rows]
        return {"notes": notes,
                "unread": sum(1 for n in notes if not n["read"])}


@router.post("/api/release-notes/read")
async def mark_release_notes_read(req: Request,
                                  user=Depends(require_user)):
    """Marca novidades como lidas só para este painel. Sem ids no
    corpo, marca todas as visíveis."""
    body = await req.json() if req.headers.get("content-length") else {}
    panel = current_panel()
    with models.session() as s:
        visible = {r.id for r in _visible_release_notes(s, panel.id)}
        wanted = body.get("ids")
        ids = visible if not wanted else visible & {
            int(i) for i in wanted if str(i).isdigit()}
        already = {r.release_note_id for r in
                   s.query(models.ReleaseNoteRead)
                   .filter_by(panel_id=panel.id).all()}
        for note_id in ids - already:
            s.add(models.ReleaseNoteRead(panel_id=panel.id,
                                         release_note_id=note_id))
        s.commit()
        return {"ok": True, "unread": len(visible - already - ids)}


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
            "has_ssh_password": bool(db.get_setting("ssh_password_enc", "")),
            "panel_code": CURRENT_PANEL_CODE.get()}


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
@_heavy_endpoint("m3u-read")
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
    if not url:
        # Sem link no pedido: usa o link da última leitura para baixar
        # a lista nova; sem nenhum link, não há o que sincronizar.
        snap = db.latest_snapshot()
        url = (snap or {}).get("url") or ""
    if not url:
        raise HTTPException(400, "Informe o link da lista (Ler link) antes de sincronizar.")
    # A lista é baixada DE NOVO em segundo plano dentro do worker,
    # antes de comparar quantidades e sincronizar (pedido do Alan:
    # nunca sincronizar a partir do snapshot antigo). A trava de
    # quantidade roda lá dentro, já com as contagens da lista nova.
    _guard_heavy(body, _heavy_label(kind), hard_kinds=(kind,))
    job_id = _start_sync_job(kind, bouquet, mappings, selected, source=source, url=url,
                             adult_map=adult, adult_bouquet=adult_bouquet, mode=mode)
    if not job_id:
        raise HTTPException(409, f"Já existe uma sincronia de {kind} em andamento. "
                                 "Aguarde terminar ou aborte a atual antes de iniciar outra.")
    return {"job_id": job_id, "status": "running", "kind": kind,
            "bouquet": bouquet, "total": 0, "target": get_target()[1]}



# ---------------- Sincronia: job em segundo plano + automática ----------------
_sync_lock = threading.Lock()


def _running_job(kind):
    """Job em andamento desse tipo, se houver (evita duas sincronias do
    mesmo tipo ao mesmo tempo). Consulta direta no banco: olhar só os
    últimos jobs deixava um job longo "sumir" quando outros jobs
    entravam na frente, e a tela achava que ele tinha parado."""
    try:
        job = db.running_job(kind)
        return job["id"] if job else None
    except Exception:
        pass
    try:
        for _j in db.latest_jobs(50):
            if _j["kind"] == kind and _j["status"] == "running":
                return _j["id"]
    except Exception:
        pass
    return None


def _save_fresh_snapshot(url, lst):
    """Guarda a lista recém-baixada como snapshot + resumo da tela."""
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
    cat_counts = {}
    for i in lst.items:
        key = (i.group or "Sem categoria", i.kind)
        cat_counts[key] = cat_counts.get(key, 0) + 1
    try:
        db.set_setting("m3u_summary", json.dumps({
            "url": url, "counts": counts,
            "category_counts": [{"name": k[0], "kind": k[1], "count": v}
                                for k, v in sorted(cat_counts.items())],
            "series": (lst.series_names or [])[:50],
            "sample": [{"name": i.name, "group": i.group, "kind": i.kind}
                       for i in lst.items[:20]],
            "item_count": len(lst.items)}, ensure_ascii=False))
    except Exception:
        pass
    return counts


def _fetch_fresh_list(kind, source, url, job_id=None):
    """Baixa a lista NOVA antes de sincronizar (manual e automática).

    Pedido do Alan: ao iniciar, o sistema baixa outra M3U nova em
    segundo plano, compara as quantidades com o banco e só então
    atualiza o que não tem — nunca sincroniza a partir do snapshot
    antigo. Se o download falhar, levanta erro claro e a sincronia
    NÃO roda com a lista velha (nunca fingir que baixou)."""
    host = urlparse(url or "").hostname or ""
    if source == "api":
        from .panel.xtream import fetch_api_items
        db.log(f"Buscando dados novos na API do provedor ({host}) "
               "antes de sincronizar...", job_id=job_id)
        try:
            lst = fetch_api_items(url, kind)
        except Exception as exc:  # noqa: BLE001
            raise ValueError(
                f"Não foi possível buscar os dados novos na API do "
                f"provedor ({_sanitize(exc)}). Sincronia não executada "
                "com dados antigos; confira o link com o fornecedor.")
    else:
        db.log(f"Baixando a lista M3U nova ({host}) antes de "
               "sincronizar...", job_id=job_id)
        try:
            lst = fetch_m3u(url)
        except Exception as exc:  # noqa: BLE001
            raise ValueError(
                f"Não foi possível baixar a lista M3U nova "
                f"({_sanitize(exc)}). Sincronia não executada com a "
                "lista antiga; confira o link com o fornecedor.")
    counts = _save_fresh_snapshot(url, lst)
    db.log(f"Lista nova baixada ({source}): {counts['movies']} filmes, "
           f"{counts['series']} séries ({counts['episodes']} episódios), "
           f"{counts['channels']} canais. Comparando com o banco...",
           job_id=job_id)
    return lst


def _start_sync_job(kind, bouquet, mappings, selected, source="m3u", url="",
                    adult_map=None, adult_bouquet=None, mode="update",
                    automatic=False):
    """Inicia uma sincronia em segundo plano e devolve o job_id.
    Toda sincronia (manual e automática) baixa a lista nova do link
    configurado dentro do worker, antes de comparar quantidades e
    sincronizar; o snapshot guardado é atualizado com a leitura nova.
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
                 "phase": "baixando_lista",
                 "log": [], "details": []})

    panel_id = CURRENT_PANEL_ID.get()

    def _worker():
        CURRENT_PANEL_ID.set(panel_id)
        summary = None
        if automatic and not _wait_heavy_clear(
                exclude_job_id=job_id,
                label=f"sincronia automática de "
                      f"{ {'movie': 'filmes', 'series': 'séries', 'channel': 'canais'}[kind] }"):
            summary = {"job_id": job_id, "kind": kind,
                       "bouquet": bouquet, "status": "aborted",
                       "total": 0, "processed": 0, "inserted": 0,
                       "updated": 0, "skipped": 0,
                       "details": ["Sincronia automática pulada: outra "
                                   "função pesada não terminou a "
                                   "tempo."]}
            db.save_job(job_id, kind, bouquet, "aborted", summary)
            return
        SYNC_SEMAPHORE.acquire()
        try:
            fetch_url = url
            if not fetch_url:
                snap = db.latest_snapshot()
                fetch_url = (snap or {}).get("url") or ""
            if not fetch_url:
                raise ValueError("Informe o link da lista (Ler link) antes de sincronizar.")
            lst = _fetch_fresh_list(kind, source, fetch_url, job_id=job_id)
            tgt, _ = get_target()
            summary = run_sync(db, tgt, lst, kind, bouquet, mappings=mappings,
                               selected=selected, job_id=job_id, url=fetch_url,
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
            # Bot central, somente para os destinos deste painel.
            telegram_bot.notify_panel(panel_id, db, DATA_DIR, summary)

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
    _check_auto_conflict(f"auto-sync-{kind}", _AUTO_SYNC_LABELS[kind],
                         time, enabled=cfg["enabled"])
    db.set_setting(f"auto_sync_{kind}", json.dumps(cfg))
    db.log(f"Sincronia automática ({kind}): {'ligada às ' + time if cfg['enabled'] else 'desligada'}")
    return {"ok": True, "config": cfg}


# ---------------- Telegram: aviso ao fim da sincronia ----------------
# Bot central do AlpSync (destinos ligados a ESTE painel). Todo destino é
# procurado pelo panel_id da requisição: um painel nunca vê, confirma
# ou recebe aviso do destino de outro.
def _telegram_status():
    # Só o liga/desliga por tipo: a configuração antiga de bot
    # próprio, se existir guardada, não é mostrada nem usada.
    st = {"enabled": tg_status(db, DATA_DIR)["enabled"]}
    st["central"] = telegram_bot.status()
    st["destinations"] = telegram_bot.destinations(
        CURRENT_PANEL_ID.get())
    return st


@router.get("/api/telegram")
def get_telegram(user=Depends(require_user)):
    return _telegram_status()


@router.post("/api/telegram")
async def save_telegram(req: Request, user=Depends(require_user)):
    body = await req.json()
    enabled = body.get("enabled")
    if enabled is not None and not isinstance(enabled, dict):
        raise HTTPException(400, "enabled deve ser um objeto {movie, series, channel}.")
    st = tg_save_config(db, DATA_DIR, enabled=enabled)
    db.log("Telegram: avisos de sincronia salvos "
           f"(avisos: "
           + ", ".join(k for k, v in st["enabled"].items() if v) + ").")
    return {"ok": True, "status": _telegram_status()}


@router.post("/api/telegram/connect")
def connect_telegram(user=Depends(require_user)):
    """Gera o código de pareamento deste painel (uso único)."""
    try:
        result = telegram_bot.create_link_code(CURRENT_PANEL_ID.get())
    except telegram_bot.TelegramBotError as exc:
        raise HTTPException(400, str(exc))
    db.log("Telegram: código de conexão gerado para este painel.")
    return {"ok": True, **result}


@router.post("/api/telegram/destinations/{destination_id}/confirm")
def confirm_telegram_destination(destination_id: int,
                                 user=Depends(require_user)):
    try:
        result = telegram_bot.confirm_destination(
            CURRENT_PANEL_ID.get(), destination_id)
    except telegram_bot.TelegramBotError as exc:
        raise HTTPException(400, str(exc))
    dest = result["destination"]
    db.log(f"Telegram: destino confirmado ({dest['title'] or dest['chat_id']}, "
           f"{dest['chat_type_label']}).")
    return {"ok": True, **result, "status": _telegram_status()}


@router.delete("/api/telegram/destinations/{destination_id}")
def remove_telegram_destination(destination_id: int,
                                user=Depends(require_user)):
    try:
        result = telegram_bot.remove_destination(
            CURRENT_PANEL_ID.get(), destination_id)
    except telegram_bot.TelegramBotError as exc:
        raise HTTPException(400, str(exc))
    dest = result["destination"]
    db.log(f"Telegram: destino removido ({dest['title'] or dest['chat_id']}, "
           f"{dest['chat_type_label']}).")
    return {"ok": True, **result, "status": _telegram_status()}


@router.post("/api/telegram/test-bot")
def test_telegram_bot(user=Depends(require_user)):
    """Botão "Testar bot": envia para os destinos ativos deste
    painel e mostra o resultado por destino."""
    try:
        result = telegram_bot.send_test(CURRENT_PANEL_ID.get())
    except telegram_bot.TelegramBotError as exc:
        raise HTTPException(400, str(exc))
    db.log("Telegram: teste do bot central enviado "
           f"({sum(1 for r in result['results'] if r['ok'])} de "
           f"{len(result['results'])} destino(s)).")
    return result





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
@_heavy_endpoint("epg-apply")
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


@router.post("/api/tools/epg/import")
@_heavy_endpoint("epg-import")
async def tool_epg_import(req: Request, user=Depends(require_user)):
    """Importar EPG: cadastra no XUI as fontes AlpSync EPG 1 e AlpSync EPG 2
    com o link da grade na source (o XUI baixa e atualiza no cron
    dele) e preenche os guias na hora, sem tocar na fonte que o
    cliente já tem. Depois, Verificar/Aplicar enxergam os guias."""
    target, kind = get_target()
    if kind != "xui":
        raise HTTPException(400, "Conecte o painel ao XUI One para importar o EPG.")
    if services.get_plain_setting("premiere_epg_enabled") == "0":
        raise HTTPException(400, "A fonte externa de EPG está desligada pelo administrador do sistema.")
    guides = premiere_epg.external_guides(force=True)
    before = target.epg_check()
    try:
        result = target.epg_import_external(guides)
    except ValueError as exc:
        raise HTTPException(400, str(exc))
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(400, f"Não foi possível importar o EPG: {_sanitize(exc)}")
    after = target.epg_check()
    totals = lambda c: {k: c[k] for k in ("total", "with_epg", "without_epg",
                                          "with_guide", "without_guide",
                                          "guides_total", "guides_with_data")}
    db.log(f"Fontes AlpSync EPG 1 e AlpSync EPG 2 cadastradas no XUI "
           f"({result['channels_imported']} canais de guia e "
           f"{result['programmes_imported']} programas preenchidos na hora; "
           f"antes {before['with_guide']} canais sem EPG com guia, "
           f"depois {after['with_guide']})")
    return {"ok": True, **result, "before": totals(before),
            "after": totals(after)}


def _tmdb_kind(body):
    kind = (body or {}).get("kind")
    if kind not in ("movie", "series"):
        raise HTTPException(400, "Tipo inválido (movie ou series).")
    return kind


@router.post("/api/tools/tmdb/check")
async def tool_tmdb_check(req: Request, user=Depends(require_user)):
    """Correção TMDB — verificar: totais e quantos filmes/séries (e
    episódios) estão sem TMDB/capa/metadados. Só leitura."""
    kind = _tmdb_kind(await req.json())
    target, tkind = get_target()
    if tkind != "xui":
        raise HTTPException(400, "Conecte o painel ao XUI One para verificar o TMDB.")
    from .panel.tmdb_fix import tmdb_check
    try:
        return tmdb_check(target, kind)
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(400, f"Não foi possível verificar: {_sanitize(exc)}")


@router.post("/api/tools/tmdb/fix")
async def tool_tmdb_fix(req: Request, user=Depends(require_user)):
    """Correção TMDB — corrigir em segundo plano (job com progresso,
    log, aborto e relatório, igual às sincronias)."""
    kind = _tmdb_kind(await req.json())
    target, tkind = get_target()
    if tkind != "xui":
        raise HTTPException(400, "Conecte o painel ao XUI One para corrigir o TMDB.")
    try:
        key, _lang = target.get_tmdb_key()
    except Exception:
        key = ""
    if not key:
        raise HTTPException(
            400, "Não há chave TMDB configurada no XUI One. Configure a "
                 "chave TMDB nas configurações do XUI e tente de novo.")
    # Uma correção por vez, e nunca junto com a sincronia do mesmo tipo
    # (as duas escrevem nos mesmos registros). Outra função pesada
    # rodando: aviso com OK/Cancelar (trava entre funções).
    _guard_heavy(
        await req.json(), _heavy_label(f"tmdb-{kind}"),
        hard_kinds=("tmdb-movie", "tmdb-series", kind),
        hard_message="Já existe uma correção TMDB ou sincronia desse "
                     "tipo em andamento. Aguarde terminar ou aborte a "
                     "atual.")
    job_id = f"tmdb-{kind}-{secrets.token_hex(4)}"
    db.save_job(job_id, f"tmdb-{kind}", "", "running",
                {"job_id": job_id, "kind": f"tmdb-{kind}",
                 "content_kind": kind, "status": "running", "total": 0,
                 "processed": 0, "corrected": 0, "not_found": 0,
                 "errors": 0, "log": [], "details": []})
    panel_id = CURRENT_PANEL_ID.get()

    def _worker():
        CURRENT_PANEL_ID.set(panel_id)
        SYNC_SEMAPHORE.acquire()
        try:
            from .panel.tmdb_fix import run_tmdb_fix
            tgt, _ = get_target()
            run_tmdb_fix(db, tgt, kind, job_id=job_id)
        except Exception as exc:  # noqa: BLE001
            db.log(f"Correção TMDB ({kind}) ERRO: {_sanitize(exc)}",
                   level="error", job_id=job_id)
            try:
                db.save_job(job_id, f"tmdb-{kind}", "", "error",
                            {"job_id": job_id, "kind": f"tmdb-{kind}",
                             "content_kind": kind, "status": "error",
                             "total": 0, "processed": 0, "corrected": 0,
                             "not_found": 0, "errors": 1,
                             "details": [f"Erro na correção TMDB: "
                                         f"{_sanitize(exc)}"]})
            except Exception:
                pass
        finally:
            SYNC_SEMAPHORE.release()

    threading.Thread(target=_worker, daemon=True).start()
    return {"job_id": job_id, "status": "running", "kind": kind}


@router.post("/api/tools/links")
async def tool_links(req: Request, user=Depends(require_user)):
    body = await req.json()
    target, _ = get_target()
    links = [l for l in body.get("links", []) if l]
    target.update_source(int(body["id"]), links)
    db.log(f"Links atualizados: item {body['id']} ({len(links)} link(s), 1º = principal)")
    return {"ok": True}


@router.post("/api/tools/links/bulk-domain")
@_heavy_endpoint("bulk-domain")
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


@router.post("/api/tools/linkcheck/start")
async def tool_linkcheck_start(req: Request, user=Depends(require_user)):
    """Verificação de links mortos: job em segundo plano (somente
    leitura no XUI), com progresso salvo para a tela acompanhar."""
    body = await req.json()
    kind = body.get("kind")
    if kind not in ("channel", "movie", "series"):
        raise HTTPException(400, "Tipo inválido (channel, movie ou series).")
    category = (body.get("category") or "").strip()
    _guard_heavy(body, _heavy_label(f"linkcheck-{kind}"),
                 hard_kinds=(f"linkcheck-{kind}",),
                 hard_message="Já existe uma verificação de links desse "
                              "tipo em andamento. Aguarde terminar ou "
                              "aborte a atual.")
    target, _ = get_target()
    job_id = f"linkcheck-{kind}-{secrets.token_hex(4)}"
    db.save_job(job_id, f"linkcheck-{kind}", category, "running",
                {"tool": "linkcheck", "job_id": job_id,
                 "kind": f"linkcheck-{kind}", "check_kind": kind,
                 "category": category, "status": "running",
                 "total": 0, "processed": 0, "counts": {}, "log": [],
                 "problems": []})
    panel_id = CURRENT_PANEL_ID.get()

    def _worker():
        CURRENT_PANEL_ID.set(panel_id)
        try:
            run_link_check(db, target, kind, category, job_id)
        except Exception as exc:  # noqa: BLE001
            db.log(f"Verificação de links ERRO: {_sanitize(exc)}",
                   level="error", job_id=job_id)
            try:
                db.save_job(job_id, f"linkcheck-{kind}", category, "error",
                            {"tool": "linkcheck", "job_id": job_id,
                             "kind": f"linkcheck-{kind}",
                             "check_kind": kind, "category": category,
                             "status": "error", "total": 0, "processed": 0,
                             "counts": {}, "log": [], "problems": [],
                             "report_text": f"Erro na verificação: {_sanitize(exc)}"})
            except Exception:
                pass

    threading.Thread(target=_worker, daemon=True).start()
    return {"job_id": job_id, "status": "running", "kind": kind}


@router.post("/api/tools/linkcheck/domain/preview")
async def tool_domain_preview(req: Request, user=Depends(require_user)):
    """Prévia do apagar por domínio: quantos itens/links casam, sem
    apagar nada e sem expor credencial dos links."""
    body = await req.json()
    kind = body.get("kind")
    if kind not in ("channel", "movie", "series"):
        raise HTTPException(400, "Tipo inválido (channel, movie ou series).")
    target, _ = get_target()
    try:
        return domain_preview(target, kind, body.get("prefix", ""))
    except ValueError as exc:
        raise HTTPException(400, str(exc))


@router.post("/api/tools/linkcheck/domain/delete")
@_heavy_endpoint("domain-delete")
async def tool_domain_delete(req: Request, user=Depends(require_user)):
    """Apagar por domínio (destrutivo; a tela confirma forte antes).
    mode="links": só os links do domínio; mode="items": item inteiro."""
    body = await req.json()
    kind = body.get("kind")
    if kind not in ("channel", "movie", "series"):
        raise HTTPException(400, "Tipo inválido (channel, movie ou series).")
    target, _ = get_target()
    try:
        return {"ok": True, **domain_delete(db, target, kind,
                                            body.get("prefix", ""),
                                            body.get("mode", "links"))}
    except ValueError as exc:
        raise HTTPException(400, str(exc))
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(400, f"Não foi possível apagar: {_sanitize(exc)}")


# ---------------- Monitor de canais ----------------
# Testa o link principal dos canais ao vivo em ciclos (a partir de
# 1 minuto); quem falha é confirmado em checagem rápida dentro do
# próprio ciclo e gera alerta no WhatsApp do dono do painel
# (fila/Evolution). Todas as fontes offline gera alerta próprio.
# Com a troca automática ligada, o primeiro backup vivo assume
# como principal (só stream_source é escrito).
_MONITOR_THREADS = {}
_MONITOR_THREAD_LOCK = threading.Lock()

def _acquire_panel_lock(name, panel_id):
    """Trava de arquivo por painel: os dois workers do uvicorn não
    podem rodar o mesmo ciclo ao mesmo tempo (a trava em memória
    só vale dentro de um processo). Devolve o arquivo travado ou
    None se outro worker já está com o ciclo."""
    try:
        os.makedirs(DATA_DIR, exist_ok=True)
        lock_file = open(os.path.join(
            DATA_DIR, f"{name}-{panel_id}.lock"), "a+")
        fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        return lock_file
    except (BlockingIOError, OSError):
        return None



def _monitor_enqueue(panel_id, marco, text, detail="Alerta do monitor de canais."):
    """Enfileira o alerta no WhatsApp do dono deste painel.
    Sem conta vinculada ou sem WhatsApp: devolve False e o alerta
    fica só no histórico do painel, sem quebrar o ciclo."""
    with models.session() as s:
        panel = s.get(models.Panel, panel_id)
        account = (s.get(models.Account, panel.account_id)
                   if panel and panel.account_id else None)
        if not account or not (account.whatsapp or "").strip():
            return False
        s.add(models.MessageLog(
            account_id=account.id, panel_id=panel_id,
            channel="whatsapp", marco=marco,
            # expires_on é a chave de dedupe da fila: aqui vai um
            # carimbo único por alerta (epoch, 10 dígitos).
            expires_on=str(int(time.time())),
            destination=account.whatsapp,
            detail=detail,
            payload=json.dumps({"text": text}, ensure_ascii=False)))
        s.commit()
    return True


def _monitor_has_whatsapp(panel_id):
    with models.session() as s:
        panel = s.get(models.Panel, panel_id)
        account = (s.get(models.Account, panel.account_id)
                   if panel and panel.account_id else None)
        return bool(account and (account.whatsapp or "").strip())


def _start_monitor_cycle(panel_id, panel_code, automatic=False):
    """Dispara um ciclo numa thread do painel. Devolve o job_id ou
    None se já houver ciclo deste painel rodando (não empilha)."""
    with _MONITOR_THREAD_LOCK:
        thread = _MONITOR_THREADS.get(panel_id)
        if thread is not None and thread.is_alive():
            return None
        lock_file = _acquire_panel_lock("channel-monitor", panel_id)
        if lock_file is None:
            return None
        job_id = f"channel-monitor-{secrets.token_hex(4)}"

        def _worker():
            CURRENT_PANEL_ID.set(panel_id)
            CURRENT_PANEL_CODE.set(panel_code)
            db.save_job(job_id, "channel-monitor", "", "running",
                        {"tool": "channel-monitor", "job_id": job_id,
                         "kind": "channel-monitor", "status": "running",
                         "automatic": automatic})
            try:
                target, _ = get_target()
                last_save = [0.0]

                def _progress(info):
                    # Progresso no job (heartbeat): a tela acompanha
                    # testados/total e um ciclo morto não fica
                    # "rodando" para sempre no banco.
                    if time.monotonic() - last_save[0] < 2:
                        return
                    last_save[0] = time.monotonic()
                    db.save_job(job_id, "channel-monitor", "", "running",
                                {"tool": "channel-monitor",
                                 "job_id": job_id,
                                 "kind": "channel-monitor",
                                 "status": "running",
                                 "automatic": automatic,
                                 "progress": info})

                summary = channel_monitor.run_cycle(
                    db, target, panel_code=panel_code,
                    enqueue=lambda marco, text: _monitor_enqueue(
                        panel_id, marco, text),
                    progress=_progress)
                db.save_job(job_id, "channel-monitor", "", "done",
                            {"tool": "channel-monitor", "job_id": job_id,
                             "kind": "channel-monitor", "status": "done",
                             "automatic": automatic, **summary})
            except Exception as exc:  # noqa: BLE001
                message = _sanitize(exc)
                db.log(f"Monitor de canais ERRO: {message}",
                       level="error", job_id=job_id)
                try:
                    state = channel_monitor.load_state(db)
                    state["last_error"] = message
                    channel_monitor._save_state(db, state)
                except Exception:
                    pass
                try:
                    db.save_job(job_id, "channel-monitor", "", "error",
                                {"tool": "channel-monitor",
                                 "job_id": job_id,
                                 "kind": "channel-monitor",
                                 "status": "error",
                                 "automatic": automatic,
                                 "error": message})
                except Exception:
                    pass
            finally:
                with _MONITOR_THREAD_LOCK:
                    _MONITOR_THREADS.pop(panel_id, None)
                try:
                    lock_file.close()
                except Exception:
                    pass

        thread = threading.Thread(target=_worker, daemon=True)
        _MONITOR_THREADS[panel_id] = thread
        thread.start()
        return job_id


def _maybe_start_monitor(now=None):
    """Chamado pelo agendador (por painel). Se o monitor está ligado
    e o intervalo venceu, dispara o ciclo — mas espera a vez se
    outra função pesada deste painel estiver rodando, sem empilhar
    e sem travar o agendador."""
    try:
        if not channel_monitor.due(db, now=now):
            return False
        panel_id = CURRENT_PANEL_ID.get()
        panel_code = CURRENT_PANEL_CODE.get() or ""
        if _monitor_running():
            return False
        if _running_heavy_jobs():
            # Espera a vez: não marca o ciclo como iniciado, o
            # próximo tick do agendador tenta de novo.
            return False
        return bool(_start_monitor_cycle(panel_id, panel_code,
                                         automatic=True))
    except Exception:
        return False


def _monitor_running():
    """Ciclo rodando de verdade? Thread viva neste worker ou job
    com heartbeat recente no banco (outro worker). Job sem
    heartbeat há mais de 3 minutos é ciclo interrompido (ex.:
    atualização no meio): fecha limpo, sem apagar histórico, para
    não travar a tela nem a trava de atualização."""
    panel_id = CURRENT_PANEL_ID.get()
    with _MONITOR_THREAD_LOCK:
        thread = _MONITOR_THREADS.get(panel_id)
        if thread is not None and thread.is_alive():
            return True
    job = db.running_job("channel-monitor")
    if not job:
        return False
    heartbeat = job.get("finished_at") or job.get("started_at") or ""
    try:
        from datetime import datetime as _dt
        age = (_dt.utcnow() - _dt.fromisoformat(heartbeat)).total_seconds()
    except Exception:
        age = 0
    if age <= 180:
        return True
    db.save_job(job["id"], "channel-monitor", "", "error",
                {"tool": "channel-monitor", "job_id": job["id"],
                 "kind": "channel-monitor", "status": "error",
                 "error": "Ciclo interrompido (atualização do sistema "
                          "ou reinício). O próximo ciclo roda no "
                          "intervalo configurado."})
    try:
        state = channel_monitor.load_state(db)
        if (state.get("progress") or {}).get("running"):
            state["progress"] = {**state["progress"],
                                 "running": False, "phase": "interrompido"}
            channel_monitor._save_state(db, state)
    except Exception:
        pass
    return False


def _monitor_scope_now(panel_id):
    """Quantos canais estão no escopo agora (assistidos/online),
    leitura leve com cache curto. Só contagens — nenhum dado de
    cliente final. Falha de leitura não quebra a tela: devolve
    None e a tela usa o último ciclo."""
    key = ("monitor-scope", panel_id)
    cached = _ttl_get(key, 15)
    if cached is not None:
        return cached
    try:
        target, tkind = get_target()
        if tkind != "xui":
            return None
        scope = target.monitor_scope()
        if not scope or not scope.get("signals"):
            return None
        counts = target.counts()
        out = {"total_all": counts.get("channel", 0),
               "watched": len(scope.get("watched_ids") or []),
               "online": len(scope.get("online_ids") or []),
               "in_scope": len((scope.get("watched_ids") or set())
                               | (scope.get("online_ids") or set())),
               "signals": scope.get("signals") or []}
    except Exception:
        return None
    _ttl_set(key, out)
    return out


@router.get("/api/tools/monitor")
def tool_monitor_status(days: int = 30, user=Depends(require_user)):
    panel_id = CURRENT_PANEL_ID.get()
    return {**channel_monitor.status(db, days=days),
            "running": _monitor_running(),
            "scope_now": _monitor_scope_now(panel_id),
            "has_whatsapp": _monitor_has_whatsapp(panel_id)}


@router.post("/api/tools/monitor/config")
async def tool_monitor_config(req: Request, user=Depends(require_user)):
    body = await req.json()
    try:
        cfg = channel_monitor.save_config(
            db, bool(body.get("enabled")),
            int(body.get("interval_min") or channel_monitor.DEFAULT_INTERVAL),
            auto_swap=bool(body.get("auto_swap")),
            scope=str(body.get("scope")
                      or channel_monitor.DEFAULT_SCOPE))
    except (ValueError, TypeError) as exc:
        raise HTTPException(400, str(exc))
    db.log("Monitor de canais "
           + (f"ligado (a cada {cfg['interval_min']} minutos, "
              "alertando no WhatsApp"
              + (", com troca automática para o backup"
                 if cfg["auto_swap"] else "")
              + (", só canais assistidos e online)."
                 if cfg["scope"] != "todos"
                 else ", todos os canais).")
              if cfg["enabled"] else "desligado."))
    return {"ok": True, "config": cfg}


@router.post("/api/tools/monitor/clear-logs")
def tool_monitor_clear_logs(user=Depends(require_user)):
    """Limpar logs: zera histórico, caídos/suspeitos e o resumo da
    tela (o gráfico de quedas zera junto). Configuração preservada.
    Com ciclo rodando, recusa: limpar no meio seria sobrescrito
    pela próxima fatia do ciclo."""
    if _monitor_running():
        raise HTTPException(409, "O monitor está verificando os "
                                 "canais agora. Aguarde o ciclo "
                                 "terminar para limpar os logs.")
    channel_monitor.clear_logs(db)
    db.log("Logs do monitor de canais limpos pelo painel.")
    return {"ok": True, **channel_monitor.status(db)}


@router.post("/api/tools/monitor/run")
async def tool_monitor_run(req: Request, user=Depends(require_user)):
    """Verificar agora: um ciclo manual, com a trava entre funções
    pesadas valendo como nas outras ferramentas."""
    try:
        body = await req.json()
    except Exception:
        body = {}
    _monitor_running()  # fecha ciclo interrompido, se houver
    _guard_heavy(body, _heavy_label("channel-monitor"),
                 hard_kinds=("channel-monitor",),
                 hard_message="O monitor já está verificando os "
                              "canais. Aguarde terminar.")
    job_id = _start_monitor_cycle(CURRENT_PANEL_ID.get(),
                                  CURRENT_PANEL_CODE.get() or "")
    if not job_id:
        raise HTTPException(409, "O monitor já está verificando os "
                                 "canais. Aguarde terminar.")
    return {"job_id": job_id, "status": "running"}


# ---------------- Canais mais assistidos ----------------
# Amostragem leve (contagem agregada por canal, somente leitura)
# a cada 5 minutos por painel, gravada no banco do sistema com
# escopo panel_id. Não roda junto com função pesada do mesmo
# painel: espera o próximo tick do agendador, sem empilhar.
_AUDIENCE_THREADS = {}
_AUDIENCE_THREAD_LOCK = threading.Lock()


def _sample_audience(panel_id, panel_code):
    CURRENT_PANEL_ID.set(panel_id)
    CURRENT_PANEL_CODE.set(panel_code)
    try:
        target, tkind = get_target()
        rows = target.audience_now() if tkind == "xui" else None
        # rows=None (sem XUI/sem fonte) e rows=[] (ninguém
        # assistindo) gravam só o marcador da tentativa: a próxima
        # coleta é daqui a 5 minutos, sem martelar o XUI.
        channel_audience.record_sample(panel_id, rows or [])
    except Exception:
        try:
            channel_audience.record_sample(panel_id, [])
        except Exception:
            pass
    finally:
        CURRENT_PANEL_ID.set(None)
        CURRENT_PANEL_CODE.set(None)


def _maybe_sample_audience(now=None):
    """Chamado pelo agendador (por painel): se venceu o intervalo
    de 5 minutos e nenhuma função pesada deste painel está
    rodando, coleta a audiência numa thread própria."""
    try:
        panel_id = CURRENT_PANEL_ID.get()
        if panel_id is None:
            return False
        if not channel_audience.due(panel_id):
            return False
        if _running_heavy_jobs():
            return False
        with _AUDIENCE_THREAD_LOCK:
            thread = _AUDIENCE_THREADS.get(panel_id)
            if thread is not None and thread.is_alive():
                return False
            thread = threading.Thread(
                target=_sample_audience,
                args=(panel_id, CURRENT_PANEL_CODE.get() or ""),
                daemon=True, name=f"alpsync-audience-{panel_id}")
            _AUDIENCE_THREADS[panel_id] = thread
            thread.start()
        return True
    except Exception:
        return False


def _audience_live_now(panel_id):
    """Leitura atual de espectadores por canal, cache de 30 s.
    Falha/sem XUI devolve None e a tela usa a última amostra."""
    key = ("audience-live", panel_id)
    cached = _ttl_get(key, 30)
    if cached is not None:
        return cached
    try:
        target, tkind = get_target()
        if tkind != "xui":
            return None
        rows = target.audience_now()
    except Exception:
        return None
    if rows is not None:
        _ttl_set(key, rows)
    return rows


@router.get("/api/tools/audience")
def tool_audience(period: str = "today", user=Depends(require_user)):
    panel_id = CURRENT_PANEL_ID.get()
    # Abrir a tela também dispara a coleta se ela estiver vencida,
    # para o histórico começar já na primeira visita.
    _maybe_sample_audience()
    return channel_audience.report(
        panel_id, period=period,
        live_rows=_audience_live_now(panel_id))


@router.get("/api/tools/source-quality")
def tool_source_quality(days: int = 30, user=Depends(require_user)):
    """Ranking de qualidade das fontes: só dados deste painel.
    Quedas antigas vêm do histórico do monitor; disponibilidade
    vem do agregado de verificações gravado a cada ciclo."""
    panel_id = CURRENT_PANEL_ID.get()
    state = channel_monitor.load_state(db)
    cfg = channel_monitor.load_config(db)
    return source_quality.report(
        panel_id, days=days, history=state.get("history") or [],
        monitor_enabled=cfg["enabled"])


# ---------------- Faxina do catálogo ----------------
# Varredura somente leitura em segundo plano; apagar só com
# seleção + confirmação do cliente. Nada é apagado sozinho.
@router.get("/api/tools/catalog-cleanup")
def tool_catalog_cleanup_status(user=Depends(require_user)):
    job = db.running_job("catalog-cleanup")
    return {"last_scan": catalog_cleanup.load_last_scan(db),
            "ignored_total": len(catalog_cleanup.load_ignored(db)),
            "running": bool(job),
            "job": job}


@router.post("/api/tools/catalog-cleanup/scan")
async def tool_catalog_cleanup_scan(req: Request,
                                    user=Depends(require_user)):
    try:
        body = await req.json()
    except Exception:
        body = {}
    _guard_heavy(body, _heavy_label("catalog-cleanup"),
                 hard_kinds=("catalog-cleanup",),
                 hard_message="A faxina já está varrendo o catálogo. "
                              "Aguarde terminar.")
    target, _ = get_target()
    job_id = f"catalog-cleanup-{secrets.token_hex(4)}"
    db.save_job(job_id, "catalog-cleanup", "", "running", {
        "tool": "catalog-cleanup", "job_id": job_id,
        "kind": "catalog-cleanup", "status": "running",
        "phase": "lendo", "done": 0, "total": 0, "percent": 0})
    panel_id = CURRENT_PANEL_ID.get()

    def _worker():
        CURRENT_PANEL_ID.set(panel_id)
        try:
            catalog_cleanup.run_scan(db, target, job_id=job_id)
        except Exception as exc:  # noqa: BLE001
            db.log(f"Faxina do catálogo ERRO: {_sanitize(exc)}",
                   level="error", job_id=job_id)
            try:
                db.save_job(job_id, "catalog-cleanup", "", "error", {
                    "tool": "catalog-cleanup", "job_id": job_id,
                    "kind": "catalog-cleanup", "status": "error",
                    "error": _sanitize(exc)})
            except Exception:
                pass

    threading.Thread(target=_worker, daemon=True).start()
    return {"job_id": job_id, "status": "running"}


@router.post("/api/tools/catalog-cleanup/ignore")
async def tool_catalog_cleanup_ignore(req: Request,
                                      user=Depends(require_user)):
    body = await req.json()
    return {"ok": True,
            **catalog_cleanup.ignore_items(db, body.get("items") or [])}


@router.post("/api/tools/catalog-cleanup/restore-ignored")
async def tool_catalog_cleanup_restore(req: Request,
                                       user=Depends(require_user)):
    return {"ok": True, **catalog_cleanup.restore_ignored(db)}


@router.post("/api/tools/catalog-cleanup/delete")
async def tool_catalog_cleanup_delete(req: Request,
                                      user=Depends(require_user)):
    """Apagar selecionados: exige confirmação explícita do cliente
    no corpo (confirm=true) além da seleção. Sem isso, nada sai."""
    body = await req.json()
    if body.get("confirm") is not True:
        raise HTTPException(
            400, "Confirme a exclusão para apagar os itens "
                 "selecionados. Nada foi apagado.")
    _guard_heavy(body, _heavy_label("catalog-cleanup"),
                 hard_kinds=("catalog-cleanup",),
                 hard_message="A faxina está varrendo o catálogo. "
                              "Aguarde terminar para apagar.")
    target, _ = get_target()
    try:
        return {"ok": True, **catalog_cleanup.delete_selected(
            db, target, body.get("keys") or [])}
    except ValueError as exc:
        raise HTTPException(400, str(exc))
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(
            400, f"Não foi possível apagar: {_sanitize(exc)}")


# ---------------- Alertas de servidor e load balancer ----------------
# Mesma leitura somente-leitura da tela Servidores; problema só
# alerta depois de confirmado em verificações seguidas, no
# WhatsApp do dono do painel. Sem WhatsApp, fica no histórico.
_SERVER_ALERT_THREADS = {}
_SERVER_ALERT_THREAD_LOCK = threading.Lock()


def _read_servers_overview():
    target, kind = get_target()
    if kind != "xui":
        raise HTTPException(400, "Conecte o painel ao XUI One para "
                                 "vigiar os servidores.")
    conn = db.get_connection()
    fernet = get_fernet(DATA_DIR)
    password = fernet.decrypt(conn["password_enc"].encode()).decode()
    from .panel.xui import read_overview
    cfg = {"host": conn["host"], "port": conn["port"],
           "database": conn["database"], "username": conn["username"]}
    return read_overview(cfg, password)


def _start_server_alert_cycle(panel_id, panel_code, automatic=False):
    with _SERVER_ALERT_THREAD_LOCK:
        thread = _SERVER_ALERT_THREADS.get(panel_id)
        if thread is not None and thread.is_alive():
            return None
        lock_file = _acquire_panel_lock("server-alerts", panel_id)
        if lock_file is None:
            return None
        job_id = f"server-alerts-{secrets.token_hex(4)}"

        def _worker():
            CURRENT_PANEL_ID.set(panel_id)
            CURRENT_PANEL_CODE.set(panel_code)
            db.save_job(job_id, "server-alerts", "", "running",
                        {"tool": "server-alerts", "job_id": job_id,
                         "kind": "server-alerts", "status": "running",
                         "automatic": automatic})
            try:
                overview = _read_servers_overview()
                summary = server_alerts.run_cycle(
                    db, server_alerts.normalize_servers(overview),
                    panel_code=panel_code,
                    enqueue=lambda marco, text: _monitor_enqueue(
                        panel_id, marco, text,
                        detail="Alerta de servidor/load balancer."))
                db.save_job(job_id, "server-alerts", "", "done",
                            {"tool": "server-alerts", "job_id": job_id,
                             "kind": "server-alerts", "status": "done",
                             "automatic": automatic, **summary})
            except Exception as exc:  # noqa: BLE001
                message = _sanitize(exc)
                db.log(f"Alertas de servidor ERRO: {message}",
                       level="error", job_id=job_id)
                try:
                    state = server_alerts.load_state(db)
                    state["last_error"] = message
                    server_alerts._save_state(db, state)
                except Exception:
                    pass
                try:
                    db.save_job(job_id, "server-alerts", "", "error",
                                {"tool": "server-alerts",
                                 "job_id": job_id,
                                 "kind": "server-alerts",
                                 "status": "error",
                                 "automatic": automatic,
                                 "error": message})
                except Exception:
                    pass
            finally:
                with _SERVER_ALERT_THREAD_LOCK:
                    _SERVER_ALERT_THREADS.pop(panel_id, None)
                try:
                    lock_file.close()
                except Exception:
                    pass

        thread = threading.Thread(target=_worker, daemon=True)
        _SERVER_ALERT_THREADS[panel_id] = thread
        thread.start()
        return job_id


def _maybe_start_server_alerts(now=None):
    """Chamado pelo agendador (por painel), igual ao monitor:
    espera a vez se outra função pesada estiver rodando."""
    try:
        if not server_alerts.due(db, now=now):
            return False
        panel_id = CURRENT_PANEL_ID.get()
        with _SERVER_ALERT_THREAD_LOCK:
            thread = _SERVER_ALERT_THREADS.get(panel_id)
            if thread is not None and thread.is_alive():
                return False
        if _running_heavy_jobs():
            return False
        return bool(_start_server_alert_cycle(
            panel_id, CURRENT_PANEL_CODE.get() or "", automatic=True))
    except Exception:
        return False


@router.get("/api/tools/server-alerts")
def tool_server_alerts_status(user=Depends(require_user)):
    panel_id = CURRENT_PANEL_ID.get()
    with _SERVER_ALERT_THREAD_LOCK:
        thread = _SERVER_ALERT_THREADS.get(panel_id)
        running = bool(thread is not None and thread.is_alive())
    return {**server_alerts.status(db), "running": running,
            "has_whatsapp": _monitor_has_whatsapp(panel_id)}


@router.post("/api/tools/server-alerts/config")
async def tool_server_alerts_config(req: Request,
                                    user=Depends(require_user)):
    body = await req.json()
    try:
        cfg = server_alerts.save_config(
            db, bool(body.get("enabled")),
            int(body.get("interval_min")
                or server_alerts.DEFAULT_INTERVAL),
            cpu_limit=body.get("cpu_limit", 90),
            mem_limit=body.get("mem_limit", 90),
            disk_limit=body.get("disk_limit", 90))
    except (ValueError, TypeError) as exc:
        raise HTTPException(400, str(exc))
    db.log("Alertas de servidor "
           + (f"ligados (a cada {cfg['interval_min']} minutos, "
              f"CPU {cfg['cpu_limit']}%, memória {cfg['mem_limit']}%, "
              f"disco {cfg['disk_limit']}%)."
              if cfg["enabled"] else "desligados."))
    return {"ok": True, "config": cfg}


@router.post("/api/tools/server-alerts/run")
async def tool_server_alerts_run(req: Request,
                                 user=Depends(require_user)):
    try:
        body = await req.json()
    except Exception:
        body = {}
    _guard_heavy(body, _heavy_label("server-alerts"),
                 hard_kinds=("server-alerts",),
                 hard_message="Os alertas de servidor já estão "
                              "verificando. Aguarde terminar.")
    job_id = _start_server_alert_cycle(CURRENT_PANEL_ID.get(),
                                       CURRENT_PANEL_CODE.get() or "")
    if not job_id:
        raise HTTPException(409, "Os alertas de servidor já estão "
                                 "verificando. Aguarde terminar.")
    return {"job_id": job_id, "status": "running"}


def _lines_target():
    target, tkind = get_target()
    if tkind != "xui":
        raise HTTPException(400, "Conecte o painel ao XUI One para ver "
                                 "as linhas.")
    return target


@router.post("/api/tools/lines/stats")
async def tool_lines_stats(req: Request, user=Depends(require_user)):
    """Limpeza de linhas — classificação: ativas, desativadas,
    vencidas, testes ativos e testes desativados/vencidos.
    Somente leitura."""
    target = _lines_target()
    try:
        return lines_stats(target)
    except ValueError as exc:
        raise HTTPException(400, str(exc))
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(400, f"Não foi possível ler as linhas: "
                                 f"{_sanitize(exc)}")


@router.post("/api/tools/lines/preview")
async def tool_lines_preview(req: Request, user=Depends(require_user)):
    """Prévia da limpeza por critério: quantas linhas sairiam e
    exemplos. Não apaga nada; linha ativa/válida nunca entra."""
    body = await req.json()
    target = _lines_target()
    try:
        return lines_preview(target, body.get("criterion"),
                             body.get("days", 365))
    except ValueError as exc:
        raise HTTPException(400, str(exc))
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(400, f"Não foi possível verificar: "
                                 f"{_sanitize(exc)}")


@router.post("/api/tools/lines/delete")
async def tool_lines_delete(req: Request, user=Depends(require_user)):
    """Limpeza de linhas (destrutivo; a tela confirma forte antes,
    com os números da prévia). Roda em segundo plano, em lotes, com
    progresso salvo para a tela acompanhar."""
    body = await req.json()
    criterion = body.get("criterion")
    days = body.get("days", 365)
    target = _lines_target()
    from .panel.lines_cleanup import validate_criterion
    try:
        criterion, days = validate_criterion(criterion, days)
    except ValueError as exc:
        raise HTTPException(400, str(exc))
    _guard_heavy(body, _heavy_label("lines-cleanup"),
                 hard_kinds=("lines-cleanup", "resellers-cleanup"),
                 hard_message="Já existe uma limpeza em andamento. "
                              "Aguarde terminar ou aborte a atual.")
    job_id = f"lines-cleanup-{secrets.token_hex(4)}"
    db.save_job(job_id, "lines-cleanup", criterion, "running",
                {"tool": "lines_cleanup", "job_id": job_id,
                 "kind": "lines-cleanup", "criterion": criterion,
                 "days": days, "status": "running", "total": 0,
                 "processed": 0, "deleted": 0, "log": [], "details": []})
    panel_id = CURRENT_PANEL_ID.get()

    def _worker():
        CURRENT_PANEL_ID.set(panel_id)
        try:
            tgt, _ = get_target()
            run_lines_cleanup(db, tgt, criterion, days, job_id)
        except Exception as exc:  # noqa: BLE001
            db.log(f"Limpeza de linhas ERRO: {_sanitize(exc)}",
                   level="error", job_id=job_id)
            try:
                db.save_job(job_id, "lines-cleanup", criterion, "error",
                            {"tool": "lines_cleanup", "job_id": job_id,
                             "kind": "lines-cleanup",
                             "criterion": criterion, "days": days,
                             "status": "error", "total": 0, "processed": 0,
                             "deleted": 0, "log": [],
                             "details": [f"Erro na limpeza de linhas: "
                                         f"{_sanitize(exc)}"],
                             "report_text": "Erro na limpeza de linhas: "
                                            f"{_sanitize(exc)}"})
            except Exception:
                pass

    threading.Thread(target=_worker, daemon=True).start()
    return {"job_id": job_id, "status": "running",
            "criterion": criterion, "days": days}


@router.post("/api/tools/resellers/stats")
async def tool_resellers_stats(req: Request, user=Depends(require_user)):
    """Limpeza de revendas — classificação: ativas, desativadas e
    bloqueadas (administradores fora, protegidos). Somente leitura."""
    target = _lines_target()
    try:
        return resellers_stats(target)
    except ValueError as exc:
        raise HTTPException(400, str(exc))
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(400, f"Não foi possível ler as revendas: "
                                 f"{_sanitize(exc)}")


@router.post("/api/tools/resellers/preview")
async def tool_resellers_preview(req: Request,
                                 user=Depends(require_user)):
    """Prévia da limpeza por critério: quantas revendas sairiam, o
    que acontece com linhas/sub-revendas/créditos e exemplos. Não
    apaga nada; revenda ativa e administrador nunca entram."""
    body = await req.json()
    target = _lines_target()
    try:
        return resellers_preview(target, body.get("criterion"))
    except ValueError as exc:
        raise HTTPException(400, str(exc))
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(400, f"Não foi possível verificar: "
                                 f"{_sanitize(exc)}")


@router.post("/api/tools/resellers/delete")
async def tool_resellers_delete(req: Request,
                                user=Depends(require_user)):
    """Limpeza de revendas (destrutivo; a tela confirma forte antes,
    com os números da prévia). Roda em segundo plano, em lotes, com
    progresso salvo para a tela acompanhar."""
    body = await req.json()
    criterion = body.get("criterion")
    target = _lines_target()
    from .panel.resellers_cleanup import validate_criterion
    try:
        criterion = validate_criterion(criterion)
    except ValueError as exc:
        raise HTTPException(400, str(exc))
    _guard_heavy(body, _heavy_label("resellers-cleanup"),
                 hard_kinds=("resellers-cleanup", "lines-cleanup"),
                 hard_message="Já existe uma limpeza em andamento. "
                              "Aguarde terminar ou aborte a atual.")
    job_id = f"resellers-cleanup-{secrets.token_hex(4)}"
    db.save_job(job_id, "resellers-cleanup", criterion, "running",
                {"tool": "resellers_cleanup", "job_id": job_id,
                 "kind": "resellers-cleanup", "criterion": criterion,
                 "status": "running", "total": 0, "processed": 0,
                 "deleted": 0, "log": [], "details": []})
    panel_id = CURRENT_PANEL_ID.get()

    def _worker():
        CURRENT_PANEL_ID.set(panel_id)
        try:
            tgt, _ = get_target()
            run_resellers_cleanup(db, tgt, criterion, job_id)
        except Exception as exc:  # noqa: BLE001
            db.log(f"Limpeza de revendas ERRO: {_sanitize(exc)}",
                   level="error", job_id=job_id)
            try:
                db.save_job(job_id, "resellers-cleanup", criterion,
                            "error",
                            {"tool": "resellers_cleanup",
                             "job_id": job_id,
                             "kind": "resellers-cleanup",
                             "criterion": criterion, "status": "error",
                             "total": 0, "processed": 0, "deleted": 0,
                             "log": [],
                             "details": ["Erro na limpeza de revendas: "
                                         f"{_sanitize(exc)}"],
                             "report_text": "Erro na limpeza de "
                                            f"revendas: {_sanitize(exc)}"})
            except Exception:
                pass

    threading.Thread(target=_worker, daemon=True).start()
    return {"job_id": job_id, "status": "running",
            "criterion": criterion}


@router.post("/api/tools/credentials")
@_heavy_endpoint("credentials")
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
@_heavy_endpoint("rename-apply")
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
@_heavy_endpoint("covers-apply")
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
@_heavy_endpoint("categories-order")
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


# ---------------- Mover canais ----------------
def _move_target():
    target, tkind = get_target()
    if tkind != "xui":
        raise HTTPException(400, "Conecte o painel ao XUI One para "
                                 "mover canais de servidor.")
    return target


@router.get("/api/tools/move-channels/overview")
def tool_move_channels_overview(user=Depends(require_user)):
    """Mover canais: categorias de canais com contagem e resumo de
    onde rodam hoje, servidores registrados e os canais para a
    seleção. Somente leitura."""
    target = _move_target()
    try:
        out = move_overview(target)
        out["ssh_configured"] = bool(
            db.get_setting("ssh_password_enc", ""))
        return out
    except ValueError as exc:
        raise HTTPException(400, str(exc))
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(400, f"Não foi possível ler os canais: "
                                 f"{_sanitize(exc)}")


@router.post("/api/tools/move-channels/preview")
async def tool_move_channels_preview(req: Request,
                                     user=Depends(require_user)):
    """Prévia do mover canais: quantos canais, de quais categorias,
    para qual servidor, quantos já estão lá. Não altera nada."""
    body = await req.json()
    target = _move_target()
    try:
        return move_preview(
            target, body.get("selection"),
            body.get("destination_ids"), body.get("options"),
            ssh_configured=bool(db.get_setting("ssh_password_enc", "")))
    except ValueError as exc:
        raise HTTPException(400, str(exc))
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(400, f"Não foi possível verificar: "
                                 f"{_sanitize(exc)}")


def _channel_restarter():
    """Restart on Edit: encerra o processo (pid) do canal no
    servidor de destino via SSH, para o monitor do XUI subir o
    canal de novo. Sem SSH configurado, retorna (None, False) e o
    relatório diz que não restartou, sem fingir."""
    ssh_pw_enc = db.get_setting("ssh_password_enc", "")
    if not ssh_pw_enc:
        return None, False
    conn = db.get_connection() or {}
    fernet = get_fernet(DATA_DIR)
    ssh_password = fernet.decrypt(ssh_pw_enc.encode()).decode()
    ssh_host_cfg = (db.get_setting("ssh_host", "") or "").strip()
    ssh_user = (db.get_setting("ssh_user", "root") or "root").strip()
    try:
        ssh_port = int(db.get_setting("ssh_port", "22") or 22)
    except ValueError:
        ssh_port = 22
    target, _kind = get_target()
    from .panel.xui import read_overview
    ov = read_overview(target.cfg, target.password)
    servers = {int(srv["id"]): srv for srv in ov["servers"]}

    def restarter(server_id, pids):
        srv = servers.get(int(server_id)) or {}
        host = _ssh_host_for(srv, ssh_host_cfg, conn.get("host") or "")
        if not host:
            raise RuntimeError("host SSH não determinado para "
                               f"{srv.get('server_name') or server_id}")
        import paramiko
        client = paramiko.SSHClient()
        client.set_missing_host_key_policy(paramiko.AutoAddPolicy())
        killed = 0
        try:
            client.connect(host, port=ssh_port, username=ssh_user,
                           password=ssh_password, timeout=15,
                           banner_timeout=15, auth_timeout=15)
            clean = [int(p) for p in pids if int(p) > 0]
            for i in range(0, len(clean), 200):
                chunk = clean[i:i + 200]
                cmd = ("for p in " + " ".join(str(p) for p in chunk)
                       + "; do kill -TERM $p 2>/dev/null && echo $p; "
                         "done; true")
                _stdin, stdout, _stderr = client.exec_command(
                    cmd, timeout=60)
                out = stdout.read().decode(errors="replace")
                stdout.channel.recv_exit_status()
                killed += len([ln for ln in out.splitlines()
                               if ln.strip().isdigit()])
        finally:
            client.close()
        return killed

    return restarter, True


@router.post("/api/tools/move-channels/start")
async def tool_move_channels_start(req: Request,
                                   user=Depends(require_user)):
    """Mover canais em massa direto no banco, em lotes, em segundo
    plano com progresso salvo. A tela confirma antes com os números
    da prévia; a trava de funções pesadas vale como nas outras."""
    body = await req.json()
    selection = body.get("selection")
    destination_ids = body.get("destination_ids")
    options = body.get("options")
    target = _move_target()
    try:
        # Valida seleção/destino já na largada (prévia rápida), para
        # não nascer job condenado a erro.
        move_preview(target, selection, destination_ids, options,
                     ssh_configured=bool(
                         db.get_setting("ssh_password_enc", "")))
    except ValueError as exc:
        raise HTTPException(400, str(exc))
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(400, f"Não foi possível verificar: "
                                 f"{_sanitize(exc)}")
    _guard_heavy(body, _heavy_label("move-channels"),
                 hard_kinds=("move-channels",),
                 hard_message="Já existe um mover canais em andamento. "
                              "Aguarde terminar ou aborte o atual.")
    job_id = f"move-channels-{secrets.token_hex(4)}"
    db.save_job(job_id, "move-channels", "", "running",
                {"tool": "move_channels", "job_id": job_id,
                 "kind": "move-channels", "status": "running",
                 "total": 0, "processed": 0, "moved": 0, "skipped": 0,
                 "log": [], "details": []})
    panel_id = CURRENT_PANEL_ID.get()

    def _worker():
        CURRENT_PANEL_ID.set(panel_id)
        try:
            tgt, _ = get_target()
            restarter = None
            ssh_ok = bool(db.get_setting("ssh_password_enc", ""))
            if (options or {}).get("restart_on_edit") in (1, True, "1"):
                try:
                    restarter, _ok = _channel_restarter()
                except Exception:  # noqa: BLE001
                    restarter = None
            run_move_channels(db, tgt, selection, destination_ids,
                              job_id, options, restarter=restarter,
                              ssh_configured=ssh_ok)
        except Exception as exc:  # noqa: BLE001
            db.log(f"Mover canais ERRO: {_sanitize(exc)}",
                   level="error", job_id=job_id)
            try:
                db.save_job(job_id, "move-channels", "", "error",
                            {"tool": "move_channels", "job_id": job_id,
                             "kind": "move-channels", "status": "error",
                             "total": 0, "processed": 0, "moved": 0,
                             "skipped": 0, "log": [],
                             "details": [f"Erro ao mover canais: "
                                         f"{_sanitize(exc)}"],
                             "report_text": "Erro ao mover canais: "
                                            f"{_sanitize(exc)}"})
            except Exception:
                pass

    threading.Thread(target=_worker, daemon=True).start()
    return {"job_id": job_id, "status": "running"}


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
            # Sem escolha salva (configuração antiga): todas as ligas.
            "leagues": clean_leagues(cfg.get("leagues")),
            "auto_enabled": bool(cfg.get("auto_enabled")),
            "auto_time": _jogos_valid_time(cfg.get("auto_time")),
            "last_auto": _jogos_last_auto(cfg.get("last_auto"))}


def _jogos_save_cfg(bouquet, cover, sports, auto_enabled=None,
                    auto_time=None, last_auto=_JOGOS_KEEP,
                    servers=_JOGOS_KEEP, leagues=_JOGOS_KEEP):
    """Salva a configuração inteira sem apagar os campos que não foram
    informados — em especial o automático, a última execução e os
    servidores escolhidos, que a aplicação manual não deve zerar."""
    current = _jogos_config()
    cfg = {"bouquet": bouquet, "cover_url": cover,
           "sports": clean_sports(sports),
           "servers": (current["servers"] if servers is _JOGOS_KEEP
                       else clean_server_ids(servers)),
           "leagues": (current["leagues"] if leagues is _JOGOS_KEEP
                       else clean_leagues(leagues)),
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
    return {"config": _jogos_config(),
            "league_options": [{"key": k, "label": v} for k, v in LEAGUES]}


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
    if auto_enabled is not None or auto_time is not None:
        _check_auto_conflict(
            "jogos-auto", "os Jogos do dia automáticos",
            _jogos_valid_time(auto_time) if auto_time is not None
            else before["auto_time"],
            enabled=(before["auto_enabled"] if auto_enabled is None
                     else bool(auto_enabled)))
    cfg = _jogos_save_cfg(bouquet, cover, body.get("sports"),
                          auto_enabled=auto_enabled, auto_time=auto_time,
                          servers=(body.get("servers")
                                   if "servers" in body else _JOGOS_KEEP),
                          leagues=(body.get("leagues")
                                   if "leagues" in body else _JOGOS_KEEP))
    if (cfg["auto_enabled"], cfg["auto_time"]) != (
            before["auto_enabled"], before["auto_time"]):
        db.log("Jogos do dia automático: "
               + (f"ligado — todo dia às {cfg['auto_time']} (Brasília)."
                  if cfg["auto_enabled"] else "desligado."))
    return {"ok": True, "config": cfg}


@router.post("/api/tools/jogos/preview")
async def tool_jogos_preview(req: Request, user=Depends(require_user)):
    """Prévia somente leitura dos jogos de hoje da API de jogos,
    só dos esportes selecionados. body: {sports: [...]} (opcional;
    sem body usa a seleção salva, padrão só futebol)."""
    try:
        body = await req.json()
    except Exception:
        body = {}
    sports = body.get("sports") or _jogos_config()["sports"]
    server_ids = (body.get("servers") if "servers" in body
                  else _jogos_config()["servers"])
    leagues = (body.get("leagues") if "leagues" in body
               else _jogos_config()["leagues"])
    target = _jogos_target()
    try:
        result = jogos_preview(target, sports=sports, server_ids=server_ids,
                               leagues=leagues)
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(400, f"Não foi possível buscar os jogos do dia: {exc}")
    return {**result, "config": _jogos_config()}


@router.post("/api/tools/jogos/apply")
@_heavy_endpoint("jogos-apply")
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
    leagues = (body.get("leagues") if "leagues" in body
               else _jogos_config()["leagues"])
    try:
        result = jogos_apply(target, bouquet, cover_url=cover,
                             limit=int(limit) if limit else None,
                             sports=sports, server_ids=server_ids,
                             leagues=leagues)
    except ValueError as exc:
        raise HTTPException(400, str(exc))
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(400, f"Não foi possível criar os jogos do dia: {exc}")
    _jogos_save_cfg(bouquet, cover, sports, servers=server_ids,
                    leagues=leagues)
    server_names = ", ".join(s["name"] for s in result.get("servers", []))
    db.log(f"Jogos do dia: {result['created']} jogos criados na categoria "
           f"{result['category_name']} (buquê {bouquet}, esportes: "
           f"{', '.join(SPORT_LABELS[s] for s in result['sports'])}, "
           f"servidores: {server_names or 'principal'}, "
           f"{result['removed_previous']} cópias anteriores removidas"
           f"{', capa personalizada' if cover else ''})")
    return {"ok": True, **result}


@router.post("/api/tools/jogos/clear")
@_heavy_endpoint("jogos-clear")
async def tool_jogos_clear(req: Request, user=Depends(require_user)):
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
                                 server_ids=cfg["servers"],
                                 leagues=cfg["leagues"])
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
            if _wait_heavy_clear(label="Jogos do dia automático"):
                _run_jogos_auto(now)

        thread = threading.Thread(target=_run, daemon=True)
        _JOGOS_AUTO_THREADS[panel_id] = thread
        thread.start()
    return True


# ---------------- Canal de jogos (programação em vídeo) ----------------
_CANAL_JOGOS_WAITING = set()
_CANAL_JOGOS_WAIT_LOCK = threading.Lock()


def _latest_canal_jogos_job(config_id=None):
    try:
        for job in db.latest_jobs(30):
            if job["kind"] == "canal-jogos":
                try:
                    _summary = json.loads(job["summary"] or "{}")
                except Exception:
                    _summary = {}
                # Job antigo sem config_id é da configuração principal.
                if config_id and _summary.get(
                        "config_id", "principal") != config_id:
                    continue
                try:
                    summary = json.loads(job["summary"] or "{}")
                except Exception:
                    summary = {}
                return {**job, "summary_parsed": summary}
    except Exception:
        pass
    return None


@router.get("/api/tools/canal-jogos/config")
def tool_canal_jogos_config(user=Depends(require_user)):
    # Garante os tokens gravados (endereço estável de cada vídeo).
    configs = canal_jg.save_configs(db, canal_jg.load_configs(db))
    cfg = configs[0]
    return {"config": canal_jg.public_config(cfg),
            "configs": [{**canal_jg.public_config(c),
                         "video_ready": os.path.exists(
                             canal_jg.video_path(DATA_DIR, c["token"]))}
                        for c in configs],
            "league_options": [{"key": k, "label": v} for k, v in LEAGUES],
            "latest_job": _latest_canal_jogos_job(cfg["id"]),
            "video_ready": os.path.exists(
                canal_jg.video_path(DATA_DIR, cfg["token"]))}


@router.post("/api/tools/canal-jogos/config")
async def tool_canal_jogos_save(req: Request, user=Depends(require_user)):
    body = await req.json()
    if body.get("create"):
        current = canal_jg.clean_config({
            "id": canal_jg.new_config_id(db),
            "channel_name": body.get("channel_name") or "⚽ NOVO CANAL",
            "category": body.get("category") or "",
            "bouquet": body.get("bouquet") or "",
            "sports": body.get("sports") or ["futebol"]})
    elif body.get("id"):
        current = canal_jg.load_config(db, str(body["id"]))
        if current is None:
            raise HTTPException(404, "Configuração de canal não encontrada.")
    else:
        current = canal_jg.load_config(db)
    auto_time = body.get("auto_time")
    if auto_time is not None and canal_jg.valid_time(auto_time, "") == "":
        raise HTTPException(400, "Horário inválido. Use HH:MM (ex.: 06:30).")
    cfg = canal_jg.clean_config({
        **current,
        "channel_name": body.get("channel_name", current["channel_name"]),
        "category": body.get("category", current["category"]),
        "bouquet": body.get("bouquet", current["bouquet"]),
        "sports": body.get("sports", current["sports"]),
        "leagues": body.get("leagues", current.get("leagues")),
        "servers": body.get("servers", current.get("servers")),
        "auto_enabled": body.get("auto_enabled", current["auto_enabled"]),
        "auto_time": auto_time if auto_time is not None
                     else current["auto_time"],
        "banner_seconds": body.get("banner_seconds",
                                   current["banner_seconds"]),
        "music_enabled": body.get("music_enabled",
                                  current["music_enabled"]),
        "music_volume": body.get("music_volume", current["music_volume"]),
    })
    if cfg["auto_enabled"] and not cfg["bouquet"]:
        raise HTTPException(
            400, "Escolha o buquê antes de ligar o automático.")
    _check_auto_conflict(f"canal-jogos-auto:{cfg['id']}",
                         "o canal de jogos automático "
                         f"({cfg['channel_name']})",
                         cfg["auto_time"], enabled=cfg["auto_enabled"])
    cfg = canal_jg.save_config(db, cfg)
    if (cfg["auto_enabled"], cfg["auto_time"]) != (
            current["auto_enabled"], current["auto_time"]):
        db.log("Canal de jogos automático: "
               + (f"ligado — todo dia às {cfg['auto_time']} (Brasília) "
                  "ele gera o vídeo com a programação e atualiza o canal."
                  if cfg["auto_enabled"] else "desligado."))
    return {"ok": True, "config": canal_jg.public_config(cfg),
            "configs": [canal_jg.public_config(c)
                        for c in canal_jg.load_configs(db)]}


@router.post("/api/tools/canal-jogos/delete")
async def tool_canal_jogos_delete(req: Request,
                                  user=Depends(require_user)):
    """Remove uma configuração de canal (o canal já criado no XUI e
    o vídeo ficam como estão; a última configuração não sai)."""
    body = await req.json()
    config_id = str(body.get("id") or "")
    kept = canal_jg.delete_config(db, config_id)
    if kept is None:
        raise HTTPException(
            400, "Não foi possível excluir: é a única configuração "
                 "ou ela não existe.")
    db.log(f"Canal de jogos: configuração {config_id} excluída "
           "(canal e vídeo no XUI ficaram como estavam).")
    return {"ok": True,
            "configs": [canal_jg.public_config(c) for c in kept]}


def _start_canal_jogos_job(automatic=False, now=None, config_id=None):
    """Inicia a geração do canal de jogos em segundo plano: busca os
    jogos do dia, gera o vídeo, hospeda no nosso servidor e cria/
    atualiza o canal no XUI. Devolve job_id, ou None se já houver
    uma geração em andamento / automático fora do horário."""
    now = now or datetime.now(ZoneInfo("America/Sao_Paulo"))
    panel_id = CURRENT_PANEL_ID.get()
    panel_code = CURRENT_PANEL_CODE.get()
    os.makedirs(DATA_DIR, exist_ok=True)
    lock_path = os.path.join(
        DATA_DIR, f"canal-jogos-{panel_id}-{config_id or 'auto'}.lock")
    with open(lock_path, "a+") as lock_file:
        try:
            fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return None
        cfg = canal_jg.load_config(db, config_id)
        if cfg is None:
            raise ValueError("Configuração de canal não encontrada.")
        if automatic and not canal_jg.schedule_due(cfg, now):
            return None
        if _running_job("canal-jogos"):
            return None
        if not cfg["bouquet"]:
            raise ValueError(
                "Escolha o buquê onde o canal de jogos vai entrar.")
        target, target_kind = get_target()
        if target_kind != "xui":
            raise ValueError(
                "Conecte o painel ao XUI One para gerar o canal de jogos.")
        job_id = f"canal-jogos-{secrets.token_hex(4)}"
        summary = {"tool": "canal_jogos", "job_id": job_id,
                   "kind": "canal-jogos", "status": "running",
                   "config_id": cfg["id"],
                   "config_name": cfg["channel_name"],
                   "phase": "buscando",
                   "phase_label": "Buscando os jogos de hoje…",
                   "automatic": bool(automatic), "percent": 5,
                   "games": 0, "duration_seconds": 0,
                   "video_url": canal_jg.video_url(cfg),
                   "log": [], "details": []}
        db.save_job(job_id, "canal-jogos", cfg["bouquet"], "running", summary)
        cfg["last_run"] = {"date": now.strftime("%Y-%m-%d"),
                           "time": now.strftime("%H:%M"),
                           "status": "running", "games": 0,
                           "duration_seconds": 0, "message": "",
                           "automatic": bool(automatic)}
        canal_jg.save_config(db, cfg)

    def _update(phase, label, percent, **extra):
        summary.update(phase=phase, phase_label=label, percent=percent,
                       **extra)
        db.save_job(job_id, "canal-jogos", cfg["bouquet"],
                    summary["status"], summary)

    def _worker():
        CURRENT_PANEL_ID.set(panel_id)
        CURRENT_PANEL_CODE.set(panel_code)
        generated = os.path.join(
            canal_jg.video_dir(DATA_DIR),
            f"{cfg['token']}.novo-{job_id}.mp4")
        try:
            preview = jogos_preview(
                target, sports=cfg["sports"],
                leagues=cfg.get("leagues"))
            games = preview["games"]
            summary["games"] = len(games)
            summary["log"].append(
                f"{len(games)} jogos encontrados hoje "
                f"({preview['date']}).")
            _update("gerando",
                    f"Gerando o vídeo com {len(games)} jogos…", 25)
            if db.abort_requested(job_id):
                raise canal_jg.VideoAborted("Geração abortada.")
            def _video_progress(label, done, total):
                percent = 25 + int(20 * done / total) if total else 25
                _update("gerando", label, percent)
            result = canal_jg.generate_video(
                games, cfg, generated,
                abort_cb=lambda: db.abort_requested(job_id),
                badge_cache_dir=canal_jg.badge_library_dir(DATA_DIR),
                progress_cb=_video_progress)
            summary["duration_seconds"] = result["duration_seconds"]
            summary["log"].append(
                f"Vídeo gerado: {result['duration_seconds']}s, "
                f"{result['size_bytes'] / 1024 / 1024:.1f} MB.")
            _update("publicando", "Publicando o vídeo e atualizando "
                                  "o canal no XUI…", 85)
            canal_jg.rotate_video(DATA_DIR, cfg["token"], generated)
            channel = canal_jg.upsert_channel(
                target, cfg, canal_jg.video_url(cfg))
            cfg["channel_id"] = channel["channel_id"]
            cfg["last_run"] = {"date": now.strftime("%Y-%m-%d"),
                               "time": now.strftime("%H:%M"),
                               "status": "done", "games": len(games),
                               "duration_seconds":
                                   result["duration_seconds"],
                               "message": "", "automatic": bool(automatic)}
            canal_jg.save_config(db, cfg)
            action = "criado" if channel["created"] else "atualizado"
            server_names = ", ".join(
                s["name"] for s in channel.get("servers") or [])
            detail = (f"Canal {cfg['channel_name']} {action} na categoria "
                      f"{channel['category']} (buquê {channel['bouquet']})"
                      + (f", rodando em: {server_names}" if server_names
                         else "")
                      + f" com {len(games)} jogos de hoje — vídeo de "
                      f"{result['duration_seconds']}s em "
                      f"{canal_jg.video_url(cfg)}")
            summary["details"].append(detail)
            summary["status"] = "done"
            _update("concluido", "Canal de jogos pronto.", 100)
            db.log(f"Canal de jogos: {detail}", job_id=job_id)
        except canal_jg.VideoAborted:
            summary["status"] = "aborted"
            summary["details"].append(
                "Geração abortada. O vídeo e o canal anteriores "
                "continuam como estavam.")
            _update("abortado", "Geração abortada.", summary["percent"])
            cfg["last_run"] = {**cfg["last_run"], "status": "aborted"}
            canal_jg.save_config(db, cfg)
            db.log("Canal de jogos: geração abortada.", job_id=job_id)
        except Exception as exc:  # noqa: BLE001
            message = _sanitize(getattr(exc, "detail", exc))
            summary["status"] = "error"
            summary["details"].append(f"Erro: {message}")
            _update("erro", "Não foi possível gerar o canal de jogos.",
                    summary["percent"])
            cfg["last_run"] = {**cfg["last_run"], "status": "error",
                               "message": message}
            canal_jg.save_config(db, cfg)
            db.log(f"Canal de jogos ERRO: {message}", level="error",
                   job_id=job_id)
        finally:
            canal_jg._remove_quiet(generated)
            try:
                db.clear_abort(job_id)
            except Exception:
                pass

    threading.Thread(target=_worker, daemon=True).start()
    return job_id


def _maybe_start_canal_jogos_auto(now=None):
    """Chamado pelo agendador (por painel): canal de jogos automático
    no horário salvo, sem página aberta. Se outra função pesada
    estiver rodando, espera a vez sem empilhar."""
    now = now or datetime.now(ZoneInfo("America/Sao_Paulo"))
    try:
        # Cada configuração (futebol, UFC...) tem sua automática;
        # dispara a primeira que estiver no horário — as outras
        # esperam a trava entre funções liberar.
        due = [c for c in canal_jg.load_configs(db)
               if canal_jg.schedule_due(c, now)]
        if not due:
            return False
        cfg = due[0]
        panel_id = CURRENT_PANEL_ID.get()
        with _CANAL_JOGOS_WAIT_LOCK:
            if panel_id in _CANAL_JOGOS_WAITING:
                return False
            busy = bool(_running_heavy_jobs())
            if busy:
                _CANAL_JOGOS_WAITING.add(panel_id)
        if busy:
            panel_code = CURRENT_PANEL_CODE.get()

            def _wait_and_start():
                CURRENT_PANEL_ID.set(panel_id)
                CURRENT_PANEL_CODE.set(panel_code)
                try:
                    if _wait_heavy_clear(label="canal de jogos automático"):
                        with _CANAL_JOGOS_WAIT_LOCK:
                            _CANAL_JOGOS_WAITING.discard(panel_id)
                        _maybe_start_canal_jogos_auto(now)
                finally:
                    with _CANAL_JOGOS_WAIT_LOCK:
                        _CANAL_JOGOS_WAITING.discard(panel_id)

            threading.Thread(target=_wait_and_start, daemon=True).start()
            return True
        job_id = _start_canal_jogos_job(automatic=True, now=now,
                                        config_id=cfg["id"])
        if not job_id:
            return False
        db.log(f"Canal de jogos automático ({cfg['channel_name']}) "
               f"iniciado às {now.strftime('%H:%M')} "
               "(horário de Brasília).",
               job_id=job_id)
        return True
    except Exception as exc:  # noqa: BLE001
        message = _sanitize(getattr(exc, "detail", exc))
        db.log(f"Canal de jogos automático ERRO: {message}", level="error")
        return False


@router.post("/api/tools/canal-jogos/start")
async def tool_canal_jogos_start(req: Request, user=Depends(require_user)):
    try:
        body = await req.json()
    except Exception:
        body = {}
    _guard_heavy(body, _heavy_label("canal-jogos"),
                 hard_kinds=("canal-jogos",),
                 hard_message="Já existe uma geração do canal de jogos "
                              "em andamento. Aguarde terminar ou aborte "
                              "a atual.")
    try:
        job_id = _start_canal_jogos_job(
            automatic=False,
            config_id=str(body.get("config_id") or "") or None)
    except ValueError as exc:
        raise HTTPException(400, str(exc))
    if not job_id:
        raise HTTPException(
            409, "Já existe uma geração do canal de jogos em andamento.")
    return {"ok": True, "job_id": job_id}


@router.get("/canal-jogos/{filename}")
def canal_jogos_video(filename: str):
    """Vídeo público do canal de jogos (o player/XUI baixa sem
    login). Endereço não adivinhável por painel; FileResponse
    suporta range/seek. Só o arquivo atual é servido."""
    if not filename.endswith(".mp4"):
        raise HTTPException(404, "Não encontrado.")
    token = filename[:-4]
    if not canal_jg._TOKEN_RE.match(token):
        raise HTTPException(404, "Não encontrado.")
    path = canal_jg.video_path(DATA_DIR, token)
    if not os.path.exists(path):
        raise HTTPException(404, "Vídeo ainda não gerado.")
    return FileResponse(
        path, media_type="video/mp4",
        headers={"Cache-Control": "no-cache",
                 "Accept-Ranges": "bytes"})


# ---------------- Backup pelo Telegram ----------------
def _latest_backup_job():
    try:
        for job in db.latest_jobs(30):
            if job["kind"] == "backup-telegram":
                try:
                    summary = json.loads(job["summary"] or "{}")
                except Exception:
                    summary = {}
                path = backup_tg.backup_file_path(
                    DATA_DIR, CURRENT_PANEL_ID.get(), job["id"])
                summary["download_available"] = bool(
                    summary.get("download_available")
                    and os.path.exists(path))
                return {**job, "summary_parsed": summary}
    except Exception:
        pass
    return None


def _backup_panel_config():
    """Configurações NÃO sensíveis que acompanham o backup.

    Fora de propósito: senha do XUI, senha SSH, tokens do Telegram e
    links M3U (costumam trazer usuário/senha embutidos)."""
    conn = db.get_connection() or {}
    panel = current_panel()
    sync_configs = {}
    auto_sync = {}
    for kind in ("movie", "series", "channel"):
        raw = db.get_setting(f"sync_config_{kind}")
        try:
            cfg = json.loads(raw) if raw else {}
        except Exception:
            cfg = {}
        if cfg:
            sync_configs[kind] = {
                key: cfg.get(key) for key in (
                    "bouquet", "adult_bouquet", "selected", "mappings",
                    "adult", "source", "mode") if key in cfg}
        raw_auto = db.get_setting(f"auto_sync_{kind}")
        try:
            auto_sync[kind] = json.loads(raw_auto) if raw_auto else None
        except Exception:
            auto_sync[kind] = None
    return {
        "gerado_em": datetime.now(ZoneInfo("America/Sao_Paulo")).isoformat(),
        "painel": {"codigo": panel.code, "nome": panel.name},
        "conexao_xui": {
            "nome": conn.get("name"), "host": conn.get("host"),
            "porta": conn.get("port"), "banco": conn.get("database"),
            "usuario": conn.get("username"),
            "senha": "NÃO incluída neste backup"},
        "sincronia": sync_configs,
        "sincronia_automatica": auto_sync,
        "jogos_do_dia": _jogos_config(),
        "telegram_sincronia": {
            "configurado": tg_status(db, DATA_DIR)["configured"],
            "token": "NÃO incluído neste backup"},
        "backup_telegram": {
            "automatico": backup_tg.status(db, DATA_DIR)["auto_enabled"],
            "horario": backup_tg.status(db, DATA_DIR)["auto_time"],
            "dia_da_semana": backup_tg.status(
                db, DATA_DIR)["auto_weekday"],
            "token": "NÃO incluído neste backup"},
        "nao_incluido": [
            "senha do banco XUI", "senha SSH", "tokens do Telegram",
            "links M3U com credencial"],
    }


def _start_backup_job(automatic=False, now=None):
    """Inicia o backup em segundo plano. Devolve job_id, ou None se já
    houver um backup em andamento / automático fora do horário."""
    now = now or datetime.now(ZoneInfo("America/Sao_Paulo"))
    panel_id = CURRENT_PANEL_ID.get()
    panel_code = CURRENT_PANEL_CODE.get()
    os.makedirs(DATA_DIR, exist_ok=True)
    lock_path = os.path.join(DATA_DIR, f"backup-telegram-{panel_id}.lock")
    with open(lock_path, "a+") as lock_file:
        try:
            fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return None
        if automatic:
            cfg = backup_tg.load_config(db, DATA_DIR)
            if not backup_tg.schedule_due(cfg, now):
                return None
        if _running_job("backup-telegram"):
            return None
        target, target_kind = get_target()
        if target_kind != "xui":
            raise ValueError(
                "Conecte o painel ao XUI One para fazer o backup.")
        job_id = f"backup-{secrets.token_hex(4)}"
        bouquet = "automático" if automatic else "manual"
        db.save_job(job_id, "backup-telegram", bouquet, "running",
                    {"tool": "backup_telegram", "job_id": job_id,
                     "kind": "backup-telegram", "bouquet": bouquet,
                     "status": "running", "phase": "gerando",
                     "phase_label": "Gerando o backup do banco XUI…",
                     "automatic": bool(automatic), "percent": 0,
                     "parts_total": 0, "parts_sent": 0,
                     "download_available": False, "log": [],
                     "details": []})
        if automatic:
            backup_tg.save_config(
                db, DATA_DIR,
                last_auto={"date": now.strftime("%Y-%m-%d"),
                           "time": now.strftime("%H:%M"),
                           "status": "running", "job_id": job_id})
    panel_config = _backup_panel_config()

    def _worker():
        CURRENT_PANEL_ID.set(panel_id)
        CURRENT_PANEL_CODE.set(panel_code)
        summary = backup_tg.run_backup(
            db, DATA_DIR, target, panel_id, panel_code, job_id,
            panel_config=panel_config, automatic=automatic, now=now)
        if automatic:
            detail = ""
            if summary.get("status") != "done":
                detail = ((summary.get("details") or [""])[-1]
                          or summary.get("phase_label") or "")
            backup_tg.save_config(
                db, DATA_DIR,
                last_auto={"date": now.strftime("%Y-%m-%d"),
                           "time": now.strftime("%H:%M"),
                           "status": summary.get("status"),
                           "job_id": job_id, "message": detail})

    threading.Thread(target=_worker, daemon=True).start()
    return job_id


_BACKUP_AUTO_WAITING = set()
_BACKUP_AUTO_WAIT_LOCK = threading.Lock()


def _maybe_start_backup_auto(now=None):
    """Chamado pelo agendador (por painel): backup automático no
    horário/dia salvos, sem página aberta. Falha fica no log. Se
    outra função pesada estiver rodando, espera a vez numa thread
    própria, sem empilhar nem travar o agendador."""
    now = now or datetime.now(ZoneInfo("America/Sao_Paulo"))
    try:
        cfg = backup_tg.load_config(db, DATA_DIR)
        if not backup_tg.schedule_due(cfg, now):
            return False
        panel_id = CURRENT_PANEL_ID.get()
        with _BACKUP_AUTO_WAIT_LOCK:
            if panel_id in _BACKUP_AUTO_WAITING:
                return False
            busy = bool(_running_heavy_jobs())
            if busy:
                _BACKUP_AUTO_WAITING.add(panel_id)
        if busy:
            panel_code = CURRENT_PANEL_CODE.get()

            def _wait_and_start():
                CURRENT_PANEL_ID.set(panel_id)
                CURRENT_PANEL_CODE.set(panel_code)
                try:
                    if _wait_heavy_clear(label="backup automático"):
                        with _BACKUP_AUTO_WAIT_LOCK:
                            _BACKUP_AUTO_WAITING.discard(panel_id)
                        _maybe_start_backup_auto(now)
                finally:
                    with _BACKUP_AUTO_WAIT_LOCK:
                        _BACKUP_AUTO_WAITING.discard(panel_id)

            threading.Thread(target=_wait_and_start, daemon=True).start()
            return True
        job_id = _start_backup_job(automatic=True, now=now)
        if not job_id:
            return False
        db.log(f"Backup automático iniciado às {now.strftime('%H:%M')} "
               "(horário de Brasília).", job_id=job_id)
        return True
    except Exception as exc:  # noqa: BLE001
        message = _sanitize(exc)
        try:
            backup_tg.save_config(
                db, DATA_DIR,
                last_auto={"date": now.strftime("%Y-%m-%d"),
                           "time": now.strftime("%H:%M"),
                           "status": "error", "message": message})
        except Exception:
            pass
        db.log(f"Backup automático ERRO: {message}", level="error")
        return False


@router.get("/api/tools/backup-telegram/config")
def tool_backup_telegram_config(user=Depends(require_user)):
    return {"config": backup_tg.status(db, DATA_DIR),
            "latest_job": _latest_backup_job()}


@router.post("/api/tools/backup-telegram/config")
async def tool_backup_telegram_save(req: Request,
                                    user=Depends(require_user)):
    body = await req.json()
    auto_time = (body.get("auto_time") or "03:30").strip()
    if not re.match(r"^([01]\d|2[0-3]):[0-5]\d$", auto_time):
        raise HTTPException(400, "Horário inválido. Use HH:MM (ex.: 03:30).")
    try:
        auto_weekday = int(body.get("auto_weekday", -1))
    except Exception:
        raise HTTPException(400, "Dia da semana inválido.")
    if auto_weekday < -1 or auto_weekday > 6:
        raise HTTPException(400, "Dia da semana inválido.")
    current = backup_tg.load_config(db, DATA_DIR)
    token = (body.get("token") or "").strip() or current["token"]
    chat_id = (body.get("chat_id")
               if body.get("chat_id") is not None
               else current["chat_id"]).strip()
    if body.get("auto_enabled") and not (token and chat_id):
        raise HTTPException(
            400, "Configure o token do bot de backup e o chat ID antes "
                 "de ligar o backup automático.")
    _check_auto_conflict("backup-telegram-auto",
                         "o backup automático pelo Telegram",
                         auto_time, weekday=auto_weekday,
                         enabled=bool(body.get("auto_enabled")))
    st = backup_tg.save_config(
        db, DATA_DIR, token=body.get("token") or None,
        chat_id=body.get("chat_id"),
        auto_enabled=bool(body.get("auto_enabled")),
        auto_time=auto_time, auto_weekday=auto_weekday)
    db.log("Bot de backup do Telegram configurado "
           f"(chat {st['chat_id'] or '—'}, automático "
           f"{'ligado às ' + st['auto_time'] if st['auto_enabled'] else 'desligado'}).")
    return {"ok": True, "config": st}


@router.post("/api/tools/backup-telegram/test")
async def tool_backup_telegram_test(req: Request,
                                    user=Depends(require_user)):
    body = await req.json()
    ok, msg = backup_tg.send_test(
        db, DATA_DIR, token=body.get("token") or None,
        chat_id=body.get("chat_id") or None)
    if not ok:
        raise HTTPException(400, msg)
    db.log("Telegram (backup): mensagem de teste enviada.")
    return {"ok": True, "message": msg}


@router.post("/api/tools/backup-telegram/start")
async def tool_backup_telegram_start(req: Request,
                                     user=Depends(require_user)):
    try:
        body = await req.json()
    except Exception:
        body = {}
    _guard_heavy(body, _heavy_label("backup-telegram"),
                 hard_kinds=("backup-telegram",),
                 hard_message="Já existe um backup em andamento. "
                              "Aguarde terminar ou aborte o atual.")
    try:
        job_id = _start_backup_job(automatic=False)
    except ValueError as exc:
        raise HTTPException(400, str(exc))
    if not job_id:
        raise HTTPException(
            409, "Já existe um backup em andamento. Aguarde terminar "
                 "ou aborte o atual.")
    return {"job_id": job_id, "status": "running"}


@router.get("/api/tools/backup-telegram/download/{job_id}")
def tool_backup_telegram_download(job_id: str,
                                  user=Depends(require_user)):
    job = db.get_job(job_id)
    if not job or job["kind"] != "backup-telegram":
        raise HTTPException(404, "Backup não encontrado.")
    try:
        summary = json.loads(job["summary"] or "{}")
    except Exception:
        summary = {}
    path = backup_tg.backup_file_path(
        DATA_DIR, CURRENT_PANEL_ID.get(), job_id)
    if not summary.get("download_available") or not os.path.exists(path):
        raise HTTPException(
            404, "Este backup não está mais guardado no servidor. "
                 "Faça um novo backup.")
    return FileResponse(
        path, media_type="application/zip",
        filename=summary.get("filename") or f"{job_id}.zip")


@router.post("/api/tools/montar")
@_heavy_endpoint("montar-preview")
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
@_heavy_endpoint("montar-apply")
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
@_heavy_endpoint("backup-canal-preview")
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
@_heavy_endpoint("backup-canal-apply")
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
    # Persistido também: o job pode estar rodando no outro worker.
    try:
        db.request_abort(job_id)
    except Exception:
        pass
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
    if summary.get("report_text"):
        return PlainTextResponse(summary["report_text"],
                                 media_type="text/plain")
    return PlainTextResponse(report_text(summary), media_type="text/plain")
