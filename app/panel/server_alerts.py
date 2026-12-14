"""Alertas de servidor e load balancer.

Vigia os servidores do XUI conectado (principal e LBs/proxies) com
a mesma leitura somente-leitura da tela Servidores (servers +
servers_stats). Problema só vira alerta depois de confirmado em
verificações seguidas — pico passageiro de CPU não grita. Alerta
uma vez por problema, avisa quando normalizar, agrupa vários
servidores num resumo só. O aviso sai pelo WhatsApp do dono do
painel (fila/Evolution); sem WhatsApp vinculado, fica no histórico
da tela, sem quebrar nada.

Config e estado vivem nas configurações do próprio painel
(panel_settings, escopo por panel_id): isolamento absoluto.
"""
import json
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

TZ = ZoneInfo("America/Sao_Paulo")
CONFIG_KEY = "server_alerts_config"
STATE_KEY = "server_alerts_state"
INTERVALS = (1, 2, 5, 10, 20, 30, 60)
DEFAULT_INTERVAL = 5
CONFIRMATIONS = 2
STALE_MINUTES = 10       # sem leitura nova do XUI por mais que isso
_HISTORY_CAP = 300

PROBLEM_LABELS = {
    "offline": "sem responder (status caído no XUI)",
    "stale": "parou de mandar leitura para o XUI",
    "cpu": "CPU alta",
    "mem": "memória alta",
    "disk": "disco cheio",
}


# ------------------------------------------------------------------ config
def _limit(value, default):
    try:
        value = int(value)
    except (TypeError, ValueError):
        return default
    return value if 50 <= value <= 99 else default


def load_config(db):
    try:
        cfg = json.loads(db.get_setting(CONFIG_KEY) or "{}")
    except Exception:
        cfg = {}
    interval = cfg.get("interval_min")
    if interval not in INTERVALS:
        interval = DEFAULT_INTERVAL
    return {"enabled": bool(cfg.get("enabled")),
            "interval_min": interval,
            "cpu_limit": _limit(cfg.get("cpu_limit"), 90),
            "mem_limit": _limit(cfg.get("mem_limit"), 90),
            "disk_limit": _limit(cfg.get("disk_limit"), 90)}


def save_config(db, enabled, interval_min, cpu_limit=90, mem_limit=90,
                disk_limit=90):
    if interval_min not in INTERVALS:
        raise ValueError(
            "Intervalo inválido. Escolha 1, 2, 5, 10, 20, 30 ou "
            "60 minutos.")
    for nome, valor in (("CPU", cpu_limit), ("memória", mem_limit),
                        ("disco", disk_limit)):
        if _limit(valor, None) is None:
            raise ValueError(
                f"Limite de {nome} inválido. Use entre 50% e 99%.")
    cfg = {"enabled": bool(enabled), "interval_min": interval_min,
           "cpu_limit": int(cpu_limit), "mem_limit": int(mem_limit),
           "disk_limit": int(disk_limit)}
    db.set_setting(CONFIG_KEY, json.dumps(cfg))
    return cfg


# ------------------------------------------------------------------ estado
def load_state(db):
    try:
        state = json.loads(db.get_setting(STATE_KEY) or "{}")
    except Exception:
        state = {}
    if not isinstance(state, dict):
        state = {}
    state.setdefault("servers", {})      # id -> problemas/última leitura
    state.setdefault("history", [])
    state.setdefault("last_run_at", None)
    state.setdefault("last_started_at", None)
    state.setdefault("last_summary", None)
    state.setdefault("last_error", None)
    return state


def _save_state(db, state):
    state["history"] = state.get("history", [])[-_HISTORY_CAP:]
    db.set_setting(STATE_KEY, json.dumps(state, ensure_ascii=False))


def due(db, now=None):
    cfg = load_config(db)
    if not cfg["enabled"]:
        return False
    last = load_state(db).get("last_started_at")
    if not last:
        return True
    try:
        last_dt = datetime.fromisoformat(last)
    except Exception:
        return True
    now = now or datetime.now(TZ)
    if last_dt.tzinfo is None:
        last_dt = last_dt.replace(tzinfo=TZ)
    return now >= last_dt + timedelta(minutes=cfg["interval_min"])


# ------------------------------------------------------------------ leitura
def _num(value):
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def normalize_servers(overview):
    """Foto de cada servidor a partir da leitura da tela Servidores.
    Métrica que o XUI não entregou fica None — a tela diz que não
    veio, nada é inventado."""
    out = []
    for s in (overview or {}).get("servers") or []:
        m = s.get("metrics") or {}
        out.append({
            "id": s.get("id"),
            "name": s.get("server_name") or f"Servidor {s.get('id')}",
            "is_main": bool(s.get("is_main")),
            "status": s.get("status"),
            "cpu": _num(m.get("cpu")),
            "mem_percent": _num(m.get("mem_used_percent")),
            "disk_percent": _num(m.get("disk_used_percent")),
            "disk_total": m.get("disk_total"),
            "connections": m.get("connections"),
            "running_streams": s.get("running_streams",
                                     m.get("running_streams")),
            "live_clients": s.get("live_clients"),
            "uptime": m.get("uptime"),
            "stats_time": m.get("stats_time"),
        })
    return out


def _problems(server, cfg, now):
    """Problemas presentes nesta leitura: {chave: detalhe}."""
    found = {}
    if server.get("status") != 1:
        found["offline"] = "status caído no XUI"
        return found  # métrica de servidor caído não vale alerta
    stats_time = server.get("stats_time")
    if stats_time:
        try:
            at = datetime.fromisoformat(str(stats_time))
            if at.tzinfo is None:
                at = at.replace(tzinfo=TZ)
            age_min = (now - at).total_seconds() / 60
            if age_min > STALE_MINUTES:
                found["stale"] = (f"última leitura há "
                                  f"{int(age_min)} minutos")
        except Exception:
            pass
    for key, field, limit_key, label in (
            ("cpu", "cpu", "cpu_limit", "CPU"),
            ("mem", "mem_percent", "mem_limit", "memória"),
            ("disk", "disk_percent", "disk_limit", "disco")):
        value = server.get(field)
        if value is not None and value >= cfg[limit_key]:
            found[key] = f"{label} em {value:.0f}% (limite {cfg[limit_key]}%)"
    return found


# ------------------------------------------------------------------ textos
def _lines(items):
    return "\n".join(f"• *{i['name']}* — {i['detail']}" for i in items)


def alert_text(panel_code, items, now):
    hora = now.strftime("%d/%m às %H:%M")
    if len(items) == 1:
        head = (f"⚠️ AlpSync — servidor com problema\n\n"
                f"*{items[0]['name']}*: {items[0]['detail']} "
                f"(confirmado em verificações seguidas, {hora}).")
    else:
        head = (f"⚠️ AlpSync — {len(items)} problemas em servidores\n\n"
                f"Confirmados em verificações seguidas ({hora}):\n\n"
                + _lines(items))
    return head + f"\n\nConfira a máquina no seu XUI.\nPainel: {panel_code}"


def recovered_text(panel_code, items, now):
    hora = now.strftime("%d/%m às %H:%M")
    if len(items) == 1:
        head = (f"✅ AlpSync — servidor normalizado\n\n"
                f"*{items[0]['name']}*: {items[0]['detail']} "
                f"normalizou ({hora}).")
    else:
        head = (f"✅ AlpSync — servidores normalizados\n\n"
                + _lines(items) + f"\n\nNormalizaram ({hora}).")
    return head + f"\nPainel: {panel_code}"


# ------------------------------------------------------------------ ciclo
def run_cycle(db, servers, panel_code="", now=None, enqueue=None):
    """Um ciclo: compara a leitura com o estado anterior.

    enqueue(kind, text) -> bool, igual ao monitor de canais.
    """
    now = now or datetime.now(TZ)
    cfg = load_config(db)
    state = load_state(db)
    state["last_started_at"] = now.isoformat()
    _save_state(db, state)
    previous = state.get("servers") or {}

    new_state, newly, recovered = {}, [], []
    active = suspect = 0
    for server in servers:
        sid = str(server["id"])
        before = (previous.get(sid) or {}).get("problems") or {}
        found = _problems(server, cfg, now)
        problems = {}
        for key, detail in found.items():
            old = before.get(key) or {}
            count = int(old.get("count") or 0) + 1
            entry = {"count": count, "detail": detail,
                     "since": old.get("since") or now.isoformat(),
                     "active": bool(old.get("active"))}
            if count >= CONFIRMATIONS and not entry["active"]:
                entry["active"] = True
                entry["alerted_at"] = now.isoformat()
                newly.append({"id": server["id"], "name": server["name"],
                              "problem": key, "detail": detail})
            if entry["active"]:
                active += 1
            else:
                suspect += 1
            problems[key] = entry
        for key, old in before.items():
            if key not in found and old.get("active"):
                recovered.append({
                    "id": server["id"], "name": server["name"],
                    "problem": key,
                    "detail": PROBLEM_LABELS.get(key, key)})
        new_state[sid] = {**server, "problems": problems,
                          "checked_at": now.isoformat()}

    alerts = []
    if newly:
        text = alert_text(panel_code, newly, now)
        sent = bool(enqueue and enqueue("server_alert", text))
        alerts.append({"kind": "problem", "at": now.isoformat(),
                       "items": newly, "sent_whatsapp": sent,
                       "text": text})
    if recovered:
        text = recovered_text(panel_code, recovered, now)
        sent = bool(enqueue and enqueue("server_recovered", text))
        alerts.append({"kind": "recovered", "at": now.isoformat(),
                       "items": recovered, "sent_whatsapp": sent,
                       "text": text})

    summary = {"at": now.isoformat(), "servers": len(servers),
               "active_problems": active, "suspect": suspect,
               "newly": [f"{i['name']}: {i['detail']}" for i in newly],
               "recovered": [f"{i['name']}: {i['detail']}"
                             for i in recovered],
               "interval_min": cfg["interval_min"],
               "alerts": len(alerts)}
    state["servers"] = new_state
    state["history"] = (state.get("history") or []) + alerts
    state["last_run_at"] = now.isoformat()
    state["last_summary"] = summary
    state["last_error"] = None
    _save_state(db, state)
    db.log(f"Alertas de servidor: {len(servers)} servidor(es), "
           f"{active} problema(s) ativo(s), {suspect} suspeito(s)"
           + (f", {len(newly)} novo(s)" if newly else "")
           + (f", {len(recovered)} normalizado(s)" if recovered else "")
           + ".")
    return summary


def status(db):
    cfg = load_config(db)
    state = load_state(db)
    servers = sorted((state.get("servers") or {}).values(),
                     key=lambda s: (not s.get("is_main"),
                                    (s.get("name") or "").lower()))
    return {"config": cfg, "intervals": list(INTERVALS),
            "confirmations": CONFIRMATIONS,
            "last_run_at": state.get("last_run_at"),
            "last_summary": state.get("last_summary"),
            "last_error": state.get("last_error"),
            "servers": servers,
            "history": list(reversed(state.get("history") or []))[:50]}
