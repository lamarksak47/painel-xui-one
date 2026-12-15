"""Agendador do sistema (uma thread, verificação a cada 30 s).

Para cada painel ativo: sincronia automática (filmes/séries/canais) e
Jogos do dia automático nos horários salvos daquele painel, sempre com
o contexto do painel definido — config, job e log nunca se misturam.
A fila com limite de sincronias simultâneas fica em panel_api
(SYNC_SEMAPHORE). Também enfileira os avisos de vencimento
(5/3/1 dia, no dia e vencido) uma única vez por marco e processa as
filas de WhatsApp (fase 3, Evolution API) e de e-mail (fase 4,
SMTP) — sem integração configurada as mensagens ficam na fila.
"""
import json
import threading
import time
from datetime import datetime
from zoneinfo import ZoneInfo

from sqlalchemy.exc import IntegrityError

from . import models, services
from .models import Account, MessageLog, Panel
from .tenant_db import CURRENT_PANEL_CODE, CURRENT_PANEL_ID, TenantDB

TZ = ZoneInfo("America/Sao_Paulo")
_started = False
_lock = threading.Lock()


def _panel_auto_sync(panel_id: int, now: datetime):
    from . import panel_api
    db = TenantDB(panel_id)
    today = now.strftime("%Y-%m-%d")
    hhmm = now.strftime("%H:%M")
    for kind in ("movie", "series", "channel"):
        raw = db.get_setting(f"auto_sync_{kind}")
        if not raw:
            continue
        try:
            cfg = json.loads(raw)
        except Exception:
            continue
        if not cfg.get("enabled") or cfg.get("time") != hhmm:
            continue
        if db.get_setting(f"auto_sync_last_{kind}") == today:
            continue
        rawc = db.get_setting(f"sync_config_{kind}")
        if not rawc:
            continue
        try:
            scfg = json.loads(rawc)
        except Exception:
            continue
        # Fontes em ordem de prioridade (config antiga de fonte
        # única migra como Fonte 1).
        from .panel import sync_sources
        scfg = sync_sources.config_with_sources(scfg, kind=kind)
        if not scfg.get("sources"):
            continue
        # Trava por painel+tipo: marca o dia antes de disparar para não
        # repetir (o job em si entra na fila global de sincronias).
        if db.get_setting(f"auto_sync_last_{kind}") == today:
            continue
        db.set_setting(f"auto_sync_last_{kind}", today)
        db.log(f"Sincronia automática ({kind}) iniciada às {hhmm} "
               "(horário de Brasília).")
        # A automática NUNCA usa o modo do zero.
        panel_api._start_sync_job(
            kind, scfg.get("bouquet", ""), scfg.get("mappings") or {},
            scfg.get("selected"), source=scfg.get("source", "m3u"),
            url=scfg.get("url", ""), sources=scfg.get("sources"),
            adult_map=scfg.get("adult") or {},
            adult_bouquet=scfg.get("adult_bouquet", ""), mode="update",
            # Categorização salva deste painel/tipo (a automática
            # respeita as mesmas regras da manual, inclusive sem
            # TMDB seguir pelo mapeamento manual com aviso).
            category_mode=scfg.get("category_mode") or "manual",
            automatic=True)


def _warning_schedule() -> dict:
    raw = services.get_system_settings().get("warning_schedule") or ""
    try:
        cfg = json.loads(raw) if isinstance(raw, str) else raw
    except Exception:
        cfg = {}
    default = {"5": True, "3": True, "1": True, "0": True, "-1": True}
    return {**default, **(cfg or {})}


def _enqueue_warnings(now: datetime):
    """Avisos de vencimento: enfileira uma vez por painel/marco/data de
    vencimento (unique no banco), nos dois canais (WhatsApp fase 3 e
    e-mail fase 4), enviados logo abaixo."""
    schedule = _warning_schedule()
    today = now.date()
    with models.session() as s:
        for panel in s.query(Panel).all():
            if panel.status == "blocked":
                continue
            days = (panel.expires_at.date() - today).days
            marco = {5: "warn_5", 3: "warn_3", 1: "warn_1",
                     0: "warn_0"}.get(days)
            if days < 0:
                marco = "expired"
            key = str(days) if days >= 0 else "-1"
            if not marco or not schedule.get(key, True):
                continue
            account = s.get(Account, panel.account_id)
            for channel, destination in (
                    ("whatsapp", account.whatsapp if account else ""),
                    ("email", account.email if account else "")):
                s.add(MessageLog(
                    account_id=panel.account_id, panel_id=panel.id,
                    channel=channel, marco=marco,
                    expires_on=panel.expires_at.date().isoformat(),
                    destination=destination,
                    detail=f"Painel {services.panel_url(panel.code)} "
                           f"vence em {panel.expires_at.date().isoformat()}."))
            try:
                s.commit()
            except IntegrityError:
                s.rollback()  # já enfileirado para esse marco


def tick(now: datetime | None = None):
    """Uma verificação completa (também usada nos testes)."""
    from . import panel_api
    now = now or datetime.now(TZ)
    with models.session() as s:
        panels = [(p.id, p.code) for p in s.query(Panel).all()
                  if services.panel_is_usable(p)]
    for panel_id, code in panels:
        CURRENT_PANEL_ID.set(panel_id)
        CURRENT_PANEL_CODE.set(code)
        try:
            _panel_auto_sync(panel_id, now)
            panel_api._maybe_start_jogos_auto(now)
            panel_api._maybe_start_canal_jogos_auto(now)
            panel_api._maybe_start_backup_auto(now)
            panel_api._maybe_start_requests_auto(now)
            panel_api._maybe_start_monitor(now)
            panel_api._maybe_start_server_alerts(now)
            panel_api._maybe_sample_audience(now)
        except Exception:
            pass
    CURRENT_PANEL_ID.set(None)
    CURRENT_PANEL_CODE.set(None)
    _enqueue_warnings(now)
    # Fase 3: envia o WhatsApp pendente (boas-vindas, Pix, renovação,
    # avisos). Sem Evolution configurada, fica tudo na fila; falha de
    # envio nunca quebra sincronias/Jogos/avisos.
    try:
        from . import whatsapp
        whatsapp.process_queue()
    except Exception:
        pass
    # Fase 4: envia o e-mail pendente (confirmação de conta, compra,
    # Pix, renovação, avisos, redefinição de senha). Sem SMTP
    # configurado, fica tudo na fila; falha nunca quebra o resto.
    try:
        from . import email_delivery
        email_delivery.process_queue()
    except Exception:
        pass


def _loop():
    while True:
        try:
            tick()
        except Exception:
            pass
        time.sleep(30)


def start_scheduler():
    global _started
    with _lock:
        if _started:
            return
        _started = True
    # Jobs "running" de uma execução anterior não estão mais rodando.
    with models.session() as s:
        for job in (s.query(models.PanelJob)
                    .filter_by(status="running").all()):
            try:
                summary = json.loads(job.summary or "{}")
            except Exception:
                summary = {}
            summary["status"] = "aborted"
            summary.setdefault("details", []).append(
                "Trabalho interrompido (sistema reiniciado durante a "
                "execução). O que já foi feito fica; é só rodar de novo "
                "para continuar de onde parou.")
            job.status = "aborted"
            job.summary = json.dumps(summary, ensure_ascii=False)
        s.commit()
    threading.Thread(target=_loop, daemon=True,
                     name="alpsync-scheduler").start()
