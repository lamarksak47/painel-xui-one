"""Ferramenta Organizar canais do XUI One.

No XUI, a ordem dos canais no aplicativo do cliente final é a ordem
da lista JSON `bouquets.bouquet_channels` (o reorder bouquet da
interface), não o ID. A tela do XUI mostra todos os canais do buquê
de uma vez; aqui o cliente escolhe buquê + categoria e organiza só
aquele trecho.

Salvar relê a ordem atual do buquê e preenche as posições ocupadas
pelos canais da categoria com a ordem nova, na sequência. Canais de
outras categorias ficam exatamente onde estavam. ID, nome, link,
categoria e pertencimento ao buquê nunca são tocados; nenhum canal
é recriado. A ordem anterior inteira é devolvida para o painel
guardar como backup, com desfazer.
"""
import json
import re
import unicodedata

from .move_channels import parse_category_ids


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
    try:
        data = json.loads(raw or "[]")
    except Exception:
        return []
    return data if isinstance(data, list) else []


def _snapshot(target):
    """Foto de leitura: buquês com a ordem, categorias de canais e
    canais. Em teste, um alvo falso expõe organize_snapshot()."""
    if getattr(target, "kind", "") != "xui":
        snap = getattr(target, "organize_snapshot", None)
        if callable(snap):
            return snap()
        raise ValueError("Conecte o painel ao XUI One para "
                         "organizar canais.")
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
                        " category_id FROM streams WHERE type=1")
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
    return bouquets, categories, channels


def organize_overview(target):
    """Buquês com a quantidade de canais de cada um. Somente
    leitura; nenhum link de fonte é lido."""
    bouquets, categories, channels = _prepare(_snapshot(target))
    return {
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


def organize_channels_list(target, bouquet_id, category_id=None):
    """Categorias com contagem dentro do buquê e, se uma categoria
    for escolhida, os canais dela na ordem atual do buquê."""
    bouquets, categories, channels = _prepare(_snapshot(target))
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
    out = {"bouquet": {"id": bouquet["id"], "name": bouquet["name"],
                       "count": len(in_bouquet)},
           "categories": cats, "channels": []}
    if category_id is not None:
        category_id = int(category_id)
        out["channels"] = [
            {"id": ch["id"], "name": ch["name"]}
            for ch in in_bouquet if category_id in ch["category_ids"]]
    return out


def _write_order(target, bouquet_id, order):
    if getattr(target, "kind", "") != "xui":
        apply_fn = getattr(target, "apply_bouquet_order", None)
        if not callable(apply_fn):
            raise ValueError("Conecte o painel ao XUI One para "
                             "organizar canais.")
        apply_fn(int(bouquet_id), list(order))
        return
    from .xui import connect
    conn = connect(target.cfg, target.password)
    try:
        with conn.cursor() as cur:
            cur.execute("UPDATE bouquets SET bouquet_channels=%s"
                        " WHERE id=%s",
                        (json.dumps(order), int(bouquet_id)))
        conn.commit()
    finally:
        conn.close()


def organize_save(target, bouquet_id, category_id, ids):
    """Grava a ordem nova só do trecho da categoria.

    Relê a ordem atual antes de gravar: se os canais da categoria
    no buquê mudaram desde que a tela carregou, recusa e pede para
    recarregar, sem sobrescrever nada. Devolve a ordem anterior
    inteira para backup/desfazer."""
    ids = [int(i) for i in ids or []]
    if len(ids) != len(set(ids)):
        raise ValueError("A lista tem canal repetido. Recarregue a tela.")
    bouquets, _categories, channels = _prepare(_snapshot(target))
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
            "Os canais dessa categoria mudaram no buquê desde que a "
            "tela carregou. Recarregue a categoria e organize de novo; "
            "nada foi alterado.")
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
    _write_order(target, bouquet_id, new_order)
    changed = sum(1 for a, b in zip(members, ids) if a != b)
    return {"changed": changed, "previous_order": current,
            "bouquet_name": bouquet["name"]}


def organize_undo(target, backup):
    """Desfaz a última organização: volta a ordem guardada,
    preservando canais que entraram no buquê depois (vão para o
    fim) e ignorando os que saíram."""
    if not backup or not backup.get("order"):
        raise ValueError("Não há organização anterior para desfazer.")
    bouquets, _categories, _channels = _prepare(_snapshot(target))
    bouquet = _find_bouquet(bouquets, backup["bouquet_id"])
    current = bouquet["order"]
    current_ids = {_as_int(r) for r in current}
    restored = [r for r in backup["order"]
                if _as_int(r) in current_ids]
    restored_ids = {_as_int(r) for r in restored}
    restored.extend(r for r in current
                    if _as_int(r) not in restored_ids)
    if restored != current:
        _write_order(target, backup["bouquet_id"], restored)
    return {"bouquet_name": bouquet["name"],
            "category_name": backup.get("category_name") or ""}
