"""Faxina do catálogo: achados para o cliente decidir, nunca sozinho.

Regras do Alan, inegociáveis:
- NUNCA automação nem apagar sozinho: a varredura é somente
  leitura e só aponta; apagar exige seleção + confirmação do
  cliente, item a item ou em lote escolhido por ele.
- Mesmo filme em Full HD/4K/cinema NÃO é duplicidade. Duplicado
  provável só quando título normalizado + ano (ou tmdb_id) +
  qualidade/categoria equivalentes. Variantes de qualidade do
  mesmo título aparecem só como "versões do mesmo título",
  informativas, nunca sugeridas para apagar por padrão. A
  qualidade pode estar só na categoria (ex.: categoria 4K), então
  nome e categoria entram na detecção.
- "Manter/ignorar" é persistente por painel: item ignorado não
  volta a ser apontado.

Achados: duplicados prováveis, sem capa, capa quebrada (só
404/410/DNS/conexão recusada — timeout ou 403 não condena),
sem sinopse, sem nota, sem ano.
"""
import json
import re
import threading
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime
from zoneinfo import ZoneInfo

from .linkcheck import _delete_local, _delete_xui, host_of, probe_link
from .normalize import normalize, normalize_category

TZ = ZoneInfo("America/Sao_Paulo")
IGNORED_KEY = "faxina_ignored"
LAST_SCAN_KEY = "faxina_last_scan"
REASONS = ("duplicado", "sem_capa", "capa_quebrada", "sem_sinopse",
           "sem_nota", "sem_ano")
REASON_LABEL = {
    "duplicado": "Duplicados prováveis",
    "sem_capa": "Sem capa",
    "capa_quebrada": "Capa quebrada",
    "sem_sinopse": "Sem sinopse",
    "sem_nota": "Sem nota",
    "sem_ano": "Sem ano",
}
_MAX_FINDINGS = 2000      # achados guardados para a tela decidir
_COVER_WORKERS = 20
_COVER_PER_HOST = 4
_COVER_TIMEOUT = (2, 3)

_QUALITY_PATTERNS = (
    ("4K", re.compile(r"\b(4k|uhd|2160p?)\b")),
    ("Cinema", re.compile(r"\b(cinema|cam|hdcam|hdts|ts)\b")),
    ("Full HD", re.compile(r"\b(full\s*hd|fhd|1080p?)\b")),
    ("HD", re.compile(r"\b(hd|720p?)\b")),
    ("SD", re.compile(r"\b(sd|480p?)\b")),
)
_QUALITY_TOKENS = {"4k", "uhd", "2160", "2160p", "cinema", "cam",
                   "hdcam", "hdts", "ts", "full", "fhd", "1080",
                   "1080p", "hd", "720", "720p", "sd", "480", "480p"}
_YEAR_RE = re.compile(r"\b(19\d{2}|20\d{2})\b")


def quality_of(name, category=""):
    """Qualidade pelo nome ou pela categoria (às vezes o 4K está
    só na categoria). '' quando não dá para saber."""
    text = normalize(f"{name or ''} {category or ''}")
    for label, pattern in _QUALITY_PATTERNS:
        if pattern.search(text):
            return label
    return ""


def base_title(name):
    """Título sem qualidade nem ano, para comparar o mesmo título
    em versões diferentes."""
    tokens = [t for t in normalize(name).split()
              if t not in _QUALITY_TOKENS and not _YEAR_RE.fullmatch(t)]
    return " ".join(tokens)


def year_of(item):
    raw = item.get("year")
    m = _YEAR_RE.search(str(raw or ""))
    if m:
        return int(m.group(1))
    m = _YEAR_RE.search(str(item.get("name") or ""))
    return int(m.group(1)) if m else 0


def _empty(value):
    return value is None or value == "" or value == 0 or value == "0" \
        or value == [] or value == "[]"


def _rating(item):
    try:
        return float(str(item.get("rating") or 0).replace(",", "."))
    except Exception:
        return 0.0


def item_key(item):
    return f"{item['kind']}:{item['id']}"


def analyze(items, broken_covers=None):
    """Análise pura do catálogo. Devolve (achados, versões):
    achados = itens com pelo menos um motivo; versões = grupos do
    mesmo título em qualidades diferentes (informativo)."""
    broken_covers = broken_covers or set()
    enriched = []
    for item in items:
        quality = quality_of(item.get("name"), item.get("category"))
        enriched.append({**item, "key": item_key(item),
                         "quality": quality,
                         "base": base_title(item.get("name")),
                         "year_found": year_of(item)})

    # Duplicado provável: mesmo tipo + título base + (ano igual
    # presente ou tmdb_id igual presente) + qualidade equivalente
    # (mesma qualidade detectada; sem qualidade nos dois, exige a
    # mesma categoria normalizada).
    groups = {}
    for it in enriched:
        if not it["base"]:
            continue
        identity = None
        if it.get("tmdb_id"):
            identity = ("tmdb", int(it["tmdb_id"]))
        elif it["year_found"]:
            identity = ("ano", it["year_found"])
        if identity is None:
            continue
        equivalence = it["quality"] or (
            "cat:" + normalize_category(it.get("category") or ""))
        key = (it["kind"], it["base"], identity, equivalence)
        groups.setdefault(key, []).append(it)
    duplicate_keys = set()
    dup_group_of = {}
    for key, group in groups.items():
        if len(group) > 1:
            names = [g["name"] for g in group]
            for g in group:
                duplicate_keys.add(g["key"])
                dup_group_of[g["key"]] = {
                    "count": len(group),
                    "others": [n for n in names if n != g["name"]][:5]}

    # Versões do mesmo título em qualidades diferentes: só
    # informativo, nunca entra como duplicado.
    version_groups = {}
    for it in enriched:
        if not it["base"] or not it["quality"]:
            continue
        identity = None
        if it.get("tmdb_id"):
            identity = ("tmdb", int(it["tmdb_id"]))
        elif it["year_found"]:
            identity = ("ano", it["year_found"])
        if identity is None:
            continue
        version_groups.setdefault(
            (it["kind"], it["base"], identity), []).append(it)
    versions = []
    for (_kind, _base, _identity), group in version_groups.items():
        qualities = sorted({g["quality"] for g in group})
        if len(qualities) > 1 and not any(
                g["key"] in duplicate_keys for g in group):
            versions.append({
                "name": group[0]["name"],
                "kind": group[0]["kind"],
                "qualities": qualities,
                "items": [{"key": g["key"], "name": g["name"],
                           "category": g.get("category") or "",
                           "quality": g["quality"]} for g in group]})
    versions.sort(key=lambda v: v["name"].lower())

    findings = []
    for it in enriched:
        reasons = []
        if it["key"] in duplicate_keys:
            reasons.append("duplicado")
        cover = str(it.get("cover") or "").strip()
        if not cover:
            reasons.append("sem_capa")
        elif cover in broken_covers:
            reasons.append("capa_quebrada")
        if _empty(str(it.get("plot") or "").strip()):
            reasons.append("sem_sinopse")
        if not _rating(it):
            reasons.append("sem_nota")
        if not it["year_found"]:
            reasons.append("sem_ano")
        if not reasons:
            continue
        findings.append({
            "key": it["key"], "kind": it["kind"], "id": it["id"],
            "name": it.get("name") or "",
            "category": it.get("category") or "Sem categoria",
            "quality": it["quality"] or "não informada",
            "year": it["year_found"] or None,
            "rating": _rating(it) or None,
            "episodes": it.get("episodes") or 0,
            "reasons": reasons,
            "duplicate_group": dup_group_of.get(it["key"]),
        })
    findings.sort(key=lambda f: (f["kind"], f["name"].lower()))
    return findings, versions


def check_covers(items, probe=None, progress=None):
    """Testa as capas (URL única uma vez, limite por domínio).
    Só 404/410/DNS/conexão recusada condena como quebrada — o
    probe_link já classifica isso como "morto"; timeout/403 viram
    "lento"/"erro" e NÃO entram."""
    probe = probe or (lambda url: probe_link(url, timeout=_COVER_TIMEOUT))
    urls = sorted({str(it.get("cover") or "").strip()
                   for it in items
                   if str(it.get("cover") or "").strip().lower()
                   .startswith(("http://", "https://"))})
    broken = set()
    if not urls:
        return broken
    host_sems = {}
    host_lock = threading.Lock()
    done = [0]
    done_lock = threading.Lock()

    def test(url):
        host = host_of(url) or "?"
        with host_lock:
            sem = host_sems.setdefault(
                host, threading.Semaphore(_COVER_PER_HOST))
        with sem:
            try:
                result = probe(url)
            except Exception:
                result = {"status": "erro"}
        with done_lock:
            done[0] += 1
            snapshot = done[0]
        if progress:
            try:
                progress(snapshot, len(urls))
            except Exception:
                pass
        return url, (result or {}).get("status")

    with ThreadPoolExecutor(max_workers=_COVER_WORKERS) as pool:
        futures = [pool.submit(test, url) for url in urls]
        for fut in as_completed(futures):
            url, status = fut.result()
            if status == "morto":
                broken.add(url)
    return broken


# ------------------------------------------------------------------ estado
def load_ignored(db):
    try:
        data = json.loads(db.get_setting(IGNORED_KEY) or "{}")
    except Exception:
        data = {}
    return data if isinstance(data, dict) else {}


def ignore_items(db, items):
    """items: [{key, name}] escolhidos pelo cliente. Persistente
    neste painel; item ignorado não volta a ser apontado."""
    ignored = load_ignored(db)
    now = datetime.now(TZ).isoformat()
    added = 0
    for item in items or []:
        key = str(item.get("key") or "")
        if not key or key in ignored:
            continue
        ignored[key] = {"name": str(item.get("name") or "")[:300],
                        "at": now}
        added += 1
    db.set_setting(IGNORED_KEY, json.dumps(ignored, ensure_ascii=False))
    if added:
        db.log(f"Faxina do catálogo: {added} item(ns) marcados como "
               "manter/ignorar pelo cliente (não serão apontados de novo).")
    return {"ignored_total": len(ignored), "added": added}


def restore_ignored(db):
    ignored = load_ignored(db)
    db.set_setting(IGNORED_KEY, "{}")
    if ignored:
        db.log(f"Faxina do catálogo: {len(ignored)} item(ns) ignorados "
               "restaurados pelo cliente (voltam a poder ser apontados).")
    return {"ignored_total": 0, "restored": len(ignored)}


def load_last_scan(db):
    try:
        data = json.loads(db.get_setting(LAST_SCAN_KEY) or "null")
    except Exception:
        data = None
    return data if isinstance(data, dict) else None


def run_scan(db, target, job_id=None, probe=None):
    """Varredura sob demanda, somente leitura no XUI. Grava o
    resultado para a tela e devolve o resumo. Nada é apagado."""
    def _progress(phase, done=0, total=0):
        if job_id:
            db.save_job(job_id, "catalog-cleanup", "", "running", {
                "tool": "catalog-cleanup", "job_id": job_id,
                "kind": "catalog-cleanup", "status": "running",
                "phase": phase, "done": done, "total": total,
                "percent": round(done * 100 / total) if total else 0})

    _progress("lendo")
    items = target.catalog_items()
    _progress("capas", 0, 0)
    last_emit = [0]

    def _cover_progress(done, total):
        if done - last_emit[0] >= 50 or done == total:
            last_emit[0] = done
            _progress("capas", done, total)

    broken = check_covers(items, probe=probe,
                          progress=_cover_progress)
    _progress("analisando")
    findings, versions = analyze(items, broken_covers=broken)
    ignored = load_ignored(db)
    visible = [f for f in findings if f["key"] not in ignored]
    counts = {reason: 0 for reason in REASONS}
    for f in visible:
        for reason in f["reasons"]:
            counts[reason] += 1
    movies = sum(1 for it in items if it["kind"] == "movie")
    series = sum(1 for it in items if it["kind"] == "series")
    result = {
        "at": datetime.now(TZ).isoformat(),
        "total_items": len(items), "movies": movies, "series": series,
        "findings_total": len(visible),
        "counts": counts,
        "reason_labels": REASON_LABEL,
        "findings": visible[:_MAX_FINDINGS],
        "findings_truncated": len(visible) > _MAX_FINDINGS,
        "versions": versions[:100],
        "ignored_total": len(ignored),
        "clean": len(visible) == 0,
    }
    db.set_setting(LAST_SCAN_KEY,
                   json.dumps(result, ensure_ascii=False))
    db.log(f"Faxina do catálogo: varredura somente leitura de "
           f"{len(items)} itens ({movies} filmes, {series} séries), "
           f"{len(visible)} achado(s) para o cliente decidir. "
           "Nada foi apagado.")
    if job_id:
        db.save_job(job_id, "catalog-cleanup", "", "done", {
            "tool": "catalog-cleanup", "job_id": job_id,
            "kind": "catalog-cleanup", "status": "done",
            "phase": "concluido", "percent": 100,
            "total_items": len(items),
            "findings_total": len(visible), "counts": counts})
    return result


def delete_selected(db, target, keys):
    """Apaga SÓ os itens selecionados e confirmados pelo cliente.
    Relê o catálogo e resolve as chaves na hora (item que sumiu é
    pulado). Reaproveita a exclusão segura do Verificar links:
    limpa vínculos de servidor/episódio, séries sem episódio e os
    buquês, sem resíduo."""
    wanted = [str(k) for k in (keys or []) if str(k).strip()]
    if not wanted:
        raise ValueError("Selecione pelo menos um item para apagar.")
    items = {item_key(it): it for it in target.catalog_items()}
    selected = [items[k] for k in dict.fromkeys(wanted) if k in items]
    missing = [k for k in dict.fromkeys(wanted) if k not in items]
    stream_ids = []
    empty_series_ids = []
    deleted_names = []
    for it in selected:
        deleted_names.append(
            f"{it.get('name') or ''} "
            f"({'filme' if it['kind'] == 'movie' else 'série'})")
        if it["kind"] == "movie":
            stream_ids.append(int(it["id"]))
        elif it.get("episode_ids"):
            stream_ids.extend(int(x) for x in it["episode_ids"])
        else:
            empty_series_ids.append(int(it["id"]))
    if getattr(target, "kind", "") == "xui":
        if stream_ids:
            _delete_xui(target, [], sorted(set(stream_ids)))
        if empty_series_ids:
            _delete_empty_series_xui(target, empty_series_ids)
    else:
        local_ids = sorted(set(stream_ids) | set(empty_series_ids))
        if local_ids:
            _delete_local(target, [], local_ids)
    # Sai da lista de achados e dos ignorados, se estava lá.
    deleted_keys = {item_key(it) for it in selected}
    last = load_last_scan(db)
    if last:
        last["findings"] = [f for f in last.get("findings") or []
                            if f["key"] not in deleted_keys]
        last["findings_total"] = max(
            0, (last.get("findings_total") or 0) - len(selected))
        counts = {reason: 0 for reason in REASONS}
        for f in last["findings"]:
            for reason in f["reasons"]:
                counts[reason] += 1
        last["counts"] = counts
        last["clean"] = last["findings_total"] == 0
        db.set_setting(LAST_SCAN_KEY,
                       json.dumps(last, ensure_ascii=False))
    ignored = load_ignored(db)
    if any(k in ignored for k in deleted_keys):
        for k in deleted_keys:
            ignored.pop(k, None)
        db.set_setting(IGNORED_KEY,
                       json.dumps(ignored, ensure_ascii=False))
    db.log(f"Faxina do catálogo: cliente confirmou e apagou "
           f"{len(selected)} item(ns) selecionado(s): "
           + "; ".join(sorted(deleted_names, key=str.lower)[:50])
           + (f" e mais {len(deleted_names) - 50}."
              if len(deleted_names) > 50 else "."))
    return {"deleted": len(selected), "deleted_names": deleted_names,
            "missing": len(missing)}


def _delete_empty_series_xui(target, series_ids):
    """Série sem episódio: apaga a linha de streams_series e tira
    o id dos buquês, numa transação."""
    from .xui import connect
    conn = connect(target.cfg, target.password)
    try:
        with conn.cursor() as cur:
            idset = set(series_ids)
            ph = ",".join(["%s"] * len(series_ids))
            cur.execute(
                f"DELETE FROM streams_series WHERE id IN ({ph})",
                series_ids)
            cur.execute("SELECT id, bouquet_channels, bouquet_movies, "
                        "bouquet_series, bouquet_radios FROM bouquets")
            for b in cur.fetchall():
                updates = {}
                for col in ("bouquet_channels", "bouquet_movies",
                            "bouquet_series", "bouquet_radios"):
                    try:
                        current = json.loads(b[col] or "[]")
                    except Exception:
                        continue
                    kept = [v for v in current
                            if not (str(v).isdigit()
                                    and int(v) in idset)]
                    if len(kept) != len(current):
                        updates[col] = json.dumps(kept)
                if updates:
                    sets = ", ".join(f"{c}=%s" for c in updates)
                    cur.execute(f"UPDATE bouquets SET {sets} WHERE id=%s",
                                (*updates.values(), b["id"]))
        conn.commit()
    except Exception:
        try:
            conn.rollback()
        except Exception:
            pass
        raise
    finally:
        conn.close()
