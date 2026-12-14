"""Ferramenta Mover canais do XUI One.

No XUI, quem decide em qual servidor (principal, load balancer,
proxy) o canal roda é a tabela `streams_servers`: uma linha de
vínculo por canal/servidor. Pela interface web do XUI, mudar mais
de mil canais de servidor trava a tela; aqui a mudança é feita
direto no banco, em lotes com respiro, com prévia e confirmação.

Regra do destino: mover deixa o canal rodando EXATAMENTE nos
servidores de destino escolhidos (um ou vários). Vínculo em
servidor fora do destino sai, vínculo que falta no destino entra
clonando o vínculo atual do canal — preservando `on_demand` e os
demais campos, só zerando o estado de execução (pid, status etc.).
Canal já exatamente no destino é pulado e contado. Canal sem
nenhum vínculo ganha vínculo no destino nascendo ON DEMAND.
Link, nome, categoria e buquê do canal nunca são tocados.
"""
import re
import time
from collections import Counter, defaultdict

_BATCH = 500
# Campos de execução do vínculo: nascem zerados no vínculo novo,
# porque descrevem o processo rodando no servidor antigo.
_RUNTIME_FIELDS = ("pid", "monitor_pid", "aes_pid", "delay_pid",
                   "stream_started", "stream_info", "bitrate",
                   "progress_info", "cc_info")

# Opções avançadas da aba Advanced/Servers do XUI que o cliente pode
# ligar/desligar em massa junto com o mover. Cada opção aponta para
# colunas candidatas (tabela, coluna); a coluna real é confirmada
# com SHOW COLUMNS no XUI conectado e opção sem coluna equivalente
# fica fora (nunca inventamos campo).
CHANNEL_OPTIONS = [
    {"key": "generate_pts", "label": "Generate PTS",
     "candidates": [("streams", "gen_timestamps"),
                    ("streams", "generate_pts")]},
    {"key": "native_frames", "label": "Native Frames",
     "candidates": [("streams", "read_native")]},
    {"key": "stream_all_codecs", "label": "Stream All Codecs",
     "candidates": [("streams", "stream_all")]},
    {"key": "allow_recording", "label": "Allow Recording",
     "candidates": [("streams", "allow_record"),
                    ("streams", "allow_recording")]},
    {"key": "output_rtmp", "label": "Output RTMP",
     "candidates": [("streams", "rtmp_output"),
                    ("streams", "output_rtmp")]},
    {"key": "direct_source", "label": "Direct Source",
     "candidates": [("streams", "direct_source")]},
    {"key": "on_demand", "label": "ON DEMAND",
     "candidates": [("streams_servers", "on_demand")]},
]
# Restart on Edit não é coluna no XUI (verificado somente leitura em
# 2026-12-14: streams/streams_servers não têm restart_on_edit, e as
# tabelas queue/signals estavam vazias, sem tipo conhecido). É uma
# AÇÃO ao terminar de aplicar: encerrar o processo (pid) do canal no
# servidor de destino via SSH, para o monitor do XUI subir o canal
# de novo já com as opções novas. Sem SSH configurado no painel, o
# restart não é executado e o relatório diz isso, sem fingir.
RESTART_OPTION = {"key": "restart_on_edit", "label": "Restart on Edit"}


def clean_options(options):
    """Normaliza as opções: chave -> 1 (ligar), 0 (desligar) ou
    ausente (manter como está)."""
    out = {}
    known = {o["key"] for o in CHANNEL_OPTIONS} | {"restart_on_edit"}
    for key, value in (options or {}).items():
        if key not in known:
            continue
        if value in (1, True, "1", "on", "ligar"):
            out[key] = 1
        elif value in (0, False, "0", "off", "desligar"):
            out[key] = 0
        # qualquer outro valor ("keep", None, "") = manter
    # Direct Source joga o canal direto e desativa todas as outras
    # funções: com ele ligado, nenhuma outra opção é aplicada,
    # mesmo se vier no pedido.
    if out.get("direct_source") == 1:
        # Direct não tem processo no servidor para restartar:
        # restart entra na mesma regra das outras opções.
        out = {"direct_source": 1}
    if out.get("on_demand") == 1:
        # Canal ON DEMAND só roda quando o cliente clica; não há
        # processo para restartar. Restart é para ON DEMAND desligado.
        out.pop("restart_on_edit", None)
    return out


def resolve_options(snapshot, options):
    """Casa cada opção pedida com a coluna real do XUI conectado.
    Retorna (resolvidas, indisponíveis)."""
    stream_cols = set(snapshot.get("stream_columns") or [])
    link_cols = set(snapshot.get("link_columns") or [])
    # Alvo falso (teste) sem lista de colunas: assume a primeira
    # candidata de cada opção.
    assume = not stream_cols
    resolved, unavailable = [], []
    labels = {o["key"]: o["label"] for o in CHANNEL_OPTIONS}
    for option in CHANNEL_OPTIONS:
        key = option["key"]
        if key not in options:
            continue  # restart_on_edit é ação, não coluna
        found = None
        for table, column in option["candidates"]:
            cols = stream_cols if table == "streams" else link_cols
            if assume or column in cols:
                found = {"key": key, "label": option["label"],
                         "value": options[key], "table": table,
                         "column": column}
                break
        if found:
            resolved.append(found)
        else:
            unavailable.append({"key": key, "label": labels[key],
                                "value": options[key]})
    return resolved, unavailable


def available_options(snapshot):
    """Opções que este XUI realmente tem, para a tela montar os
    interruptores."""
    resolved, _ = resolve_options(
        snapshot, {o["key"]: 1 for o in CHANNEL_OPTIONS})
    # Restart on Edit sempre visível: é ação nossa, não depende de
    # coluna existir no XUI conectado.
    return ([{"key": r["key"], "label": r["label"]} for r in resolved]
            + [dict(RESTART_OPTION)])


# ------------------------------------------------------------------ seleção
def _clean_ids(values):
    out = []
    for value in values or []:
        try:
            ivalue = int(value)
        except (TypeError, ValueError):
            continue
        if ivalue not in out:
            out.append(ivalue)
    return out


def clean_selection(selection):
    """Normaliza a seleção da tela: tudo, categorias inteiras,
    canais individuais e exclusões pontuais dentro de categoria/
    tudo (desmarcar um canal de uma categoria marcada)."""
    selection = selection or {}
    return {
        "all": bool(selection.get("all")),
        "category_ids": _clean_ids(selection.get("category_ids")),
        "channel_ids": _clean_ids(selection.get("channel_ids")),
        "excluded_channel_ids": _clean_ids(
            selection.get("excluded_channel_ids")),
    }


def clean_destination(destination_ids):
    ids = [i for i in _clean_ids(destination_ids) if i > 0]
    if not ids:
        raise ValueError("Escolha pelo menos um servidor de destino.")
    return ids


def parse_category_ids(value):
    """streams.category_id vem como '[414]', '414' ou '[1,2]'."""
    return [int(n) for n in re.findall(r"\d+", str(value or ""))]


# ------------------------------------------------------------------ leitura
def _snapshot(target):
    """Foto de leitura: servidores, categorias de canais, canais e
    vínculos. Em teste, um alvo falso expõe move_snapshot()."""
    if getattr(target, "kind", "") != "xui":
        snap = getattr(target, "move_snapshot", None)
        if callable(snap):
            return snap()
        raise ValueError("Conecte o painel ao XUI One para mover canais.")
    from .xui import connect
    conn = connect(target.cfg, target.password)
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT id, server_name, is_main, enabled"
                        " FROM servers ORDER BY is_main DESC, id")
            servers = [{
                "id": int(r["id"]),
                "name": r["server_name"] or f"Servidor {r['id']}",
                "is_main": bool(r["is_main"]),
                "enabled": (bool(r["enabled"])
                            if r["enabled"] is not None else True),
            } for r in cur.fetchall()]
            cur.execute("SELECT id, category_name, cat_order, is_adult"
                        " FROM streams_categories"
                        " WHERE category_type='live'"
                        " ORDER BY cat_order, id")
            categories = [{
                "id": int(r["id"]),
                "name": r["category_name"] or f"Categoria {r['id']}",
                "is_adult": bool(r["is_adult"]),
            } for r in cur.fetchall()]
            cur.execute("SELECT id, stream_display_name AS name,"
                        " category_id FROM streams WHERE type=1"
                        " ORDER BY stream_display_name, id")
            channels = cur.fetchall()
            cur.execute("SHOW COLUMNS FROM streams")
            stream_columns = [r["Field"] for r in cur.fetchall()]
            cur.execute("SHOW COLUMNS FROM streams_servers")
            link_columns = [r["Field"] for r in cur.fetchall()]
            wanted = [c for c in ("server_stream_id", "stream_id",
                                  "server_id", "on_demand")
                      if c in link_columns]
            cur.execute("SELECT " + ", ".join(f"`{c}`" for c in wanted)
                        + " FROM streams_servers")
            links = cur.fetchall()
        return {"servers": servers, "categories": categories,
                "channels": channels, "links": links,
                "link_columns": link_columns,
                "stream_columns": stream_columns}
    finally:
        conn.close()


def _prepare(snapshot):
    """Organiza a foto: canal -> categorias existentes (0 = sem
    categoria), canal -> servidores atuais."""
    cat_ids = {c["id"] for c in snapshot["categories"]}
    channels = []
    for row in snapshot["channels"]:
        cats = [c for c in parse_category_ids(row.get("category_id"))
                if c in cat_ids]
        channels.append({
            "id": int(row["id"]),
            "name": row.get("name") or f"Canal {row['id']}",
            "category_ids": cats or [0],
        })
    links_by_channel = defaultdict(list)
    for link in snapshot["links"]:
        try:
            links_by_channel[int(link["stream_id"])].append(link)
        except (TypeError, ValueError, KeyError):
            continue
    return channels, links_by_channel


def _server_names(snapshot):
    return {s["id"]: s["name"] for s in snapshot["servers"]}


def move_overview(target):
    """Categorias de canais com contagem e resumo de onde rodam
    hoje, servidores registrados e os canais (id, nome, categorias,
    servidores atuais) para a tela montar a seleção. Somente
    leitura; nenhum link de fonte é lido."""
    snapshot = _snapshot(target)
    channels, links_by_channel = _prepare(snapshot)
    names = _server_names(snapshot)
    by_category = defaultdict(list)
    for channel in channels:
        for cat_id in channel["category_ids"]:
            by_category[cat_id].append(channel)

    def summary(members):
        counts = Counter()
        without = 0
        for channel in members:
            server_ids = {int(l["server_id"])
                          for l in links_by_channel.get(channel["id"], [])
                          if l.get("server_id") is not None}
            if not server_ids:
                without += 1
            for server_id in server_ids:
                counts[server_id] += 1
        return ([{"server_id": sid,
                  "name": names.get(sid, f"Servidor {sid}"),
                  "count": counts[sid]}
                 for sid in sorted(counts)], without)

    categories = []
    for cat in snapshot["categories"]:
        members = by_category.get(cat["id"], [])
        servers, without = summary(members)
        categories.append({**cat, "count": len(members),
                           "servers": servers,
                           "without_server": without})
    if by_category.get(0):
        servers, without = summary(by_category[0])
        categories.append({"id": 0, "name": "Sem categoria",
                           "is_adult": False,
                           "count": len(by_category[0]),
                           "servers": servers,
                           "without_server": without})
    out_channels = []
    for channel in channels:
        server_ids = sorted({int(l["server_id"])
                             for l in links_by_channel.get(
                                 channel["id"], [])
                             if l.get("server_id") is not None})
        out_channels.append({**channel, "server_ids": server_ids})
    return {"servers": snapshot["servers"],
            "categories": categories,
            "channels": out_channels,
            "total_channels": len(channels),
            "options": available_options(snapshot)}


def _selected_channels(channels, selection):
    selected_cats = set(selection["category_ids"])
    selected_ids = set(selection["channel_ids"])
    excluded = set(selection["excluded_channel_ids"])
    out = []
    for channel in channels:
        chosen = (selection["all"]
                  or channel["id"] in selected_ids
                  or bool(selected_cats & set(channel["category_ids"])))
        if chosen and channel["id"] not in excluded:
            out.append(channel)
    return out


def _validate_destination(snapshot, destination_ids):
    destination = clean_destination(destination_ids)
    known = {s["id"] for s in snapshot["servers"]}
    missing = [i for i in destination if i not in known]
    if missing:
        raise ValueError("Servidor de destino não encontrado no XUI: "
                         + ", ".join(str(i) for i in missing))
    return destination


def _plan_counts(selected, links_by_channel, destination):
    dest = set(destination)
    exact = created = 0
    current = Counter()
    for channel in selected:
        server_ids = {int(l["server_id"])
                      for l in links_by_channel.get(channel["id"], [])
                      if l.get("server_id") is not None}
        if not server_ids:
            created += 1
        elif server_ids == dest:
            exact += 1
        for server_id in server_ids:
            current[server_id] += 1
    return exact, created, current


def move_preview(target, selection, destination_ids, options=None,
                 ssh_configured=False):
    """Prévia sem alterar nada: quantos canais, de quais categorias,
    para qual servidor, quantos já estão lá e quantos estão sem
    vínculo."""
    selection = clean_selection(selection)
    snapshot = _snapshot(target)
    destination = _validate_destination(snapshot, destination_ids)
    channels, links_by_channel = _prepare(snapshot)
    selected = _selected_channels(channels, selection)
    if not selected:
        raise ValueError("Selecione pelo menos um canal, uma categoria "
                         "ou tudo para mover.")
    names = _server_names(snapshot)
    cat_names = {c["id"]: c["name"] for c in snapshot["categories"]}
    cat_names[0] = "Sem categoria"
    by_category = Counter()
    for channel in selected:
        by_category[channel["category_ids"][0]] += 1
    exact, created, current = _plan_counts(
        selected, links_by_channel, destination)
    cleaned = clean_options(options)
    resolved, unavailable = resolve_options(snapshot, cleaned)
    restart_requested = cleaned.get("restart_on_edit") == 1
    return {
        "total_selected": len(selected),
        "destination": [{"id": i, "name": names.get(i, f"Servidor {i}")}
                        for i in destination],
        "already_there": exact,
        "to_move": len(selected) - exact,
        "without_link": created,
        "categories": [{"id": cid, "name": cat_names.get(cid, str(cid)),
                        "count": by_category[cid]}
                       for cid in sorted(by_category)],
        "current_servers": [
            {"server_id": sid, "name": names.get(sid, f"Servidor {sid}"),
             "count": current[sid]} for sid in sorted(current)],
        "examples": [c["name"] for c in selected[:20]],
        "options": resolved,
        "options_unavailable": unavailable,
        "restart": {
            "requested": restart_requested,
            "channels": len(selected) if restart_requested else 0,
            "destination": [names.get(i, f"Servidor {i}")
                            for i in destination],
            "ssh_configured": bool(ssh_configured),
            "will_restart": bool(restart_requested and ssh_configured),
            "warning": ("Restart on Edit precisa do acesso SSH "
                        "configurado na tela Conexão; sem ele, os "
                        "canais são movidos mas não restartados."
                        if restart_requested and not ssh_configured
                        else None),
        },
    }


# ------------------------------------------------------------------ mover
def _new_link_row(base, channel_id, server_id, columns,
                  force_on_demand=False):
    """Vínculo novo clonando o atual (preserva on_demand e demais
    campos), com o estado de execução zerado."""
    row = {c: (base or {}).get(c) for c in columns
           if c != "server_stream_id"}
    row["stream_id"] = channel_id
    if "server_id" in row:
        row["server_id"] = server_id
    if force_on_demand and "on_demand" in row:
        row["on_demand"] = 1
    for field in _RUNTIME_FIELDS:
        if field in row:
            row[field] = None
    if "stream_status" in row:
        row["stream_status"] = 0
    if "current_source" in row:
        row["current_source"] = 0
    if "ondemand_check" in row:
        row["ondemand_check"] = 0
    return row


def _batch_ops(selected, links_by_channel, destination, columns,
               templates):
    """Operações de um lote: o que sai, o que entra e os contadores.
    Canal já exatamente no destino não gera operação (pulado)."""
    dest = set(destination)
    ops = {"delete_keys": [], "delete_pairs": [], "insert_rows": []}
    moved = skipped = created = 0
    moved_names = []
    for channel in selected:
        links = links_by_channel.get(channel["id"], [])
        by_server = defaultdict(list)
        for link in links:
            if link.get("server_id") is not None:
                by_server[int(link["server_id"])].append(link)
        current = set(by_server)
        if current == dest and all(len(v) == 1
                                   for v in by_server.values()):
            skipped += 1
            continue
        moved += 1
        moved_names.append(channel["name"])
        if not links:
            created += 1
        for server_id, rows in by_server.items():
            if server_id not in dest:
                ops["delete_pairs"].append((channel["id"], server_id))
            elif len(rows) > 1:
                # Duplicado no destino: fica o primeiro vínculo.
                for extra in rows[1:]:
                    if extra.get("server_stream_id") is not None:
                        ops["delete_keys"].append(
                            extra["server_stream_id"])
        base = links[0] if links else None
        for server_id in destination:
            if server_id in current:
                continue
            row_base = base if base is not None else templates.get(server_id)
            ops["insert_rows"].append(_new_link_row(
                row_base, channel["id"], server_id, columns,
                force_on_demand=base is None))
    return ops, {"moved": moved, "skipped": skipped,
                 "created_link": created, "moved_names": moved_names,
                 "links_added": len(ops["insert_rows"]),
                 "links_removed": len(ops["delete_pairs"])
                 + len(ops["delete_keys"])}


def _apply_batch_xui(target, ops, columns, destination=()):
    """Aplica um lote numa transação: ou o lote inteiro entra, ou
    nada dele (falha no meio não deixa metade bagunçada)."""
    from .xui import connect
    conn = connect(target.cfg, target.password)
    try:
        with conn.cursor() as cur:
            if ops["delete_keys"]:
                ph = ",".join(["%s"] * len(ops["delete_keys"]))
                cur.execute("DELETE FROM streams_servers"
                            f" WHERE server_stream_id IN ({ph})",
                            ops["delete_keys"])
            for stream_id, server_id in ops["delete_pairs"]:
                cur.execute("DELETE FROM streams_servers"
                            " WHERE stream_id=%s AND server_id=%s",
                            (stream_id, server_id))
            insert_cols = [c for c in columns
                           if c != "server_stream_id"]
            if ops["insert_rows"] and insert_cols:
                cols_sql = ",".join(f"`{c}`" for c in insert_cols)
                ph = ",".join(["%s"] * len(insert_cols))
                cur.executemany(
                    f"INSERT INTO streams_servers({cols_sql})"
                    f" VALUES({ph})",
                    [[row.get(c) for c in insert_cols]
                     for row in ops["insert_rows"]])
            for upd in ops.get("option_updates", []):
                ids = upd["channel_ids"]
                if not ids:
                    continue
                ph = ",".join(["%s"] * len(ids))
                if upd["table"] == "streams":
                    cur.execute(
                        f"UPDATE streams SET `{upd['column']}`=%s"
                        f" WHERE id IN ({ph})",
                        [upd["value"], *ids])
                else:
                    dest = list(destination)
                    dph = ",".join(["%s"] * len(dest))
                    cur.execute(
                        f"UPDATE streams_servers"
                        f" SET `{upd['column']}`=%s"
                        f" WHERE stream_id IN ({ph})"
                        f" AND server_id IN ({dph})",
                        [upd["value"], *ids, *dest])
        conn.commit()
    except Exception:
        try:
            conn.rollback()
        except Exception:
            pass
        raise
    finally:
        conn.close()


def _full_link_rows(target, snapshot, selected, destination):
    """Linhas completas de vínculo dos canais selecionados e um
    modelo por servidor de destino (para clonar preservando os
    campos). A foto de leitura traz só o resumo."""
    if getattr(target, "kind", "") != "xui":
        links = snapshot["links"]
        templates = {}
        for link in links:
            sid = link.get("server_id")
            if sid in destination and sid not in templates:
                templates[sid] = link
        return links, templates
    from .xui import connect
    conn = connect(target.cfg, target.password)
    try:
        with conn.cursor() as cur:
            ids = [c["id"] for c in selected]
            links = []
            for i in range(0, len(ids), _BATCH):
                chunk = ids[i:i + _BATCH]
                ph = ",".join(["%s"] * len(chunk))
                cur.execute("SELECT * FROM streams_servers"
                            f" WHERE stream_id IN ({ph})", chunk)
                links.extend(cur.fetchall())
            templates = {}
            for server_id in destination:
                cur.execute("SELECT * FROM streams_servers"
                            " WHERE server_id=%s LIMIT 1", (server_id,))
                row = cur.fetchone()
                if row:
                    templates[server_id] = row
        return links, templates
    finally:
        conn.close()


def _report(destination_names, total, moved, skipped, created,
            links_added, links_removed, categories, moved_names,
            status, options=(), restart=None):
    lines = ["Mover canais — destino: "
             + ", ".join(destination_names),
             f"Canais selecionados: {total}",
             f"Movidos: {moved}"
             + (" (abortado no meio)" if status == "aborted" else ""),
             f"Já estavam no destino (pulados): {skipped}",
             f"Sem vínculo que ganharam vínculo no destino: {created}",
             f"Vínculos criados: {links_added} · "
             f"vínculos removidos: {links_removed}"]
    if options:
        lines.append("Opções aplicadas: " + ", ".join(
            f"{o['label']}={'ligado' if o['value'] else 'desligado'}"
            for o in options))
    if restart and restart.get("requested"):
        if restart.get("error"):
            lines.append("Restart on Edit: NÃO executado — "
                         + restart["error"])
        else:
            lines.append(
                f"Restart on Edit: {restart.get('restarted', 0)} "
                f"processo(s) encerrado(s) para o monitor do XUI "
                f"subir de novo, em "
                + (", ".join(restart.get("servers") or []) or "—")
                + f"; {restart.get('without_process', 0)} canal(is) "
                  f"sem processo rodando (nada a restartar)"
                + (f"; falhas: {restart['failures']}"
                   if restart.get("failures") else "") + ".")
    lines += [
             "",
             "Categorias: " + (", ".join(
                 f"{c['name']} ({c['count']})" for c in categories)
                 or "—"),
             "",
             f"Canais movidos ({len(moved_names)}):"]
    lines += [f"- {name}" for name in moved_names] or ["- nenhum"]
    return "\n".join(lines)


def _run_restart(target, snapshot, selected, destination, names,
                 restarter, ssh_configured, result):
    """Restart on Edit: encerra o processo (pid) de cada canal
    selecionado nos servidores de destino, via SSH (restarter),
    para o monitor do XUI subir o canal de novo. Sem SSH, registra
    o erro em vez de fingir que restartou."""
    if not ssh_configured:
        result["error"] = ("acesso SSH não configurado na tela "
                           "Conexão — canais movidos, mas não "
                           "restartados")
        return
    if restarter is None:
        result["error"] = ("não foi possível preparar o acesso SSH "
                           "— canais movidos, mas não restartados")
        return
    links, _templates = _full_link_rows(
        target, snapshot, selected, destination)
    dest = set(destination)
    pids_by_server = defaultdict(list)
    channels_with_pid = set()
    for link in links:
        try:
            sid = int(link["server_id"])
            cid = int(link["stream_id"])
            pid = int(link.get("pid") or 0)
        except (TypeError, ValueError, KeyError):
            continue
        if sid in dest and pid > 0:
            pids_by_server[sid].append(pid)
            channels_with_pid.add(cid)
    result["without_process"] = len(selected) - len(channels_with_pid)
    failures = []
    for server_id in destination:
        pids = sorted(set(pids_by_server.get(server_id, [])))
        if not pids:
            continue
        try:
            killed = restarter(server_id, pids)
            result["restarted"] += int(killed or 0)
            result["servers"].append(
                names.get(server_id, f"Servidor {server_id}"))
            if int(killed or 0) < len(pids):
                result["failures"] += len(pids) - int(killed or 0)
        except Exception as exc:  # noqa: BLE001
            result["failures"] += len(pids)
            failures.append(
                f"{names.get(server_id, server_id)}: {exc}")
    if failures:
        result["error"] = "; ".join(failures)


def run_move_channels(db, target, selection, destination_ids, job_id,
                      options=None, restarter=None,
                      ssh_configured=False):
    """Move os canais selecionados para o(s) servidor(es) de
    destino em lotes de 500 com respiro, progresso salvo no job
    (a tela acompanha e sobrevive a atualizar a página)."""
    from .sync import ABORT_REQUESTS
    selection = clean_selection(selection)
    snapshot = _snapshot(target)
    destination = _validate_destination(snapshot, destination_ids)
    channels, _ = _prepare(snapshot)
    selected = _selected_channels(channels, selection)
    if not selected:
        raise ValueError("Selecione pelo menos um canal, uma categoria "
                         "ou tudo para mover.")
    cleaned_options = clean_options(options)
    resolved_options, unavailable_options = resolve_options(
        snapshot, cleaned_options)
    restart_requested = cleaned_options.get("restart_on_edit") == 1
    restart_result = {"requested": restart_requested, "restarted": 0,
                      "without_process": 0, "failures": 0,
                      "servers": [], "error": None}
    names = _server_names(snapshot)
    destination_names = [names.get(i, f"Servidor {i}")
                         for i in destination]
    cat_names = {c["id"]: c["name"] for c in snapshot["categories"]}
    cat_names[0] = "Sem categoria"
    by_category = Counter(c["category_ids"][0] for c in selected)
    categories = [{"id": cid, "name": cat_names.get(cid, str(cid)),
                   "count": by_category[cid]}
                  for cid in sorted(by_category)]
    links, templates = _full_link_rows(
        target, snapshot, selected, destination)
    links_by_channel = defaultdict(list)
    for link in links:
        try:
            links_by_channel[int(link["stream_id"])].append(link)
        except (TypeError, ValueError, KeyError):
            continue
    columns = snapshot.get("link_columns") or sorted(
        {k for link in links for k in link})
    if "stream_id" not in columns:
        columns = ["stream_id", "server_id", "on_demand"]

    totals = {"processed": 0, "moved": 0, "skipped": 0,
              "created_link": 0, "links_added": 0, "links_removed": 0}
    moved_names = []

    def summary(status, error=None):
        return {
            "tool": "move_channels", "job_id": job_id,
            "kind": "move-channels", "status": status,
            "total": len(selected), **totals,
            "destination": [{"id": i, "name": n} for i, n in
                            zip(destination, destination_names)],
            "categories": categories,
            "options": resolved_options,
            "options_unavailable": unavailable_options,
            "restart": dict(restart_result),
            "log": [], "details": [error] if error else [],
            "report_text": _report(
                destination_names, len(selected), totals["moved"],
                totals["skipped"], totals["created_link"],
                totals["links_added"], totals["links_removed"],
                categories, moved_names, status, resolved_options,
                restart_result),
            # compatibilidade com a tela de Relatório
            "bouquet": "Mover canais",
            "m3u_qty": len(selected),
            "target_qty_before": len(selected),
            "inserted": totals["created_link"],
            "updated": totals["moved"], "skipped": totals["skipped"],
        }

    def save(status="running", error=None):
        db.save_job(job_id, "move-channels",
                    ", ".join(destination_names), status,
                    summary(status, error))

    def abort_requested():
        if job_id in ABORT_REQUESTS:
            return True
        checker = getattr(db, "abort_requested", None)
        return bool(checker and checker(job_id))

    save()
    status = "done"
    error = None
    try:
        for i in range(0, len(selected), _BATCH):
            if abort_requested():
                status = "aborted"
                break
            batch = selected[i:i + _BATCH]
            ops, counts = _batch_ops(batch, links_by_channel,
                                     destination, columns, templates)
            # Opções valem para todos os selecionados do lote,
            # inclusive quem já estava no destino.
            ops["option_updates"] = [
                {**o, "channel_ids": [c["id"] for c in batch],
                 "destination_ids": list(destination)}
                for o in resolved_options]
            if getattr(target, "kind", "") == "xui":
                _apply_batch_xui(target, ops, columns, destination)
            else:
                target.apply_move_ops(ops)
            for key in ("moved", "skipped", "created_link",
                        "links_added", "links_removed"):
                totals[key] += counts[key]
            totals["processed"] += len(batch)
            moved_names.extend(counts["moved_names"])
            save()
            time.sleep(0.05)  # respiro para o banco do cliente
    except Exception as exc:  # noqa: BLE001
        status = "error"
        error = f"Erro ao mover canais: {exc}"
    if restart_requested and status == "done":
        # Falha de restart não desfaz o mover; aparece no relatório.
        try:
            _run_restart(target, snapshot, selected, destination,
                         names, restarter, ssh_configured,
                         restart_result)
        except Exception as exc:  # noqa: BLE001
            restart_result["error"] = f"falha ao restartar: {exc}"
    elif restart_requested:
        restart_result["error"] = ("aplicação não terminou "
                                   f"({status}); restart não executado")
    save(status, error)
    db.log(f"Mover canais para {', '.join(destination_names)}: "
           f"{totals['moved']} movidos, {totals['skipped']} já estavam "
           f"no destino, {totals['created_link']} ganharam vínculo, "
           f"de {len(selected)} selecionados"
           + (". Opções: " + ", ".join(
               f"{o['label']}={'ligado' if o['value'] else 'desligado'}"
               for o in resolved_options) if resolved_options else "")
           + (f". Restart on Edit: {restart_result['restarted']} "
              f"processo(s) encerrado(s)"
              if restart_requested and not restart_result["error"]
              else (f". Restart on Edit não executado: "
                    f"{restart_result['error']}"
                    if restart_requested else ""))
           + (" (abortado)" if status == "aborted" else "")
           + (f". {error}" if error else "."),
           level="error" if error else "info", job_id=job_id)
    ABORT_REQUESTS.discard(job_id)
    clearer = getattr(db, "clear_abort", None)
    if clearer:
        try:
            clearer(job_id)
        except Exception:
            pass
    return summary(status, error)
