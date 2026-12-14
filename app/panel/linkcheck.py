"""Ferramenta de links: verificação de links mortos e apagar por domínio.

Verificação (somente leitura no XUI): testa cada link de
streams.stream_source com requisição parcial (GET com Range dos
primeiros bytes, timeout curto, seguindo redirecionamento, sem baixar
o arquivo inteiro), paralelismo moderado com respiro por domínio, e
classifica OK / morto / erro / lento. Canal com principal morto e
backup vivo é destacado, sem alterar nada.

Apagar por domínio (destrutivo, com prévia e confirmação na tela):
modo "links" apaga só os links daquele domínio, mantendo o item se
sobrar outro link (item sem nenhum link é apagado); modo "items"
apaga o item inteiro mesmo tendo outro link. Ao apagar item, limpa
buquês, streams_servers, vínculos de episódios e séries que ficarem
sem episódio, sem deixar resíduo.

Credenciais embutidas nos links nunca aparecem em log/relatório/tela:
tudo passa por mask_url().
"""
import json
import re
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from urllib.parse import parse_qsl, urlparse

KIND_LABEL = {"channel": "Canais", "movie": "Filmes", "series": "Séries"}
SITUATION_LABEL = {
    "ok": "OK",
    "principal_morto_backup_ok": "principal morto, backup OK",
    "morto": "morto",
    "erro": "erro",
    "lento": "lento/timeout",
    "sem_link": "sem link",
}

_PROBE_TIMEOUT = (3.05, 5)
_MAX_WORKERS = 8
_PER_HOST = 2


# ---------------------------------------------------------------- máscara
def mask_url(url):
    """Link seguro para mostrar: domínio + caminho mascarado.

    Tira usuário/senha do netloc, mascara os trechos do caminho que
    costumam ser credencial (Xtream: /live/USUARIO/SENHA/id.ts) e os
    valores de parâmetros sensíveis da query."""
    url = str(url or "").strip()
    if not url:
        return ""
    try:
        p = urlparse(url)
    except Exception:
        return "link inválido"
    if not p.hostname:
        return "link sem domínio"
    host = p.hostname
    if p.port:
        host = f"{host}:{p.port}"
    segments = [s for s in (p.path or "").split("/") if s != ""]
    if len(segments) >= 3:
        # /live/USUARIO/SENHA/123.ts -> /live/•••/•••/123.ts
        masked = [segments[0]] + ["•••"] * (len(segments) - 2) + [segments[-1]]
    elif len(segments) == 2:
        masked = [segments[0], "•••"]
    else:
        masked = segments
    path = "/" + "/".join(masked) if masked else ""
    query = ""
    if p.query:
        parts = []
        for key, _val in parse_qsl(p.query, keep_blank_values=True):
            parts.append(f"{key}=•••")
        query = "?" + "&".join(parts)
    return f"{host}{path}{query}"


def host_of(url):
    try:
        return (urlparse(str(url or "")).hostname or "").lower()
    except Exception:
        return ""


# ------------------------------------------------------------- casamento
def normalize_prefix(text):
    """Normaliza o que o cliente digitou: domínio ou começo do link."""
    return str(text or "").strip().lower()


def link_matches_prefix(url, prefix):
    """O link começa com o domínio/prefixo digitado?

    Aceita: "fonte-antiga.com" (casa o domínio e subdomínios),
    "fonte-antiga.com:8080", "fonte-antiga.com/live" (domínio +
    começo do caminho) e o começo do link inteiro com http://."""
    prefix = normalize_prefix(prefix)
    url = str(url or "").strip()
    if not prefix or not url:
        return False
    if "://" in prefix:
        return url.lower().startswith(prefix)
    # domínio[/caminho] digitado sem esquema
    p = urlparse(url)
    host = (p.hostname or "").lower()
    if not host:
        return False
    typed_host, _, typed_path = prefix.partition("/")
    typed_host = typed_host.split("@")[-1]
    if ":" in typed_host:
        name, _, port = typed_host.partition(":")
        if host != name and not host.endswith("." + name):
            return False
        if port.isdigit() and p.port and int(port) != p.port:
            return False
    else:
        if host != typed_host and not host.endswith("." + typed_host):
            return False
    if typed_path:
        return (p.path or "").lower().startswith("/" + typed_path)
    return True


# ------------------------------------------------------------------ probe
def probe_link(url, getter=None, timeout=_PROBE_TIMEOUT):
    """Testa um link de forma leve. Devolve dict com status:
    ok | morto | erro | lento, http_code e detalhe curto (sem
    credencial). getter injetável para testes: getter(url, timeout)
    devolve o código HTTP ou levanta exceção (requests)."""
    started = time.monotonic()
    try:
        if getter is not None:
            code = getter(url, timeout)
        else:
            code = _http_probe(url, timeout)
    except Exception as exc:  # noqa: BLE001 - classificação abaixo
        name = type(exc).__name__
        text = str(exc).lower()
        elapsed = time.monotonic() - started
        if "timeout" in name.lower() or "timed out" in text:
            return {"status": "lento", "http_code": None,
                    "detail": "timeout", "elapsed": round(elapsed, 2)}
        if any(k in text for k in ("name or service not known",
                                   "nodename nor servname",
                                   "temporary failure in name resolution",
                                   "getaddrinfo failed", "name resolution")):
            return {"status": "morto", "http_code": None,
                    "detail": "domínio não resolve (DNS)",
                    "elapsed": round(elapsed, 2)}
        if any(k in text for k in ("connection refused", "econnrefused",
                                   "connection reset", "connection aborted",
                                   "remote end closed", "eof occurred")):
            return {"status": "morto", "http_code": None,
                    "detail": "conexão recusada/fechada",
                    "elapsed": round(elapsed, 2)}
        return {"status": "erro", "http_code": None,
                "detail": f"falha de conexão ({name})",
                "elapsed": round(elapsed, 2)}
    elapsed = time.monotonic() - started
    if code in (200, 206):
        status, detail = "ok", f"HTTP {code}"
    elif code in (404, 410):
        status, detail = "morto", f"HTTP {code}"
    else:
        status, detail = "erro", f"HTTP {code}"
    return {"status": status, "http_code": code, "detail": detail,
            "elapsed": round(elapsed, 2)}


def _http_probe(url, timeout):
    """GET parcial: pede só os primeiros bytes e fecha. Segue
    redirecionamento (o requests segue por padrão)."""
    import requests
    headers = {"Range": "bytes=0-1023",
               "User-Agent": "AlpSync-LinkCheck/1.0"}
    with requests.get(url, headers=headers, timeout=timeout,
                      stream=True) as resp:
        try:
            next(resp.iter_content(chunk_size=1024), None)
        except Exception:
            # Corpo ilegível não muda o veredito do status.
            pass
        return resp.status_code


def classify_item(results):
    """Situação do item a partir dos resultados dos links dele
    (1º = principal, demais = backups)."""
    if not results:
        return "sem_link"
    main = results[0]["status"]
    if main == "ok":
        return "ok"
    if any(r["status"] == "ok" for r in results[1:]):
        return "principal_morto_backup_ok"
    statuses = {r["status"] for r in results}
    if statuses == {"morto"}:
        return "morto"
    if "lento" in statuses and statuses <= {"lento", "morto"}:
        return "lento"
    return "erro"


# ------------------------------------------------------------ verificação
def run_link_check(db, target, kind, category, job_id, probe=None,
                   workers=_MAX_WORKERS):
    """Verifica os links do tipo/categoria em segundo plano (chamado
    pela thread do job). Somente leitura no XUI. Salva o progresso no
    job para a tela acompanhar e sobreviver a atualizar a página."""
    from .sync import ABORT_REQUESTS
    probe = probe or probe_link
    items = target.list_items(kind, category=category or None,
                              limit=1000000)
    total = len(items)
    counts = {k: 0 for k in SITUATION_LABEL}
    problems = []          # itens não-OK, para o relatório
    log_lines = []
    processed = 0
    aborted = False
    started = time.monotonic()
    last_save = 0.0

    # Cache por link: o mesmo link em vários itens é testado uma vez
    # só (educação com a fonte e velocidade).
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
                hit = probe(url)
                with cache_lock:
                    cache[url] = hit
                time.sleep(0.05)  # respiro por domínio
        return hit

    def check_item(item):
        sources = [s for s in (item.get("source") or []) if s]
        results = [test(u) for u in sources]
        return item, sources, results, classify_item(results)

    def summary(status):
        return {
            "tool": "linkcheck", "job_id": job_id,
            "kind": f"linkcheck-{kind}", "check_kind": kind,
            "category": category or "", "bouquet": category or "todas",
            "status": status, "total": total, "processed": processed,
            "counts": dict(counts), "problems": problems[-2000:],
            "log": log_lines[-60:],
            "report_text": _check_report(kind, category, total, processed,
                                         counts, problems, status),
            # compatibilidade com a tela de Relatório
            "m3u_qty": total, "target_qty_before": total,
            "inserted": counts["ok"],
            "updated": counts["principal_morto_backup_ok"],
            "skipped": counts["morto"] + counts["erro"] + counts["lento"],
            "details": [],
        }

    def save(status="running", force=False):
        nonlocal last_save
        now = time.monotonic()
        if force or now - last_save >= 2:
            last_save = now
            db.save_job(job_id, f"linkcheck-{kind}", category or "",
                        status, summary(status))

    db.log(f"Verificação de links ({KIND_LABEL.get(kind, kind)}"
           f"{', categoria ' + category if category else ''}): "
           f"{total} itens para testar.", job_id=job_id)
    save(force=True)
    with ThreadPoolExecutor(max_workers=max(1, workers)) as pool:
        futures = {}
        for item in items:
            if job_id in ABORT_REQUESTS:
                aborted = True
                break
            futures[pool.submit(check_item, item)] = item
        for fut in as_completed(futures):
            if job_id in ABORT_REQUESTS:
                aborted = True
            try:
                item, sources, results, situation = fut.result()
            except Exception as exc:  # noqa: BLE001
                item = futures[fut]
                sources, results, situation = [], [], "erro"
                log_lines.append({"action": "erro", "name": item.get("name", ""),
                                  "detail": f"falha ao testar ({type(exc).__name__})"})
            processed += 1
            counts[situation] = counts.get(situation, 0) + 1
            if situation != "ok":
                entry = {
                    "id": item.get("id"), "name": item.get("name", ""),
                    "category": item.get("category") or "Sem categoria",
                    "situation": situation,
                    "links": [{"masked": mask_url(u),
                               "status": r["status"],
                               "detail": r["detail"]}
                              for u, r in zip(sources, results)],
                }
                problems.append(entry)
                log_lines.append({
                    "action": SITUATION_LABEL[situation],
                    "name": item.get("name", ""),
                    "detail": (entry["links"][0]["masked"]
                               if entry["links"] else "sem link")})
            if processed % 20 == 0:
                save()
            if aborted:
                for pending in futures:
                    pending.cancel()
                break
    status = "aborted" if aborted else "done"
    save(status, force=True)
    elapsed = int(time.monotonic() - started)
    db.log(f"Verificação de links {status}: {processed}/{total} itens, "
           f"{counts['ok']} OK, "
           f"{counts['principal_morto_backup_ok']} principal morto com "
           f"backup OK, {counts['morto']} mortos, {counts['erro']} com "
           f"erro, {counts['lento']} lentos ({elapsed}s). Nada foi "
           f"alterado no XUI.", job_id=job_id)
    ABORT_REQUESTS.discard(job_id)
    return summary(status)


def _check_report(kind, category, total, processed, counts, problems,
                  status):
    lines = [f"Verificação de links — {KIND_LABEL.get(kind, kind)}"
             + (f" · categoria {category}" if category else ""),
             f"Testados {processed} de {total} itens"
             + (" (abortado)" if status == "aborted" else ""),
             f"OK: {counts['ok']} · Principal morto, backup OK: "
             f"{counts['principal_morto_backup_ok']} · Mortos: "
             f"{counts['morto']} · Erro: {counts['erro']} · "
             f"Lentos/timeout: {counts['lento']} · Sem link: "
             f"{counts['sem_link']}", ""]
    if not problems:
        lines.append("Nenhum problema encontrado.")
        return "\n".join(lines)
    by_cat = {}
    for p in problems:
        by_cat.setdefault(p["category"], []).append(p)
    for cat in sorted(by_cat):
        lines.append(f"[{cat}]")
        for p in sorted(by_cat[cat], key=lambda x: x["name"].lower()):
            links = "; ".join(
                f"{l['masked']} ({SITUATION_LABEL.get(l['status'], l['status'])}"
                f", {l['detail']})" for l in p["links"]) or "sem link"
            lines.append(f"- {p['name']} — "
                          f"{SITUATION_LABEL[p['situation']]} — {links}")
        lines.append("")
    return "\n".join(lines).rstrip()


# ------------------------------------------------------- apagar por domínio
def _matching_items(target, kind, prefix):
    items = target.list_items(kind, limit=1000000)
    out = []
    for item in items:
        sources = [s for s in (item.get("source") or []) if s]
        matched = [s for s in sources if link_matches_prefix(s, prefix)]
        if matched:
            kept = [s for s in sources if s not in matched]
            out.append({"item": item, "sources": sources,
                        "matched": matched, "kept": kept})
    return out


def domain_preview(target, kind, prefix):
    """Prévia do apagar por domínio: quantos itens/links casam, quantos
    ficariam sem link e exemplos (sem credencial). Não apaga nada."""
    prefix = normalize_prefix(prefix)
    if len(prefix) < 4:
        raise ValueError("Digite o domínio ou o começo do link "
                         "(ex.: fonte-antiga.com).")
    matches = _matching_items(target, kind, prefix)
    return {
        "kind": kind, "prefix": prefix,
        "items": len(matches),
        "links": sum(len(m["matched"]) for m in matches),
        "items_without_link_left": sum(1 for m in matches if not m["kept"]),
        "items_with_backup_left": sum(1 for m in matches if m["kept"]),
        "examples": [{
            "id": m["item"].get("id"), "name": m["item"].get("name", ""),
            "category": m["item"].get("category") or "Sem categoria",
            "masked": mask_url(m["matched"][0]),
            "matched_links": len(m["matched"]),
            "kept_links": len(m["kept"]),
        } for m in matches[:50]],
        "names": [m["item"].get("name", "") for m in matches],
    }


def domain_delete(db, target, kind, prefix, mode="links"):
    """Apaga por domínio. mode="links": só os links do domínio (item
    sem link restante é apagado). mode="items": item inteiro mesmo
    tendo outro link. Devolve relatório do que foi apagado."""
    prefix = normalize_prefix(prefix)
    if len(prefix) < 4:
        raise ValueError("Digite o domínio ou o começo do link "
                         "(ex.: fonte-antiga.com).")
    if mode not in ("links", "items"):
        raise ValueError("Modo inválido.")
    matches = _matching_items(target, kind, prefix)
    if not matches:
        return {"kind": kind, "prefix": prefix, "mode": mode,
                "items_matched": 0, "links_removed": 0,
                "items_deleted": 0, "items_kept": 0,
                "deleted_names": [], "kept_names": [],
                "report_text": _delete_report(kind, prefix, mode, [], [])}
    to_update = []   # (id, links restantes)
    to_delete = []   # ids de itens
    deleted_names, kept_names = [], []
    links_removed = 0
    for m in matches:
        links_removed += len(m["matched"])
        if mode == "items" or not m["kept"]:
            to_delete.append(int(m["item"]["id"]))
            deleted_names.append(m["item"].get("name", ""))
        else:
            to_update.append((int(m["item"]["id"]), m["kept"]))
            kept_names.append(m["item"].get("name", ""))
    if getattr(target, "kind", "") == "xui":
        _delete_xui(target, to_update, to_delete)
    else:
        _delete_local(target, to_update, to_delete)
    report = _delete_report(kind, prefix, mode, deleted_names, kept_names)
    db.log(f"Apagar por domínio ({KIND_LABEL.get(kind, kind)}, "
           f"{prefix}, modo {'item inteiro' if mode == 'items' else 'só links'}): "
           f"{links_removed} links removidos, {len(to_delete)} itens "
           f"apagados, {len(to_update)} itens mantidos com outro link.")
    return {"kind": kind, "prefix": prefix, "mode": mode,
            "items_matched": len(matches), "links_removed": links_removed,
            "items_deleted": len(to_delete), "items_kept": len(to_update),
            "deleted_names": deleted_names, "kept_names": kept_names,
            "report_text": report}


def _delete_report(kind, prefix, mode, deleted_names, kept_names):
    lines = [f"Apagar por domínio — {KIND_LABEL.get(kind, kind)} · {prefix}",
             "Modo: " + ("apagar o item inteiro" if mode == "items"
                         else "apagar só os links do domínio"), ""]
    lines.append(f"Itens apagados ({len(deleted_names)}):")
    lines += [f"- {n}" for n in sorted(deleted_names, key=str.lower)] or ["- nenhum"]
    lines.append("")
    lines.append(f"Itens mantidos com outro link ({len(kept_names)}):")
    lines += [f"- {n}" for n in sorted(kept_names, key=str.lower)] or ["- nenhum"]
    return "\n".join(lines)


def _chunks(ids, size=1000):
    for i in range(0, len(ids), size):
        yield ids[i:i + size]


def _delete_local(target, to_update, to_delete):
    conn = target.db.conn
    with conn:
        for item_id, links in to_update:
            conn.execute("UPDATE staging_streams SET source_json=? WHERE id=?",
                         (json.dumps(links), item_id))
        for chunk in _chunks(to_delete):
            ph = ",".join(["?"] * len(chunk))
            conn.execute(f"DELETE FROM staging_streams WHERE id IN ({ph})",
                         chunk)


def _delete_xui(target, to_update, to_delete):
    """Apaga/atualiza no XUI numa transação, limpando buquês, vínculos
    de servidor/episódio e séries que ficarem sem episódio."""
    from .xui import connect
    conn = connect(target.cfg, target.password)
    try:
        with conn.cursor() as cur:
            for item_id, links in to_update:
                cur.execute("UPDATE streams SET stream_source=%s WHERE id=%s",
                            (json.dumps(links), item_id))
            if to_delete:
                idset = set(to_delete)
                # Séries donas dos episódios apagados (para limpar a
                # série se ela ficar sem nenhum episódio).
                series_ids = set()
                for chunk in _chunks(to_delete):
                    ph = ",".join(["%s"] * len(chunk))
                    cur.execute("SELECT DISTINCT series_id FROM "
                                f"streams_episodes WHERE stream_id IN ({ph})",
                                chunk)
                    series_ids.update(r["series_id"] for r in cur.fetchall())
                # Tabelas de vínculo com stream_id que existem neste XUI.
                cur.execute(
                    "SELECT TABLE_NAME AS t FROM information_schema.COLUMNS "
                    "WHERE TABLE_SCHEMA = DATABASE() "
                    "AND COLUMN_NAME = 'stream_id'")
                link_tables = [r["t"] for r in cur.fetchall()
                               if r["t"] in ("streams_servers",
                                             "streams_episodes",
                                             "streams_options",
                                             "streams_arguments",
                                             "providers_streams")]
                for table in link_tables:
                    for chunk in _chunks(to_delete):
                        ph = ",".join(["%s"] * len(chunk))
                        cur.execute(f"DELETE FROM {table} "
                                    f"WHERE stream_id IN ({ph})", chunk)
                for chunk in _chunks(to_delete):
                    ph = ",".join(["%s"] * len(chunk))
                    cur.execute(f"DELETE FROM streams WHERE id IN ({ph})",
                                chunk)
                # Séries sem episódio restante: apaga a linha da série.
                empty_series = []
                for sid in series_ids:
                    cur.execute("SELECT COUNT(*) AS n FROM streams_episodes "
                                "WHERE series_id=%s", (sid,))
                    if not cur.fetchone()["n"]:
                        empty_series.append(sid)
                for chunk in _chunks(empty_series):
                    ph = ",".join(["%s"] * len(chunk))
                    cur.execute(f"DELETE FROM streams_series WHERE id IN ({ph})",
                                chunk)
                # Buquês: tira os ids apagados (e séries vazias) de
                # todas as colunas de conteúdo.
                remove_ids = idset | set(empty_series)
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
                                        and int(v) in remove_ids)]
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
