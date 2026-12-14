"""Monitor de canais — alerta e, se ligado, troca para o backup.

Testa periodicamente o link PRINCIPAL dos canais ao vivo no escopo
do XUI conectado. O escopo padrão (pedido do Alan, 2026-12-14) é só
canal ASSISTIDO (cliente conectado agora, lines_live.stream_id) ou
ONLINE (rodando no servidor, streams_servers.pid): canal que fica
mais offline que online mas ninguém assiste não gera alerta nem
troca. Cliente clicou e o canal não startou = assistido sem pid,
entra no escopo e alerta. Dá para escolher monitorar todos. (mesmo teste leve do Verificar links: primeiros bytes,
timeout curto, paralelismo moderado com respiro por domínio, link
repetido testado uma vez). Quem falha ganha uma confirmação rápida
dentro do próprio ciclo, segundos depois: só é declarado caído se
falhar de novo — assim, com varredura de 1 minuto, a troca para o
backup acontece em cerca de 1 minuto, sem esperar o próximo ciclo
para confirmar. Caído gera UM alerta; continua caído, não repete;
voltou, gera aviso de volta. Se TODAS as fontes do canal estiverem
offline, o alerta é outro, dizendo isso. Muitos caindo de uma vez
vão num resumo agrupado, não em dezenas de mensagens.

Com "Trocar para o backup automaticamente" ligado, canal confirmado
caído tem os backups testados: o primeiro backup vivo vira o novo
principal em stream_source e o link morto vai para o fim da lista,
sem apagar link nenhum. Sem backup vivo, só alerta. A única escrita
no XUI é stream_source dos canais trocados, em lote transacional.
O alerta sai pelo WhatsApp do dono do painel (fila/Evolution).

Config e estado vivem nas configurações do próprio painel
(panel_settings, escopo por panel_id): isolamento absoluto entre
clientes, cada painel monitora só o XUI dele.
"""
import json
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from . import source_quality
from .linkcheck import host_of, mask_url, probe_link

TZ = ZoneInfo("America/Sao_Paulo")
CONFIG_KEY = "channel_monitor_config"
STATE_KEY = "channel_monitor_state"
INTERVALS = (1, 2, 5, 10, 20, 30, 60)
DEFAULT_INTERVAL = 5
SCOPES = ("assistidos_online", "todos")
DEFAULT_SCOPE = "assistidos_online"
CONFIRMATIONS = 2          # falha + confirmação rápida no mesmo ciclo
CONFIRM_DELAY_S = 3        # respiro antes de retestar quem falhou
_HISTORY_CAP = 300
_ALERT_NAMES_CAP = 30      # nomes por mensagem; resto vira "e mais X"
# Velocidade (2026-12-14): com 8 trabalhadores e 2 por domínio, um
# ciclo de ~1.800 canais no mesmo domínio levava dezenas de minutos
# e a tela parecia travada. Probe é espera de rede, não CPU: mais
# paralelismo, limite por domínio maior e timeout mais curto. O
# limite por domínio continua existindo para não derrubar a fonte.
_MAX_WORKERS = 80
_PER_HOST = 20
PROBE_TIMEOUT = (2, 2.5)     # conectar, ler os primeiros bytes
_CHUNK = 300               # canais por fatia: alerta/troca/progresso
                           # saem a cada fatia, sem esperar o ciclo todo


# ------------------------------------------------------------------ config
def load_config(db):
    try:
        cfg = json.loads(db.get_setting(CONFIG_KEY) or "{}")
    except Exception:
        cfg = {}
    interval = cfg.get("interval_min")
    if interval not in INTERVALS:
        interval = DEFAULT_INTERVAL
    scope = cfg.get("scope")
    if scope not in SCOPES:
        scope = DEFAULT_SCOPE
    return {"enabled": bool(cfg.get("enabled")),
            "interval_min": interval,
            "auto_swap": bool(cfg.get("auto_swap")),
            "scope": scope}


def save_config(db, enabled, interval_min, auto_swap=False,
                scope=DEFAULT_SCOPE):
    if interval_min not in INTERVALS:
        raise ValueError(
            "Intervalo inválido. Escolha 1, 2, 5, 10, 20, 30 ou "
            "60 minutos.")
    if scope not in SCOPES:
        raise ValueError(
            "Escopo inválido. Escolha só assistidos e online ou "
            "todos os canais.")
    cfg = {"enabled": bool(enabled), "interval_min": interval_min,
           "auto_swap": bool(auto_swap), "scope": scope}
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
    state.setdefault("channels", {})     # id -> suspeito/caído
    state.setdefault("history", [])      # alertas recentes
    state.setdefault("last_run_at", None)
    state.setdefault("last_started_at", None)
    state.setdefault("last_summary", None)
    state.setdefault("last_error", None)
    state.setdefault("progress", None)
    state.setdefault("scope", None)
    return state


def _save_state(db, state):
    state["history"] = state.get("history", [])[-_HISTORY_CAP:]
    db.set_setting(STATE_KEY, json.dumps(state, ensure_ascii=False))


def clear_logs(db):
    """Limpa os logs da tela: histórico de alertas/trocas (o gráfico
    de quedas usa o mesmo histórico, então zera junto), canais
    caídos/suspeitos exibidos e o resumo da última verificação.
    A configuração (liga/desliga, intervalo, escopo, troca
    automática) vive em outra chave e não é tocada. O horário de
    início do último ciclo fica, para limpar não disparar um ciclo
    novo fora de hora."""
    state = load_state(db)
    state["channels"] = {}
    state["history"] = []
    state["last_run_at"] = None
    state["last_summary"] = None
    state["last_error"] = None
    state["progress"] = None
    _save_state(db, state)
    return state


def due(db, now=None):
    """Chegou a hora do próximo ciclo? (ligado e intervalo vencido
    desde o início do último ciclo — ciclo não empilha)."""
    cfg = load_config(db)
    if not cfg["enabled"]:
        return False
    state = load_state(db)
    last = state.get("last_started_at")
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


# ------------------------------------------------------------------ probe
def _default_probe(url):
    return probe_link(url, timeout=PROBE_TIMEOUT)


def _interleave_by_host(urls):
    """Alterna domínios na fila: sem isso, os primeiros trabalhadores
    ficam todos presos no semáforo do mesmo domínio enquanto links
    de outros domínios esperam atrás na fila."""
    by_host = {}
    for url in urls:
        by_host.setdefault(host_of(url) or "?", []).append(url)
    out = []
    queues = list(by_host.values())
    while queues:
        queues = [q for q in queues if q]
        for q in queues:
            out.append(q.pop(0))
    return out


def _probe_urls(urls, probe, on_done=None):
    """Testa uma lista de links. Devolve {link: resultado}. Link
    repetido é testado uma vez só, com limite por domínio.
    on_done(url, resultado) é chamado a cada link concluído (é o
    que alimenta a barra de progresso da tela)."""
    cache = {}
    cache_lock = threading.Lock()
    host_sems = {}
    host_lock = threading.Lock()

    def test(url):
        with cache_lock:
            hit = cache.get(url)
        if hit is not None:
            return hit
        host = host_of(url) or "?"
        with host_lock:
            sem = host_sems.setdefault(host, threading.Semaphore(_PER_HOST))
        with sem:
            with cache_lock:
                hit = cache.get(url)
            if hit is None:
                try:
                    hit = probe(url)
                except Exception as exc:  # noqa: BLE001
                    hit = {"status": "erro",
                           "detail": f"falha ao testar ({type(exc).__name__})"}
                with cache_lock:
                    cache[url] = hit
        return hit

    unique = _interleave_by_host(list(dict.fromkeys(u for u in urls if u)))
    if not unique:
        return {}
    results = {}
    with ThreadPoolExecutor(max_workers=_MAX_WORKERS) as pool:
        futures = {pool.submit(test, url): url for url in unique}
        for fut in as_completed(futures):
            url = futures[fut]
            results[url] = fut.result()
            if on_done:
                try:
                    on_done(url, results[url])
                except Exception:
                    pass  # progresso nunca quebra o ciclo
    return results


def _sources(item):
    return [str(x) for x in (item.get("source") or [])]


def _main_index(sources):
    for i, url in enumerate(sources):
        if url:
            return i
    return None


def _probe_mains(items, probe, on_progress=None):
    """Testa o link principal de cada canal. Devolve {id: resultado}.
    on_progress(testados, ok, falharam) durante a varredura."""
    mains = {}
    for item in items:
        sources = _sources(item)
        idx = _main_index(sources)
        mains[item["id"]] = sources[idx] if idx is not None else None
    per_url = {}
    for url in mains.values():
        if url:
            per_url[url] = per_url.get(url, 0) + 1
    done = sum(1 for u in mains.values() if not u)
    ok = failed = 0
    lock = threading.Lock()

    def _done(url, result):
        nonlocal done, ok, failed
        with lock:
            n = per_url.get(url, 1)
            done += n
            if (result or {}).get("status") == "ok":
                ok += n
            else:
                failed += n
            snapshot = (done, ok, failed)
        if on_progress:
            on_progress(*snapshot)

    if on_progress:
        on_progress(done, ok, failed)
    probed = _probe_urls([u for u in mains.values() if u], probe,
                         on_done=_done)
    return {
        cid: (probed[url] if url else
              {"status": "sem_link", "detail": "sem link principal"})
        for cid, url in mains.items()
    }


# ------------------------------------------------------------------ textos
def _names_block(channels):
    lines = [f"• {c['name']}" for c in channels[:_ALERT_NAMES_CAP]]
    extra = len(channels) - _ALERT_NAMES_CAP
    if extra > 0:
        lines.append(f"…e mais {extra} canal(is).")
    return "\n".join(lines)


def alert_text(panel_code, down, now, auto_swap=False):
    hora = now.strftime("%d/%m às %H:%M")
    if len(down) == 1:
        head = (f"⚠️ AlpSync — canal caído\n\n"
                f"O link principal de *{down[0]['name']}* parou de "
                f"responder (confirmado em nova checagem rápida, {hora}).")
    else:
        head = (f"⚠️ AlpSync — {len(down)} canais caídos\n\n"
                f"Os links principais abaixo pararam de responder "
                f"(confirmado em nova checagem rápida, {hora}):\n\n"
                + _names_block(down))
    if auto_swap:
        tail = ("\n\nO backup não assumiu (sem backup vivo ou a "
                "troca não pôde ser gravada). Confira a fonte no "
                "seu XUI e o histórico do monitor.")
    else:
        tail = ("\n\nConfira a fonte ou o backup no seu XUI. "
                "Para o backup assumir sozinho, ligue \u201cTrocar para "
                "o backup automaticamente\u201d no Monitor de canais.")
    return head + tail + f"\nPainel: {panel_code}"


def swap_text(panel_code, swapped, now):
    hora = now.strftime("%d/%m às %H:%M")
    if len(swapped) == 1:
        head = (f"🔄 AlpSync — backup assumiu\n\n"
                f"O link principal de *{swapped[0]['name']}* caiu "
                f"(confirmado em nova checagem rápida, {hora}) e o backup "
                f"vivo assumiu como principal. O link morto foi para "
                f"o fim da lista, sem ser apagado.")
    else:
        head = (f"🔄 AlpSync — backup assumiu em {len(swapped)} canais\n\n"
                f"Os links principais abaixo caíram (confirmado em nova "
                f"checagem rápida, {hora}) e o backup vivo de cada um "
                f"assumiu como principal:\n\n"
                + _names_block(swapped)
                + "\n\nOs links mortos foram para o fim da lista, "
                  "sem ser apagados.")
    return head + f"\nPainel: {panel_code}"


def recovered_text(panel_code, back, now):
    hora = now.strftime("%d/%m às %H:%M")
    if len(back) == 1:
        head = (f"✅ AlpSync — canal de volta\n\n"
                f"*{back[0]['name']}* voltou a responder ({hora}).")
    else:
        head = (f"✅ AlpSync — {len(back)} canais de volta\n\n"
                + _names_block(back)
                + f"\n\nVoltaram a responder ({hora}).")
    return head + f"\nPainel: {panel_code}"


def _sources_phrase(total):
    total = int(total or 0)
    if total == 2:
        return "As duas fontes"
    if total == 1:
        return "A única fonte"
    return f"Todas as {total} fontes"


def all_offline_text(panel_code, channels, now):
    """Alerta próprio: não é só o principal que caiu — nenhuma
    fonte do canal responde, então não há backup para assumir."""
    hora = now.strftime("%d/%m às %H:%M")
    if len(channels) == 1:
        c = channels[0]
        head = (f"🚨 AlpSync — todas as fontes offline\n\n"
                f"{_sources_phrase(c.get('sources_total'))} de "
                f"*{c['name']}* estão offline ({hora}). Não há backup "
                f"vivo para assumir: confira o fornecedor dessa fonte.")
    else:
        lines = [f"• {c['name']} — {int(c.get('sources_total') or 0)} "
                 f"fonte(s) offline"
                 for c in channels[:_ALERT_NAMES_CAP]]
        extra = len(channels) - _ALERT_NAMES_CAP
        if extra > 0:
            lines.append(f"…e mais {extra} canal(is).")
        head = (f"🚨 AlpSync — todas as fontes offline em "
                f"{len(channels)} canais\n\n"
                f"Nenhuma fonte dos canais abaixo responde ({hora}), "
                f"então não há backup vivo para assumir:\n\n"
                + "\n".join(lines)
                + "\n\nConfira o fornecedor dessas fontes.")
    return head + f"\nPainel: {panel_code}"


def source_back_text(panel_code, channels, now):
    hora = now.strftime("%d/%m às %H:%M")
    if len(channels) == 1:
        head = (f"✅ AlpSync — fonte de volta\n\n"
                f"Uma fonte de *{channels[0]['name']}* voltou a "
                f"responder ({hora}). O link principal continua "
                f"caído, mas já não estão todas as fontes offline.")
    else:
        head = (f"✅ AlpSync — fonte de volta em {len(channels)} canais\n\n"
                + _names_block(channels)
                + f"\n\nUma fonte de cada canal acima voltou a responder "
                  f"({hora}); o link principal continua caído.")
    return head + f"\nPainel: {panel_code}"


# ------------------------------------------------------------------ troca
def _plan_swaps(down_items, probe):
    """Para cada canal caído, testa os backups e planeja a troca:
    primeiro backup vivo vira principal, link morto vai ao fim,
    nenhum link é apagado. Devolve (planos, sem_backup_vivo, info),
    com info[id] = total de fontes e backups vivos de cada canal —
    é o que separa "principal caiu" de "todas as fontes offline"."""
    backup_urls = []
    for item in down_items:
        sources = _sources(item)
        idx = _main_index(sources)
        if idx is not None:
            backup_urls.extend(u for u in sources[idx + 1:] if u)
    probed = _probe_urls(backup_urls, probe)
    plans, no_backup, info = [], [], {}
    for item in down_items:
        sources = _sources(item)
        main_idx = _main_index(sources)
        total = len([u for u in sources if u])
        if main_idx is None:
            info[item["id"]] = {"sources_total": total,
                                "alive_backups": 0}
            no_backup.append(item)
            continue
        alive = [i for i in range(main_idx + 1, len(sources))
                 if sources[i]
                 and (probed.get(sources[i]) or {}).get("status") == "ok"]
        info[item["id"]] = {"sources_total": total,
                            "alive_backups": len(alive)}
        chosen_idx = alive[0] if alive else None
        if chosen_idx is None:
            no_backup.append(item)
            continue
        rest = [u for i, u in enumerate(sources)
                if i not in (main_idx, chosen_idx)]
        new_sources = [sources[chosen_idx]] + rest + [sources[main_idx]]
        plans.append({
            "id": item["id"], "name": item.get("name", ""),
            "category": item.get("category") or "",
            "old_sources": sources, "new_sources": new_sources,
            "from_position": chosen_idx + 1, "to_position": 1,
            "dead_from_position": main_idx + 1,
            "dead_to_position": len(new_sources),
            "total_links": len(new_sources),
            "domain": host_of(sources[main_idx]),
            "new_domain": host_of(sources[chosen_idx]),
            "masked_dead": mask_url(sources[main_idx]),
            "masked_new": mask_url(sources[chosen_idx]),
        })
    return plans, no_backup, info


def _apply_swaps(target, plans):
    """Escreve stream_source dos canais planejados, em lotes de 500
    (transação por lote no alvo). Antes de escrever, relê os canais
    e só troca quem continua exatamente como foi lido no ciclo —
    se algo mudou no meio, aquele canal fica para o próximo ciclo.
    Devolve (aplicados, falhas)."""
    if not plans:
        return [], []
    try:
        fresh = {it["id"]: _sources(it)
                 for it in target.list_items("channel", limit=1000000)}
    except Exception:
        fresh = None
    ready, failed = [], []
    for plan in plans:
        if fresh is not None and fresh.get(plan["id"]) != plan["old_sources"]:
            failed.append({**plan, "error": "canal mudou durante a verificação"})
        else:
            ready.append(plan)
    applied = []
    for i in range(0, len(ready), 500):
        batch = ready[i:i + 500]
        try:
            target.update_many([(p["id"], p["new_sources"]) for p in batch])
            applied.extend(batch)
        except Exception as exc:  # noqa: BLE001 - sem credencial no erro
            for plan in batch:
                failed.append({**plan,
                               "error": f"falha ao gravar ({type(exc).__name__})"})
    return applied, failed


def _detail(entry, newly_down):
    """Detalhe seguro para histórico/estatística: nome e só o
    domínio/DNS do link que caiu, nunca o link com credencial."""
    return {"id": entry["id"], "name": entry["name"],
            "domain": entry.get("domain") or "",
            "newly_down": bool(newly_down),
            "all_offline": bool(entry.get("all_offline")),
            "sources_total": int(entry.get("sources_total") or 0)}


# ------------------------------------------------------------------ ciclo
def run_cycle(db, target, panel_code="", probe=None, now=None,
              enqueue=None, confirm_delay=None, sleep=None,
              progress=None):
    """Um ciclo do monitor, fatiado.

    Os canais são processados em fatias (_CHUNK): cada fatia é
    varrida, confirmada, classificada e já gera alerta/troca e
    grava estado/histórico/progresso — nada espera o ciclo inteiro
    terminar (com ~1.800 canais, o ciclo antigo levava dezenas de
    minutos e a tela parecia travada). Suspeitos/caídos do ciclo
    anterior vão na frente da fila.

    enqueue(kind, text) -> bool: entrega o alerta (WhatsApp do dono);
    devolve True se enfileirou, False se não há para quem enviar.
    progress(dict): andamento para a tela/job, chamado durante a
    varredura e ao fim de cada fatia.
    """
    probe = probe or _default_probe
    now = now or datetime.now(TZ)
    started = time.monotonic()
    cfg = load_config(db)
    auto_swap = cfg["auto_swap"]
    state = load_state(db)
    previous = state.get("channels") or {}
    state["last_started_at"] = now.isoformat()

    all_items = target.list_items("channel", limit=1000000)
    total_all = len(all_items)
    # Escopo: padrão só assistidos (lines_live) ou online (pid no
    # servidor). Fora do escopo não testa, não alerta, não troca e
    # sai do estado (sem alerta repetido nem aviso de volta).
    scope_info = {"mode": cfg["scope"], "total_all": total_all,
                  "in_scope": total_all, "watched": None,
                  "online": None, "signals": [],
                  "at": now.isoformat()}
    items = all_items
    if cfg["scope"] != "todos":
        reader = getattr(target, "monitor_scope", None)
        scope = reader() if callable(reader) else None
        if scope is not None:
            signals = scope.get("signals") or []
            if not signals:
                raise ValueError(
                    "Este XUI não entrega quem está assistindo nem "
                    "quais canais estão rodando, então não dá para "
                    "monitorar só assistidos e online. Escolha "
                    "\u201ctodos os canais\u201d no Monitor de canais.")
            watched = {int(i) for i in scope.get("watched_ids") or []}
            online = {int(i) for i in scope.get("online_ids") or []}
            in_scope_ids = watched | online
            items = [it for it in all_items
                     if int(it["id"]) in in_scope_ids]
            scope_info.update({
                "in_scope": len(items),
                "watched": len([it for it in all_items
                                if int(it["id"]) in watched]),
                "online": len([it for it in all_items
                               if int(it["id"]) in online]),
                "signals": signals})
    state["scope"] = scope_info
    by_id = {it["id"]: it for it in items}
    total = len(items)
    # Quem já estava suspeito/caído primeiro: é quem pode precisar
    # de troca/alerta/volta mais cedo.
    items.sort(key=lambda it: 0 if (previous.get(str(it["id"])) or {})
               .get("status") in ("down", "suspect") else 1)
    # Estado parcial durante o ciclo: mantém o que já se sabia dos
    # canais ainda não varridos e atualiza fatia a fatia.
    channels = {cid: dict(c) for cid, c in previous.items()
                if cid.isdigit() and int(cid) in by_id}
    state["channels"] = channels

    agg = {"ok": 0, "suspect": 0, "newly_down": [], "recovered": [],
           "swapped": [], "swap_failed": [], "all_offline": [],
           "source_back": [], "alerts": 0}
    done_base = 0
    last_emit = [0.0]

    def emit(phase, done, ok_partial=0, failed_partial=0, force=False):
        elapsed = time.monotonic() - started
        eta = (elapsed / done * (total - done)) if done and total > done else 0
        info = {
            "running": phase != "concluido",
            "phase": phase,
            "total": total, "done": done,
            "ok": agg["ok"] + ok_partial,
            "failed": failed_partial,
            "down": sum(1 for c in channels.values()
                        if c.get("status") == "down"),
            "swapped": len(agg["swapped"]),
            "started_at": now.isoformat(),
            "updated_at": datetime.now(TZ).isoformat(),
            "elapsed_s": round(elapsed, 1),
            "eta_s": round(eta, 1),
            "percent": round(done * 100 / total) if total else 100,
            "scope": scope_info,
        }
        state["progress"] = info
        if progress:
            try:
                progress(info)
            except Exception:
                pass
        if force or time.monotonic() - last_emit[0] >= 2:
            last_emit[0] = time.monotonic()
            _save_state(db, state)
        return info

    emit("varredura", 0, force=True)
    try:
        for chunk_start in range(0, total, _CHUNK):
            chunk = items[chunk_start:chunk_start + _CHUNK]

            def _prog(done, ok_p, failed_p, base=chunk_start):
                emit("varredura", base + done, ok_p, failed_p)

            results = _probe_mains(chunk, probe, on_progress=_prog)

            # Confirmação rápida dentro da própria fatia: quem falhou
            # e ainda não estava caído é retestado segundos depois.
            to_confirm = [
                it for it in chunk
                if (results.get(it["id"]) or {}).get("status") != "ok"
                and (previous.get(str(it["id"])) or {}).get("status") != "down"
                and int((previous.get(str(it["id"])) or {}).get("fails") or 0) < 1]
            if to_confirm:
                emit("confirmacao", chunk_start + len(chunk), force=True)
                delay = CONFIRM_DELAY_S if confirm_delay is None else confirm_delay
                if delay:
                    (sleep or time.sleep)(delay)
                results.update(_probe_mains(to_confirm, probe))

            newly_down, recovered, down_items = [], [], []
            ok = suspect = 0
            for item in chunk:
                cid = str(item["id"])
                result = results.get(item["id"]) or {
                    "status": "erro", "detail": "sem resultado"}
                before = previous.get(cid) or {}
                if result["status"] == "ok":
                    ok += 1
                    channels.pop(cid, None)
                    if before.get("status") == "down":
                        recovered.append({"id": item["id"],
                                          "name": item.get("name", ""),
                                          "category": item.get("category") or ""})
                    continue
                fails = max(CONFIRMATIONS,
                            int(before.get("fails") or 0) + 1)
                sources = _sources(item)
                main_idx = _main_index(sources)
                main_url = sources[main_idx] if main_idx is not None else ""
                entry = {
                    "name": item.get("name", ""),
                    "category": item.get("category") or "Sem categoria",
                    "fails": fails,
                    "detail": result.get("detail") or result["status"],
                    "masked": mask_url(main_url),
                    "domain": host_of(main_url),
                    "all_offline": bool(before.get("all_offline")),
                    "sources_total": len([u for u in sources if u]),
                    "sources_alive": 0,
                    "last_checked_at": now.isoformat(),
                }
                if fails >= CONFIRMATIONS:
                    entry["status"] = "down"
                    entry["since"] = before.get("since") or now.isoformat()
                    down_items.append({"id": item["id"], **entry})
                    if before.get("status") != "down":
                        newly_down.append({"id": item["id"], **entry})
                else:
                    entry["status"] = "suspect"
                    entry["since"] = before.get("since") or now.isoformat()
                    suspect += 1
                channels[cid] = entry

            # Backups de todo canal caído da fatia: com a troca
            # ligada planeja a promoção; sem ela, separa "principal
            # caiu" de "todas as fontes offline".
            plans = []
            if down_items:
                emit("backups", chunk_start + len(chunk), force=True)
                plans, _no_backup, info = _plan_swaps(
                    [by_id[d["id"]] for d in down_items], probe)
                for d in down_items:
                    inf = info.get(d["id"]) or {}
                    entry = channels.get(str(d["id"]))
                    if entry is not None:
                        entry["sources_total"] = inf.get(
                            "sources_total", entry.get("sources_total") or 0)
                        entry["sources_alive"] = inf.get("alive_backups", 0)
                        entry["all_offline"] = bool(
                            entry["sources_total"] >= 1
                            and not inf.get("alive_backups"))
                        d.update({k: entry[k] for k in
                                  ("all_offline", "sources_total",
                                   "sources_alive")})
                for d in newly_down:
                    entry = channels.get(str(d["id"])) or {}
                    d.update({k: entry.get(k) for k in
                              ("all_offline", "sources_total",
                               "sources_alive")})

            swapped, swap_failed = [], []
            if auto_swap and down_items:
                applied, failed = _apply_swaps(target, plans)
                newly_ids = {d["id"] for d in newly_down}
                for plan in applied:
                    plan = {**plan, "newly_down": plan["id"] in newly_ids}
                    swapped.append(plan)
                    channels.pop(str(plan["id"]), None)
                swap_failed = failed
            swapped_ids = {p["id"] for p in swapped}
            still_down = [d for d in down_items
                          if d["id"] not in swapped_ids]
            newly_still_down = [d for d in newly_down
                                if d["id"] not in swapped_ids]
            newly_all_offline = [
                d for d in still_down if d.get("all_offline")
                and not (previous.get(str(d["id"])) or {}).get("all_offline")]
            regular_newly_down = [d for d in newly_still_down
                                  if not d.get("all_offline")]
            source_back = [
                d for d in still_down if not d.get("all_offline")
                and (previous.get(str(d["id"])) or {}).get("all_offline")]
            all_offline_now = [d for d in still_down
                               if d.get("all_offline")]

            alerts = []
            if swapped:
                text = swap_text(panel_code, swapped, now)
                sent = bool(enqueue and enqueue("channel_swap", text))
                alerts.append({
                    "kind": "swap", "at": now.isoformat(),
                    "channels": [p["name"] for p in swapped],
                    "details": [_detail(p, p["newly_down"])
                                for p in swapped],
                    "swaps": [{"id": p["id"], "name": p["name"],
                               "from_position": p["from_position"],
                               "to_position": p["to_position"],
                               "dead_to_position": p["dead_to_position"],
                               "total_links": p["total_links"],
                               "domain": p["domain"],
                               "new_domain": p["new_domain"],
                               "masked_dead": p["masked_dead"],
                               "masked_new": p["masked_new"]}
                              for p in swapped],
                    "sent_whatsapp": sent, "text": text})
            if newly_all_offline:
                text = all_offline_text(panel_code, newly_all_offline, now)
                sent = bool(enqueue and enqueue("channel_all_offline", text))
                newly_ids = {d["id"] for d in newly_down}
                alerts.append({
                    "kind": "all_offline", "at": now.isoformat(),
                    "channels": [c["name"] for c in newly_all_offline],
                    "details": [_detail(c, c["id"] in newly_ids)
                                for c in newly_all_offline],
                    "sent_whatsapp": sent, "text": text})
            if regular_newly_down:
                text = alert_text(panel_code, regular_newly_down, now,
                                  auto_swap=auto_swap)
                sent = bool(enqueue and enqueue("channel_alert", text))
                alerts.append({
                    "kind": "down", "at": now.isoformat(),
                    "channels": [c["name"] for c in regular_newly_down],
                    "details": [_detail(c, True)
                                for c in regular_newly_down],
                    "sent_whatsapp": sent, "text": text})
            if source_back:
                text = source_back_text(panel_code, source_back, now)
                sent = bool(enqueue and enqueue("channel_source_back", text))
                alerts.append({
                    "kind": "source_back", "at": now.isoformat(),
                    "channels": [c["name"] for c in source_back],
                    "details": [_detail(c, False) for c in source_back],
                    "sent_whatsapp": sent, "text": text})
            if recovered:
                text = recovered_text(panel_code, recovered, now)
                sent = bool(enqueue and enqueue("channel_recovered", text))
                alerts.append({
                    "kind": "recovered", "at": now.isoformat(),
                    "channels": [c["name"] for c in recovered],
                    "details": [_detail(c, False) for c in recovered],
                    "sent_whatsapp": sent, "text": text})

            agg["ok"] += ok
            agg["suspect"] += suspect
            agg["newly_down"] += [c["name"] for c in newly_down]
            agg["recovered"] += [c["name"] for c in recovered]
            agg["swapped"] += [p["name"] for p in swapped]
            agg["swap_failed"] += [p["name"] for p in swap_failed]
            agg["all_offline"] += [c["name"] for c in all_offline_now]
            agg["source_back"] += [c["name"] for c in source_back]
            agg["alerts"] += len(alerts)
            # Qualidade das fontes: agregado leve por domínio desta
            # fatia (verificações ok/total = base da disponibilidade,
            # quedas novas, canais atendidos). Só domínio, nunca o
            # link. Falha aqui nunca quebra o ciclo do monitor.
            try:
                per_domain = {}
                newly_ids = {d["id"] for d in newly_down}
                all_off_ids = {d["id"] for d in newly_all_offline}
                for item in chunk:
                    sources = _sources(item)
                    idx = _main_index(sources)
                    main_url = sources[idx] if idx is not None else ""
                    domain = host_of(main_url) or "sem domínio"
                    dom = per_domain.setdefault(domain, {
                        "checks": 0, "ok": 0, "channels": 0,
                        "falls": 0, "affected_ids": [],
                        "all_offline": 0, "swaps": 0})
                    dom["checks"] += 1
                    dom["channels"] += 1
                    if (results.get(item["id"]) or {}).get("status") == "ok":
                        dom["ok"] += 1
                    if item["id"] in newly_ids:
                        dom["falls"] += 1
                        dom["affected_ids"].append(item["id"])
                    if item["id"] in all_off_ids:
                        dom["all_offline"] += 1
                for plan in swapped:
                    domain = plan.get("domain") or "sem domínio"
                    if domain in per_domain:
                        per_domain[domain]["swaps"] += 1
                source_quality.record_cycle(
                    getattr(db, "panel_id", None), per_domain, now=now)
            except Exception:
                pass
            # Fatia pronta: histórico e estado já valem na tela,
            # mesmo com o resto do ciclo ainda varrendo.
            state["channels"] = channels
            state["history"] = (state.get("history") or []) + alerts
            done_base = chunk_start + len(chunk)
            emit("varredura", done_base, force=True)
    except Exception:
        state["progress"] = {**(state.get("progress") or {}),
                             "running": False, "phase": "erro",
                             "updated_at": datetime.now(TZ).isoformat()}
        try:
            _save_state(db, state)
        except Exception:
            pass
        raise

    down = sum(1 for c in channels.values() if c.get("status") == "down")
    summary = {
        "at": now.isoformat(),
        "total": total, "total_all": total_all, "scope": scope_info,
        "ok": agg["ok"], "suspect": agg["suspect"],
        "down": down,
        "newly_down": agg["newly_down"],
        "recovered": agg["recovered"],
        "swapped": agg["swapped"],
        "swap_failed": agg["swap_failed"],
        "all_offline": agg["all_offline"],
        "source_back": agg["source_back"],
        "interval_min": cfg["interval_min"],
        "auto_swap": auto_swap,
        "alerts": agg["alerts"],
        "duration_s": round(time.monotonic() - started, 1),
    }
    state["channels"] = channels
    state["last_run_at"] = now.isoformat()
    state["last_summary"] = summary
    state["last_error"] = None
    emit("concluido", total, force=True)
    _save_state(db, state)
    db.log(f"Monitor de canais: {total} de {total_all} canais "
           f"({'assistidos/online' if cfg['scope'] != 'todos' else 'todos'}), "
           f"{agg['ok']} OK, "
           f"{agg['suspect']} suspeito(s), {down} caído(s)"
           + (f", {len(agg['newly_down'])} caíram agora"
              if agg["newly_down"] else "")
           + (f", {len(agg['all_offline'])} com todas as fontes offline"
              if agg["all_offline"] else "")
           + (f", {len(agg['swapped'])} trocaram para o backup"
              if agg["swapped"] else "")
           + (f", {len(agg['swap_failed'])} troca(s) não aplicada(s)"
              if agg["swap_failed"] else "")
           + (f", {len(agg['recovered'])} voltaram"
              if agg["recovered"] else "")
           + (f" em {summary['duration_s']}s.")
           + ("" if auto_swap else " Troca automática desligada."))
    return summary


# ------------------------------------------------------------------ métricas
STATS_PERIODS = (7, 30)


def stats(db, days=30, now=None):
    """Quedas por DNS/fornecedor e ranking de canais que mais
    caíram, a partir do histórico registrado (quedas confirmadas e
    trocas). Só domínio, nunca link com credencial."""
    if days not in STATS_PERIODS:
        days = 30
    now = now or datetime.now(TZ)
    since = now - timedelta(days=days)
    state = load_state(db)
    by_domain = {}
    by_channel = {}
    total_falls = total_swaps = total_all_offline = 0
    for entry in state.get("history") or []:
        if entry.get("kind") not in ("down", "swap", "all_offline"):
            continue
        try:
            at = datetime.fromisoformat(entry.get("at") or "")
        except Exception:
            continue
        if at.tzinfo is None:
            at = at.replace(tzinfo=TZ)
        if at < since:
            continue
        for detail in entry.get("details") or []:
            domain = (detail.get("domain") or "").strip() or "sem domínio"
            is_swap = entry["kind"] == "swap"
            is_all_offline = entry["kind"] == "all_offline"
            # Queda conta uma vez: na queda nova. Transição para
            # todas-offline depois não recounta a queda, só o caso.
            is_fall = bool(detail.get("newly_down")) or (
                entry["kind"] == "down" and "newly_down" not in detail)
            dom = by_domain.setdefault(
                domain, {"domain": domain, "falls": 0, "swaps": 0,
                         "all_offline": 0, "channels": set()})
            key = detail.get("id") or detail.get("name") or ""
            chan = by_channel.setdefault(
                key, {"id": detail.get("id"), "name": detail.get("name", ""),
                      "domain": domain, "falls": 0, "swaps": 0,
                      "all_offline": 0, "last_at": entry["at"]})
            if is_fall:
                total_falls += 1
                dom["falls"] += 1
                chan["falls"] += 1
            if is_swap:
                total_swaps += 1
                dom["swaps"] += 1
                chan["swaps"] += 1
            if is_all_offline:
                total_all_offline += 1
                dom["all_offline"] += 1
                chan["all_offline"] += 1
            dom["channels"].add(key)
            chan["domain"] = domain
            chan["last_at"] = entry["at"]
    domains = sorted(
        ({**d, "channels": len(d["channels"])} for d in by_domain.values()),
        key=lambda d: (-d["falls"], -d["swaps"], d["domain"]))
    if len(domains) > 8:
        rest = domains[8:]
        domains = domains[:8] + [{
            "domain": "Outros", "falls": sum(d["falls"] for d in rest),
            "swaps": sum(d["swaps"] for d in rest),
            "all_offline": sum(d["all_offline"] for d in rest),
            "channels": sum(d["channels"] for d in rest)}]
    ranking = sorted(
        by_channel.values(),
        key=lambda c: (-c["falls"], -c["swaps"], c["name"].lower()))[:10]
    return {"days": days, "total_falls": total_falls,
            "total_swaps": total_swaps,
            "total_all_offline": total_all_offline,
            "by_domain": domains,
            "ranking": ranking}


def status(db, days=30):
    """Foto do monitor para a tela: config, última verificação,
    canais caídos/suspeitos agora, histórico e métricas do período."""
    cfg = load_config(db)
    state = load_state(db)
    channels = state.get("channels") or {}
    down = [{"id": cid, **c} for cid, c in channels.items()
            if c.get("status") == "down"]
    suspect = [{"id": cid, **c} for cid, c in channels.items()
               if c.get("status") == "suspect"]
    down.sort(key=lambda c: (c.get("since") or "", c["name"].lower()))
    suspect.sort(key=lambda c: c["name"].lower())
    return {
        "config": cfg,
        "scopes": list(SCOPES),
        "scope": state.get("scope"),
        "intervals": list(INTERVALS),
        "confirm_delay_s": CONFIRM_DELAY_S,
        "last_run_at": state.get("last_run_at"),
        "progress": state.get("progress"),
        "last_summary": state.get("last_summary"),
        "last_error": state.get("last_error"),
        "down": down,
        "suspect": suspect,
        "history": list(reversed(state.get("history") or []))[:50],
        "stats": stats(db, days=days),
    }
