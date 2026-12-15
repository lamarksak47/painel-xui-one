"""Ferramenta Organizar buquês do XUI One.

No XUI, o vínculo canal↔buquê é a lista JSON ordenada
`bouquets.bouquet_channels` (ids de streams type=1, na ordem que o
cliente final vê no aplicativo) — não há tabela de relação. Mover
um canal de buquê é tirar o id da lista do buquê de origem e
acrescentar no FIM da lista do buquê de destino, sem bagunçar a
ordem de quem já está lá. ID, link, nome, categoria e opções de
servidor nunca são tocados; nenhum canal é recriado nem apagado.

Modos: "move" (sai da origem e entra no destino — o caso do canal
adulto no meio dos normais) e "add" (só entra no destino e continua
na origem). Origem "Todos os canais" (source_id=0) com "move"
significa sair de todos os outros buquês e ficar só no destino.
Canal que já está exatamente como ficaria é pulado e contado;
id repetido antigo na lista é limpo ao mover aquele canal.
"""
import json
import time
from collections import Counter, defaultdict

from .move_channels import clean_selection, parse_category_ids

_BATCH = 500
MODES = ("move", "add")


def _as_int(value):
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _parse_order(raw):
    try:
        data = json.loads(raw or "[]")
    except Exception:
        return []
    return data if isinstance(data, list) else []


def _snapshot(target):
    """Foto de leitura: buquês com a ordem, categorias de canais e
    canais. Em teste, um alvo falso expõe bouquet_snapshot()."""
    if getattr(target, "kind", "") != "xui":
        snap = getattr(target, "bouquet_snapshot", None)
        if callable(snap):
            return snap()
        raise ValueError("Conecte o painel ao XUI One para "
                         "organizar buquês.")
    from .xui import connect
    conn = connect(target.cfg, target.password)
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT id, bouquet_name, bouquet_channels"
                        " FROM bouquets ORDER BY id")
            bouquets = cur.fetchall()
            cur.execute("SELECT id, category_name, cat_order, is_adult"
                        " FROM streams_categories"
                        " WHERE category_type='live'"
                        " ORDER BY cat_order, id")
            categories = cur.fetchall()
            cur.execute("SELECT id, stream_display_name AS name,"
                        " category_id FROM streams WHERE type=1"
                        " ORDER BY stream_display_name, id")
            channels = cur.fetchall()
        return {"bouquets": bouquets, "categories": categories,
                "channels": channels}
    finally:
        conn.close()


def _prepare(snapshot):
    cat_ids = {int(c["id"]) for c in snapshot["categories"]}
    channels = {}
    for row in snapshot["channels"]:
        cats = [c for c in parse_category_ids(row.get("category_id"))
                if c in cat_ids]
        channels[int(row["id"])] = {
            "id": int(row["id"]),
            "name": row.get("name") or f"Canal {row['id']}",
            "category_ids": cats or [0],
            "bouquet_ids": [],
        }
    categories = [{
        "id": int(c["id"]),
        "name": c.get("category_name") or c.get("name")
                or f"Categoria {c['id']}",
        "is_adult": bool(c.get("is_adult")),
    } for c in snapshot["categories"]]
    bouquets = []
    for b in snapshot["bouquets"]:
        order = _parse_order(b.get("bouquet_channels"))
        bouquets.append({
            "id": int(b["id"]),
            "name": b.get("bouquet_name") or b.get("name")
                    or f"Buquê {b['id']}",
            "order": order,
        })
    for bouquet in bouquets:
        seen = set()
        for raw in bouquet["order"]:
            cid = _as_int(raw)
            if cid in channels and cid not in seen:
                seen.add(cid)
                channels[cid]["bouquet_ids"].append(bouquet["id"])
    return bouquets, categories, channels


def bouquet_overview(target):
    """Buquês com contagem, categorias e canais (com os buquês de
    cada um) para a tela montar origem/seleção/destino. Somente
    leitura; nenhum link de fonte é lido."""
    bouquets, categories, channels = _prepare(_snapshot(target))
    counts = Counter()
    for channel in channels.values():
        for bid in channel["bouquet_ids"]:
            counts[bid] += 1
    by_category = defaultdict(int)
    for channel in channels.values():
        for cat_id in channel["category_ids"]:
            by_category[cat_id] += 1
    cats = [{**c, "count": by_category.get(c["id"], 0)}
            for c in categories if by_category.get(c["id"])]
    if by_category.get(0):
        cats.append({"id": 0, "name": "Sem categoria",
                     "is_adult": False, "count": by_category[0]})
    return {
        "bouquets": [{"id": b["id"], "name": b["name"],
                      "count": counts.get(b["id"], 0)}
                     for b in bouquets],
        "categories": cats,
        "channels": [channels[cid] for cid in channels],
        "total_channels": len(channels),
    }


def _validate(bouquets, source_id, destination_id, mode):
    mode = str(mode or "move").strip().lower()
    if mode not in MODES:
        raise ValueError("Escolha o modo: mover ou só adicionar.")
    try:
        source_id = int(source_id or 0)
        destination_id = int(destination_id or 0)
    except (TypeError, ValueError):
        raise ValueError("Buquê inválido. Recarregue a tela.")
    known = {b["id"]: b for b in bouquets}
    if destination_id not in known:
        raise ValueError("Escolha o buquê de destino.")
    if source_id and source_id not in known:
        raise ValueError("Buquê de origem não encontrado no XUI. "
                         "Recarregue a tela.")
    if source_id and source_id == destination_id:
        raise ValueError("O buquê de destino precisa ser diferente "
                         "do buquê de origem.")
    return source_id, destination_id, mode, known


def _selected(channels, selection, source_id):
    """Selecionados dentro do escopo da origem (buquê escolhido ou
    todos os canais), na ordem da foto de leitura."""
    selected_cats = set(selection["category_ids"])
    selected_ids = set(selection["channel_ids"])
    excluded = set(selection["excluded_channel_ids"])
    out = []
    for channel in channels.values():
        if source_id and source_id not in channel["bouquet_ids"]:
            continue
        chosen = (selection["all"]
                  or channel["id"] in selected_ids
                  or bool(selected_cats & set(channel["category_ids"])))
        if chosen and channel["id"] not in excluded:
            out.append(channel)
    return out


def _channel_plan(channel, source_id, destination_id, mode):
    """(muda?, já está no destino?, buquês de onde sai)."""
    current = set(channel["bouquet_ids"])
    in_dest = destination_id in current
    if mode == "add":
        return (not in_dest), in_dest, []
    if source_id:
        removes = [source_id] if source_id in current else []
    else:
        removes = sorted(current - {destination_id})
    return bool(removes) or not in_dest, in_dest, removes


def _plan(selected, source_id, destination_id, mode):
    to_change = already = 0
    removed_from = Counter()
    for channel in selected:
        changes, in_dest, removes = _channel_plan(
            channel, source_id, destination_id, mode)
        if changes:
            to_change += 1
        if in_dest:
            already += 1
        for bid in removes:
            removed_from[bid] += 1
    return to_change, already, removed_from


def bouquet_preview(target, selection, source_id, destination_id,
                    mode="move"):
    """Prévia sem alterar nada: quantos mudam, de onde para onde,
    quantos já estão no destino e quantos ficam como estão."""
    selection = clean_selection(selection)
    bouquets, categories, channels = _prepare(_snapshot(target))
    source_id, destination_id, mode, known = _validate(
        bouquets, source_id, destination_id, mode)
    selected = _selected(channels, selection, source_id)
    if not selected:
        raise ValueError("Selecione pelo menos um canal, uma categoria "
                         "ou tudo para organizar.")
    to_change, already, removed_from = _plan(
        selected, source_id, destination_id, mode)
    cat_names = {c["id"]: c["name"] for c in categories}
    cat_names[0] = "Sem categoria"
    by_category = Counter(c["category_ids"][0] for c in selected)
    return {
        "total_selected": len(selected),
        "to_change": to_change,
        "already_in_destination": already,
        "unchanged": len(selected) - to_change,
        "mode": mode,
        "source": ({"id": source_id, "name": known[source_id]["name"]}
                   if source_id else
                   {"id": 0, "name": "Todos os canais"}),
        "destination": {"id": destination_id,
                        "name": known[destination_id]["name"]},
        "removed_from": [
            {"id": bid, "name": known[bid]["name"],
             "count": removed_from[bid]}
            for bid in sorted(removed_from)],
        "categories": [{"id": cid, "name": cat_names.get(cid, str(cid)),
                        "count": by_category[cid]}
                       for cid in sorted(by_category)],
        "examples": [c["name"] for c in selected[:20]],
        "warning": ("Origem “Todos os canais” no modo Mover: os "
                    "canais selecionados saem de todos os outros "
                    "buquês e ficam só no buquê de destino."
                    if mode == "move" and not source_id else None),
    }


def _apply_lists(target, lists):
    """Grava as listas JSON dos buquês afetados numa transação.
    Em teste, o alvo falso expõe apply_bouquet_lists()."""
    if getattr(target, "kind", "") != "xui":
        apply_fn = getattr(target, "apply_bouquet_lists", None)
        if not callable(apply_fn):
            raise ValueError("Conecte o painel ao XUI One para "
                             "organizar buquês.")
        apply_fn({int(k): list(v) for k, v in lists.items()})
        return
    from .xui import connect
    conn = connect(target.cfg, target.password)
    try:
        with conn.cursor() as cur:
            for bouquet_id, order in lists.items():
                cur.execute(
                    "UPDATE bouquets SET bouquet_channels=%s"
                    " WHERE id=%s",
                    (json.dumps(order), int(bouquet_id)))
        conn.commit()
    except Exception:
        try:
            conn.rollback()
        except Exception:
            pass
        raise
    finally:
        conn.close()


def _batch_lists(bouquets, batch, source_id, destination_id, mode):
    """Listas novas dos buquês afetados por um lote, a partir da
    foto relida: removidos saem (todas as ocorrências), quem entra
    vai para o fim do destino na ordem do lote, preservando o tipo
    (texto/número) que o destino já usa."""
    orders = {b["id"]: list(b["order"]) for b in bouquets}
    dest_order = orders[destination_id]
    dest_ids = {_as_int(r) for r in dest_order}
    as_str = any(isinstance(r, str) for r in dest_order)
    affected = set()
    changed = skipped = added = removed = 0
    changed_names = []
    for channel in batch:
        current = set(channel["bouquet_ids"])
        changes, in_dest, removes = _channel_plan(
            channel, source_id, destination_id, mode)
        if not changes:
            skipped += 1
            continue
        changed += 1
        changed_names.append(channel["name"])
        for bid in removes:
            before = len(orders[bid])
            orders[bid] = [r for r in orders[bid]
                           if _as_int(r) != channel["id"]]
            removed += 1 if len(orders[bid]) < before else 0
            affected.add(bid)
        if not in_dest and channel["id"] not in dest_ids:
            dest_order.append(str(channel["id"]) if as_str
                              else channel["id"])
            dest_ids.add(channel["id"])
            added += 1
            affected.add(destination_id)
    lists = {bid: orders[bid] for bid in affected}
    counts = {"changed": changed, "skipped": skipped,
              "added": added, "removed": removed,
              "changed_names": changed_names}
    return lists, counts


def _report(source_name, destination_name, mode, total, changed,
            skipped, added, removed, categories, names, status):
    verb = "movidos" if mode == "move" else "adicionados"
    lines = [f"Organizar buquês — {source_name} → {destination_name}"
             f" ({'mover' if mode == 'move' else 'só adicionar'})",
             f"Canais selecionados: {total}",
             f"Canais {verb}: {changed}"
             + (" (abortado no meio)" if status == "aborted" else ""),
             f"Já estavam como ficariam (pulados): {skipped}",
             f"Entraram no buquê de destino: {added} · "
             f"saíram de outro buquê: {removed}",
             "",
             "Categorias: " + (", ".join(
                 f"{c['name']} ({c['count']})" for c in categories)
                 or "—"),
             "",
             f"Canais alterados ({len(names)}):"]
    lines += [f"- {name}" for name in names] or ["- nenhum"]
    return "\n".join(lines)


def run_bouquet_organize(db, target, selection, source_id,
                         destination_id, mode, job_id):
    """Aplica em lotes de 500 com respiro, relendo a foto a cada
    lote (não sobrescreve mudança feita no meio) e salvando o
    progresso no job para a tela acompanhar."""
    from .sync import ABORT_REQUESTS
    selection = clean_selection(selection)
    bouquets, categories, channels = _prepare(_snapshot(target))
    source_id, destination_id, mode, known = _validate(
        bouquets, source_id, destination_id, mode)
    selected = _selected(channels, selection, source_id)
    if not selected:
        raise ValueError("Selecione pelo menos um canal, uma categoria "
                         "ou tudo para organizar.")
    source_name = (known[source_id]["name"] if source_id
                   else "Todos os canais")
    destination_name = known[destination_id]["name"]
    cat_names = {c["id"]: c["name"] for c in categories}
    cat_names[0] = "Sem categoria"
    by_category = Counter(c["category_ids"][0] for c in selected)
    cats = [{"id": cid, "name": cat_names.get(cid, str(cid)),
             "count": by_category[cid]} for cid in sorted(by_category)]
    totals = {"processed": 0, "changed": 0, "skipped": 0,
              "added": 0, "removed": 0}
    changed_names = []

    def summary(status, error=None):
        return {
            "tool": "bouquet_organize", "job_id": job_id,
            "kind": "bouquet-organize", "status": status,
            "total": len(selected), **totals,
            "mode": mode,
            "source": {"id": source_id, "name": source_name},
            "destination": {"id": destination_id,
                            "name": destination_name},
            "categories": cats,
            "log": [], "details": [error] if error else [],
            "report_text": _report(
                source_name, destination_name, mode, len(selected),
                totals["changed"], totals["skipped"], totals["added"],
                totals["removed"], cats, changed_names, status),
            # compatibilidade com a tela de Relatório
            "bouquet": destination_name,
            "m3u_qty": len(selected),
            "target_qty_before": len(selected),
            "inserted": totals["added"],
            "updated": totals["changed"],
            "skipped": totals["skipped"],
        }

    def save(status="running", error=None):
        db.save_job(job_id, "bouquet-organize", destination_name,
                    status, summary(status, error))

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
            # Relê a foto do lote: canal que mudou de buquê no meio
            # do caminho é avaliado pelo estado atual, não pelo
            # estado de quando a tela carregou.
            fresh_bouquets, _cats, fresh_channels = _prepare(
                _snapshot(target))
            fresh_batch = [fresh_channels[c["id"]] for c in batch
                           if c["id"] in fresh_channels]
            lists, counts = _batch_lists(
                fresh_bouquets, fresh_batch, source_id,
                destination_id, mode)
            if lists:
                _apply_lists(target, lists)
            for key in ("changed", "skipped", "added", "removed"):
                totals[key] += counts[key]
            totals["processed"] += len(batch)
            changed_names.extend(counts["changed_names"])
            save()
            time.sleep(0.05)  # respiro para o banco do cliente
    except Exception as exc:  # noqa: BLE001
        status = "error"
        error = f"Erro ao organizar buquês: {exc}"
    save(status, error)
    db.log(f"Organizar buquês {source_name} → {destination_name} "
           f"({'mover' if mode == 'move' else 'só adicionar'}): "
           f"{totals['changed']} canais alterados, "
           f"{totals['skipped']} já estavam como ficariam, "
           f"{totals['added']} entraram no destino, "
           f"{totals['removed']} saíram de outro buquê, "
           f"de {len(selected)} selecionados"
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
