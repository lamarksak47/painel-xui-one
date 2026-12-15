"""Motor de sincronia.
Trava de quantidade (regra do Alan): sem diferença entre a quantidade
da lista M3U e a do alvo naquele tipo/buquê, a sincronia NÃO roda.
Com diferença: item novo -> insere; mesmo item com o mesmo link -> pula;
mesmo item com link diferente -> atualiza. Categorias existentes são
reaproveitadas (nunca duplicadas).
Mapeamento de categorias (config do Alan): cada categoria da M3U vai
para a categoria XUI escolhida na tela; categorias não marcadas são
puladas. A sincronia roda em segundo plano e grava o progresso no job,
para a tela mostrar a barra de progresso."""
import json
import secrets
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import replace
from datetime import datetime
from zoneinfo import ZoneInfo

from . import auto_category as auto_cat
from .m3u import M3UList, series_name_from_title
from .normalize import normalize, normalize_category, normalize_channel
from .tmdb import search_tmdb, tmdb_image

KIND_ITEMS = {"movie": "movies", "series": "series_episodes", "channel": "channels"}

# Jobs que o usuário pediu para abortar (em memória, por job_id).
ABORT_REQUESTS: set[str] = set()


def _eps(n: int) -> str:
    return "1 ep" if n == 1 else f"{n} eps"


def _group_series(entries):
    groups: dict[str, list] = {}
    for e in entries or []:
        groups.setdefault(e.get("category") or "Sem categoria", []).append(e)
    return [(cat, sorted(items, key=lambda x: (x.get("name") or "").lower()))
            for cat, items in sorted(groups.items(), key=lambda kv: kv[0].lower())]


def added_text(kind: str, summary: dict) -> str:
    """Texto da aba "Adicionados e atualizados", no formato que o Alan usa
    para mandar no WhatsApp. Filmes/canais: só adicionados, por categoria.
    Séries: novas e atualizadas, por categoria, com nº de episódios."""
    date = summary.get("finished_date") or ""
    if kind == "series":
        lines = [f"🔥 ATUALIZAÇÃO de series {date} 🔥", ""]
        novas = _group_series(summary.get("series_added") or [])
        atus = _group_series(summary.get("series_updated") or [])
        if novas:
            lines.append("✅ SÉRIES NOVAS")
            for cat, items in novas:
                lines.append(cat)
                for e in items:
                    lines.append(f"› {e['name']} ({_eps(e.get('episodes', 0))})")
            lines.append("")
        if atus:
            lines.append("🔄 SÉRIES ATUALIZADAS")
            for cat, items in atus:
                lines.append(cat)
                for e in items:
                    lines.append(f"› {e['name']} ({_eps(e.get('episodes', 0))})")
            lines.append("")
        if not novas and not atus:
            lines.append("Nenhuma série nova ou atualizada nesta sincronia.")
        if summary.get("series_overflow"):
            lines.append(f"(+ {summary['series_overflow']} outras não listadas)")
        return "\n".join(lines).rstrip() + "\n"
    label = "CANAIS" if kind == "channel" else "FILMES"
    total = summary.get("inserted", 0)
    lines = [f"📊 SINCRONIZAÇÃO DE {label} CONCLUÍDA", date,
             f"✅ Resumo: {total} novas adições", ""]
    by_cat = summary.get("added_by_cat") or {}
    counts = summary.get("added_counts") or {}
    cats = sorted(set(list(by_cat) + list(counts)), key=str.lower)
    if not cats:
        lines.append("Nenhum item adicionado nesta sincronia.")
    for cat in cats:
        n = counts.get(cat, len(by_cat.get(cat, [])))
        lines.append(f"{cat} ({n})")
        for name in sorted(by_cat.get(cat, []), key=str.lower):
            lines.append(f"  • {name}")
    if summary.get("added_overflow"):
        lines.append(f"  • ... e mais {summary['added_overflow']} itens não listados")
    return "\n".join(lines).rstrip() + "\n"


def _norm_name(kind, name):
    return normalize_channel(name) if kind == "channel" else normalize(name)


def category_value_preserving_extras(current, dest_id):
    """Valor de category_id ('[id]' ou '[id, id]') com a categoria
    de destino da sincronia em primeiro, preservando as categorias
    extras que o item já tem (ex.: a categoria automática Top 10,
    que entra como segunda categoria, ou uma segunda categoria
    colocada à mão no XUI). A fase de correção só corrige a
    categoria principal: apagar as extras a cada sincronia
    desmontaria o Top 10 até a remontagem do fim da sincronia (e
    para sempre, se ela falhasse no meio). Devolve (valor, mudou).
    """
    from .top10 import format_category_ids, parse_category_ids
    dest_id = int(dest_id)
    ids = parse_category_ids(current)
    if ids and ids[0] == dest_id:
        return current, False
    # A primeira é a principal antiga: é substituída pela de
    # destino (remapear a categoria move o item, não copia). Só
    # as extras além da primeira são preservadas.
    return format_category_ids(
        [dest_id] + [i for i in ids[1:] if i != dest_id]), True


def build_movie_properties(name, dest_cat_name, meta, tmdb):
    """movie_properties no formato que o XUI One já usa nos filmes
    originais (ver streams de exemplo no banco): capa TMDB, sinopse,
    elenco, diretor, gênero, data de lançamento, trailer e duração."""
    cover = (meta or {}).get("cover") or ""
    if tmdb and tmdb.get("poster_path"):
        cover = cover or tmdb_image(tmdb["poster_path"])
    backdrop = []
    if tmdb and tmdb.get("backdrop_path"):
        backdrop = [tmdb_image(tmdb["backdrop_path"], "w1280")]
    release = (meta or {}).get("release_date") or (tmdb or {}).get("release_date") or ""
    runtime = int((meta or {}).get("runtime") or 0)
    rating = (meta or {}).get("rating") or (tmdb or {}).get("vote_average") or 0
    try:
        rating = float(rating)
    except Exception:
        rating = 0.0
    props = {
        "kinopoisk_url": f"https://www.themoviedb.org/movie/{tmdb['tmdb_id']}" if tmdb and tmdb.get("tmdb_id") else "",
        "tmdb_id": (tmdb or {}).get("tmdb_id") or "",
        "name": name,
        "o_name": (tmdb or {}).get("original_title") or name,
        "cover_big": cover, "movie_image": cover,
        "release_date": release, "releasedate": release,
        "episode_run_time": str(runtime) if runtime else "",
        "youtube_trailer": (meta or {}).get("trailer") or "",
        "director": (meta or {}).get("director") or "",
        "actors": (meta or {}).get("cast") or "",
        "cast": (meta or {}).get("cast") or "",
        "description": (meta or {}).get("plot") or (tmdb or {}).get("overview") or "",
        "plot": (meta or {}).get("plot") or (tmdb or {}).get("overview") or "",
        "age": "", "mpaa_rating": "", "rating_count_kinopoisk": 0,
        "country": "", "genre": (meta or {}).get("genre") or "",
        "backdrop_path": backdrop,
        "duration_secs": runtime * 60 if runtime else 0,
        "duration": f"{runtime // 60:02d}:{runtime % 60:02d}:00" if runtime else "",
        "video": [], "audio": [], "bitrate": 0,
        "rating": str(rating) if rating else "",
        "category_name": dest_cat_name or "", "category_id": None,
    }
    return json.dumps(props, ensure_ascii=False)


def enrich_movie(item, provider_meta, tmdb_key, cache):
    """Devolve (tmdb_id, ícone, movie_properties, rating, year) de um
    filme, a partir dos metadados do provedor + busca no TMDB (com a
    chave já configurada no XUI). Resultados ficam em cache na corrida.
    Sem chave TMDB, usa só os dados do provedor (capa e sinopse vêm
    de lá mesmo) e o tmdb_id fica vazio."""
    key = normalize(item.name)
    if key in cache:
        return cache[key]
    meta = dict(provider_meta.get(key) or {})
    # Metadados que já vieram no item (modo API) completam o que falta.
    for f in ("cover", "plot", "cast", "director", "genre", "release_date",
              "trailer", "runtime", "year", "rating"):
        if not meta.get(f) and getattr(item, f, None):
            meta[f] = getattr(item, f)
    if not meta.get("cover") and item.tvg_logo:
        meta["cover"] = item.tvg_logo
    tmdb = None
    if tmdb_key:
        year = int(meta.get("year") or item.year or 0) or None
        tmdb = search_tmdb(tmdb_key, item.name, year=year, media_type="movie")
    props = build_movie_properties(item.name, item.group or "", meta, tmdb)
    out = ((tmdb or {}).get("tmdb_id") or "",
           meta.get("cover") or "",
           props,
           float(meta.get("rating") or (tmdb or {}).get("vote_average") or 0) or 0.0,
           int(meta.get("year") or item.year or 0) or 0)
    cache[key] = out
    return out


def enrich_series_meta(series_name, provider_meta, tmdb_key, cache):
    """Metadados da série (linha de streams_series): capa, sinopse,
    elenco, diretor, gênero, avaliação, data, trailer e TMDB id."""
    key = normalize(series_name)
    if key in cache:
        return cache[key]
    meta = dict(provider_meta.get(key) or {})
    tmdb = None
    if tmdb_key:
        tmdb = search_tmdb(tmdb_key, series_name, media_type="tv")
    if tmdb:
        meta.setdefault("tmdb_id", tmdb.get("tmdb_id") or "")
        if tmdb.get("poster_path") and not meta.get("cover"):
            meta["cover"] = tmdb_image(tmdb["poster_path"])
        if tmdb.get("backdrop_path"):
            meta["backdrop"] = tmdb_image(tmdb["backdrop_path"], "original")
        if not meta.get("plot") and tmdb.get("overview"):
            meta["plot"] = tmdb["overview"]
        if not meta.get("release_date") and tmdb.get("release_date"):
            meta["release_date"] = tmdb["release_date"]
        if not meta.get("rating") and tmdb.get("vote_average"):
            meta["rating"] = tmdb["vote_average"]
    cache[key] = meta
    return meta


def run_sync(db, target, m3u: M3UList, kind: str, bouquet: str,
             mappings: dict | None = None, selected: list | None = None,
             job_id: str | None = None, url: str = "",
             adult_map: dict | None = None, adult_bouquet: str | None = None,
             mode: str = "update", cover_collector: list | None = None,
             urls: list | None = None,
             source_stats: list | None = None,
             category_mode: str = "manual",
             new_items_collector: list | None = None) -> dict:
    """mode: "update" (padrão — mantém o que já existe) ou "fresh"
    (do zero — apaga todo o conteúdo do tipo no XUI e recria as
    categorias na ordem da lista antes de sincronizar).
    cover_collector: lista opcional onde a sincronia anota os
    filmes/séries NOVOS (id + capa original) para a logo nas capas
    aplicar em segundo plano depois — gerar capa nunca trava a
    sincronia, nem numa sincronia do zero com dezenas de milhares.
    new_items_collector: lista opcional onde a sincronia anota as
    novidades (nome + capa + categoria) para o banner/vídeo de
    apresentação gerar em segundo plano depois: filme novo e
    série nova ou com episódio novo, sempre fora o conteúdo
    adulto (material de divulgação). Limitada às primeiras
    centenas — o material mostra só as primeiras capas e a
    contagem total vem do resumo da sincronia.
    urls: links de todas as fontes mescladas, em ordem de
    prioridade (metadados do provedor vêm de todas, a primeira
    ganha); sem urls, vale o url único de sempre. source_stats:
    resumo da mesclagem por fonte (só host/método/contagens, nunca
    o link), guardado no resumo/relatório da sincronia.
    category_mode: "manual" (padrão — mapeamento de categorias de
    sempre), "platform" ou "genre" (categorização automática via
    TMDB, só filmes/séries; adulto continua no fluxo manual e,
    sem TMDB ativo no XUI, a automação não é aplicada e a
    sincronia segue pelo mapeamento manual com aviso)."""
    category_mode = auto_cat.clean_mode(category_mode, kind)
    if mode not in ("update", "fresh"):
        mode = "update"
    if kind == "channel":
        mode = "update"  # do zero só vale para filmes e séries
    job_id = job_id or f"sync-{kind}-{secrets.token_hex(4)}"
    mappings = mappings or {}
    adult_map = adult_map or {}
    adult_bouquet = (adult_bouquet or "").strip() or None
    # Uma só conexão MySQL para a sincronia inteira (XuiTarget abre uma
    # nova por item sem isso). Fechada no finally do loop e na trava.
    if hasattr(target, "enable_persistent"):
        target.enable_persistent()

    def _close_target():
        try:
            if hasattr(target, "close"):
                target.close()
        except Exception:
            pass
    # Itens do tipo, já filtrados pelas categorias marcadas.
    all_items = getattr(m3u, KIND_ITEMS[kind])
    if selected is not None:
        sel = set(selected)
        items = [i for i in all_items if (i.group or "Sem categoria") in sel]
    else:
        items = list(all_items)
    total = len(items)
    if kind == "series":
        m3u_qty = len({i.series or i.name for i in items})
    else:
        m3u_qty = total
    target_counts = target.counts()
    target_key = {"movie": "movie", "series": "series", "channel": "channel"}[kind]
    target_qty = target_counts[target_key]

    summary = {"job_id": job_id, "kind": kind, "bouquet": bouquet,
               "adult_bouquet": adult_bouquet or "",
               "mode": mode, "wiped": {},
               "m3u_qty": m3u_qty, "target_qty_before": target_qty,
               "total": total, "processed": 0,
               "inserted": 0, "updated": 0, "skipped": 0, "not_selected": len(all_items) - total,
               "categories_reused": 0, "categories_created": 0,
               "blocked_by_quantity_gate": False, "details": [], "log": [],
               "series_total": 0, "series_processed": 0,
               "series_new_count": 0, "series_updated_count": 0, "series_skipped_count": 0,
               "added_by_cat": {}, "added_counts": {}, "added_overflow": 0,
               "series_added": [], "series_updated": [], "series_overflow": 0,
               "correction": {"categoria": 0, "direct_source": 0, "tmdb_capa": 0,
                              "buque": 0, "series": 0, "episodios": 0},
               "correction_total": 0,
               "phase": "preparando",
               "correction_processed": 0, "correction_items_total": 0,
               "correction_series_processed": 0, "correction_series_total": 0,
               "correction_rows_processed": 0, "correction_rows_total": 0,
               "correction_enrich_processed": 0, "correction_enrich_total": 0,
               "sources": list(source_stats or []),
               "category_mode": category_mode,
               "auto_category": {
                   "mode": category_mode, "applied": False,
                   "warning": "", "categories": [],
                   "categories_count": 0, "titles": 0,
                   "classified": 0, "reserve": 0,
                   "adult_excluded": 0, "from_cache": 0,
                   "errors": 0, "processed": 0, "total": 0},
               "finished_date": "", "status": "running"}

    # Agregação por série (episódios são itens avulsos no loop).
    series_added_map: dict = {}
    series_updated_map: dict = {}

    def _save(status):
        summary["status"] = status
        summary["series_added"] = sorted(
            series_added_map.values(),
            key=lambda e: (e["category"].lower(), e["name"].lower()))[:5000]
        summary["series_updated"] = sorted(
            series_updated_map.values(),
            key=lambda e: (e["category"].lower(), e["name"].lower()))[:5000]
        summary["series_overflow"] = max(
            0, len(series_added_map) + len(series_updated_map) - 5000)
        summary["finished_date"] = datetime.now(
            ZoneInfo("America/Sao_Paulo")).strftime("%d/%m/%Y")
        db.save_job(job_id, kind, bouquet, status, summary)

    db.log(f"Sincronia {kind} iniciada (buquê: {bouquet or 'todos'}, {total} itens)", job_id=job_id)
    _save("running")

    # ---- Destino de cada categoria da lista (mapeamento do Alan) ----
    # Calculado uma só vez e usado pela correção e pela sincronia normal.
    dest_map = {}   # grupo M3U -> nome da categoria XUI de destino
    dest_ids = {}   # grupo M3U -> id da categoria XUI de destino
    dest_adult = {}  # grupo M3U -> True se a categoria é conteúdo adulto
    try:
        _all_cats = list(target.categories())
    except Exception:
        _all_cats = []
    _existing_cat_names = {normalize_category(c["name"]) for c in _all_cats}
    # Categorias que JÁ são adultas no XUI: o conteúdo delas é adulto
    # mesmo que o Alan não marque a caixinha "Adulto" na linha.
    _adult_cat_names = {normalize_category(c["name"]) for c in _all_cats if c.get("is_adult")}
    _xui_kind = {"movie": "movie", "series": "series",
                 "channel": "live"}[kind]
    # Categorias existentes DESTE tipo (categorização automática só
    # reaproveita categoria do mesmo tipo, nunca duplica).
    _typed_existing = {
        normalize_category(c["name"]) for c in _all_cats
        if str(c.get("kind") or "") in (kind, _xui_kind)}
    _max_cat_order = max(
        [int(c.get("cat_order") or 0) for c in _all_cats
         if str(c.get("kind") or "") in (kind, _xui_kind)] or [0])

    def _title_of(item):
        if kind == "series":
            return (item.series
                    or series_name_from_title(item.name)
                    or "Sem nome da série")
        return item.name

    # Destino manual e adulto de cada grupo, sem criar categoria
    # ainda: a categorização automática decide antes de qualquer
    # escrita (inclusive antes da limpeza do modo do zero).
    _group_order = []
    for _it in items:
        _g = _it.group or "Sem categoria"
        if _g in dest_map:
            continue
        _group_order.append(_g)
        _d = mappings.get(_g) if mappings else None
        dest_map[_g] = _d or _g
        dest_adult[_g] = bool(adult_map.get(_g)) or \
            normalize_category(dest_map[_g]) in _adult_cat_names
        dest_ids[_g] = None

    _fresh = (mode == "fresh" and kind in ("movie", "series"))

    # ---- Categorização automática por plataforma/gênero ----
    # Alternativa ao mapeamento manual, só neste tipo. Adulto fica
    # fora (fluxo manual + buquê adulto de sempre); sem TMDB ativo
    # no XUI a automação não é aplicada e a sincronia segue pelo
    # mapeamento manual, com aviso no log e no relatório. Nada é
    # apagado ao trocar de modo: categoria antiga fica no XUI.
    auto_active = False
    auto_dest_by_title = {}  # título normalizado -> (nome, id) ou None
    _auto_fallback_groups = set()
    _adult_title_keys = set()  # adulto pelo XUI/TMDB: buquê adulto
    if category_mode != "manual" and kind in ("movie", "series"):
        _mode_label = ("plataforma" if category_mode == "platform"
                       else "gênero")
        _kind_label = "filmes" if kind == "movie" else "séries"
        # TMDB id já conhecido no catálogo (Correção TMDB/sincronias
        # anteriores) e item já em categoria adulta no XUI.
        _known_tmdb = {}
        _existing_adult_titles = set()
        _existing_adult_dest = {}
        _cat_name_by_id = {c.get("id"): c.get("name")
                           for c in _all_cats}
        _adult_cat_ids = {c.get("id") for c in _all_cats
                          if c.get("is_adult")}
        if hasattr(target, "top10_catalog"):
            try:
                for _row in target.top10_catalog(kind) or []:
                    _key = normalize(_row.get("name") or "")
                    if _row.get("tmdb_id") and _key not in _known_tmdb:
                        _known_tmdb[_key] = str(_row["tmdb_id"])
                    if _row.get("adult") and not _fresh:
                        _existing_adult_titles.add(_key)
                        for _cid in _row.get("category_ids") or []:
                            if _cid in _adult_cat_ids:
                                _existing_adult_dest[_key] = (
                                    _cat_name_by_id.get(_cid)
                                    or dest_map.get(
                                        "Sem categoria", ""),
                                    _cid)
                                break
            except Exception:
                _known_tmdb = {}
                _existing_adult_titles = set()
                _existing_adult_dest = {}
        _entries = {}
        _adult_only_titles = set()
        for _it in items:
            _g = _it.group or "Sem categoria"
            _title = _title_of(_it)
            _key = normalize(_title)
            if dest_adult.get(_g):
                if _key not in _entries:
                    _adult_only_titles.add(_key)
                continue
            _adult_only_titles.discard(_key)
            _entry = _entries.get(_key)
            if _entry is None:
                _entry = {"key": _key, "name": _title,
                          "year": int(getattr(_it, "year", 0) or 0),
                          "tmdb_id": (str(getattr(_it, "tmdb_id", "")
                                          or "")
                                      or _known_tmdb.get(_key, "")),
                          "count": 0, "groups": set()}
                _entries[_key] = _entry
            _entry["groups"].add(_g)
            # Filme conta item a item; série conta uma vez.
            _entry["count"] = (_entry["count"] + 1
                               if kind == "movie" else 1)
            if not _entry["tmdb_id"] and getattr(_it, "tmdb_id", ""):
                _entry["tmdb_id"] = str(_it.tmdb_id)
        # Item já em categoria adulta no XUI não é recategorizado
        # pela automação (não expõe adulto na categoria comum).
        for _key in list(_entries):
            if _key in _existing_adult_titles:
                _entry = _entries.pop(_key)
                _dest = _existing_adult_dest.get(_key)
                if _dest and _dest[1]:
                    # Mantém a categoria adulta que ele já tem.
                    auto_dest_by_title[_key] = _dest
                else:
                    auto_dest_by_title[_key] = None
                    _auto_fallback_groups.update(_entry["groups"])
                _adult_title_keys.add(_key)
                _adult_only_titles.add(_key)
        _auto = summary["auto_category"]
        _auto["titles"] = len(_entries)
        _auto["total"] = len(_entries)
        _auto["adult_excluded"] = len(_adult_only_titles)
        try:
            _tmdb_key, _tmdb_lang = (
                target.get_tmdb_key()
                if hasattr(target, "get_tmdb_key")
                else ("", "pt-BR"))
        except Exception:
            _tmdb_key, _tmdb_lang = "", "pt-BR"
        if not _tmdb_key:
            # Automação não aplicada: fluxo manual idêntico ao de
            # sempre, inclusive buquê.
            auto_dest_by_title = {}
            _adult_title_keys = set()
            _auto["warning"] = (
                f"Categorização automática por {_mode_label} não "
                f"foi aplicada nesta sincronia de {_kind_label}: "
                "não encontrei a chave do TMDB configurada no seu "
                "XUI. A sincronia seguiu pelo mapeamento manual de "
                "categorias, sem apagar nada. Configure a chave "
                "do TMDB no XUI (é a mesma que a sincronia usa "
                "para capa e sinopse) para a automação valer na "
                "próxima sincronia.")
            db.log(_auto["warning"], level="warning", job_id=job_id)
            summary["details"].append(_auto["warning"])
        else:
            summary["phase"] = "categorizacao"
            _save("running")
            db.log(
                f"Categorização automática por {_mode_label} "
                f"({_kind_label}): identificando "
                f"{len(_entries)} títulos no TMDB "
                f"({len(_adult_only_titles)} adultos fora da "
                "automação, no fluxo manual de sempre)...",
                job_id=job_id)
            _cache_entries = auto_cat.load_cache(
                db, kind, category_mode)

            def _auto_progress(done, total_titles):
                _auto["processed"] = done
                _auto["total"] = total_titles
                if done % 50 == 0 or done == total_titles:
                    _save("running")
                if done % 1000 == 0:
                    db.log(
                        f"Categorização automática ({_kind_label}): "
                        f"{done}/{total_titles} títulos "
                        "identificados.", job_id=job_id)

            _classified = auto_cat.classify_entries(
                list(_entries.values()), kind, category_mode,
                _tmdb_key, language=_tmdb_lang or "pt-BR",
                cache_entries=_cache_entries,
                progress=_auto_progress,
                abort_check=lambda: job_id in ABORT_REQUESTS)
            auto_cat.save_cache(db, kind, category_mode,
                                _cache_entries)
            _auto["processed"] = len(_classified["results"])
            _auto["from_cache"] = _classified["stats"]["from_cache"]
            _auto["errors"] = _classified["stats"]["errors"]
            if _classified["aborted"]:
                summary["status"] = "aborted"
                summary["details"].append(
                    "Sincronia abortada pelo usuário durante a "
                    "categorização automática — nada foi alterado "
                    "no XUI.")
                db.log(f"Sincronia {kind} abortada pelo usuário na "
                       "categorização automática; nada foi "
                       "alterado.", level="warning", job_id=job_id)
                _save("aborted")
                _close_target()
                return summary
            if _classified["fatal"]:
                _auto["warning"] = (
                    f"Categorização automática por {_mode_label} "
                    f"não foi aplicada nesta sincronia de "
                    f"{_kind_label}: {_classified['fatal']}. A "
                    "sincronia seguiu pelo mapeamento manual de "
                    "categorias, sem apagar nada e sem mover o "
                    "catálogo para a categoria de reserva por "
                    "erro do TMDB. O que já foi identificado fica "
                    "guardado e a próxima sincronia retoma daí.")
                db.log(_auto["warning"], level="warning",
                       job_id=job_id)
                summary["details"].append(_auto["warning"])
                auto_dest_by_title = {}
                _auto_fallback_groups = set()
                _adult_title_keys = set()
            else:
                auto_active = True
                _auto["applied"] = True
                _counts = {}
                for _key, _entry in _entries.items():
                    _result = _classified["results"].get(_key) or {}
                    _label = _result.get("label") or ""
                    if _label == auto_cat.ADULT_LABEL:
                        # Adulto pelo TMDB: fora da automação,
                        # destino manual do grupo dele.
                        auto_dest_by_title[_key] = None
                        _auto_fallback_groups.update(
                            _entry["groups"])
                        _adult_title_keys.add(_key)
                        _auto["adult_excluded"] += 1
                        continue
                    _cat_name = auto_cat.category_name(
                        kind, category_mode, _label)
                    auto_dest_by_title[_key] = (_cat_name, None)
                    _counts[_cat_name] = (_counts.get(_cat_name, 0)
                                          + _entry["count"])
                    if _label:
                        _auto["classified"] += 1
                    else:
                        _auto["reserve"] += 1
                _auto["categories"] = auto_cat.counts_sorted(
                    kind, category_mode, _counts)
                _auto["categories_count"] = len(_counts)
                _reserve_name = auto_cat.category_name(
                    kind, category_mode, "")
                db.log(
                    f"Categorização automática por {_mode_label} "
                    f"({_kind_label}): {_auto['classified']} "
                    f"títulos classificados em {len(_counts)} "
                    f"categorias, {_auto['reserve']} sem "
                    f"{_mode_label} no TMDB vão para "
                    f"\"{_reserve_name}\", "
                    f"{_auto['adult_excluded']} adultos fora da "
                    f"automação, {_auto['from_cache']} do cache "
                    "deste painel. Categorias: "
                    + ", ".join(
                        f"{c['name']} ({c['items']})"
                        for c in _auto["categories"][:30])
                    + ("..." if len(_counts) > 30 else ""),
                    job_id=job_id)
            summary["phase"] = "preparando"
            _save("running")

    # ---- Sincronia do zero: apaga tudo do tipo e recria as categorias
    # na ordem da lista, ANTES de calcular o destino de cada categoria
    # (o ensure_category abaixo já encontra as categorias recriadas).
    # Não há nada para corrigir depois de apagar: a correção é pulada
    # e a trava de quantidade não se aplica (o alvo vira 0).
    if _fresh:
        if auto_active:
            # Categorias automáticas na ordem sensata (reserva por
            # último) e, depois, as adultas do mapeamento manual.
            _ordered = [(c["name"], False) for c in
                        summary["auto_category"]["categories"]]
            _seen_dest = {normalize_category(n) for n, _a in _ordered}
            for _g in _group_order:
                if not dest_adult.get(_g):
                    continue
                _d = dest_map[_g]
                if normalize_category(_d) in _seen_dest:
                    continue
                _seen_dest.add(normalize_category(_d))
                _ordered.append((_d, True))
        else:
            _ordered = []
            _seen_g = set()
            for _it in items:
                _g = _it.group or "Sem categoria"
                if _g in _seen_g:
                    continue
                _seen_g.add(_g)
                _ordered.append((dest_map[_g], dest_adult[_g]))
        summary["phase"] = "limpeza"
        _save("running")
        db.log(f"Sincronia do zero ({kind}): apagando TODOS os {kind} do XUI "
               f"({target_qty} no banco) e recriando as categorias na ordem da lista...",
               job_id=job_id)
        try:
            wiped = target.wipe_kind(kind, _ordered) if hasattr(target, "wipe_kind") else {}
        except Exception as exc:  # noqa: BLE001
            summary["status"] = "error"
            summary["details"].append(f"Erro ao apagar o conteúdo antigo: {exc}")
            db.log(f"Sincronia do zero ({kind}) ERRO na limpeza: {exc}", level="error", job_id=job_id)
            _save("error")
            _close_target()
            return summary
        summary["wiped"] = wiped
        summary["phase"] = "sincronia"
        # As categorias foram recriadas: contam como criadas, não
        # como reaproveitadas, no resumo da sincronia.
        _existing_cat_names = set()
        _typed_existing = set()
        _max_cat_order = 0
        db.log(f"Sincronia do zero ({kind}): apagados {wiped.get('streams', 0)} streams, "
               f"{wiped.get('series_rows', 0)} séries, {wiped.get('episode_links', 0)} vínculos de episódios, "
               f"{wiped.get('categories_deleted', 0)} categorias antigas; "
               f"{wiped.get('categories_created', 0)} categorias recriadas na ordem da lista.",
               job_id=job_id)
        _save("running")

    # Categorias de destino manual: no modo manual, todas (como
    # sempre); com a automação aplicada, só as adultas e as de
    # títulos adultos pelo TMDB — destino manual de grupo comum
    # não é criado à toa, e o mapeamento salvo continua guardado
    # para voltar ao Padrão quando o cliente quiser.
    for _g in _group_order:
        if auto_active and not dest_adult.get(_g) \
                and _g not in _auto_fallback_groups:
            continue
        _d = dest_map[_g]
        _cid = None
        try:
            _cid = target.ensure_category(
                _d, kind, is_adult=dest_adult[_g])
        except Exception:
            _cid = None
        dest_ids[_g] = _cid
        if normalize_category(_d) in _existing_cat_names:
            summary["categories_reused"] += 1
        else:
            summary["categories_created"] += 1
            _existing_cat_names.add(normalize_category(_d))

    # Categorias automáticas: reaproveita a existente do mesmo
    # tipo (nunca duplica) e a nova nasce agrupada depois das que
    # já existem, na ordem sensata, sem mexer na ordem antiga.
    if auto_active:
        _auto_ids = {}
        _new_order = _max_cat_order
        for _cat in summary["auto_category"]["categories"]:
            _name = _cat["name"]
            _exists = normalize_category(_name) in _typed_existing
            if not _exists:
                _new_order += 10
            try:
                _cid = target.ensure_category(
                    _name, kind, is_adult=False, typed=True,
                    cat_order=None if _exists else _new_order)
            except TypeError:
                # Alvo antigo/sem suporte a typed: nome já traz o
                # prefixo do tipo (FILMES | / SÉRIES |).
                _cid = target.ensure_category(_name, kind)
            except Exception:
                _cid = None
            _auto_ids[_name] = _cid
            if _exists:
                summary["categories_reused"] += 1
            else:
                summary["categories_created"] += 1
                _typed_existing.add(normalize_category(_name))
        for _key, _dest in list(auto_dest_by_title.items()):
            if _dest is not None:
                auto_dest_by_title[_key] = (
                    _dest[0], _auto_ids.get(_dest[0]))

    def _dest_for(title, group):
        """(nome, id) da categoria principal deste título: a
        automática quando aplicada e o grupo não é adulto; senão
        o destino manual do grupo (adulto, título adulto pelo
        TMDB, modo Padrão ou automação não aplicada)."""
        if auto_active and not dest_adult.get(group):
            _dest = auto_dest_by_title.get(normalize(title or ""))
            if _dest is not None:
                return _dest
            if normalize(title or "") in auto_dest_by_title:
                return dest_map.get(group) or group, dest_ids.get(group)
            _reserve = auto_cat.category_name(
                kind, category_mode, "")
            return _reserve, None
        return dest_map.get(group) or group, dest_ids.get(group)

    # Grupos de séries calculados ANTES da correção: a barra já nasce em
    # séries (0 / 7.872) e a correção ganha progresso por série.
    _series_order = []
    _series_groups = {}
    if kind == "series":
        for _it in items:
            _sn = _it.series or series_name_from_title(_it.name) or "Sem nome da série"
            _sk = normalize(_sn)
            _cn = _it.group or "Sem categoria"
            _dest_name, _dest_id = _dest_for(_sn, _cn)
            _gk = (_sk, _dest_name)
            if _gk not in _series_groups:
                _series_groups[_gk] = {"name": _sn, "key": _sk, "category": _dest_name,
                                       "dest_id": _dest_id, "episodes": [],
                                       "group": _cn}
                _series_order.append(_gk)
            _series_groups[_gk]["episodes"].append(_it)
        summary["series_total"] = len(_series_order)
        summary["correction_series_total"] = len(_series_order)
    summary["phase"] = "correcao" if kind in ("movie", "series") else "sincronia"
    if kind in ("movie", "series"):
        summary["correction_items_total"] = len(items)
    _save("running")

    def _bq_for(group, title=None):
        """Buquê de destino: grupo adulto (e título adulto pelo
        XUI/TMDB na categorização automática) vai para o buquê
        adulto, quando escolhido; o resto, para o principal."""
        if adult_bouquet and (
                dest_adult.get(group or "Sem categoria")
                or normalize(title or "") in _adult_title_keys):
            return adult_bouquet
        return bouquet

    def _bq_ids_for(bq_name, bq_col):
        """Ids que já estão num buquê (conjunto, aceitando texto e número)."""
        if not bq_name or not hasattr(target, "bouquet_get"):
            return set()
        try:
            _bq = target.bouquet_get(bq_name)
            if _bq:
                return set(json.loads(_bq.get(bq_col) or "[]"))
        except Exception:
            pass
        return set()

    _corr = summary["correction"]
    _meta_cache: dict = {}
    _tmdb_key_holder = {"key": None, "loaded": False}

    def _tmdb_key():
        if not _tmdb_key_holder["loaded"]:
            _tmdb_key_holder["loaded"] = True
            try:
                _k, _l = target.get_tmdb_key() if hasattr(target, "get_tmdb_key") else ("", "pt-BR")
            except Exception:
                _k, _l = "", "pt-BR"
            _tmdb_key_holder["key"] = _k or ""
        return _tmdb_key_holder["key"]

    def _provider_meta():
        """Metadados do provedor por nome normalizado (capa, sinopse,
        elenco, diretor, gênero, avaliação, data, trailer). No modo M3U,
        uma só chamada à API do provedor; no modo API, os itens já
        trazem os metadados. Devolve {} se não houver fonte."""
        if kind not in ("movie", "series"):
            return {}
        out = {}
        # Metadados de TODAS as fontes mescladas, em ordem de
        # prioridade: o que a Fonte 1 já trouxe, a Fonte 2 não
        # sobrescreve. Falha de metadado não é falha da sincronia
        # (a lista já foi baixada) e o log nunca traz o link, que
        # costuma ter usuário/senha embutidos.
        def _merge_meta(_key, _meta):
            # Prioridade sem buraco: o valor da fonte anterior fica,
            # campo vazio dela é completado pela fonte seguinte.
            _cur = out.setdefault(_key, {})
            for _f, _v in (_meta or {}).items():
                if _v and not _cur.get(_f):
                    _cur[_f] = _v

        for _src_url in (urls or ([url] if url else [])):
            try:
                from .xtream import fetch_provider_meta
                for _k, _v in (fetch_provider_meta(
                        _src_url, kind) or {}).items():
                    _merge_meta(_k, _v)
            except Exception:  # noqa: BLE001
                from .sync_sources import host_of
                db.log("Metadados do provedor indisponíveis "
                       f"({host_of(_src_url)}); correção usa TMDB, "
                       "capa da lista e as outras fontes.",
                       level="warning", job_id=job_id)
        for _it in items:
            m = {}
            for _f in ("cover", "plot", "cast", "director", "genre", "release_date",
                       "trailer", "runtime", "year", "rating"):
                if getattr(_it, _f, None):
                    m[_f] = getattr(_it, _f)
            if _it.tvg_logo:
                m.setdefault("cover", _it.tvg_logo)
            if m:
                _key = normalize(_it.series or _it.name) if kind == "series" else normalize(_it.name)
                _merge_meta(_key, m)
        return out

    _provider_meta_holder = {"meta": None, "loaded": False}

    def _get_provider_meta():
        """Metadados do provedor carregados uma só vez por sincronia
        (a correção e a inserção de novos reutilizam o mesmo dicionário)."""
        if not _provider_meta_holder["loaded"]:
            _provider_meta_holder["loaded"] = True
            _provider_meta_holder["meta"] = _provider_meta()
        return _provider_meta_holder["meta"] or {}

    def _correct_series_rows(provider_meta, tmdb_key, bq_col, details=None):
        """Garante a linha de cada série em streams_series e o buquê."""
        if not hasattr(target, "series_details") or not hasattr(target, "ensure_series_row"):
            return
        try:
            existing = target.series_details()
        except Exception:
            existing = {}
        series_groups = {}
        for _it in items:
            _sname = _it.series or series_name_from_title(_it.name) or "Sem nome da série"
            _key = normalize(_sname)
            if _key not in series_groups:
                _g = _it.group or "Sem categoria"
                _dest_name, _dest_id = _dest_for(_sname, _g)
                series_groups[_key] = {"name": _sname, "dest": _dest_name,
                                       "dest_id": _dest_id, "group": _g}
        summary["correction_rows_total"] = len(series_groups)
        summary["correction_rows_processed"] = 0
        _save("running")
        # Enriquecimento TMDB em paralelo (5 ao mesmo tempo): antes era 1
        # busca por série, em sequência — ~20 min para 7.872 séries sem
        # nenhum feedback na tela. O cache evita repetir a mesma série.
        _need_meta = []
        for _key, _g in series_groups.items():
            if not _g["dest_id"]:
                continue
            _row = existing.get(_key)
            if (not _row) or (not _row.get("tmdb_id")) or (not _row.get("cover")):
                _need_meta.append((_key, _g["name"]))
        _enriched = {}
        summary["correction_enrich_total"] = len(_need_meta)
        summary["correction_enrich_processed"] = 0
        if _need_meta:
            def _one_meta(_kn):
                _k, _nm = _kn
                return _k, enrich_series_meta(_nm, provider_meta, tmdb_key, _meta_cache)
            with ThreadPoolExecutor(max_workers=5) as _pool:
                _futs = [_pool.submit(_one_meta, _kn) for _kn in _need_meta]
                _mdone = 0
                for _f in as_completed(_futs):
                    if job_id in ABORT_REQUESTS:
                        return
                    _mdone += 1
                    summary["correction_enrich_processed"] = _mdone
                    if _mdone % 50 == 0:
                        db.log(f"Correção (series): TMDB/capa de séries {_mdone}/{len(_need_meta)}.", job_id=job_id)
                        _save("running")
                    try:
                        _k3, _m3 = _f.result()
                        _enriched[_k3] = _m3
                    except Exception:
                        pass
            summary["correction_enrich_processed"] = len(_need_meta)
            _save("running")
        # Buquê de destino por série: adulta vai para o buquê adulto,
        # as demais para o buquê principal. Série no buquê errado é movida.
        _bq_main_ids = _bq_ids_for(bouquet, bq_col)
        _bq_adult_ids = _bq_ids_for(adult_bouquet, bq_col)
        _bq_add = {}
        _bq_remove = {}

        def _route_series_id(sid, group, title=None):
            _exp = _bq_for(group, title)
            _other = adult_bouquet if _exp == bouquet else bouquet
            _exp_ids = _bq_adult_ids if _exp == adult_bouquet and adult_bouquet else _bq_main_ids
            _other_ids = _bq_main_ids if _exp == adult_bouquet and adult_bouquet else _bq_adult_ids
            if sid not in _exp_ids and int(sid) not in _exp_ids:
                _bq_add.setdefault(_exp, []).append(sid)
            if _other and (sid in _other_ids or int(sid) in _other_ids):
                _bq_remove.setdefault(_other, []).append(sid)
        _row_n = 0
        for _key, _g in series_groups.items():
            if job_id in ABORT_REQUESTS:
                return
            if not _g["dest_id"]:
                continue
            _row_n += 1
            if _row_n % 10 == 0:
                summary["correction_rows_processed"] = _row_n
                _save("running")
            _row = existing.get(_key)
            _needs_tmdb = (not _row) or (not _row.get("tmdb_id")) or (not _row.get("cover"))
            if _needs_tmdb:
                _meta = _enriched.get(_key) or dict(provider_meta.get(_key) or {})
            else:
                _meta = dict(provider_meta.get(_key) or {})
            if not _row:
                try:
                    _sid = target.ensure_series_row(_g["name"], _g["dest_id"], _meta, existing)
                except Exception as exc:  # noqa: BLE001
                    db.log(f"Correção: não consegui criar a série {_g['name']} ({exc}).",
                           level="warning", job_id=job_id)
                    continue
                if _sid:
                    _corr["series"] += 1
                    _route_series_id(_sid, _g["group"], _g["name"])
                    existing[_key] = {"id": _sid, "title": _g["name"],
                                      "category_id": f"[{_g['dest_id']}]",
                                      "cover": _meta.get("cover") or "",
                                      "tmdb_id": _meta.get("tmdb_id")}
            else:
                _upd = {}
                if not _row.get("cover") and _meta.get("cover"):
                    _upd["cover"] = _meta["cover"]
                    _upd["cover_big"] = _meta["cover"]
                if not _row.get("tmdb_id") and _meta.get("tmdb_id"):
                    try:
                        _upd["tmdb_id"] = int(_meta["tmdb_id"])
                    except Exception:
                        pass
                _cat_val, _cat_changed = \
                    category_value_preserving_extras(
                        _row.get("category_id"), _g["dest_id"])
                if _cat_changed:
                    _upd["category_id"] = _cat_val
                    _corr["categoria"] += 1
                if _upd:
                    try:
                        target.update_series_row(_row["id"], _upd)
                        _corr["series"] += 1
                    except Exception:
                        pass
                _route_series_id(_row["id"], _g["group"], _g["name"])
        for _bq_name, _ids in _bq_add.items():
            if _bq_name and _ids and hasattr(target, "bouquet_add"):
                try:
                    _corr["buque"] += target.bouquet_add(_bq_name, bq_col, _ids, as_str=False)
                except Exception:
                    pass
        for _bq_name, _ids in _bq_remove.items():
            if _bq_name and _ids and hasattr(target, "bouquet_remove"):
                try:
                    target.bouquet_remove(_bq_name, bq_col, _ids, as_str=False)
                except Exception:
                    pass
        # Reparo dos vínculos episódio→série (streams_episodes): o XUI
        # conta temporadas/episódios da tela TV Series a partir dessa
        # tabela, e o painel nunca a preencheu — por isso as séries
        # sincronizadas mostravam 0 temporadas e 0 episódios. Só entram
        # episódios que já estão no banco (nada é duplicado: cada
        # (temporada, episódio) vincula um único stream; episódios
        # duplicados de sincronias antigas ficam como estão, sem vínculo
        # duplo). Episódio 0 (SxxE00, especial) é um episódio real e
        # também é vinculado; só fica de fora o episódio sem temporada
        # (sem SxxExx no nome). Séries que já têm todos os episódios
        # vinculados são puladas — na segunda corrida o reparo não custa
        # quase nada.
        if details and hasattr(target, "series_episode_links") and hasattr(target, "insert_episode_links"):
            try:
                _sids = [v["id"] for v in existing.values() if v.get("id")]
                _links = target.series_episode_links(_sids)
            except Exception:
                _links = {}
            _linked_by_series: dict = {}
            for (_sid, _sea, _ep), _stid in _links.items():
                _linked_by_series.setdefault(_sid, set()).add((_sea, _ep))
            _new_links = []
            for _gk, _g in _series_groups.items():
                _sid = (existing.get(_g["key"]) or {}).get("id")
                if not _sid:
                    continue
                _eps = _g["episodes"]
                _want = {(_e.season, _e.episode) for _e in _eps if _e.season}
                _have = _linked_by_series.get(_sid, set())
                if _want and _want <= _have:
                    continue  # série já toda vinculada
                _seen = set(_have)
                for _e in _eps:
                    if not _e.season:
                        continue
                    _ke = (_e.season, _e.episode)
                    if _ke in _seen:
                        continue
                    _rows = details.get(normalize(_e.name)) or []
                    if not _rows:
                        continue
                    _seen.add(_ke)
                    _new_links.append((_sid, _e.season, _e.episode, min(r["id"] for r in _rows)))
            if _new_links:
                try:
                    _corr["episodios"] += target.insert_episode_links(_new_links)
                except Exception as exc:  # noqa: BLE001
                    db.log(f"Correção: falha ao vincular episódios às séries ({exc}).",
                           level="error", job_id=job_id)
            _save("running")
        summary["correction_rows_processed"] = len(series_groups)
        _save("running")

    def _run_correction():
        """Fase de correção (Filmes e Séries): lê o banco e corrige os
        streams que já existem mas subiram errados — categoria fora do
        formato do XUI ('437' em vez de '[437]'), direct_source
        desligado, container, TMDB/capa ausentes e fora do buquê.
        NÃO toca em streams fora da lista M3U. Roda antes da trava de
        quantidade, para corrigir mesmo quando não há nada novo.
        Devolve o mapa de streams do alvo (nome -> [linhas]), para a
        sincronia reaproveitar a leitura sem varrer o banco de novo."""
        if kind not in ("movie", "series"):
            return None
        if getattr(target, "kind", "") != "xui":
            return None
        if not hasattr(target, "stream_details") or not hasattr(target, "fix_streams"):
            return None
        bq_col = {"movie": "bouquet_movies", "series": "bouquet_series"}[kind]
        # Metadados do provedor (1 chamada HTTP) em paralelo com a
        # leitura dos streams do alvo (1 varredura no MySQL): antes era
        # uma depois da outra, somando os dois tempos.
        import threading as _threading
        _meta_box: dict = {}
        _meta_thread = _threading.Thread(
            target=lambda: _meta_box.__setitem__("meta", _get_provider_meta()), daemon=True)
        _meta_thread.start()
        try:
            details = target.stream_details(kind)
        except Exception as exc:  # noqa: BLE001
            _meta_thread.join()
            db.log(f"Correção: não consegui ler os streams do alvo ({exc}).",
                   level="warning", job_id=job_id)
            return None
        _meta_thread.join()
        bq_as_str = kind == "movie"
        # Ids já em cada buquê (o de filmes guarda strings; o de séries, números).
        bq_ids = _bq_ids_for(bouquet, bq_col)
        bq_adult_ids = _bq_ids_for(adult_bouquet, bq_col)
        provider_meta = _meta_box.get("meta") or {}
        tmdb_key = _tmdb_key()
        if kind == "movie" and not tmdb_key and not provider_meta:
            db.log("Correção: sem chave TMDB no XUI e sem metadados do provedor — "
                   "TMDB/capa não poderão ser preenchidos.", level="warning", job_id=job_id)
        fixes = []
        bouquet_add = {}     # buquê -> ids a incluir
        bouquet_remove = {}  # buquê -> ids a retirar (conteúdo no buquê errado)
        enrich_jobs = []
        n = 0
        _corr_series_seen = set()
        for it in items:
            if job_id in ABORT_REQUESTS:
                return
            n += 1
            if kind == "series":
                # Progresso por série (não por episódio): a barra anda
                # enquanto a correção verifica os episódios.
                _sk3 = normalize(it.series or series_name_from_title(it.name) or "Sem nome da série")
                if _sk3 not in _corr_series_seen:
                    _corr_series_seen.add(_sk3)
                    summary["correction_series_processed"] = len(_corr_series_seen)
                    if len(_corr_series_seen) % 10 == 0:
                        _save("running")
            elif n % 5000 == 0:
                summary["correction_processed"] = n
                _save("running")
            rows_for_name = details.get(_norm_name(kind, it.name)) or []
            if not rows_for_name:
                continue
            dest, dest_id = _dest_for(
                _title_of(it), it.group or "Sem categoria")
            if not dest_id:
                continue
            expected_cat = f"[{dest_id}]" if kind == "movie" else str(dest_id)
            for ex in rows_for_name:
                row = {"id": ex["id"], "category_id": ex.get("category_id"),
                       "direct_source": ex.get("direct_source"),
                       "target_container": ex.get("target_container"),
                       "tmdb_id": ex.get("tmdb_id"), "stream_icon": ex.get("icon") or "",
                       "movie_properties": ex.get("movie_properties") or "",
                       "rating": ex.get("rating") or 0}
                changed = False
                if kind == "movie":
                    # Filme: corrige só a categoria principal e
                    # preserva as extras (Top 10 etc.). Episódio
                    # continua com o id puro, como já é no XUI.
                    _cat_val, _cat_changed = \
                        category_value_preserving_extras(
                            ex.get("category_id"), dest_id)
                    if _cat_changed:
                        row["category_id"] = _cat_val
                        _corr["categoria"] += 1
                        changed = True
                elif (ex.get("category_id") or "") != expected_cat:
                    row["category_id"] = expected_cat
                    _corr["categoria"] += 1
                    changed = True
                if ex.get("direct_source") != 1:
                    row["direct_source"] = 1
                    _corr["direct_source"] += 1
                    changed = True
                if (ex.get("target_container") or "") != "mp4":
                    row["target_container"] = "mp4"
                    _corr["direct_source"] += 1
                    changed = True
                if kind == "movie":
                    if not ex.get("tmdb_id") or not ex.get("icon") or not ex.get("movie_properties"):
                        enrich_jobs.append((it, ex, dest, row))
                elif not ex.get("icon"):
                    # Episódio sem capa: usa a capa da série.
                    _cover = (provider_meta.get(normalize(it.series or "")) or {}).get("cover") or it.tvg_logo or it.cover or ""
                    if _cover:
                        row["stream_icon"] = _cover
                        _corr["tmdb_capa"] += 1
                        changed = True
                if bouquet and kind == "movie":
                    # Buquê de filmes guarda ids de streams; o de séries guarda
                    # ids de streams_series (tratado em _correct_series_rows).
                    # Adulto vai para o buquê adulto; se estiver no normal,
                    # sai de lá. Normal no buquê adulto volta para o principal.
                    _exp_bq = _bq_for(it.group or "Sem categoria", _title_of(it))
                    _other_bq = adult_bouquet if _exp_bq == bouquet else bouquet
                    _exp_ids = bq_adult_ids if _exp_bq == adult_bouquet and adult_bouquet else bq_ids
                    _other_ids = bq_ids if _exp_bq == adult_bouquet and adult_bouquet else bq_adult_ids
                    _bid = str(ex["id"]) if bq_as_str else int(ex["id"])
                    if _bid not in _exp_ids and ex["id"] not in _exp_ids:
                        bouquet_add.setdefault(_exp_bq, []).append(ex["id"])
                        _corr["buque"] += 1
                    if _other_bq and (_bid in _other_ids or ex["id"] in _other_ids):
                        bouquet_remove.setdefault(_other_bq, []).append(ex["id"])
                if changed:
                    fixes.append(row)
            if n % 500 == 0:
                db.log(f"Correção ({kind}): {n}/{len(items)} verificados "
                       f"({_corr['categoria']} categoria, {_corr['direct_source']} direct/container, "
                       f"{len(enrich_jobs)} sem TMDB/capa, {_corr['buque']} fora do buquê).",
                       job_id=job_id)
        # Enriquecimento TMDB/capa dos filmes (em paralelo, com cache).
        if enrich_jobs:
            def _one(_job):
                _it, _ex, _dest, _row = _job
                return (_it, _ex, _dest, _row) + enrich_movie(
                    replace(_it, group=_dest), provider_meta, tmdb_key, _meta_cache)
            with ThreadPoolExecutor(max_workers=5) as pool:
                futs = [pool.submit(_one, j) for j in enrich_jobs]
                _done_n = 0
                for f in as_completed(futs):
                    _done_n += 1
                    if _done_n % 200 == 0:
                        db.log(f"Correção ({kind}): TMDB/capa {_done_n}/{len(enrich_jobs)}.",
                               job_id=job_id)
                    try:
                        (_it, _ex, _dest, _row, _tmdb_id, _icon, _props,
                         _rating, _year) = f.result()
                    except Exception:
                        continue
                    _filled = False
                    if _tmdb_id and not _ex.get("tmdb_id"):
                        try:
                            _row["tmdb_id"] = int(_tmdb_id)
                            _filled = True
                        except Exception:
                            pass
                    if _icon and not _ex.get("icon"):
                        _row["stream_icon"] = _icon
                        _filled = True
                    if _props and not _ex.get("movie_properties"):
                        _row["movie_properties"] = _props
                        _filled = True
                    if _rating and not _ex.get("rating"):
                        _row["rating"] = _rating
                        _filled = True
                    if _filled:
                        _corr["tmdb_capa"] += 1
                        if _row not in fixes:
                            fixes.append(_row)
        if fixes:
            try:
                target.fix_streams(fixes)
            except Exception as exc:  # noqa: BLE001
                db.log(f"Correção: falha ao gravar as correções ({exc}).",
                       level="error", job_id=job_id)
        for _bq_name, _ids in bouquet_add.items():
            if _bq_name and _ids and hasattr(target, "bouquet_add"):
                try:
                    target.bouquet_add(_bq_name, bq_col, _ids, as_str=bq_as_str)
                except Exception as exc:  # noqa: BLE001
                    db.log(f"Correção: falha ao incluir no buquê ({exc}).",
                           level="error", job_id=job_id)
        for _bq_name, _ids in bouquet_remove.items():
            if _bq_name and _ids and hasattr(target, "bouquet_remove"):
                try:
                    target.bouquet_remove(_bq_name, bq_col, _ids, as_str=bq_as_str)
                except Exception as exc:  # noqa: BLE001
                    db.log(f"Correção: falha ao retirar do buquê ({exc}).",
                           level="error", job_id=job_id)
        if kind == "series":
            _correct_series_rows(provider_meta, tmdb_key, bq_col, details)
        summary["correction_total"] = sum(_corr.values())
        summary["phase"] = "sincronia"
        _save("running")
        if summary["correction_total"]:
            db.log(f"Correção ({kind}) concluída: {summary['correction_total']} correções — "
                   f"{_corr['categoria']} categoria, {_corr['direct_source']} direct/container, "
                   f"{_corr['tmdb_capa']} TMDB/capa, {_corr['buque']} buquê, {_corr['series']} séries, "
                   f"{_corr['episodios']} episódios vinculados.",
                   job_id=job_id)
        return details

    # Do zero não há nada para corrigir: o conteúdo antigo foi apagado.
    _details = None if _fresh else _run_correction()
    if job_id in ABORT_REQUESTS:
        summary["status"] = "aborted"
        summary["details"].append("Sincronia abortada pelo usuário.")
        _save("aborted")
        _close_target()
        return summary

    # Trava de quantidade: não se aplica no modo do zero (o alvo foi
    # apagado e virou 0, então sempre há diferença).
    if not _fresh and m3u_qty == target_qty:
        summary["blocked_by_quantity_gate"] = True
        summary["status"] = "blocked"
        msg = (f"Trava de quantidade: lista e alvo têm a mesma quantidade "
               f"de {kind} ({m3u_qty}). Sincronia não executada.")
        db.log(msg, level="warning", job_id=job_id)
        summary["details"].append(msg)
        _save("blocked")
        _close_target()
        return summary

    summary["phase"] = "sincronia"
    _save("running")

    # Índices do alvo carregados uma só vez (buscar item por item numa
    # lista de 30 mil seria lento demais).
    # Séries usam um índice por série (episódios agrupados) e COMPLETO: o
    # índice por nome é limitado a 100 mil itens e o alvo tem 266 mil
    # episódios. Filmes/canais continuam com o índice por nome.
    index = {}
    target_series = {}
    if kind == "series":
        # Reaproveita a varredura da correção (stream_details já trouxe
        # TODOS os episódios com o link): antes a sincronia varria o
        # banco de novo aqui (~9 s parados). Cai para series_index() se
        # a correção não tiver rodado / não tiver trazido nada.
        if _details:
            try:
                from .normalize import SERIES_EP_RE
                for _nk, _rows in _details.items():
                    _sk = normalize(series_name_from_title(_nk) or _nk)
                    _epm = SERIES_EP_RE.search(_nk)
                    _ek = (int(_epm.group(1)), int(_epm.group(2))) if _epm else ("nome", _nk)
                    for _r in _rows:
                        target_series.setdefault(_sk, {})[_ek] = {"id": _r["id"], "source": _r.get("source") or []}
            except Exception:
                target_series = {}
        if not target_series:
            try:
                target_series = target.series_index() if hasattr(target, "series_index") else {}
            except Exception:
                target_series = {}
    else:
        try:
            index = target.name_index(kind) if hasattr(target, "name_index") else {}
        except Exception:
            index = {}

    def _track_added(dest, name):
        summary["added_counts"][dest] = summary["added_counts"].get(dest, 0) + 1
        total_names = sum(len(v) for v in summary["added_by_cat"].values())
        if total_names < 5000:
            summary["added_by_cat"].setdefault(dest, []).append(name)
        else:
            summary["added_overflow"] += 1


    def _log_item(name, action, episodes=0):
        entry = {"name": name, "action": action}
        if episodes:
            entry["episodes"] = episodes
        summary["log"].append(entry)
        if len(summary["log"]) > 300:
            del summary["log"][:-300]

    def _series_display(item):
        # Episódios sem nome de série na M3U (só "S01E09") não podem
        # aparecer como se fossem séries: vão para "Sem nome da série".
        return item.series or series_name_from_title(item.name) or "Sem nome da série"

    def _ep_key(item):
        if item.season and item.episode:
            return (item.season, item.episode)
        return ("nome", normalize(item.name))

    def _run_series():
        """Sincronia por série, não por episódio: cada série é decidida
        inteira de uma vez. Série nova -> todos os episódios em lote.
        Série existente sem episódio novo -> pula a série inteira, sem
        nenhuma escrita. Série existente com episódios novos -> insere
        só os novos (e atualiza links mudados), em lote. Um commit por série."""
        # Grupos já calculados antes da correção (a barra nasce em séries).
        groups = _series_groups
        order = _series_order
        summary["series_total"] = len(order)
        summary["phase"] = "sincronia"
        _save("running")
        # Id da linha de cada série em streams_series (para vincular os
        # episódios novos em streams_episodes — é de lá que o XUI tira
        # SEASONS/EPISODES). A correção já criou as linhas das séries da
        # lista; aqui é só o mapa título -> id.
        _series_row_ids: dict = {}
        _series_row_covers: dict = {}
        if hasattr(target, "series_details"):
            try:
                _details_rows = target.series_details()
                _series_row_ids = {k: v["id"] for k, v in _details_rows.items() if v.get("id")}
                _series_row_covers = {k: v.get("cover") or "" for k, v in _details_rows.items()}
            except Exception:
                _series_row_ids = {}
                _series_row_covers = {}
        for gkey in order:
            if job_id in ABORT_REQUESTS:
                summary["status"] = "aborted"
                summary["details"].append("Sincronia abortada pelo usuário.")
                db.log(f"Sincronia {kind} abortada pelo usuário em {summary['series_processed']}/{summary['series_total']} séries "
                       f"({summary['inserted']} episódios inseridos, {summary['updated']} atualizados, "
                       f"{summary['skipped']} pulados).", level="warning", job_id=job_id)
                _save("aborted")
                return "aborted"
            g = groups[gkey]
            eps = g["episodes"]
            skey = g["key"]
            dest = g["category"]
            existing_eps = target_series.get(skey, {})
            is_new_series = skey not in target_series
            new_items = []
            changed = []
            skipped_n = 0
            for ep in eps:
                ex = existing_eps.get(_ep_key(ep))
                if ex is None:
                    new_items.append(ep)
                elif (ex.get("source") or []) == ([ep.url] if ep.url else []):
                    skipped_n += 1
                else:
                    changed.append((_ep_key(ep), ex["id"], [ep.url] if ep.url else []))
            if not new_items and not changed:
                summary["skipped"] += len(eps)
                summary["series_skipped_count"] += 1
                _log_item(g["name"], "pulada", len(eps))
            else:
                if new_items:
                    _new_ids = target.insert_many([
                        replace(ep, group=dest,
                                category_id=(g.get("dest_id")
                                             if auto_active else None))
                        for ep in new_items])
                    # Vincula os episódios novos à série em streams_episodes
                    # (é de lá que o XUI tira SEASONS/EPISODES): sem isso a
                    # série nova nasce com 0 temporadas e 0 episódios.
                    _sid = _series_row_ids.get(skey)
                    if not _sid and g.get("dest_id") and hasattr(target, "ensure_series_row"):
                        try:
                            _sid = target.ensure_series_row(
                                g["name"], g["dest_id"], _get_provider_meta().get(skey, {}))
                            if _sid:
                                _series_row_ids[skey] = _sid
                        except Exception:
                            _sid = None
                    if _sid and isinstance(_new_ids, list) and len(_new_ids) == len(new_items) \
                            and hasattr(target, "insert_episode_links"):
                        _links = [(_sid, ep.season, ep.episode, nid)
                                  for ep, nid in zip(new_items, _new_ids)
                                  if ep.season]
                        if _links:
                            try:
                                _corr["episodios"] += target.insert_episode_links(_links)
                            except Exception:
                                pass
                    # Logo nas capas: série NOVA entra na fila para
                    # receber a capa personalizada em segundo plano
                    # depois da sincronia (gerar capa não trava aqui).
                    # Banner/vídeo das novidades: série nova ou com
                    # episódio novo entra na lista (adulto fora).
                    _want_cover = cover_collector is not None \
                        and is_new_series
                    _want_promo = new_items_collector is not None \
                        and len(new_items_collector) < 500 \
                        and not dest_adult.get(
                            g.get("group") or "Sem categoria") \
                        and normalize_category(dest) \
                        not in _adult_cat_names \
                        and skey not in _adult_title_keys
                    if _want_cover or _want_promo:
                        _orig_cover = (
                            _series_row_covers.get(skey)
                            or (_get_provider_meta().get(skey) or {}).get("cover")
                            or next((ep.cover or ep.tvg_logo
                                     for ep in new_items
                                     if ep.cover or ep.tvg_logo), ""))
                        if _want_promo:
                            new_items_collector.append({
                                "name": g["name"],
                                "cover": _orig_cover or "",
                                "category": dest})
                        _ep_ids = (_new_ids if isinstance(_new_ids, list)
                                   else [])
                        if _want_cover and _orig_cover \
                                and (_sid or _ep_ids):
                            cover_collector.append({
                                "kind": "series",
                                "id": _sid or _ep_ids[0],
                                "name": g["name"],
                                "original_url": _orig_cover,
                                "episode_ids": [] if _sid else _ep_ids})
                    for ep in new_items:
                        existing_eps[_ep_key(ep)] = {"id": None, "source": [ep.url] if ep.url else []}
                if changed:
                    target.update_many([(cid, links) for _, cid, links in changed])
                    for ekey, cid, links in changed:
                        existing_eps[ekey] = {"id": cid, "source": links}
                target_series[skey] = existing_eps
                summary["inserted"] += len(new_items)
                summary["updated"] += len(changed)
                summary["skipped"] += skipped_n
                if is_new_series:
                    series_added_map[(dest, skey)] = {"name": g["name"], "category": dest, "episodes": len(new_items)}
                    summary["series_new_count"] += 1
                    _log_item(g["name"], "inserida", len(new_items))
                elif new_items:
                    series_updated_map[(dest, skey)] = {"name": g["name"], "category": dest, "episodes": len(new_items)}
                    summary["series_updated_count"] += 1
                    _log_item(g["name"], "atualizada", len(new_items))
                else:
                    # Só troca de link em episódios que já existiam: conta
                    # como atualizado, mas não é episódio novo.
                    _log_item(g["name"], "atualizada")
            summary["processed"] += len(eps)
            summary["series_processed"] += 1
            if summary["series_processed"] % 10 == 0 or summary["series_processed"] == summary["series_total"]:
                _save("running")
            if summary["processed"] // 500 != (summary["processed"] - len(eps)) // 500:
                db.log(f"Sincronia {kind}: {summary['series_processed']}/{summary['series_total']} séries "
                       f"({summary['processed']} episódios, {summary['inserted']} inseridos, "
                       f"{summary['updated']} atualizados, {summary['skipped']} pulados)", job_id=job_id)
        return "ok"

    _new_movie_ids = []        # filmes novos -> buquê principal no fim
    _new_adult_movie_ids = []  # filmes adultos novos -> buquê adulto no fim

    try:
        if kind == "series":
            if _run_series() == "aborted":
                return summary
        for pos, item in enumerate(items if kind != "series" else [], 1):
            if job_id in ABORT_REQUESTS:
                summary["status"] = "aborted"
                summary["details"].append("Sincronia abortada pelo usuário.")
                db.log(f"Sincronia {kind} abortada pelo usuário em {pos - 1}/{total} itens "
                       f"({summary['inserted']} inseridos, {summary['updated']} atualizados, "
                       f"{summary['skipped']} pulados).", level="warning", job_id=job_id)
                _save("aborted")
                return summary
            cat_name = item.group or "Sem categoria"
            dest, dest_id = _dest_for(item.name, cat_name)
            existing = index.get(_norm_name(kind, item.name))
            new_links = [item.url] if item.url else []
            if existing is None:
                new_item = replace(
                    item, group=dest,
                    category_id=dest_id if auto_active else None)
                if kind == "movie" and getattr(target, "kind", "") == "xui":
                    # Filme novo já sobe com TMDB/capa/metadados.
                    _tmdb_id, _icon, _props, _rating, _year = enrich_movie(
                        new_item, _get_provider_meta(), _tmdb_key(), _meta_cache)
                    new_item = replace(new_item, tmdb_id=_tmdb_id,
                                       tvg_logo=_icon or new_item.tvg_logo,
                                       cover=_icon or new_item.cover,
                                       movie_properties=_props, rating=_rating,
                                       year=_year)
                _new_id = target.insert(new_item)
                # Logo nas capas: filme NOVO entra na fila para
                # receber a capa personalizada em segundo plano
                # depois da sincronia (gerar capa não trava aqui).
                if cover_collector is not None and kind == "movie" and _new_id:
                    _orig_cover = new_item.tvg_logo or new_item.cover or ""
                    if _orig_cover:
                        cover_collector.append({
                            "kind": "movie", "id": _new_id,
                            "name": item.name,
                            "original_url": _orig_cover,
                            "episode_ids": []})
                # Banner/vídeo das novidades: filme novo entra na
                # lista para gerar em segundo plano depois (adulto
                # fora do material de divulgação).
                if new_items_collector is not None \
                        and kind == "movie" \
                        and len(new_items_collector) < 500 \
                        and not dest_adult.get(cat_name) \
                        and normalize(item.name) \
                        not in _adult_title_keys:
                    new_items_collector.append({
                        "name": item.name,
                        "cover": new_item.tvg_logo
                        or new_item.cover or "",
                        "category": dest})
                if kind == "movie" and bouquet and _new_id:
                    if dest_adult.get(cat_name) or \
                            normalize(item.name) in _adult_title_keys:
                        _new_adult_movie_ids.append(_new_id)
                    else:
                        _new_movie_ids.append(_new_id)
                index[_norm_name(kind, item.name)] = {"id": _new_id, "source": new_links}
                summary["inserted"] += 1
                _log_item(item.name, "inserido")
                _track_added(dest, item.name)
                if len(summary["details"]) < 200:
                    summary["details"].append(f"Novo {kind}: {item.name}")
            elif (existing.get("source") or []) == new_links:
                summary["skipped"] += 1
                _log_item(item.name, "pulado")
            else:
                target.update_source(existing["id"], new_links)
                index[_norm_name(kind, item.name)] = {**existing, "source": new_links}
                summary["updated"] += 1
                _log_item(item.name, "atualizado")
                if len(summary["details"]) < 200:
                    summary["details"].append(f"Atualizado {kind}: {item.name} (link alterado)")
            summary["processed"] = pos
            if pos % 50 == 0 or pos == total:
                _save("running")
                if pos % 500 == 0:
                    db.log(f"Sincronia {kind}: {pos}/{total} processados "
                           f"({summary['inserted']} inseridos, {summary['updated']} atualizados, "
                           f"{summary['skipped']} pulados)", job_id=job_id)
    except Exception as exc:  # noqa: BLE001
        summary["status"] = "error"
        summary["details"].append(f"Erro na sincronia: {exc}")
        db.log(f"Sincronia {kind} ERRO: {exc}", level="error", job_id=job_id)
        _save("error")
        return summary
    finally:
        _close_target()

    # Filmes novos entram no buquê escolhido (o XUI só serve no buquê
    # o que está na lista JSON do buquê). Adultos vão para o buquê adulto.
    if kind == "movie" and getattr(target, "kind", "") == "xui" \
            and hasattr(target, "bouquet_add"):
        try:
            _added = 0
            if bouquet and _new_movie_ids:
                _added += target.bouquet_add(bouquet, "bouquet_movies", _new_movie_ids, as_str=True)
            if adult_bouquet and _new_adult_movie_ids:
                _added += target.bouquet_add(adult_bouquet, "bouquet_movies", _new_adult_movie_ids, as_str=True)
            if _added:
                summary["correction"]["buque"] += _added
                summary["correction_total"] = sum(summary["correction"].values())
        except Exception:
            pass

    if len(summary["details"]) == 200:
        summary["details"].append("… (detalhes limitados aos 200 primeiros itens)")
    # O total de correções inclui os episódios vinculados durante a
    # sincronia (não só os da fase de correção).
    summary["correction_total"] = sum(summary["correction"].values())
    db.log(f"Sincronia {kind} concluída: {summary['inserted']} inseridos, "
           f"{summary['updated']} atualizados, {summary['skipped']} pulados.",
           job_id=job_id)
    _save("done")
    return summary


def report_text(summary: dict) -> str:
    if str(summary.get("kind") or "").startswith("tmdb-"):
        label = "filmes" if summary["kind"] == "tmdb-movie" else "séries"
        lines = [f"Relatório da Correção TMDB — {label}",
                 f"Job: {summary['job_id']}",
                 f"Total no XUI: {summary.get('total_all', 0)} | "
                 f"com falta: {summary.get('missing', 0)} | "
                 f"completos: {summary.get('complete', 0)}"]
        if summary["kind"] == "tmdb-series":
            lines.append(
                f"Episódios: {summary.get('episodes_total', 0)} no total | "
                f"{summary.get('episodes_missing', 0)} com falta | "
                f"{summary.get('episodes_corrected', 0)} corrigidos")
        lines.append(
            f"Processados: {summary.get('processed', 0)}/{summary.get('total', 0)} | "
            f"Corrigidos: {summary.get('corrected', 0)} | "
            f"Não encontrados no TMDB: {summary.get('not_found', 0)} | "
            f"Erros: {summary.get('errors', 0)} | "
            f"Sem alteração: {summary.get('unchanged', 0)}")
        if summary.get("series_corrected"):
            lines.append("")
            lines.append("Corrigido por série:")
            for e in summary["series_corrected"]:
                parts = []
                if e.get("series"):
                    parts.append("série")
                if e.get("episodes"):
                    parts.append(f"{e['episodes']} episódio(s)")
                lines.append(f"› {e['name']} ({', '.join(parts)})")
            if summary.get("series_overflow"):
                lines.append(f"(+ {summary['series_overflow']} outras séries)")
        if summary.get("not_found_examples"):
            lines.append("")
            lines.append("Não encontrados no TMDB (exemplos):")
            lines.extend(f"• {n}" for n in summary["not_found_examples"])
        if summary.get("error_examples"):
            lines.append("")
            lines.append("Erros (exemplos):")
            lines.extend(f"• {n}" for n in summary["error_examples"])
        if summary.get("details"):
            lines.append("")
            lines.extend(summary["details"])
        return "\n".join(lines) + "\n"
    lines = [f"Relatório de sincronia — {summary['kind']} (buquê: {summary['bouquet'] or 'todos'})",
             f"Job: {summary['job_id']}",
             f"Quantidade na lista M3U: {summary['m3u_qty']}",
             f"Quantidade no alvo antes: {summary['target_qty_before']}",
             f"Inseridos: {summary['inserted']} | Atualizados: {summary['updated']} | Pulados: {summary['skipped']}",
             f"Categorias reaproveitadas: {summary['categories_reused']} | Criadas: {summary['categories_created']}"]
    for _src in summary.get("sources") or []:
        _metodo = "API" if _src.get("method") == "api" else "M3U"
        lines.append(
            f"Fonte {_src.get('index')} ({_metodo}, {_src.get('host') or 'sem host'}): "
            f"{_src.get('titles', 0)} títulos na fonte, "
            f"{_src.get('kept_items', 0)} itens entraram na mesclagem, "
            f"{_src.get('duplicates_skipped', 0)} repetidos ignorados "
            "por já existirem nas fontes anteriores.")
    _auto = summary.get("auto_category") or {}
    if _auto.get("mode") in ("platform", "genre"):
        _mode_label = ("plataforma" if _auto["mode"] == "platform"
                       else "gênero")
        if _auto.get("applied"):
            lines.append(
                f"Categorização automática por {_mode_label}: "
                f"{_auto.get('classified', 0)} títulos "
                f"classificados em "
                f"{_auto.get('categories_count', 0)} categorias, "
                f"{_auto.get('reserve', 0)} na categoria de "
                f"reserva, {_auto.get('adult_excluded', 0)} "
                "adultos fora da automação (fluxo manual).")
            for _cat in _auto.get("categories") or []:
                lines.append(f"  {_cat['name']}: {_cat['items']}")
        elif _auto.get("warning"):
            lines.append(_auto["warning"])
    _promo = summary.get("promo") or {}
    if _promo:
        _label = "filmes" if summary.get("kind") == "movie" \
            else "séries"
        if _promo.get("generated"):
            _parts = []
            if _promo.get("banner"):
                _parts.append("banner")
            if _promo.get("video"):
                _parts.append("vídeo de apresentação")
            lines.append(
                f"Banner/vídeo das novidades de {_label}: "
                f"{' e '.join(_parts)} gerado(s) com "
                f"{_promo.get('shown_count', 0)} capa(s) de "
                f"{_promo.get('new_count', 0)} novidade(s) — "
                "baixe no bloco Banner e vídeo das novidades "
                f"da tela de sincronia de {_label}.")
            if _promo.get("warning"):
                lines.append(_promo["warning"])
        elif _promo.get("error"):
            lines.append(
                f"Banner/vídeo das novidades de {_label}: não "
                f"foi possível gerar ({_promo['error']}). A "
                "sincronia não foi afetada.")
        elif _promo.get("skipped"):
            lines.append(
                f"Banner/vídeo das novidades de {_label}: "
                f"{_promo['skipped']}")
        elif _promo.get("job_id"):
            lines.append(
                f"Banner/vídeo das novidades de {_label}: "
                "gerando em segundo plano com "
                f"{_promo.get('new_count', 0)} novidade(s) — "
                "acompanhe e baixe no bloco Banner e vídeo das "
                f"novidades da tela de sincronia de {_label}.")
    _adv = summary.get("advanced") or {}
    if summary.get("mode") == "advanced" and _adv:
        _label = "filmes" if summary["kind"] == "movie" else "séries"
        if _adv.get("phase") == "preview":
            _c = _adv.get("counts") or {}
            lines.append(
                f"Sincronia avançada de {_label} — PRÉVIA (nada foi "
                f"alterado): {_c.get('matched', 0)} casados (só "
                f"trocam o link), {_c.get('new', 0)} só na lista "
                f"nova, {_c.get('orphans', 0)} só no banco, "
                f"{_c.get('review', 0)} para revisão, "
                f"{_c.get('unchanged', 0)} já iguais, "
                f"{_adv.get('adult_discarded', 0)} adulto(s) novo(s) "
                "descartado(s). Aplique na tela de sincronia depois "
                "de conferir.")
        else:
            lines.append(
                f"Sincronia avançada de {_label}: "
                f"{_adv.get('link_swapped', 0)} trocaram só o link "
                f"(ID, nome, capa e categoria preservados), "
                f"{_adv.get('inserted_new', 0)} entraram novos, "
                f"{_adv.get('review_left', 0)} ficaram para "
                f"revisão, {_adv.get('removed_orphans', 0)} "
                "removidos por decisão do cliente, "
                f"{_adv.get('adult_discarded', 0)} adulto(s) "
                "novo(s) descartado(s).")
    if summary["blocked_by_quantity_gate"]:
        lines.append("BLOQUEADO pela trava de quantidade: sem diferença, nada foi alterado.")
    _wiped = summary.get("wiped") or {}
    if summary.get("mode") == "fresh" and _wiped:
        lines.append(f"Modo do zero: apagados {_wiped.get('streams', 0)} streams, "
                     f"{_wiped.get('series_rows', 0)} séries, "
                     f"{_wiped.get('episode_links', 0)} vínculos de episódios e "
                     f"{_wiped.get('categories_deleted', 0)} categorias antigas; "
                     f"{_wiped.get('categories_created', 0)} categorias recriadas na ordem da lista.")
    lines.append("")
    lines.extend(summary["details"])
    _corr = summary.get("correction") or {}
    _ctot = summary.get("correction_total") or 0
    if _ctot:
        lines.append("")
        lines.append(f"Correção de itens já existentes: {_ctot} correções — "
                     f"{_corr.get('categoria', 0)} categoria, "
                     f"{_corr.get('direct_source', 0)} direct source/container, "
                     f"{_corr.get('tmdb_capa', 0)} TMDB/capa, "
                     f"{_corr.get('buque', 0)} incluídos no buquê, "
                     f"{_corr.get('series', 0)} séries, "
                     f"{_corr.get('episodios', 0)} episódios vinculados às séries.")
    if summary.get("log"):
        lines.append("")
        lines.append("Últimos itens processados (nome — ação):")
        lines.extend(f"{e['action']}: {e['name']}" for e in summary["log"])
    lines.append("")
    lines.append(added_text(summary["kind"], summary))
    return "\n".join(lines)
