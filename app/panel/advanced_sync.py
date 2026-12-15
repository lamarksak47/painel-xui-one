"""Sincronia avançada de filmes/séries (troca de fornecedor).

Caso de uso (Alan, 2026-12-14): o cliente troca o fornecedor de VOD.
A lista nova tem os mesmos títulos, organizada diferente e com links
diferentes. Apagar tudo e subir do zero muda os IDs e quebra o
aplicativo do cliente final (favorito/continuar assistindo apontam
para um ID que não existe mais). A avançada casa a lista nova com o
catálogo que já está no banco e troca SÓ o link: ID, nome, capa,
categoria, buquê e posição ficam intactos.

Fluxo em duas fases, sempre manual (a automática nunca usa este modo):
1. Prévia (somente leitura): baixa a lista nova, casa com o catálogo
   por índice em memória (TMDB primeiro, depois nome normalizado+ano
   sem marca de qualidade) e mostra três grupos — casados (só trocam
   o link), só na lista nova (o cliente decide se entram) e só no
   banco (o cliente decide se ficam ou saem). Casamento duvidoso vai
   para revisão, nunca é aplicado no chute. Nada é alterado.
2. Aplicação (só depois da confirmação na prévia): relê a lista nova,
   recalcula o casamento e aplica as decisões do cliente. Casado é um
   UPDATE só da fonte pelo ID existente — garantia testada igual à do
   Refazer capas (sem recriar item, sem mudar ID/categoria/buquê/capa).

Incremental: depois da primeira aplicação, o casamento lista->ID e o
retrato dos links ficam guardados por painel/tipo. Nas próximas, item
casado e inalterado é pulado sem recasar; só entra no processamento o
que é novo ou o que mudou de link. Quantidade e links iguais: nem
começa (prévia volta "sem diferença").

Item novo entra na categoria em camadas: mapeamento salvo do cliente
manda; depois categoria de mesmo nome no XUI; sem correspondente, o
gênero (do provedor ou do TMDB) procura uma categoria existente que
combine; última saída, a categoria "Recém adicionados".

Adulto: sem TMDB e com nome genérico, casamento seguro não existe.
Adulto novo sem casamento é descartado (não entra); adulto que já
está no banco fica como está, nunca é apagado nem entra no grupo
"só no banco". Conteúdo comum sem casamento nunca é descartado no
automático: vai para revisão/prévia.

Isolamento: estado, prévia e decisões são do painel (settings do
TenantDB daquele painel) e do tipo — filmes não interferem em séries.
Nenhum link de fonte entra em log, relatório ou prévia: só nomes,
categorias e contagens.
"""
import hashlib
import json
import secrets
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import replace
from datetime import datetime
from zoneinfo import ZoneInfo

from . import auto_category as auto_cat
from .catalog_cleanup import quality_of
from .m3u import series_name_from_title
from .normalize import normalize, normalize_category
from .sync import ABORT_REQUESTS, enrich_movie, enrich_series_meta
from .sync_sources import title_key

KINDS = ("movie", "series")
RECENT_CATEGORY = "Recém adicionados"
_SAMPLE = 200          # exemplos por grupo na prévia (nomes, sem link)
_GENRE_WORKERS = 8


def clean_config(raw):
    """Opções da avançada daquele tipo (guardadas na config de
    sincronia do tipo): manter o link antigo como reserva e o que
    fazer com item novo (perguntar na prévia ou entrar direto)."""
    raw = raw if isinstance(raw, dict) else {}
    return {
        "keep_old_link": bool(raw.get("keep_old_link")),
        "new_items": raw.get("new_items")
        if raw.get("new_items") in ("ask", "auto") else "ask",
    }


def _link_hash(url):
    return hashlib.sha256((url or "").encode("utf-8")).hexdigest()[:16]


def _state_key(kind):
    return f"advanced_sync_state_{kind}"


def load_state(db, kind):
    try:
        raw = db.get_setting(_state_key(kind))
        state = json.loads(raw) if raw else {}
    except Exception:
        state = {}
    if not isinstance(state, dict):
        state = {}
    state.setdefault("map", {})
    state.setdefault("series", {})
    state.setdefault("kept_orphans", [])
    state.setdefault("declined_new", {})
    return state


def save_state(db, kind, state):
    db.set_setting(_state_key(kind),
                   json.dumps(state, ensure_ascii=False))


def _year_of(name, year=0):
    try:
        year = int(year or 0)
    except Exception:
        year = 0
    if year:
        return year
    for tok in normalize(name).split():
        if len(tok) == 4 and tok.isdigit() \
                and 1900 <= int(tok) <= 2099:
            return int(tok)
    return 0


def _base_key(name):
    """Chave do título sem ano (para casar quando um lado não informa
    o ano): title_key já tira qualidade; aqui sai também o ano."""
    key = title_key(name)
    toks = [t for t in key.split()
            if not (t.startswith("ano") and t[3:].isdigit())]
    return " ".join(toks)


def _item_keys(name, tmdb_id, year=0):
    keys = []
    if tmdb_id:
        keys.append(f"tmdb:{tmdb_id}")
    key = title_key(name, year)
    if key:
        keys.append(f"title:{key}")
    return keys


class _Matcher:
    """Índice em memória do catálogo existente: TMDB, nome+ano e
    nome sem ano. Casamento nunca chuta: candidato único casa;
    vários candidatos (sem desempate por qualidade) vão para revisão."""

    def __init__(self, catalog):
        self.by_id = {}
        self.by_tmdb = {}
        self.by_title = {}
        self.by_base = {}
        for row in catalog:
            self.by_id[int(row["id"])] = row
            if row.get("tmdb_id"):
                self.by_tmdb.setdefault(
                    str(row["tmdb_id"]), []).append(row)
            self.by_title.setdefault(
                title_key(row["name"], row.get("year") or 0),
                []).append(row)
            self.by_base.setdefault(
                _base_key(row["name"]), []).append(row)
        self.claimed = set()
        # Candidatos de casamento duvidoso: estão em revisão, então
        # nunca caem no grupo só-no-banco (não podem ser removidos
        # por decisão em bloco enquanto o cliente não resolve).
        self.review_ids = set()

    def _pick(self, candidates, name, category=""):
        """(linha, ambíguo): desempata variantes de qualidade do
        mesmo título (Full HD/4K/cinema são itens distintos no banco
        e continuam distintos aqui)."""
        free = [c for c in candidates
                if int(c["id"]) not in self.claimed]
        if not free:
            return None, bool(candidates)
        if len(free) == 1:
            return free[0], False
        want = quality_of(name, category)
        if want:
            same = [c for c in free
                    if quality_of(c["name"],
                                  c.get("category") or "") == want]
            if len(same) == 1:
                return same[0], False
            if same:
                free = same
        self.review_ids.update(int(c["id"]) for c in free)
        return None, True

    def match(self, name, tmdb_id="", year=0, category=""):
        """(linha ou None, motivo) — motivo: tmdb/nome/ambiguo/nenhum."""
        if tmdb_id:
            cands = self.by_tmdb.get(str(tmdb_id)) or []
            if cands:
                row, amb = self._pick(cands, name, category)
                if row:
                    return row, "tmdb"
                if amb:
                    return None, "ambiguo"
        key = title_key(name, year)
        cands = self.by_title.get(key) or []
        if cands:
            row, amb = self._pick(cands, name, category)
            if row:
                return row, "nome"
            if amb:
                return None, "ambiguo"
        # Sem ano de um dos lados: nome sem ano, só se único e com
        # anos compatíveis (iguais ou um deles desconhecido).
        cands = self.by_base.get(_base_key(name)) or []
        want_year = _year_of(name, year)
        compat = [c for c in cands
                  if not want_year or not _year_of(
                      c["name"], c.get("year") or 0)
                  or _year_of(c["name"],
                              c.get("year") or 0) == want_year]
        if compat:
            row, amb = self._pick(compat, name, category)
            if row:
                return row, "nome"
            if amb:
                return None, "ambiguo"
        return None, "nenhum"

    def claim(self, row):
        self.claimed.add(int(row["id"]))


def _adult_groups(items, adult_map, mappings, categories):
    """Grupos da lista que são conteúdo adulto: marcados pelo
    cliente ou cujo destino já é categoria adulta no XUI."""
    adult_cat_names = {normalize_category(c["name"])
                       for c in categories if c.get("is_adult")}
    out = set()
    for item in items:
        group = item.group or "Sem categoria"
        if group in out:
            continue
        dest = (mappings or {}).get(group) or group
        if (adult_map or {}).get(group) \
                or normalize_category(dest) in adult_cat_names \
                or normalize_category(group) in adult_cat_names:
            out.add(group)
    return out


def _genre_category(genre, categories, kind):
    """Categoria existente que combina com o gênero: segmento exato
    depois do '|' (FILMES | AÇÃO), nome igual ao gênero ou nome que
    contém o gênero como palavra. Adulto nunca recebe pelo gênero."""
    want = normalize(genre)
    if not want:
        return None
    xui_kind = {"movie": "movie", "series": "series"}[kind]
    typed = [c for c in categories
             if str(c.get("kind") or "") in (kind, xui_kind)
             and not c.get("is_adult")]
    for c in typed:
        segment = normalize(str(c["name"]).split("|")[-1])
        if segment == want:
            return c["name"]
    for c in typed:
        if normalize(c["name"]) == want:
            return c["name"]
    for c in typed:
        if f" {want} " in f" {normalize(c['name'])} ":
            return c["name"]
    return None


def _resolve_new_category(item, kind, mappings, categories,
                          genre_of):
    """Camadas da categoria do item novo. Devolve (nome, camada).
    Não cria categoria aqui: quem cria é a aplicação (a prévia é
    somente leitura)."""
    group = item.group or "Sem categoria"
    mapped = (mappings or {}).get(group)
    if mapped:
        return mapped, "mapeamento"
    xui_kind = {"movie": "movie", "series": "series"}[kind]
    for c in categories:
        if str(c.get("kind") or "") in (kind, xui_kind) \
                and not c.get("is_adult") \
                and normalize_category(c["name"]) == \
                normalize_category(group):
            return c["name"], "mesmo_nome"
    genre = genre_of(item)
    if genre:
        found = _genre_category(genre, categories, kind)
        if found:
            return found, "genero"
    return RECENT_CATEGORY, "recentes"


def _genre_lookup(db, target, kind, entries):
    """{chave do título: gênero} para os itens novos que precisam da
    camada do gênero: primeiro o gênero que já veio do provedor;
    sem ele, TMDB (cache de classificação do painel + consulta com a
    chave do XUI, em paralelo e só para esses títulos). Sem TMDB,
    devolve o que o provedor trouxe — a última camada resolve."""
    out = {}
    pending = {}
    for entry in entries:
        item = entry["item"]
        key = title_key(entry["title"], getattr(item, "year", 0))
        genre = (getattr(item, "genre", "") or "").split(",")[0].strip()
        if genre:
            out[key] = genre
        elif key not in pending:
            pending[key] = entry
    if not pending:
        return out
    cache = auto_cat.load_cache(db, kind, "genre")
    still = {}
    for key, entry in pending.items():
        item = entry["item"]
        hit = None
        if getattr(item, "tmdb_id", ""):
            hit = auto_cat.cache_get(
                cache, auto_cat.id_cache_key(item.tmdb_id), "genre")
        if hit is None:
            hit = auto_cat.cache_get(
                cache, auto_cat.title_cache_key(
                    entry["title"], getattr(item, "year", 0)), "genre")
        if hit:
            out[key] = hit
        else:
            still[key] = entry
    if not still:
        return out
    try:
        api_key, language = target.get_tmdb_key()
    except Exception:
        api_key, language = "", "pt-BR"
    if not api_key:
        return out
    from .tmdb import search_tmdb, tmdb_details
    media = "movie" if kind == "movie" else "tv"

    def _one(key_entry):
        key, entry = key_entry
        item = entry["item"]
        tmdb_id = getattr(item, "tmdb_id", "") or ""
        if not tmdb_id:
            found = search_tmdb(
                api_key, entry["title"],
                year=int(getattr(item, "year", 0) or 0) or None,
                media_type=media, language=language)
            tmdb_id = (found or {}).get("tmdb_id") or ""
        if not tmdb_id:
            return key, ""
        details = tmdb_details(api_key, tmdb_id, media_type=media,
                               language=language)
        genre = ((details or {}).get("genre") or "") \
            .split(",")[0].strip()
        return key, genre

    with ThreadPoolExecutor(max_workers=_GENRE_WORKERS) as pool:
        futures = [pool.submit(_one, kv) for kv in still.items()]
        for fut in as_completed(futures):
            try:
                key, genre = fut.result()
            except Exception:
                continue
            if genre:
                out[key] = genre
                auto_cat.cache_put(cache, key, genre)
    try:
        auto_cat.save_cache(db, kind, "genre", cache)
    except Exception:
        pass
    return out


def build_plan(db, target, items, kind, mappings=None, adult_map=None,
               state=None, progress=None):
    """Casamento lista nova x catálogo (somente leitura).

    Devolve o plano com os grupos da prévia. O plano guarda os itens
    da lista (com link) só em memória — o que vai para a tela e para
    o job são nomes/categorias/contagens, nunca o link."""
    mappings = mappings or {}
    state = state if state is not None else load_state(db, kind)
    categories = list(target.categories())
    catalog = target.advanced_catalog(kind)
    adult_groups = _adult_groups(items, adult_map, mappings, categories)
    kept_orphans = {int(i) for i in state.get("kept_orphans") or []}
    declined = state.get("declined_new") or {}
    saved_map = state.get("map") or {}

    plan = {
        "kind": kind, "matched": [], "unchanged": [], "new": [],
        "review": [], "orphans": [], "adult_discarded": 0,
        "adult_existing": 0, "incremental_skipped": 0,
        "catalog_total": len(catalog), "list_total": 0,
        "categories": categories,
    }

    if kind == "movie":
        matcher = _Matcher(catalog)
        plan["list_total"] = len(items)
        for pos, item in enumerate(items, 1):
            if progress and pos % 500 == 0:
                progress(pos, len(items))
            group = item.group or "Sem categoria"
            if group in adult_groups:
                plan["adult_discarded"] += 1
                continue
            keys = _item_keys(item.name, item.tmdb_id, item.year)
            # Incremental: casamento guardado e link igual = pula sem
            # recasar. Link mudou = casa direto pelo ID guardado.
            row = None
            for key in keys:
                saved = saved_map.get(key)
                if saved and int(saved[0]) in matcher.by_id \
                        and int(saved[0]) not in matcher.claimed:
                    row = matcher.by_id[int(saved[0])]
                    if saved[1] == _link_hash(item.url):
                        matcher.claim(row)
                        plan["incremental_skipped"] += 1
                        plan["unchanged"].append(
                            {"item": item, "row": row,
                             "via": "incremental"})
                        row = "skip"
                    break
            if row == "skip":
                continue
            if row is not None:
                matcher.claim(row)
                plan["matched"].append(
                    {"item": item, "row": row, "via": "incremental"})
                continue
            row, via = matcher.match(item.name, item.tmdb_id,
                                     item.year, group)
            if row is not None:
                matcher.claim(row)
                same = (row.get("source") or []) == \
                    ([item.url] if item.url else [])
                plan["unchanged" if same else "matched"].append(
                    {"item": item, "row": row, "via": via})
            elif via == "ambiguo":
                plan["review"].append(
                    {"item": item, "title": item.name,
                     "category": group,
                     "reason": "mais de um item igual no banco"})
            else:
                key = keys[-1] if keys else ""
                if declined.get(key) == _link_hash(item.url):
                    continue
                plan["new"].append({"item": item, "title": item.name,
                                    "category": group})
        for row in catalog:
            if int(row["id"]) in matcher.claimed:
                continue
            if row.get("adult"):
                plan["adult_existing"] += 1
                continue
            if int(row["id"]) in kept_orphans \
                    or int(row["id"]) in matcher.review_ids:
                continue
            plan["orphans"].append(row)
        _fill_new_categories(db, target, plan, kind, mappings)
        return plan

    # Séries: casa a série, depois episódio por temporada/número.
    matcher = _Matcher(catalog)
    groups = {}
    order = []
    for item in items:
        title = item.series or series_name_from_title(item.name) \
            or "Sem nome da série"
        group = item.group or "Sem categoria"
        gkey = (title_key(title, item.year), group)
        if gkey not in groups:
            groups[gkey] = {"title": title, "category": group,
                            "episodes": [], "tmdb_id": item.tmdb_id,
                            "year": item.year, "first": item}
            order.append(gkey)
        groups[gkey]["episodes"].append(item)
        if item.tmdb_id and not groups[gkey]["tmdb_id"]:
            groups[gkey]["tmdb_id"] = item.tmdb_id
    plan["list_total"] = len(order)
    saved_series = state.get("series") or {}
    for pos, gkey in enumerate(order, 1):
        if progress and pos % 200 == 0:
            progress(pos, len(order))
        g = groups[gkey]
        if g["category"] in adult_groups:
            plan["adult_discarded"] += 1
            continue
        row = None
        saved_id = saved_series.get(gkey[0])
        if saved_id and int(saved_id) in matcher.by_id \
                and int(saved_id) not in matcher.claimed:
            row = matcher.by_id[int(saved_id)]
            via = "incremental"
        else:
            row, via = matcher.match(g["title"], g["tmdb_id"],
                                     g["year"], g["category"])
        if row is None:
            if via == "ambiguo":
                plan["review"].append(
                    {"item": g["first"], "title": g["title"],
                     "category": g["category"], "group": g,
                     "reason": "mais de uma série igual no banco"})
            else:
                key = f"title:{gkey[0]}"
                if declined.get(key) == _link_hash(
                        g["episodes"][0].url if g["episodes"] else ""):
                    continue
                plan["new"].append(
                    {"item": g["first"], "title": g["title"],
                     "category": g["category"], "group": g})
            continue
        matcher.claim(row)
        existing_eps = row.get("episodes") or {}
        changed, new_eps, same_eps = [], [], 0
        for ep in g["episodes"]:
            season, episode = int(ep.season or 0), int(ep.episode or 0)
            if not season and not episode:
                from .normalize import SERIES_EP_RE
                m = SERIES_EP_RE.search(ep.name or "")
                if m:
                    season, episode = int(m.group(1)), int(m.group(2))
            ex = existing_eps.get((season, episode)) \
                if season or episode else None
            if ex is None:
                new_eps.append(ep)
            elif (ex.get("source") or []) == \
                    ([ep.url] if ep.url else []):
                same_eps += 1
            else:
                changed.append({"item": ep, "row": ex})
        entry = {"group": g, "row": row, "via": via,
                 "changed": changed, "new_episodes": new_eps,
                 "same_episodes": same_eps}
        if changed or new_eps:
            plan["matched"].append(entry)
        else:
            plan["unchanged"].append(entry)
            if via == "incremental":
                plan["incremental_skipped"] += 1
    for row in catalog:
        if int(row["id"]) in matcher.claimed:
            continue
        if row.get("adult"):
            plan["adult_existing"] += 1
            continue
        if int(row["id"]) in kept_orphans \
                or int(row["id"]) in matcher.review_ids:
            continue
        plan["orphans"].append(row)
    _fill_new_categories(db, target, plan, kind, mappings)
    return plan


def _fill_new_categories(db, target, plan, kind, mappings):
    """Categoria de destino de cada item novo, pelas camadas. Só
    consulta gênero para quem não resolveu nas duas primeiras."""
    if not plan["new"]:
        return
    categories = plan["categories"]
    need_genre = []
    for entry in plan["new"]:
        item = entry["item"]
        group = entry["category"]
        mapped = (mappings or {}).get(group)
        if mapped:
            entry["dest_category"], entry["dest_layer"] = \
                mapped, "mapeamento"
            continue
        xui_kind = {"movie": "movie", "series": "series"}[kind]
        same = next(
            (c["name"] for c in categories
             if str(c.get("kind") or "") in (kind, xui_kind)
             and not c.get("is_adult")
             and normalize_category(c["name"]) ==
             normalize_category(group)), None)
        if same:
            entry["dest_category"], entry["dest_layer"] = \
                same, "mesmo_nome"
        else:
            need_genre.append(entry)
    if not need_genre:
        return
    genres = _genre_lookup(db, target, kind, need_genre)
    for entry in need_genre:
        item = entry["item"]
        key = title_key(entry["title"], getattr(item, "year", 0))
        genre = genres.get(key) or ""
        found = _genre_category(genre, categories, kind) \
            if genre else None
        if found:
            entry["dest_category"], entry["dest_layer"] = found, "genero"
            entry["genre"] = genre
        else:
            entry["dest_category"], entry["dest_layer"] = \
                RECENT_CATEGORY, "recentes"


def plan_counts(plan, kind):
    if kind == "movie":
        return {
            "matched": len(plan["matched"]),
            "unchanged": len(plan["unchanged"]),
            "new": len(plan["new"]),
            "review": len(plan["review"]),
            "orphans": len(plan["orphans"]),
            "episodes_changed": 0, "episodes_new": 0,
        }
    return {
        "matched": len(plan["matched"]),
        "unchanged": len(plan["unchanged"]),
        "new": len(plan["new"]),
        "review": len(plan["review"]),
        "orphans": len(plan["orphans"]),
        "episodes_changed": sum(len(e["changed"])
                                for e in plan["matched"]),
        "episodes_new": sum(len(e["new_episodes"])
                            for e in plan["matched"]),
    }


def plan_preview(plan, kind):
    """Prévia para a tela: contagens + exemplos (nomes/categorias).
    Nenhum link, nenhuma credencial."""
    def _samples(entries, title_of, extra=None):
        out = []
        for e in entries[:_SAMPLE]:
            row = {"name": title_of(e)}
            if extra:
                row.update(extra(e))
            out.append(row)
        return out

    if kind == "movie":
        matched = _samples(
            plan["matched"], lambda e: e["item"].name,
            lambda e: {"category": e["item"].group or "Sem categoria",
                       "via": e["via"]})
        new = _samples(
            plan["new"], lambda e: e["title"],
            lambda e: {"category": e["category"],
                       "dest_category": e.get("dest_category") or "",
                       "dest_layer": e.get("dest_layer") or ""})
        orphans = _samples(
            plan["orphans"], lambda r: r["name"],
            lambda r: {"category": r.get("category") or ""})
    else:
        matched = _samples(
            plan["matched"], lambda e: e["group"]["title"],
            lambda e: {
                "category": e["group"]["category"], "via": e["via"],
                "episodes_changed": len(e["changed"]),
                "episodes_new": len(e["new_episodes"])})
        new = _samples(
            plan["new"], lambda e: e["title"],
            lambda e: {"category": e["category"],
                       "dest_category": e.get("dest_category") or "",
                       "dest_layer": e.get("dest_layer") or "",
                       "episodes": len(e["group"]["episodes"])})
        orphans = _samples(
            plan["orphans"], lambda r: r["name"],
            lambda r: {"category": r.get("category") or "",
                       "episodes": len(r.get("episodes") or {})})
    review = _samples(
        plan["review"], lambda e: e["title"],
        lambda e: {"category": e["category"],
                   "reason": e["reason"]})
    return {
        "counts": plan_counts(plan, kind),
        "matched_samples": matched, "new_samples": new,
        "orphan_samples": orphans, "review_samples": review,
        "adult_discarded": plan["adult_discarded"],
        "adult_existing": plan["adult_existing"],
        "incremental_skipped": plan["incremental_skipped"],
        "catalog_total": plan["catalog_total"],
        "list_total": plan["list_total"],
    }


def _summary_base(job_id, kind, bouquet):
    return {
        "job_id": job_id, "kind": kind, "bouquet": bouquet or "",
        "adult_bouquet": "", "mode": "advanced", "wiped": {},
        "m3u_qty": 0, "target_qty_before": 0, "total": 0,
        "processed": 0, "inserted": 0, "updated": 0, "skipped": 0,
        "not_selected": 0, "categories_reused": 0,
        "categories_created": 0, "blocked_by_quantity_gate": False,
        "details": [], "log": [], "series_total": 0,
        "series_processed": 0, "series_new_count": 0,
        "series_updated_count": 0, "series_skipped_count": 0,
        "added_by_cat": {}, "added_counts": {}, "added_overflow": 0,
        "series_added": [], "series_updated": [], "series_overflow": 0,
        "correction": {"categoria": 0, "direct_source": 0,
                       "tmdb_capa": 0, "buque": 0, "series": 0,
                       "episodios": 0},
        "correction_total": 0, "phase": "preparando",
        "advanced": {}, "finished_date": "", "status": "running",
    }


def run_advanced(db, target, m3u, kind, bouquet, mappings=None,
                 selected=None, job_id=None, adult_map=None,
                 adult_bouquet=None, phase="preview", decisions=None,
                 config=None, sources_fingerprint="",
                 cover_collector=None, new_items_collector=None,
                 source_stats=None):
    """Prévia (phase='preview', somente leitura) ou aplicação
    (phase='apply', depois da confirmação) da sincronia avançada.

    O resumo segue o formato da sincronia normal (inseridos/
    atualizados/pulados, adicionados por categoria) para log,
    relatório e Telegram funcionarem sem caminho especial: Telegram
    só sai se entrar item novo, nas regras atuais. A prévia termina
    com status 'preview' e nunca avisa Telegram."""
    config = clean_config(config)
    decisions = decisions or {}
    job_id = job_id or f"sync-{kind}-{secrets.token_hex(4)}"
    if hasattr(target, "enable_persistent"):
        target.enable_persistent()
    all_items = [i for i in m3u.items if i.kind == kind]
    if selected is not None:
        sel = set(selected)
        items = [i for i in all_items
                 if (i.group or "Sem categoria") in sel]
    else:
        items = list(all_items)
    summary = _summary_base(job_id, kind, bouquet)
    summary["adult_bouquet"] = adult_bouquet or ""
    summary["sources"] = list(source_stats or [])
    summary["not_selected"] = len(all_items) - len(items)
    label = "filmes" if kind == "movie" else "séries"

    def _save(status):
        summary["status"] = status
        summary["finished_date"] = datetime.now(
            ZoneInfo("America/Sao_Paulo")).strftime("%d/%m/%Y")
        db.save_job(job_id, kind, bouquet, status, summary)

    def _log_item(name, action, episodes=0):
        entry = {"name": name, "action": action}
        if episodes:
            entry["episodes"] = episodes
        summary["log"].append(entry)
        if len(summary["log"]) > 300:
            del summary["log"][:-300]

    try:
        summary["phase"] = "casamento"
        _save("running")
        db.log(f"Sincronia avançada de {label} "
               f"({'prévia, nada é alterado' if phase == 'preview' else 'aplicando as decisões da prévia'}): "
               f"casando a lista nova com o catálogo do banco...",
               job_id=job_id)

        def _progress(done, total):
            summary["processed"] = done
            summary["total"] = total
            _save("running")

        state = load_state(db, kind)
        plan = build_plan(db, target, items, kind, mappings=mappings,
                          adult_map=adult_map, state=state,
                          progress=_progress)
        counts = plan_counts(plan, kind)
        summary["m3u_qty"] = plan["list_total"]
        summary["target_qty_before"] = plan["catalog_total"]
        summary["total"] = plan["list_total"]
        summary["processed"] = plan["list_total"]
        summary["series_total"] = plan["list_total"] \
            if kind == "series" else 0
        preview = plan_preview(plan, kind)
        summary["advanced"] = {
            "phase": phase, "preview": preview, "counts": counts,
            "config": config,
            "sources_fingerprint": sources_fingerprint,
            "adult_discarded": plan["adult_discarded"],
            "adult_existing": plan["adult_existing"],
            "incremental_skipped": plan["incremental_skipped"],
        }
        nothing = not (counts["matched"] or counts["new"]
                       or counts["orphans"] or counts["review"])
        summary["advanced"]["nothing_to_do"] = bool(nothing)
        if phase == "preview":
            summary["skipped"] = counts["unchanged"]
            if nothing:
                db.log(f"Sincronia avançada de {label}: sem "
                       "diferença — quantidade e links iguais aos "
                       "já casados, nada para fazer.", job_id=job_id)
            else:
                db.log(
                    f"Prévia da sincronia avançada de {label} pronta: "
                    f"{counts['matched']} casado(s) (só trocam o "
                    f"link), {counts['new']} só na lista nova, "
                    f"{counts['orphans']} só no banco, "
                    f"{counts['review']} para revisão, "
                    f"{counts['unchanged']} já iguais. Nada foi "
                    "alterado — confira e confirme para aplicar.",
                    job_id=job_id)
            _save("preview")
            return summary
        if job_id in ABORT_REQUESTS:
            summary["details"].append(
                "Sincronia avançada abortada pelo usuário antes de "
                "aplicar. Nada foi alterado.")
            _save("aborted")
            return summary
        _apply(db, target, plan, kind, bouquet, adult_bouquet,
               decisions, config, state, summary, _save, _log_item,
               job_id, cover_collector, new_items_collector)
        if summary["status"] != "aborted":
            state["fingerprint"] = sources_fingerprint
            state["updated_at"] = datetime.now(
                ZoneInfo("America/Sao_Paulo")).isoformat()
            save_state(db, kind, state)
            _save("done")
        return summary
    except Exception as exc:  # noqa: BLE001
        summary["details"].append(
            f"Erro na sincronia avançada: {exc}")
        db.log(f"Sincronia avançada de {label} ERRO: {exc}",
               level="error", job_id=job_id)
        _save("error")
        return summary
    finally:
        try:
            if hasattr(target, "close"):
                target.close()
        except Exception:
            pass


def _apply(db, target, plan, kind, bouquet, adult_bouquet, decisions,
           config, state, summary, _save, _log_item, job_id,
           cover_collector, new_items_collector):
    label = "filmes" if kind == "movie" else "séries"
    keep_old = bool(decisions.get(
        "keep_old_link", config.get("keep_old_link")))
    include_new = decisions.get("include_new")
    if include_new is None:
        include_new = config.get("new_items") == "auto"
    remove_orphans = bool(decisions.get("remove_orphans"))
    summary["phase"] = "aplicando"
    summary["processed"] = 0
    _save("running")

    def _links(new_url, old_links):
        links = [new_url] if new_url else []
        if keep_old:
            for old in old_links or []:
                if old and old not in links:
                    links.append(old)
        return links

    def _track_added(dest, name):
        summary["added_counts"][dest] = \
            summary["added_counts"].get(dest, 0) + 1
        total_names = sum(len(v) for v in
                          summary["added_by_cat"].values())
        if total_names < 5000:
            summary["added_by_cat"].setdefault(dest, []).append(name)
        else:
            summary["added_overflow"] += 1

    new_movie_ids = []
    total_steps = len(plan["matched"]) + len(plan["new"]) \
        + len(plan["orphans"])
    summary["total"] = max(total_steps, 1)
    done_steps = 0

    def _step(n=1):
        nonlocal done_steps
        done_steps += n
        summary["processed"] = done_steps
        if done_steps % 50 == 0 or done_steps >= total_steps:
            _save("running")

    # 1) Casados: UPDATE só da fonte pelo ID existente. Nome, capa,
    # categoria, buquê e posição não são tocados.
    pairs = []
    if kind == "movie":
        for entry in plan["matched"]:
            if job_id in ABORT_REQUESTS:
                break
            item, row = entry["item"], entry["row"]
            pairs.append((int(row["id"]),
                          _links(item.url, row.get("source"))))
            for key in _item_keys(item.name, item.tmdb_id, item.year):
                state["map"][key] = [int(row["id"]),
                                     _link_hash(item.url)]
            summary["updated"] += 1
            _log_item(item.name, "atualizado")
            _step()
        for entry in plan["unchanged"]:
            item, row = entry["item"], entry["row"]
            for key in _item_keys(item.name, item.tmdb_id, item.year):
                state["map"][key] = [int(row["id"]),
                                     _link_hash(item.url)]
            summary["skipped"] += 1
    else:
        for entry in plan["matched"]:
            if job_id in ABORT_REQUESTS:
                break
            g, row = entry["group"], entry["row"]
            state["series"][title_key(g["title"], g["year"])] = \
                int(row["id"])
            for ch in entry["changed"]:
                pairs.append((int(ch["row"]["id"]),
                              _links(ch["item"].url,
                                     ch["row"].get("source"))))
                summary["updated"] += 1
            summary["skipped"] += entry["same_episodes"]
            if entry["new_episodes"]:
                _insert_new_episodes(
                    db, target, entry, summary, _log_item,
                    cover_collector, new_items_collector)
            elif entry["changed"]:
                _log_item(g["title"], "atualizada")
            summary["series_processed"] += 1
            _step()
        for entry in plan["unchanged"]:
            g, row = entry["group"], entry["row"]
            state["series"][title_key(g["title"], g["year"])] = \
                int(row["id"])
            summary["skipped"] += entry["same_episodes"]
            summary["series_skipped_count"] += 1
            summary["series_processed"] += 1
    if pairs:
        target.update_many(pairs)
    if job_id in ABORT_REQUESTS:
        summary["details"].append(
            "Sincronia avançada abortada pelo usuário — o que já "
            "foi aplicado fica como está.")
        db.log(f"Sincronia avançada de {label} abortada pelo "
               "usuário.", level="warning", job_id=job_id)
        _save("aborted")
        return

    # 2) Só na lista nova: entra se o cliente aprovou na prévia (ou
    # se a configuração manda entrar direto). Sem aprovação, fica
    # registrado para não perguntar de novo pelo mesmo link.
    if include_new:
        for entry in plan["new"]:
            if job_id in ABORT_REQUESTS:
                break
            if kind == "movie":
                new_id = _insert_new_movie(
                    db, target, entry, summary, _track_added,
                    _log_item, cover_collector, new_items_collector)
                if new_id:
                    new_movie_ids.append(new_id)
                    item = entry["item"]
                    for key in _item_keys(item.name, item.tmdb_id,
                                          item.year):
                        state["map"][key] = [int(new_id),
                                             _link_hash(item.url)]
            else:
                series_id = _insert_new_series(
                    db, target, entry, bouquet, summary, _log_item,
                    cover_collector, new_items_collector)
                if series_id:
                    g = entry["group"]
                    state["series"][title_key(g["title"],
                                              g["year"])] = \
                        int(series_id)
            _step()
    else:
        for entry in plan["new"]:
            if kind == "movie":
                item = entry["item"]
                keys = _item_keys(item.name, item.tmdb_id, item.year)
                if keys:
                    state["declined_new"][keys[-1]] = \
                        _link_hash(item.url)
            else:
                g = entry["group"]
                state["declined_new"][f"title:{title_key(g['title'], g['year'])}"] = \
                    _link_hash(g["episodes"][0].url
                               if g["episodes"] else "")
            _step()
    if new_movie_ids and bouquet \
            and getattr(target, "kind", "") == "xui" \
            and hasattr(target, "bouquet_add"):
        try:
            target.bouquet_add(bouquet, "bouquet_movies",
                               new_movie_ids, as_str=True)
        except Exception:
            pass
    if job_id in ABORT_REQUESTS:
        summary["details"].append(
            "Sincronia avançada abortada pelo usuário — o que já "
            "foi aplicado fica como está.")
        _save("aborted")
        return

    # 3) Só no banco: sai apenas se o cliente mandou remover na
    # prévia. Adulto nunca entra neste grupo. Quem fica é guardado
    # para não voltar a perguntar na próxima.
    removed = 0
    if remove_orphans and plan["orphans"]:
        stream_ids, series_ids = [], []
        for row in plan["orphans"]:
            if kind == "movie":
                stream_ids.append(int(row["id"]))
            else:
                series_ids.append(int(row["id"]))
                stream_ids.extend(
                    int(ep["id"])
                    for ep in (row.get("episodes") or {}).values())
            _log_item(row["name"], "removido")
        target.delete_advanced(kind, stream_ids, series_ids)
        removed = len(plan["orphans"])
        removed_ids = {int(r["id"]) for r in plan["orphans"]}
        state["kept_orphans"] = [
            i for i in state.get("kept_orphans") or []
            if int(i) not in removed_ids]
        state["map"] = {
            k: v for k, v in (state.get("map") or {}).items()
            if int(v[0]) not in removed_ids}
        state["series"] = {
            k: v for k, v in (state.get("series") or {}).items()
            if int(v) not in removed_ids}
    else:
        kept = {int(i) for i in state.get("kept_orphans") or []}
        kept.update(int(r["id"]) for r in plan["orphans"])
        state["kept_orphans"] = sorted(kept)
    _step(len(plan["orphans"]))

    counts = plan_counts(plan, kind)
    summary["advanced"].update({
        "link_swapped": counts["matched"]
        if kind == "movie" else counts["episodes_changed"],
        "inserted_new": summary["inserted"],
        "review_left": counts["review"],
        "removed_orphans": removed,
        "kept_orphans": 0 if remove_orphans else counts["orphans"],
        "keep_old_link": keep_old,
        "include_new": bool(include_new),
    })
    summary["details"].append(
        f"Sincronia avançada de {label}: "
        f"{summary['advanced']['link_swapped']} trocaram só o link "
        f"(ID e categoria preservados), {summary['inserted']} "
        f"entraram novos, {counts['review']} ficaram para revisão, "
        f"{removed} removidos por decisão do cliente, "
        f"{plan['adult_discarded']} adulto(s) novo(s) descartado(s).")
    db.log(summary["details"][-1], job_id=job_id)
    summary["processed"] = summary["total"]


def _ensure_dest_category(target, entry, kind, summary):
    dest = entry.get("dest_category") or RECENT_CATEGORY
    existing = {normalize_category(c["name"])
                for c in target.categories()
                if str(c.get("kind") or "") in
                (kind, {"movie": "movie", "series": "series"}[kind])}
    cat_id = target.ensure_category(dest, kind, typed=True)
    if normalize_category(dest) in existing:
        summary["categories_reused"] += 1
    else:
        summary["categories_created"] += 1
    return dest, cat_id


def _insert_new_movie(db, target, entry, summary, track_added,
                      log_item, cover_collector, new_items_collector):
    item = entry["item"]
    dest, cat_id = _ensure_dest_category(target, entry, "movie",
                                        summary)
    new_item = replace(item, group=dest, category_id=cat_id)
    if getattr(target, "kind", "") == "xui":
        try:
            tmdb_key, _lang = target.get_tmdb_key()
        except Exception:
            tmdb_key = ""
        tmdb_id, icon, props, rating, year = enrich_movie(
            new_item, {}, tmdb_key or "", {})
        new_item = replace(new_item, tmdb_id=tmdb_id,
                           tvg_logo=icon or new_item.tvg_logo,
                           cover=icon or new_item.cover,
                           movie_properties=props, rating=rating,
                           year=year)
    new_id = target.insert(new_item)
    if not new_id:
        return None
    summary["inserted"] += 1
    track_added(dest, item.name)
    log_item(item.name, "inserido")
    if cover_collector is not None:
        cover = new_item.tvg_logo or new_item.cover or ""
        if cover:
            cover_collector.append({
                "kind": "movie", "id": new_id, "name": item.name,
                "original_url": cover, "episode_ids": []})
    if new_items_collector is not None \
            and len(new_items_collector) < 500:
        new_items_collector.append({
            "name": item.name,
            "cover": new_item.tvg_logo or new_item.cover or "",
            "category": dest})
    return new_id


def _insert_new_episodes(db, target, entry, summary, log_item,
                         cover_collector, new_items_collector):
    """Episódios novos de série já casada: entram vinculados à série
    existente (mesmo ID de série), sem tocar nos que já estavam."""
    g, row = entry["group"], entry["row"]
    new_eps = entry["new_episodes"]
    dest = row.get("category") or g["category"]
    new_ids = target.insert_many(
        [replace(ep, group=dest, category_id=None)
         for ep in new_eps])
    if isinstance(new_ids, list) and len(new_ids) == len(new_eps) \
            and hasattr(target, "insert_episode_links"):
        links = [(int(row["id"]), int(ep.season or 0),
                  int(ep.episode or 0), int(nid))
                 for ep, nid in zip(new_eps, new_ids) if ep.season]
        if links:
            try:
                target.insert_episode_links(links)
            except Exception:
                pass
    summary["inserted"] += len(new_eps)
    summary["series_updated_count"] += 1
    summary["series_updated"].append(
        {"name": g["title"], "category": dest,
         "episodes": len(new_eps)})
    log_item(g["title"], "atualizada", len(new_eps))
    if new_items_collector is not None \
            and len(new_items_collector) < 500:
        cover = next((ep.cover or ep.tvg_logo for ep in new_eps
                      if ep.cover or ep.tvg_logo), "")
        new_items_collector.append(
            {"name": g["title"], "cover": cover, "category": dest})


def _insert_new_series(db, target, entry, bouquet, summary, log_item,
                       cover_collector, new_items_collector):
    g = entry["group"]
    dest, cat_id = _ensure_dest_category(target, entry, "series",
                                        summary)
    meta = {}
    if getattr(target, "kind", "") == "xui":
        try:
            tmdb_key, _lang = target.get_tmdb_key()
        except Exception:
            tmdb_key = ""
        meta = enrich_series_meta(g["title"], {}, tmdb_key or "", {})
        if g["tmdb_id"] and not meta.get("tmdb_id"):
            meta["tmdb_id"] = g["tmdb_id"]
    series_id = None
    if hasattr(target, "ensure_series_row"):
        try:
            series_id = target.ensure_series_row(
                g["title"], cat_id, meta, existing={})
        except Exception:
            series_id = None
    episodes = g["episodes"]
    new_ids = target.insert_many(
        [replace(ep, group=dest, category_id=None)
         for ep in episodes])
    if series_id and isinstance(new_ids, list) \
            and len(new_ids) == len(episodes) \
            and hasattr(target, "insert_episode_links"):
        links = [(int(series_id), int(ep.season or 0),
                  int(ep.episode or 0), int(nid))
                 for ep, nid in zip(episodes, new_ids) if ep.season]
        if links:
            try:
                target.insert_episode_links(links)
            except Exception:
                pass
    if series_id and bouquet \
            and getattr(target, "kind", "") == "xui" \
            and hasattr(target, "bouquet_add"):
        try:
            target.bouquet_add(bouquet, "bouquet_series",
                               [series_id], as_str=False)
        except Exception:
            pass
    summary["inserted"] += len(episodes)
    summary["series_new_count"] += 1
    summary["series_added"].append(
        {"name": g["title"], "category": dest,
         "episodes": len(episodes)})
    log_item(g["title"], "inserida", len(episodes))
    cover = meta.get("cover") or next(
        (ep.cover or ep.tvg_logo for ep in episodes
         if ep.cover or ep.tvg_logo), "")
    if cover_collector is not None and cover and series_id:
        cover_collector.append({
            "kind": "series", "id": series_id, "name": g["title"],
            "original_url": cover, "episode_ids": []})
    if new_items_collector is not None \
            and len(new_items_collector) < 500:
        new_items_collector.append(
            {"name": g["title"], "cover": cover, "category": dest})
    return series_id
