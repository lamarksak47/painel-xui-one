"""Ferramenta Organizar itens do XUI One (canais, filmes e séries).

No XUI, a ordem no aplicativo do cliente final é a ordem da lista
JSON do buquê para o tipo (`bouquet_channels`, `bouquet_movies` ou
`bouquet_series`), não o ID. A tela do XUI mostra todos os itens do
buquê de uma vez; aqui o cliente escolhe tipo + buquê + categoria e
organiza só aquele trecho.

Salvar relê a ordem atual do buquê e preenche as posições ocupadas
pelos itens da categoria com a ordem nova, na sequência. Itens de
outras categorias ficam exatamente onde estavam. ID, nome, link,
categoria e pertencimento ao buquê nunca são tocados; nenhum item
é recriado. A ordem anterior inteira é devolvida para o painel
guardar como backup, com desfazer por tipo/buquê/categoria.
"""
import json
import re
import unicodedata

from .move_channels import parse_category_ids

KINDS = {
    "channel": {"category_type": "live", "bouquet_column": "bouquet_channels",
                "singular": "canal", "plural": "canais"},
    "movie": {"category_type": "movie", "bouquet_column": "bouquet_movies",
              "singular": "filme", "plural": "filmes"},
    "series": {"category_type": "series", "bouquet_column": "bouquet_series",
               "singular": "série", "plural": "séries"},
}


def _kind_config(kind):
    try:
        return KINDS[kind or "channel"]
    except KeyError:
        raise ValueError("Tipo inválido (channel, movie ou series).")


def _norm(text):
    text = unicodedata.normalize("NFKD", str(text or ""))
    text = "".join(c for c in text if not unicodedata.combining(c))
    return text.lower().strip()


def natural_key(name):
    """Chave de ordem natural: número ordena numericamente (2 antes
    de 10) e palavra vem antes de número na mesma posição, para
    'Premiere Clube' ficar antes de 'Premiere 1'."""
    key = []
    for part in re.split(r"(\d+)", _norm(name)):
        if not part:
            continue
        if part.isdigit():
            key.append((1, int(part), ""))
        else:
            for word in part.split():
                key.append((0, 0, word))
    return key


def sort_natural(channels):
    return sorted(channels,
                  key=lambda c: (natural_key(c["name"]), c["id"]))


def _parse_order(raw):
    if isinstance(raw, list):
        return raw
    try:
        data = json.loads(raw or "[]")
    except Exception:
        return []
    return data if isinstance(data, list) else []


def _snapshot(target, kind="channel"):
    """Foto de leitura do tipo: buquês com a ordem, categorias e
    itens. Em teste, um alvo falso expõe organize_snapshot(kind)
    (a assinatura antiga sem tipo continua aceita para canais)."""
    cfg = _kind_config(kind)
    if getattr(target, "kind", "") != "xui":
        snap = getattr(target, "organize_snapshot", None)
        if callable(snap):
            try:
                return snap(kind or "channel")
            except TypeError:
                return snap()
        raise ValueError("Conecte o painel ao XUI One para "
                         "organizar itens.")
    from .xui import connect
    conn = connect(target.cfg, target.password)
    try:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT id, bouquet_name, " + cfg["bouquet_column"] +
                " AS bouquet_order FROM bouquets ORDER BY id")
            bouquets = cur.fetchall()
            cur.execute("SELECT id, category_name, cat_order, is_adult"
                        " FROM streams_categories"
                        " WHERE category_type=%s"
                        " ORDER BY cat_order, id",
                        (cfg["category_type"],))
            categories = cur.fetchall()
            if kind == "series":
                cur.execute("SELECT id, title AS name, category_id"
                            " FROM streams_series")
            else:
                stream_type = 1 if kind == "channel" else 2
                cur.execute("SELECT id, stream_display_name AS name,"
                            " category_id FROM streams WHERE type=%s",
                            (stream_type,))
            items = cur.fetchall()
        return {"bouquets": bouquets, "categories": categories,
                "items": items, "channels": items}
    finally:
        conn.close()


def _prepare(snapshot, kind="channel"):
    cat_ids = {int(c["id"]) for c in snapshot["categories"]}
    cfg = _kind_config(kind)
    channels = {}
    for row in snapshot.get("items") or snapshot.get("channels") or []:
        cats = [c for c in parse_category_ids(row.get("category_id"))
                if c in cat_ids]
        channels[int(row["id"])] = {
            "id": int(row["id"]),
            "name": row.get("name") or f"{cfg['singular'].capitalize()} {row['id']}",
            "category_ids": cats or [0],
        }
    categories = [{
        "id": int(c["id"]),
        "name": c.get("category_name") or c.get("name")
                or f"Categoria {c['id']}",
        "is_adult": bool(c.get("is_adult")),
    } for c in snapshot["categories"]]
    bouquets = []
    for b in snapshot["bouquets"]:
        order = _parse_order(b.get("bouquet_order")
                             or b.get(cfg["bouquet_column"])
                             or b.get("order"))
        bouquets.append({
            "id": int(b["id"]),
            "name": b.get("bouquet_name") or b.get("name")
                    or f"Buquê {b['id']}",
            "order": order,
        })
    return bouquets, categories, channels


def organize_overview(target, kind="channel"):
    """Buquês com a quantidade de itens do tipo em cada um. Somente
    leitura; nenhum link de fonte é lido."""
    _kind_config(kind)
    bouquets, categories, channels = _prepare(
        _snapshot(target, kind), kind)
    return {
        "kind": kind or "channel",
        "bouquets": [{"id": b["id"], "name": b["name"],
                      "count": len([i for i in b["order"]
                                    if _as_int(i) in channels])}
                     for b in bouquets],
        "categories": categories,
    }


def _as_int(value):
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _find_bouquet(bouquets, bouquet_id):
    for b in bouquets:
        if b["id"] == int(bouquet_id):
            return b
    raise ValueError("Buquê não encontrado no XUI. Recarregue a tela.")


def organize_channels_list(target, bouquet_id, category_id=None,
                           kind="channel"):
    """Categorias do tipo com contagem dentro do buquê e, se uma
    categoria for escolhida, os itens dela na ordem atual."""
    _kind_config(kind)
    bouquets, categories, channels = _prepare(
        _snapshot(target, kind), kind)
    bouquet = _find_bouquet(bouquets, bouquet_id)
    in_bouquet = []
    seen = set()
    for raw in bouquet["order"]:
        cid = _as_int(raw)
        if cid in channels and cid not in seen:
            seen.add(cid)
            in_bouquet.append(channels[cid])
    counts = {}
    for ch in in_bouquet:
        for cat_id in ch["category_ids"]:
            counts[cat_id] = counts.get(cat_id, 0) + 1
    cats = [{**c, "count": counts.get(c["id"], 0)}
            for c in categories if counts.get(c["id"])]
    if counts.get(0):
        cats.append({"id": 0, "name": "Sem categoria",
                     "is_adult": False, "count": counts[0]})
    out = {"kind": kind or "channel", "bouquet": {"id": bouquet["id"], "name": bouquet["name"],
                       "count": len(in_bouquet)},
           "categories": cats, "channels": [], "items": []}
    if category_id is not None:
        category_id = int(category_id)
        out["items"] = out["channels"] = [
            {"id": ch["id"], "name": ch["name"]}
            for ch in in_bouquet if category_id in ch["category_ids"]]
    return out


def _write_orders(target, orders, kind="channel"):
    """Grava uma ou mais ordens de buquê. No XUI real, todas as
    atualizações vão numa transação só: ou o destino e os outros
    buquês mudam juntos, ou nada muda."""
    cfg = _kind_config(kind)
    orders = [(int(bouquet_id), list(order))
              for bouquet_id, order in orders]
    if not orders:
        return
    if getattr(target, "kind", "") != "xui":
        apply_fn = getattr(target, "apply_bouquet_order", None)
        if not callable(apply_fn):
            raise ValueError("Conecte o painel ao XUI One para "
                             "organizar itens.")
        for bouquet_id, order in orders:
            try:
                apply_fn(bouquet_id, list(order), kind or "channel")
            except TypeError:
                apply_fn(bouquet_id, list(order))
        return
    from .xui import connect
    conn = connect(target.cfg, target.password)
    try:
        with conn.cursor() as cur:
            for bouquet_id, order in orders:
                cur.execute(
                    "UPDATE bouquets SET " + cfg["bouquet_column"] +
                    "=%s WHERE id=%s",
                    (json.dumps(order), bouquet_id))
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def _write_order(target, bouquet_id, order, kind="channel"):
    _write_orders(target, [(bouquet_id, order)], kind)


def organize_save(target, bouquet_id, category_id, ids,
                  kind="channel"):
    """Grava a ordem nova só do trecho da categoria.

    Relê a ordem atual antes de gravar: se os canais da categoria
    no buquê mudaram desde que a tela carregou, recusa e pede para
    recarregar, sem sobrescrever nada. Devolve a ordem anterior
    inteira para backup/desfazer."""
    cfg = _kind_config(kind)
    ids = [int(i) for i in ids or []]
    if len(ids) != len(set(ids)):
        raise ValueError(
            f"A lista tem {cfg['singular']} repetido. "
            "Recarregue a tela.")
    bouquets, _categories, channels = _prepare(
        _snapshot(target, kind), kind)
    bouquet = _find_bouquet(bouquets, bouquet_id)
    category_id = int(category_id)
    current = bouquet["order"]
    members = []
    seen = set()
    for raw in current:
        cid = _as_int(raw)
        if (cid in channels and cid not in seen
                and category_id in channels[cid]["category_ids"]):
            seen.add(cid)
            members.append(cid)
    if set(ids) != set(members):
        raise ValueError(
            f"Os {cfg['plural']} dessa categoria mudaram no buquê "
            "desde que a tela carregou. Recarregue a categoria e "
            "organize de novo; nada foi alterado.")
    # Preenche as posições da categoria com a ordem nova, mantendo o
    # tipo original de cada entrada (texto ou número) e sem mexer
    # nas posições das outras categorias.
    raw_by_id = {}
    for raw in current:
        cid = _as_int(raw)
        if cid in seen and cid not in raw_by_id:
            raw_by_id[cid] = raw
    new_order = list(current)
    positions = [i for i, raw in enumerate(current)
                 if _as_int(raw) in seen]
    # Duplicado antigo no buquê: a primeira ocorrência é a posição
    # do canal; ocorrências extras ficam como estavam.
    first_positions = []
    used = set()
    for i in positions:
        cid = _as_int(current[i])
        if cid not in used:
            used.add(cid)
            first_positions.append(i)
    for pos, cid in zip(first_positions, ids):
        new_order[pos] = raw_by_id[cid]
    if new_order == current:
        return {"changed": 0, "previous_order": current,
                "bouquet_name": bouquet["name"]}
    _write_order(target, bouquet_id, new_order, kind)
    changed = sum(1 for a, b in zip(members, ids) if a != b)
    return {"changed": changed, "previous_order": current,
            "bouquet_name": bouquet["name"]}


def organize_undo(target, backup):
    """Desfaz a última organização: volta a ordem guardada,
    preservando canais que entraram no buquê depois (vão para o
    fim) e ignorando os que saíram."""
    if not backup or not backup.get("order"):
        raise ValueError("Não há organização anterior para desfazer.")
    kind = backup.get("kind") or "channel"
    _kind_config(kind)
    bouquets, _categories, _channels = _prepare(
        _snapshot(target, kind), kind)
    bouquet = _find_bouquet(bouquets, backup["bouquet_id"])
    current = bouquet["order"]
    current_ids = {_as_int(r) for r in current}
    restored = [r for r in backup["order"]
                if _as_int(r) in current_ids]
    restored_ids = {_as_int(r) for r in restored}
    restored.extend(r for r in current
                    if _as_int(r) not in restored_ids)
    if restored != current:
        _write_order(target, backup["bouquet_id"], restored, kind)
    return {"kind": kind, "bouquet_name": bouquet["name"],
            "category_name": backup.get("category_name") or ""}


def _bouquet_state(target, bouquet_id, kind):
    bouquets, categories, channels = _prepare(
        _snapshot(target, kind), kind)
    bouquet = _find_bouquet(bouquets, bouquet_id)
    in_ids, seen = [], set()
    for raw in bouquet["order"]:
        cid = _as_int(raw)
        if cid in channels and cid not in seen:
            seen.add(cid)
            in_ids.append(cid)
    return bouquet, categories, channels, in_ids, seen


def bouquet_categories(target, bouquet_id, kind="channel"):
    """Todas as categorias do tipo, com total de itens e quantos
    já estão no buquê escolhido. Somente leitura."""
    _kind_config(kind)
    bouquet, categories, channels, in_ids, seen = _bouquet_state(
        target, bouquet_id, kind)
    totals, inside = {}, {}
    for ch in channels.values():
        for cat_id in ch["category_ids"]:
            totals[cat_id] = totals.get(cat_id, 0) + 1
            if ch["id"] in seen:
                inside[cat_id] = inside.get(cat_id, 0) + 1
    cats = [{**c, "total": totals.get(c["id"], 0),
             "in_bouquet": inside.get(c["id"], 0),
             "count": totals.get(c["id"], 0)} for c in categories]
    if totals.get(0):
        cats.append({"id": 0, "name": "Sem categoria",
                     "is_adult": False, "total": totals[0],
                     "in_bouquet": inside.get(0, 0),
                     "count": totals[0]})
    return {"kind": kind or "channel",
            "bouquet": {"id": bouquet["id"], "name": bouquet["name"],
                        "count": len(in_ids)},
            "categories": cats}


def _move_plan(target, bouquet_id, category_ids, kind):
    """Plano exclusivo: os itens das categorias marcadas ficam só
    no buquê selecionado e saem de todos os outros buquês do tipo."""
    bouquets, categories, channels = _prepare(
        _snapshot(target, kind), kind)
    bouquet = _find_bouquet(bouquets, bouquet_id)
    valid = {c["id"] for c in categories} | {0}
    marked = []
    for raw in category_ids or []:
        cid = int(raw)
        if cid not in valid:
            raise ValueError("Categoria não encontrada no XUI. "
                             "Recarregue a tela.")
        if cid not in marked:
            marked.append(cid)
    marked_set = set(marked)

    selected, selected_set = [], set()
    for cat_id in marked:
        items = [ch for ch in channels.values()
                 if cat_id in ch["category_ids"]]
        for ch in sort_natural(items):
            if ch["id"] not in selected_set:
                selected_set.add(ch["id"])
                selected.append(ch["id"])

    def valid_ids(order):
        ids, seen = [], set()
        for raw in order:
            cid = _as_int(raw)
            if cid in channels and cid not in seen:
                seen.add(cid)
                ids.append(cid)
        return ids, seen

    in_ids, seen = valid_ids(bouquet["order"])
    entering = [cid for cid in selected if cid not in seen]
    already_ids = [cid for cid in selected if cid in seen]

    leaving_by_bouquet = []
    leaving_ids_by_bouquet = {}
    other_orders = {}
    selected_elsewhere = set()
    for other in bouquets:
        if other["id"] == bouquet["id"]:
            continue
        _other_ids, other_seen = valid_ids(other["order"])
        leaving = [cid for cid in selected if cid in other_seen]
        if not leaving:
            continue
        selected_elsewhere.update(leaving)
        leaving_ids_by_bouquet[other["id"]] = leaving
        leaving_by_bouquet.append({
            "id": other["id"], "name": other["name"],
            "count": len(leaving)})
        other_orders[other["id"]] = [
            raw for raw in other["order"]
            if _as_int(raw) not in selected_set]

    already_exclusive = [cid for cid in already_ids
                         if cid not in selected_elsewhere]
    return {
        "bouquet": bouquet, "bouquets": bouquets,
        "channels": channels, "in_ids": in_ids, "seen": seen,
        "marked": marked, "selected": selected,
        "selected_set": selected_set, "entering": entering,
        "already_ids": already_ids,
        "already_exclusive": already_exclusive,
        "leaving_by_bouquet": leaving_by_bouquet,
        "leaving_ids_by_bouquet": leaving_ids_by_bouquet,
        "leaving_total": sum(len(v) for v in
                              leaving_ids_by_bouquet.values()),
        "leaving_items": len(selected_elsewhere),
        "other_orders": other_orders,
    }


def bouquet_move_preview(target, bouquet_id, category_ids,
                         kind="channel"):
    """Prévia exclusiva: quantos entram, quantos já estavam só no
    buquê selecionado e quantos saem de cada outro buquê."""
    _kind_config(kind)
    plan = _move_plan(target, bouquet_id, category_ids, kind)
    bouquet = plan["bouquet"]
    return {"kind": kind or "channel",
            "bouquet": {"id": bouquet["id"],
                        "name": bouquet["name"],
                        "count": len(plan["in_ids"])},
            "marked_categories": len(plan["marked"]),
            "selected": len(plan["selected"]),
            "entering": len(plan["entering"]),
            "already": len(plan["already_ids"]),
            "already_exclusive": len(plan["already_exclusive"]),
            "already_only": len(plan["already_exclusive"]),
            "leaving_total": plan["leaving_total"],
            "leaving_items": plan["leaving_items"],
            "leaving_by_bouquet": plan["leaving_by_bouquet"],
            "total_after": len(plan["in_ids"])
            + len(plan["entering"])}


def bouquet_move_apply(target, bouquet_id, category_ids,
                       kind="channel"):
    """Deixa os itens das categorias marcadas só no buquê escolhido.

    Quem já está no destino mantém a posição; os novos entram no
    fim, na ordem natural dentro de cada categoria marcada. Os
    mesmos itens são removidos de todos os outros buquês do tipo,
    preservando os demais itens e a ordem deles. Itens de
    categorias desmarcadas continuam no destino. ID, nome, link e
    categoria do item nunca são tocados."""
    _kind_config(kind)
    plan = _move_plan(target, bouquet_id, category_ids, kind)
    bouquet = plan["bouquet"]
    current = list(bouquet["order"])
    new_order = list(current)
    # IDs novos no mesmo formato das entradas existentes do buquê.
    as_text = any(isinstance(r, str) for r in current)
    new_order.extend(str(i) if as_text else i
                     for i in plan["entering"])

    writes = []
    previous_orders = {}
    if new_order != current:
        writes.append((bouquet["id"], new_order))
        previous_orders[str(bouquet["id"])] = current
    for other in plan["bouquets"]:
        other_id = other["id"]
        if other_id not in plan["other_orders"]:
            continue
        other_current = list(other["order"])
        other_new = plan["other_orders"][other_id]
        if other_new != other_current:
            writes.append((other_id, other_new))
            previous_orders[str(other_id)] = other_current
    if writes:
        _write_orders(target, writes, kind)
    return {"kind": kind or "channel",
            "bouquet_name": bouquet["name"],
            "marked_categories": len(plan["marked"]),
            "selected": len(plan["selected"]),
            "added": len(plan["entering"]),
            "already": len(plan["already_ids"]),
            "already_exclusive": len(plan["already_exclusive"]),
            "already_only": len(plan["already_exclusive"]),
            "leaving_total": plan["leaving_total"],
            "leaving_items": plan["leaving_items"],
            "leaving_by_bouquet": plan["leaving_by_bouquet"],
            "added_ids": plan["entering"],
            "exclusive_removed_ids_by_bouquet": {
                str(k): list(v) for k, v in
                plan["leaving_ids_by_bouquet"].items()},
            "previous_order": current,
            "previous_orders": previous_orders}


def bouquet_move_undo(target, backup):
    """Desfaz a última aplicação em todos os buquês afetados,
    preservando itens que entraram depois por fora e ignorando
    itens que não existem mais no catálogo."""
    if not backup or backup.get("previous_order") is None:
        raise ValueError("Não há aplicação anterior para desfazer.")
    kind = backup.get("kind") or "channel"
    _kind_config(kind)
    bouquets, _categories, channels = _prepare(
        _snapshot(target, kind), kind)
    destination = _find_bouquet(bouquets, backup["bouquet_id"])
    previous_orders = backup.get("previous_orders") or {}
    if not isinstance(previous_orders, dict):
        previous_orders = {}
    previous_orders = {str(k): list(v or [])
                       for k, v in previous_orders.items()}
    previous_orders.setdefault(str(destination["id"]),
                               list(backup["previous_order"]))
    added = {int(i) for i in backup.get("added_ids") or []}
    writes = []
    restored_names = []
    for bouquet in bouquets:
        key = str(bouquet["id"])
        if key not in previous_orders:
            continue
        current = list(bouquet["order"])
        restored, restored_ids = [], set()
        for raw in previous_orders[key]:
            cid = _as_int(raw)
            if cid in channels:
                restored.append(raw)
                restored_ids.add(cid)
        for raw in current:
            cid = _as_int(raw)
            if cid not in channels or cid in restored_ids:
                continue
            # No destino, item que entrou por esta aplicação sai;
            # nos outros buquês, entrada posterior por fora fica.
            if bouquet["id"] == destination["id"] and cid in added:
                continue
            restored_ids.add(cid)
            restored.append(raw)
        if restored != current:
            writes.append((bouquet["id"], restored))
            restored_names.append(bouquet["name"])
    if writes:
        _write_orders(target, writes, kind)
    return {"kind": kind, "bouquet_name": destination["name"],
            "restored_bouquets": restored_names}
