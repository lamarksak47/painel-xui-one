"""Ferramenta Correção TMDB (Ferramentas do painel).

Verifica filmes/séries do XUI conectado e completa o que falta de
TMDB: tmdb_id, capa, sinopse, elenco, diretor, gênero, nota, duração,
ano/data — sem sobrescrever dado bom que já existe, sem tocar em
links, categorias ou buquês. Nas séries, corrige também os metadados
dos episódios vinculados (nome, sinopse, foto, data de exibição e
nota), buscando a temporada certa no TMDB pelo número de
temporada/episódio que já está no banco.

A chave TMDB é a já configurada no próprio XUI (settings), lida em
tempo de execução pelo target — nunca gravada em código ou log.
A correção roda em segundo plano como job (progresso, log, aborto e
relatório persistidos), igual às sincronias.
"""
import json
import re
import secrets
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime
from zoneinfo import ZoneInfo

from .normalize import normalize
from .sync import ABORT_REQUESTS
from .tmdb import (TmdbError, clean_title, search_tmdb, tmdb_details,
                   tmdb_image, tmdb_season_episodes)

MAX_WORKERS = 5  # mesmo paralelismo moderado da correção da sincronia


def _props(raw):
    try:
        data = json.loads(raw or "{}")
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _empty(value):
    return value is None or value == "" or value == 0 or value == "0" \
        or value == [] or value == "[]"


def _year_of(date_str):
    m = re.search(r"\b(19\d{2}|20\d{2})\b", str(date_str or ""))
    return int(m.group(1)) if m else 0


# ---------------- O que está faltando ----------------

def movie_missing_reasons(row):
    props = _props(row.get("movie_properties"))
    reasons = []
    if not row.get("tmdb_id"):
        reasons.append("sem_tmdb")
    if not row.get("icon"):
        reasons.append("sem_capa")
    if _empty(props.get("plot")) and _empty(props.get("description")):
        reasons.append("sem_metadados")
    if not row.get("rating") and _empty(props.get("rating")):
        reasons.append("sem_nota")
    if not row.get("year") and _empty(props.get("release_date")):
        reasons.append("sem_ano")
    return reasons


def series_missing_reasons(row):
    reasons = []
    if not row.get("tmdb_id"):
        reasons.append("sem_tmdb")
    if not row.get("cover"):
        reasons.append("sem_capa")
    if not row.get("plot") or not row.get("genre") or not row.get("cast") \
            or not row.get("director") or not row.get("release_date"):
        reasons.append("sem_metadados")
    if not row.get("rating"):
        reasons.append("sem_nota")
    return reasons


_GENERIC_EP_RE = re.compile(
    r"^(.*?)[\s\-–—:]*S\d{1,2}\s*E\d{1,3}\s*$", re.IGNORECASE)
_GENERIC_ONLY_RE = re.compile(
    r"^(epis[oó]dio|episode|ep\.?|cap[ií]tulo)?\s*\d{1,4}$", re.IGNORECASE)


def _episode_name_missing(row):
    """Nome do episódio faltando: sem nome nas propriedades e o nome de
    exibição é vazio/genérico (só a série + SxxExx, ou só o número)."""
    props = _props(row.get("movie_properties"))
    if not _empty(props.get("name")):
        return False
    name = (row.get("name") or "").strip()
    if not name:
        return True
    if _GENERIC_ONLY_RE.match(name):
        return True
    m = _GENERIC_EP_RE.match(name)
    if m:
        prefix = normalize(m.group(1) or "")
        return not prefix or prefix == normalize(row.get("series_title") or "")
    return False


def episode_missing_reasons(row):
    props = _props(row.get("movie_properties"))
    reasons = []
    if _episode_name_missing(row):
        reasons.append("sem_nome")
    if _empty(props.get("plot")) and _empty(props.get("description")):
        reasons.append("sem_sinopse")
    if not row.get("icon") and _empty(props.get("cover_big")) \
            and _empty(props.get("movie_image")):
        reasons.append("sem_foto")
    if _empty(props.get("release_date")) and not row.get("year"):
        reasons.append("sem_data")
    if not row.get("rating") and _empty(props.get("rating")):
        reasons.append("sem_nota")
    return reasons


def _breakdown(rows, reasons_fn):
    out = {}
    missing = 0
    for row in rows:
        reasons = reasons_fn(row)
        if reasons:
            missing += 1
        for r in reasons:
            out[r] = out.get(r, 0) + 1
    return missing, out


def tmdb_check(target, kind):
    """Verificação (só leitura): totais e quantos estão sem TMDB."""
    try:
        key, _lang = target.get_tmdb_key()
    except Exception:
        key = ""
    if kind == "movie":
        rows = target.tmdb_movies()
        missing, breakdown = _breakdown(rows, movie_missing_reasons)
        return {"kind": kind, "total": len(rows), "missing": missing,
                "complete": len(rows) - missing, "breakdown": breakdown,
                "has_tmdb_key": bool(key)}
    series = target.tmdb_series()
    episodes = target.tmdb_episodes()
    missing, breakdown = _breakdown(series, series_missing_reasons)
    ep_missing, ep_breakdown = _breakdown(episodes, episode_missing_reasons)
    return {"kind": kind, "total": len(series), "missing": missing,
            "complete": len(series) - missing, "breakdown": breakdown,
            "episodes_total": len(episodes),
            "episodes_missing": ep_missing,
            "episodes_complete": len(episodes) - ep_missing,
            "episodes_breakdown": ep_breakdown,
            "has_tmdb_key": bool(key)}


# ---------------- Preenchimento (só o que falta) ----------------

def _fill_props(props, values):
    """Completa chaves vazias das propriedades; devolve True se mudou."""
    changed = False
    for k, v in values.items():
        if v and _empty(props.get(k)):
            props[k] = v
            changed = True
    return changed


def _movie_update(row, d):
    """Campos a gravar num filme a partir dos detalhes do TMDB."""
    if not d:
        return {}
    poster = tmdb_image(d.get("poster_path") or "")
    backdrop = tmdb_image(d.get("backdrop_path") or "", "w1280")
    runtime = int(d.get("runtime") or 0)
    vote = float(d.get("vote_average") or 0)
    upd = {}
    if not row.get("tmdb_id") and d.get("tmdb_id"):
        try:
            upd["tmdb_id"] = int(d["tmdb_id"])
        except Exception:
            pass
    if not row.get("icon") and poster:
        upd["stream_icon"] = poster
    if not row.get("year") and _year_of(d.get("release_date")):
        upd["year"] = _year_of(d["release_date"])
    if not row.get("rating") and vote:
        upd["rating"] = vote
    props = _props(row.get("movie_properties"))
    changed = _fill_props(props, {
        "tmdb_id": d.get("tmdb_id") or "",
        "kinopoisk_url": (f"https://www.themoviedb.org/movie/{d['tmdb_id']}"
                          if d.get("tmdb_id") else ""),
        "name": row.get("name") or d.get("title") or "",
        "o_name": d.get("original_title") or d.get("title") or "",
        "cover_big": poster, "movie_image": poster,
        "release_date": d.get("release_date") or "",
        "releasedate": d.get("release_date") or "",
        "episode_run_time": str(runtime) if runtime else "",
        "duration": (f"{runtime // 60:02d}:{runtime % 60:02d}:00"
                     if runtime else ""),
        "duration_secs": runtime * 60 if runtime else 0,
        "youtube_trailer": d.get("trailer") or "",
        "director": d.get("director") or "",
        "actors": d.get("cast") or "", "cast": d.get("cast") or "",
        "description": d.get("overview") or "",
        "plot": d.get("overview") or "",
        "genre": d.get("genre") or "",
        "backdrop_path": [backdrop] if backdrop else [],
        "rating": str(vote) if vote else "",
    })
    if changed:
        upd["movie_properties"] = json.dumps(props, ensure_ascii=False)
    return upd


def _series_update(row, d):
    if not d:
        return {}
    poster = tmdb_image(d.get("poster_path") or "")
    backdrop = tmdb_image(d.get("backdrop_path") or "", "original")
    vote = float(d.get("vote_average") or 0)
    upd = {}
    if not row.get("tmdb_id") and d.get("tmdb_id"):
        try:
            upd["tmdb_id"] = int(d["tmdb_id"])
        except Exception:
            pass
    if not row.get("cover") and poster:
        upd["cover"] = poster
    if not row.get("cover_big") and poster:
        upd["cover_big"] = poster
    if not row.get("plot") and d.get("overview"):
        upd["plot"] = d["overview"]
    if not row.get("genre") and d.get("genre"):
        upd["genre"] = d["genre"]
    if not row.get("cast") and d.get("cast"):
        upd["cast"] = d["cast"]
    if not row.get("director") and d.get("director"):
        upd["director"] = d["director"]
    if not row.get("release_date") and d.get("release_date"):
        upd["release_date"] = d["release_date"]
    if not row.get("rating") and vote:
        upd["rating"] = vote
    if not row.get("episode_run_time") and d.get("runtime"):
        upd["episode_run_time"] = int(d["runtime"])
    if _empty(row.get("backdrop_path")) and backdrop:
        upd["backdrop_path"] = json.dumps([backdrop])
    if not row.get("youtube_trailer") and d.get("trailer"):
        upd["youtube_trailer"] = d["trailer"]
    return upd


def _episode_update(row, ep, series_tmdb_id):
    if not ep:
        return {}
    still = tmdb_image(ep.get("still_path") or "", "w780")
    runtime = int(ep.get("runtime") or 0)
    vote = float(ep.get("vote_average") or 0)
    upd = {}
    if not row.get("tmdb_id") and ep.get("tmdb_id"):
        try:
            upd["tmdb_id"] = int(ep["tmdb_id"])
        except Exception:
            pass
    if not row.get("icon") and still:
        upd["stream_icon"] = still
    if not row.get("year") and _year_of(ep.get("air_date")):
        upd["year"] = _year_of(ep["air_date"])
    if not row.get("rating") and vote:
        upd["rating"] = vote
    if _episode_name_missing(row) and ep.get("name"):
        title = (row.get("series_title") or "").strip()
        tag = f"S{int(row.get('season') or 0):02d}E{int(row.get('episode') or 0):02d}"
        upd["stream_display_name"] = (
            f"{title} {tag} - {ep['name']}" if title else f"{tag} - {ep['name']}")
    props = _props(row.get("movie_properties"))
    changed = _fill_props(props, {
        "tmdb_id": str(series_tmdb_id or ""),
        "kinopoisk_url": (f"https://www.themoviedb.org/tv/{series_tmdb_id}"
                          if series_tmdb_id else ""),
        "name": ep.get("name") or "",
        "o_name": ep.get("name") or "",
        "cover_big": still, "movie_image": still,
        "release_date": ep.get("air_date") or "",
        "releasedate": ep.get("air_date") or "",
        "episode_run_time": str(runtime) if runtime else "",
        "duration": (f"{runtime // 60:02d}:{runtime % 60:02d}:00"
                     if runtime else ""),
        "duration_secs": runtime * 60 if runtime else 0,
        "director": ep.get("director") or "",
        "actors": ep.get("cast") or "", "cast": ep.get("cast") or "",
        "description": ep.get("overview") or "",
        "plot": ep.get("overview") or "",
        "rating": str(vote) if vote else "",
    })
    if changed:
        upd["movie_properties"] = json.dumps(props, ensure_ascii=False)
    return upd


# ---------------- Execução em segundo plano ----------------

def run_tmdb_fix(db, target, kind, job_id=None, search_fn=None,
                 details_fn=None, season_fn=None, max_workers=MAX_WORKERS):
    """Corrige os itens com falta do tipo escolhido. Roda como job:
    progresso/log/relatório persistidos, aborto pelo ABORT_REQUESTS
    (mesmo botão das sincronias)."""
    search_fn = search_fn or search_tmdb
    details_fn = details_fn or tmdb_details
    season_fn = season_fn or tmdb_season_episodes
    job_kind = f"tmdb-{kind}"
    job_id = job_id or f"{job_kind}-{secrets.token_hex(4)}"
    label = "filmes" if kind == "movie" else "séries"
    if hasattr(target, "enable_persistent"):
        target.enable_persistent()

    summary = {"job_id": job_id, "kind": job_kind, "content_kind": kind,
               "bouquet": "", "status": "running", "total": 0,
               "processed": 0, "corrected": 0, "not_found": 0,
               "errors": 0, "unchanged": 0,
               "inserted": 0, "updated": 0, "skipped": 0,
               "m3u_qty": 0, "target_qty_before": 0,
               "total_all": 0, "missing": 0, "complete": 0,
               "episodes_total": 0, "episodes_missing": 0,
               "episodes_corrected": 0,
               "series_corrected": [], "series_overflow": 0,
               "not_found_examples": [], "error_examples": [],
               "details": [], "log": [], "finished_date": ""}

    def _save(status):
        summary["status"] = status
        summary["updated"] = summary["corrected"]
        summary["skipped"] = summary["not_found"] + summary["errors"]
        summary["finished_date"] = datetime.now(
            ZoneInfo("America/Sao_Paulo")).strftime("%d/%m/%Y")
        db.save_job(job_id, job_kind, "", status, summary)

    def _log(action, name):
        summary["log"].append({"action": action, "name": name})
        if len(summary["log"]) > 200:
            summary["log"] = summary["log"][-200:]

    def _not_found(name, count=1):
        summary["not_found"] += count
        if len(summary["not_found_examples"]) < 50:
            summary["not_found_examples"].append(name)
        _log("não encontrado", name)

    def _error(name, exc, count=1):
        summary["errors"] += count
        if len(summary["error_examples"]) < 50:
            summary["error_examples"].append(f"{name}: {exc}")
        _log("erro", name)

    _abort_check = {"at": 0.0, "value": False}

    def _aborted():
        if job_id in ABORT_REQUESTS:
            return True
        # Pedido persistido no banco (o clique em Abortar pode cair no
        # outro worker do uvicorn); consulta no máximo a cada 5 s.
        now = time.monotonic()
        if now - _abort_check["at"] >= 5:
            _abort_check["at"] = now
            try:
                _abort_check["value"] = bool(db.abort_requested(job_id))
            except Exception:
                _abort_check["value"] = False
        return _abort_check["value"]

    try:
        key, language = target.get_tmdb_key()
    except Exception:
        key, language = "", "pt-BR"
    if not key:
        summary["details"].append(
            "Sem chave TMDB configurada no XUI One (settings) — "
            "nada foi corrigido.")
        db.log("Correção TMDB: sem chave TMDB no XUI, nada corrigido.",
               level="warning", job_id=job_id)
        _save("error")
        return summary

    details_cache = {}

    def _fetch_details(tmdb_id, media_type):
        cache_key = (media_type, str(tmdb_id))
        if cache_key not in details_cache:
            details_cache[cache_key] = details_fn(
                key, tmdb_id, media_type=media_type, language=language)
        return details_cache[cache_key]

    def _fetch_by_title(name, year, media_type, existing_id=None):
        """Detalhes pelo id que já existe; sem id (ou id inválido),
        busca pelo título limpo + ano e pega os detalhes do achado."""
        if existing_id:
            found = _fetch_details(existing_id, media_type)
            if found:
                return found
        clean, title_year = clean_title(name)
        hit = search_fn(key, name, year=year or title_year,
                        media_type=media_type, language=language,
                        raise_errors=True)
        if not hit or not hit.get("tmdb_id"):
            return None
        return _fetch_details(hit["tmdb_id"], media_type) or hit

    def _run_units(units, fetch, apply_result):
        """Busca em paralelo (unidades) e aplica no fio principal.
        fetch(unit) -> resultado; apply_result(unit, result, error)
        conta progresso e devolve atualizações a gravar [(tabela, row)].
        Devolve 'done', 'aborted' ou 'auth_error'."""
        pending_writes = {"streams": [], "series": []}

        def _flush():
            ok = True
            for table, fn in (("streams", target.update_streams_fields),
                              ("series", target.update_series_fields)):
                rows = pending_writes[table]
                if not rows:
                    continue
                pending_writes[table] = []
                try:
                    fn(rows)
                except Exception as exc:  # noqa: BLE001
                    ok = False
                    summary["errors"] += len(rows)
                    summary["corrected"] -= len(rows)
                    if table == "streams" and kind == "series":
                        summary["episodes_corrected"] = max(
                            0, summary["episodes_corrected"] - len(rows))
                    db.log(f"Correção TMDB: falha ao gravar ({exc}).",
                           level="error", job_id=job_id)
            return ok

        if not units:
            return "done"
        pool = ThreadPoolExecutor(max_workers=max_workers)
        futures = {pool.submit(fetch, unit): unit for unit in units}
        outcome = "done"
        try:
            for fut in as_completed(futures):
                unit = futures[fut]
                try:
                    result, error = fut.result(), None
                except TmdbError as exc:
                    result, error = None, exc
                    if exc.status in (401, 403):
                        outcome = "auth_error"
                except Exception as exc:  # noqa: BLE001
                    result, error = None, exc
                for table, row in apply_result(unit, result, error):
                    pending_writes[table].append(row)
                if sum(len(v) for v in pending_writes.values()) >= 200:
                    _flush()
                if summary["processed"] % 20 == 0:
                    _save("running")
                if summary["processed"] and summary["processed"] % 500 == 0:
                    db.log(f"Correção TMDB ({label}): "
                           f"{summary['processed']}/{summary['total']} "
                           f"processados ({summary['corrected']} corrigidos, "
                           f"{summary['not_found']} não encontrados).",
                           job_id=job_id)
                if outcome == "auth_error":
                    break
                if _aborted():
                    outcome = "aborted"
                    break
        finally:
            for fut in futures:
                fut.cancel()
            pool.shutdown(wait=False)
            _flush()
        return outcome

    try:
        if kind == "movie":
            rows = target.tmdb_movies()
            missing = [r for r in rows if movie_missing_reasons(r)]
            summary.update(total_all=len(rows), missing=len(missing),
                           complete=len(rows) - len(missing),
                           total=len(missing), m3u_qty=len(rows),
                           target_qty_before=len(missing))
            db.log(f"Correção TMDB (filmes) iniciada: {len(missing)} de "
                   f"{len(rows)} filmes com falta de TMDB/capa/metadados.",
                   job_id=job_id)
            _save("running")
            # Agrupa duplicados pelo mesmo título/ano (ou id): uma só
            # busca no TMDB corrige todas as linhas iguais.
            groups = {}
            for r in missing:
                clean, title_year = clean_title(r["name"])
                gkey = (str(r["tmdb_id"]) if r.get("tmdb_id")
                        else f"{normalize(clean)}|{r.get('year') or title_year or ''}")
                groups.setdefault(gkey, []).append(r)
            units = list(groups.values())

            def _fetch(group):
                first = group[0]
                return _fetch_by_title(first["name"], first.get("year"),
                                       "movie", first.get("tmdb_id"))

            def _apply(group, result, error):
                writes = []
                for r in group:
                    summary["processed"] += 1
                    if error is not None:
                        _error(r["name"], error)
                        continue
                    if not result:
                        _not_found(r["name"])
                        continue
                    upd = _movie_update(r, result)
                    if upd:
                        summary["corrected"] += 1
                        _log("corrigido", r["name"])
                        writes.append(("streams", {"id": r["id"], **upd}))
                    else:
                        summary["unchanged"] += 1
                        _log("sem alteração", r["name"])
                return writes

            outcome = _run_units(units, _fetch, _apply)
        else:
            series = target.tmdb_series()
            episodes = target.tmdb_episodes()
            missing_series = [r for r in series if series_missing_reasons(r)]
            missing_eps = [r for r in episodes if episode_missing_reasons(r)]
            summary.update(total_all=len(series), missing=len(missing_series),
                           complete=len(series) - len(missing_series),
                           episodes_total=len(episodes),
                           episodes_missing=len(missing_eps),
                           total=len(missing_series) + len(missing_eps),
                           m3u_qty=len(series),
                           target_qty_before=len(missing_series))
            db.log(f"Correção TMDB (séries) iniciada: "
                   f"{len(missing_series)} de {len(series)} séries e "
                   f"{len(missing_eps)} de {len(episodes)} episódios com "
                   f"falta de TMDB/capa/metadados.", job_id=job_id)
            _save("running")
            per_series = {}

            def _mark_series(name, series_fixed=False, episodes_fixed=0):
                entry = per_series.setdefault(
                    name, {"name": name, "series": False, "episodes": 0})
                entry["series"] = entry["series"] or series_fixed
                entry["episodes"] += episodes_fixed

            # Fase 1: as séries (também resolve o TMDB id que os
            # episódios usam para buscar a temporada).
            series_by_id = {r["id"]: dict(r) for r in series}

            def _fetch_series(row):
                return _fetch_by_title(row["title"], None, "tv",
                                       row.get("tmdb_id"))

            def _apply_series(row, result, error):
                summary["processed"] += 1
                if error is not None:
                    _error(row["title"], error)
                    return []
                if not result:
                    _not_found(row["title"])
                    return []
                if result.get("tmdb_id"):
                    series_by_id[row["id"]]["tmdb_id"] = result["tmdb_id"]
                upd = _series_update(row, result)
                if upd:
                    summary["corrected"] += 1
                    _mark_series(row["title"], series_fixed=True)
                    _log("corrigido", row["title"])
                    return [("series", {"id": row["id"], **upd})]
                summary["unchanged"] += 1
                _log("sem alteração", row["title"])
                return []

            outcome = _run_units(missing_series, _fetch_series, _apply_series)

            # Fase 2: episódios, agrupados por série+temporada (uma só
            # chamada ao TMDB por temporada).
            if outcome == "done":
                season_groups = {}
                orphans = []
                for ep in missing_eps:
                    srow = series_by_id.get(ep["series_id"]) or {}
                    tmdb_id = srow.get("tmdb_id") or ep.get("series_tmdb_id")
                    if not tmdb_id:
                        orphans.append(ep)
                        continue
                    ep = {**ep, "_series_tmdb_id": tmdb_id,
                          "series_title": ep.get("series_title")
                          or srow.get("title") or ""}
                    season_groups.setdefault(
                        (str(tmdb_id), int(ep["season"] or 0)), []).append(ep)
                for ep in orphans:
                    summary["processed"] += 1
                    _not_found(ep.get("series_title") or ep["name"])
                if orphans:
                    _save("running")
                units = list(season_groups.items())

                def _fetch_season(unit):
                    (tmdb_id, season), _eps = unit
                    return season_fn(key, tmdb_id, season, language=language)

                def _apply_season(unit, result, error):
                    (tmdb_id, _season), eps = unit
                    writes = []
                    for ep in eps:
                        summary["processed"] += 1
                        label_ep = (f"{ep.get('series_title') or ep['name']} "
                                    f"S{int(ep['season'] or 0):02d}"
                                    f"E{int(ep['episode'] or 0):02d}")
                        if error is not None:
                            _error(label_ep, error)
                            continue
                        found = (result or {}).get(int(ep["episode"] or 0))
                        if not found:
                            _not_found(label_ep)
                            continue
                        upd = _episode_update(ep, found, tmdb_id)
                        if upd:
                            summary["corrected"] += 1
                            summary["episodes_corrected"] += 1
                            _mark_series(ep.get("series_title") or ep["name"],
                                         episodes_fixed=1)
                            _log("corrigido", label_ep)
                            writes.append(("streams",
                                           {"id": ep["stream_id"], **upd}))
                        else:
                            summary["unchanged"] += 1
                            _log("sem alteração", label_ep)
                    return writes

                outcome = _run_units(units, _fetch_season, _apply_season)
            corrected_series = sorted(per_series.values(),
                                      key=lambda e: e["name"].lower())
            summary["series_corrected"] = corrected_series[:500]
            summary["series_overflow"] = max(0, len(corrected_series) - 500)
    except Exception as exc:  # noqa: BLE001
        summary["details"].append(f"Erro na correção TMDB: {exc}")
        db.log(f"Correção TMDB ({label}) ERRO: {exc}",
               level="error", job_id=job_id)
        _save("error")
        return summary
    finally:
        try:
            if hasattr(target, "close"):
                target.close()
        except Exception:
            pass
        try:
            db.clear_abort(job_id)
        except Exception:
            pass
        ABORT_REQUESTS.discard(job_id)

    if outcome == "auth_error":
        summary["details"].append(
            "O TMDB recusou a chave configurada no XUI (401/403) — "
            "confira a chave TMDB nas configurações do XUI One.")
        db.log("Correção TMDB interrompida: chave TMDB recusada (401/403).",
               level="error", job_id=job_id)
        _save("error")
    elif outcome == "aborted":
        summary["details"].append(
            "Correção abortada pelo usuário — o que já foi corrigido fica.")
        db.log(f"Correção TMDB ({label}) abortada: "
               f"{summary['corrected']} corrigidos até aqui.",
               level="warning", job_id=job_id)
        _save("aborted")
    else:
        db.log(f"Correção TMDB ({label}) concluída: "
               f"{summary['corrected']} corrigidos, "
               f"{summary['not_found']} não encontrados no TMDB, "
               f"{summary['errors']} erros.",
               job_id=job_id)
        _save("done")
    return summary
