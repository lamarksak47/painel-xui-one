"""Função Pedidos: o cliente final pede, o painel adiciona.

Desenho aprovado pelo Alan (2026-12-15):
- O dono do painel cadastra até 14 fontes de VOD (links M3U,
  guardados criptografados, nunca expostos).
- Todo dia, em horário programado, o painel baixa as fontes e
  indexa o catálogo delas (só título/chave/tipo/ano/capa e o
  payload de inserção criptografado), por painel.
- A página pública subdomínio/pedidos recebe o nome do filme ou
  da série. Busca primeiro no XUI do dono: se já existe, informa
  a categoria (o cliente às vezes não acha e pede o que já tem).
- Se não existe no XUI mas existe numa fonte, INSERE
  automaticamente, sem perguntar ao dono: categoria de pedidos
  do tipo e buquê configurado na tela.
- Se não está em fonte nenhuma, o pedido fica em espera e é
  rechecando a cada atualização diária das fontes.
- Conteúdo adulto nunca entra por pedido público: item adulto
  da fonte nem é indexado, e título que já está em categoria
  adulta do XUI não tem a categoria revelada na página pública.
- Pedido repetido do mesmo título não duplica a fila nem insere
  duas vezes (unique por painel + título + tipo pedido, com
  contador de repetições).
"""
import json
import re
import threading
import time
from datetime import datetime, timedelta, timezone
from urllib.parse import urlparse

from sqlalchemy import func, update
from sqlalchemy.exc import IntegrityError

from .. import models
from .m3u import M3UItem, fetch_m3u
from .normalize import normalize, normalize_category
from .sync_sources import host_of, title_key

MAX_SOURCES = 14
MAX_TITLE_LEN = 120
CATEGORY_NAMES = {"movie": "FILMES | PEDIDOS",
                  "series": "SÉRIES | PEDIDOS"}
# Limite da página pública por IP (hash do IP, nunca o IP puro).
RATE_PER_HOUR = 10
RATE_PER_DAY = 30
RATE_PANEL_PER_DAY = 500
# Teto de segurança do índice por fonte (lista absurda não estoura
# o banco do sistema); o normal é muito abaixo disso.
MAX_INDEX_ITEMS = 250_000
MAX_EPISODES_PER_SERIES = 3000

# Baixar M3U grande de vários painéis ao mesmo tempo pesa na
# máquina: no máximo 2 atualizações de fontes simultâneas no
# sistema inteiro, e dentro de um painel as fontes são lidas uma
# de cada vez.
_REFRESH_SEMAPHORE = threading.BoundedSemaphore(2)

_YEAR_RE = re.compile(r"\b(19\d{2}|20\d{2})\b")

# Adulto pelo grupo/categoria da fonte: token inteiro no nome
# normalizado do grupo. "18" sozinho no grupo (FILMES | +18)
# também é adulto. Nome do item só condena com marca explícita
# (xxx/adulto/pornô/+18), para filme comum com "sexo" no título
# não ser barrado por engano.
_ADULT_GROUP_TOKENS = {
    "adulto", "adultos", "adult", "xxx", "porno", "pornografia",
    "erotico", "erotica", "eroticos", "playboy", "18",
}
_ADULT_TITLE_TOKENS = {"xxx", "adulto", "adultos", "porno",
                       "pornografia"}


def utcnow():
    return datetime.now(timezone.utc).replace(tzinfo=None)


def is_adult_item(name, group):
    """Conteúdo adulto pela categoria/nome na fonte. Adulto nunca
    é indexado nem inserido por pedido público."""
    raw = f"{group or ''} {name or ''}"
    if "+18" in raw or "18+" in raw:
        return True
    group_tokens = set(normalize(group).split())
    if group_tokens & _ADULT_GROUP_TOKENS:
        return True
    title_tokens = set(normalize(name).split())
    return bool(title_tokens & _ADULT_TITLE_TOKENS)


def extract_year(text, year=0):
    """Ano do campo ou do nome (o último ano plausível do título)."""
    try:
        year = int(year or 0)
    except Exception:
        year = 0
    if 1900 <= year <= 2099:
        return year
    found = _YEAR_RE.findall(str(text or ""))
    return int(found[-1]) if found else 0


def base_key_of(key):
    """Chave do título sem o ano (para casar pedido sem ano)."""
    return " ".join(t for t in (key or "").split()
                    if not (t.startswith("ano")
                            and _YEAR_RE.fullmatch(t[3:])))


def parse_query(title):
    """(título limpo, ano, title_key, base_key) do pedido digitado.

    O ano pode vir no nome ("Filme (2024)"); a chave usa o mesmo
    title_key da mesclagem de fontes (sem acento/caixa/qualidade),
    então "Filme 4K" e "filme" casam."""
    title = re.sub(r"\s+", " ", str(title or "")).strip()
    year = extract_year(title)
    key = title_key(title, year)
    return title, year, key, base_key_of(key)


# ---------------- configuração do painel ----------------
def clean_config(raw):
    raw = raw if isinstance(raw, dict) else {}
    auto_time = str(raw.get("auto_time") or "05:30").strip()
    if not re.match(r"^([01]\d|2[0-3]):[0-5]\d$", auto_time):
        auto_time = "05:30"
    return {
        "enabled": bool(raw.get("enabled")),
        "auto_time": auto_time,
        "bouquet": str(raw.get("bouquet") or "").strip()[:160],
        "last_auto_date": str(raw.get("last_auto_date") or ""),
    }


def load_config(db):
    raw = db.get_setting("requests_config")
    try:
        cfg = json.loads(raw) if raw else {}
    except Exception:
        cfg = {}
    return clean_config(cfg)


def save_config(db, cfg):
    cfg = clean_config(cfg)
    db.set_setting("requests_config",
                   json.dumps(cfg, ensure_ascii=False))
    return cfg


# ---------------- fontes ----------------
def list_sources(panel_id):
    with models.session() as s:
        rows = (s.query(models.RequestSource)
                .filter_by(panel_id=panel_id)
                .order_by(models.RequestSource.id).all())
        return [source_public(r, i + 1)
                for i, r in enumerate(rows)]


def source_public(row, position=None):
    """Fonte como a tela vê: host e contagens, NUNCA o link."""
    return {
        "id": row.id,
        "position": position,
        "host": row.host or "",
        "movies": row.movies_count or 0,
        "series": row.series_count or 0,
        "episodes": row.episodes_count or 0,
        "last_ok_at": row.last_ok_at.isoformat()
        if row.last_ok_at else None,
        "last_attempt_at": row.last_attempt_at.isoformat()
        if row.last_attempt_at else None,
        "last_error": row.last_error or "",
    }


def add_source(panel_id, url):
    """Cadastra uma fonte (máx. 14). Devolve a fonte pública.
    ValueError com mensagem clara, sem expor o link."""
    url = str(url or "").strip()
    if not url.lower().startswith(("http://", "https://")):
        raise ValueError("O link da fonte precisa começar com "
                         "http:// ou https://.")
    if len(url) > 2000:
        raise ValueError("Link da fonte muito longo.")
    with models.session() as s:
        rows = (s.query(models.RequestSource)
                .filter_by(panel_id=panel_id).all())
        if len(rows) >= MAX_SOURCES:
            raise ValueError(
                f"No máximo {MAX_SOURCES} fontes de pedidos. "
                "Remova uma fonte antes de adicionar outra.")
        if any((r.url or "") == url for r in rows):
            raise ValueError("Essa fonte já está cadastrada.")
        row = models.RequestSource(panel_id=panel_id, url=url,
                                   host=host_of(url))
        s.add(row)
        s.commit()
        return source_public(row, len(rows) + 1)


def delete_source(panel_id, source_id):
    """Remove a fonte e o índice dela. Pedidos em espera ficam:
    outra fonte (ou uma nova) pode atender depois."""
    with models.session() as s:
        row = (s.query(models.RequestSource)
               .filter_by(id=source_id, panel_id=panel_id).first())
        if row is None:
            return False
        (s.query(models.RequestIndexItem)
         .filter_by(panel_id=panel_id, source_id=source_id)
         .delete(synchronize_session=False))
        s.delete(row)
        s.commit()
        return True


# ---------------- índice das fontes ----------------
def index_rows_from_m3u(m3u_list):
    """Linhas do índice a partir da lista lida: filmes um a um,
    séries agrupadas com os episódios. Adulto fora, canal fora,
    duplicado dentro da mesma fonte fica só o primeiro."""
    movies = {}
    series = {}
    for item in m3u_list.items:
        if item.kind not in ("movie", "series"):
            continue
        if is_adult_item(item.name, item.group):
            continue
        if not item.url:
            continue
        if item.kind == "movie":
            year = extract_year(item.name, item.year)
            key = title_key(item.name, year)
            if not key or key in movies:
                continue
            movies[key] = {
                "kind": "movie", "title": item.name[:300],
                "title_key": key[:300],
                "base_key": base_key_of(key)[:300], "year": year,
                "group_name": (item.group or "")[:200],
                "cover": item.tvg_logo or item.cover or "",
                "episodes": 0,
                "payload": json.dumps(
                    {"url": item.url,
                     "logo": item.tvg_logo or item.cover or "",
                     "group": item.group or ""},
                    ensure_ascii=False),
            }
        else:
            sname = (item.series or item.name or "").strip()
            year = extract_year(sname, item.year)
            key = title_key(sname, year)
            if not key:
                continue
            row = series.get(key)
            if row is None:
                row = series[key] = {
                    "kind": "series", "title": sname[:300],
                    "title_key": key[:300],
                    "base_key": base_key_of(key)[:300],
                    "year": year,
                    "group_name": (item.group or "")[:200],
                    "cover": item.tvg_logo or item.cover or "",
                    "episodes": 0, "_eps": {}, "_group": item.group,
                }
            if not row["cover"] and (item.tvg_logo or item.cover):
                row["cover"] = item.tvg_logo or item.cover
            season = int(item.season or 0)
            episode = int(item.episode or 0)
            ekey = (season, episode) if (season or episode) \
                else ("nome", normalize(item.name))
            if ekey in row["_eps"] \
                    or len(row["_eps"]) >= MAX_EPISODES_PER_SERIES:
                continue
            row["_eps"][ekey] = {
                "name": item.name, "url": item.url,
                "season": season, "episode": episode,
                "logo": item.tvg_logo or item.cover or "",
            }
    out = list(movies.values())
    for row in series.values():
        eps = sorted(row.pop("_eps").values(),
                     key=lambda e: (e["season"], e["episode"],
                                    e["name"].lower()))
        group = row.pop("_group", "")
        row["episodes"] = len(eps)
        row["payload"] = json.dumps(
            {"cover": row["cover"], "group": group or "",
             "episodes": eps}, ensure_ascii=False)
        out.append(row)
    return out[:MAX_INDEX_ITEMS]


def _sanitize_error(exc):
    """Erro sem credencial de link (mesma regra do painel)."""
    s = str(exc)
    s = re.sub(r"((?:username|password|user|pass|token)=)[^&\s'\"]*",
               r"\1***", s, flags=re.IGNORECASE)
    s = re.sub(r"(https?://)[^/@\s'\"]+@", r"\1***@", s)
    s = re.sub(r"(/(?:movie|series|live)/)[^/\s'\"]+/[^/\s'\"]+/",
               r"\1***/***/", s)
    s = re.sub(r"https?://\S+", "(link da fonte)", s)
    return s[:300]


def refresh_source(panel_id, source_id, fetch=None):
    """Baixa uma fonte e substitui o índice dela. Falha mantém o
    índice anterior e registra o erro na fonte. Devolve o resumo
    público da fonte (host/contagens/erro, nunca o link)."""
    fetch = fetch or fetch_m3u
    with models.session() as s:
        row = (s.query(models.RequestSource)
               .filter_by(id=source_id, panel_id=panel_id).first())
        if row is None:
            raise ValueError("Fonte não encontrada neste painel.")
        url = row.url
        row.last_attempt_at = utcnow()
        s.commit()
    try:
        m3u_list = fetch(url)
        rows = index_rows_from_m3u(m3u_list)
        if not rows:
            raise ValueError(
                "A fonte não trouxe filmes nem séries aproveitáveis "
                "(só canais, adulto ou lista vazia).")
    except Exception as exc:  # noqa: BLE001
        with models.session() as s:
            row = s.get(models.RequestSource, source_id)
            if row is not None and row.panel_id == panel_id:
                row.last_error = _sanitize_error(exc)
                s.commit()
                return {**source_public(row), "ok": False}
        raise
    movies = sum(1 for r in rows if r["kind"] == "movie")
    series = sum(1 for r in rows if r["kind"] == "series")
    episodes = sum(r["episodes"] for r in rows)
    now = utcnow()
    with models.session() as s:
        (s.query(models.RequestIndexItem)
         .filter_by(panel_id=panel_id, source_id=source_id)
         .delete(synchronize_session=False))
        for i in range(0, len(rows), 1000):
            s.bulk_insert_mappings(models.RequestIndexItem, [
                {**r, "panel_id": panel_id, "source_id": source_id,
                 "updated_at": now}
                for r in rows[i:i + 1000]])
        row = s.get(models.RequestSource, source_id)
        row.movies_count = movies
        row.series_count = series
        row.episodes_count = episodes
        row.last_ok_at = now
        row.last_error = ""
        row.host = host_of(url)
        s.commit()
        return {**source_public(row), "ok": True}


def refresh_all(panel_id, fetch=None, progress=None):
    """Atualiza todas as fontes do painel, uma de cada vez, com
    limite de concorrência entre painéis. Uma fonte fora do ar
    não derruba as outras nem apaga o índice dela."""
    with models.session() as s:
        ids = [r.id for r in
               s.query(models.RequestSource.id)
               .filter_by(panel_id=panel_id)
               .order_by(models.RequestSource.id).all()]
    results = []
    with _REFRESH_SEMAPHORE:
        for pos, source_id in enumerate(ids, 1):
            try:
                result = refresh_source(panel_id, source_id,
                                        fetch=fetch)
            except Exception as exc:  # noqa: BLE001
                result = {"id": source_id, "ok": False,
                          "last_error": _sanitize_error(exc)}
            results.append(result)
            if progress:
                progress(pos, len(ids), result)
    return results


# ---------------- catálogo atual do XUI ----------------
_CATALOG_CACHE = {}
_CATALOG_CACHE_LOCK = threading.Lock()
_CATALOG_TTL_S = 600


def _catalog_index(panel_id, target, force=False):
    """Índice do catálogo atual (filmes + séries) por chave de
    título, com cache curto por painel: a página pública não pode
    varrer o XUI inteiro a cada pedido. Inserção invalida."""
    now = time.monotonic()
    with _CATALOG_CACHE_LOCK:
        cached = _CATALOG_CACHE.get(panel_id)
        if cached and not force and now - cached[0] < _CATALOG_TTL_S:
            return cached[1]
    exact, base = {}, {}
    for item in target.catalog_items():
        if item.get("kind") not in ("movie", "series"):
            continue
        year = extract_year(item.get("name"),
                            item.get("year") or 0)
        key = title_key(item.get("name") or "", year)
        if not key:
            continue
        entry = {**item, "year": year, "title_key": key,
                 "base_key": base_key_of(key)}
        exact.setdefault((item["kind"], key), entry)
        base.setdefault((item["kind"], entry["base_key"]),
                        []).append(entry)
    index = {"exact": exact, "base": base}
    with _CATALOG_CACHE_LOCK:
        _CATALOG_CACHE[panel_id] = (now, index)
    return index


def _invalidate_catalog(panel_id):
    with _CATALOG_CACHE_LOCK:
        _CATALOG_CACHE.pop(panel_id, None)


def _match_catalog(index, key, base, year, kind_pref):
    kinds = [kind_pref] if kind_pref in ("movie", "series") \
        else ["movie", "series"]
    for kind in kinds:
        hit = index["exact"].get((kind, key))
        if hit:
            return hit
    for kind in kinds:
        cands = index["base"].get((kind, base)) or []
        if year:
            cands = [c for c in cands
                     if not c["year"] or c["year"] == year]
        if cands:
            return cands[0]
    return None


def _match_index(panel_id, key, base, year, kind_pref):
    """Item do índice das fontes que casa com o pedido, na ordem
    das fontes cadastradas (a primeira que tiver ganha)."""
    with models.session() as s:
        q = (s.query(models.RequestIndexItem)
             .join(models.RequestSource,
                   models.RequestIndexItem.source_id
                   == models.RequestSource.id)
             .filter(models.RequestIndexItem.panel_id == panel_id))
        if kind_pref in ("movie", "series"):
            q = q.filter(models.RequestIndexItem.kind == kind_pref)
        rows = (q.filter(models.RequestIndexItem.title_key == key)
                .order_by(models.RequestSource.id,
                          models.RequestIndexItem.id).all())
        if not rows:
            rows = (q.filter(models.RequestIndexItem.base_key == base)
                    .order_by(models.RequestSource.id,
                              models.RequestIndexItem.id).all())
            if year:
                rows = [r for r in rows
                        if not r.year or r.year == year]
        if not rows:
            return None
        row = rows[0]
        return {"id": row.id, "kind": row.kind, "title": row.title,
                "year": row.year or 0, "cover": row.cover or "",
                "group": row.group_name or "",
                "episodes": row.episodes or 0,
                "payload": json.loads(row.payload or "{}")}


# ---------------- inserção automática ----------------
def _insert_from_index(panel_id, target, bouquet, found):
    """Insere o título da fonte no XUI pelo mesmo caminho testado
    da sincronia. Devolve (id inserido, categoria, episódios).
    Nunca toca em item existente nem recria ID."""
    kind = found["kind"]
    category = CATEGORY_NAMES[kind]
    payload = found["payload"]
    if kind == "movie":
        item = M3UItem(
            name=found["title"], url=payload.get("url") or "",
            group=category, tvg_logo=payload.get("logo") or
            found["cover"] or "", kind="movie",
            year=found["year"] or 0,
            cover=found["cover"] or "")
        if getattr(target, "kind", "") == "xui":
            from .sync import enrich_movie
            try:
                tmdb_key, _lang = target.get_tmdb_key()
            except Exception:
                tmdb_key = ""
            tmdb_id, icon, props, rating, year = enrich_movie(
                item, {}, tmdb_key or "", {})
            item.tmdb_id = tmdb_id
            item.tvg_logo = icon or item.tvg_logo
            item.cover = icon or item.cover
            item.movie_properties = props
            item.rating = rating
            item.year = year or item.year
        target.ensure_category(category, "movie", typed=True)
        new_id = target.insert(item)
        if bouquet and new_id \
                and getattr(target, "kind", "") == "xui":
            try:
                target.bouquet_add(bouquet, "bouquet_movies",
                                   [new_id], as_str=True)
            except Exception:
                pass
        return new_id, category, 0
    # Série: episódios + linha da série + vínculos + buquê.
    episodes = payload.get("episodes") or []
    if not episodes:
        raise ValueError("A fonte não trouxe episódios dessa série.")
    cat_id = target.ensure_category(category, "series", typed=True)
    meta = {"cover": found["cover"] or payload.get("cover") or ""}
    if getattr(target, "kind", "") == "xui":
        from .sync import enrich_series_meta
        try:
            tmdb_key, _lang = target.get_tmdb_key()
        except Exception:
            tmdb_key = ""
        meta = {**enrich_series_meta(found["title"], {},
                                     tmdb_key or "", {}),
                **{k: v for k, v in meta.items() if v}}
    series_id = None
    if hasattr(target, "ensure_series_row"):
        try:
            # existing={} força criar a linha nova sem reler todas
            # as séries: já conferimos que ela não existe.
            series_id = target.ensure_series_row(
                found["title"], cat_id, meta, existing={})
        except Exception:
            series_id = None
    items = [M3UItem(
        name=ep.get("name") or found["title"],
        url=ep.get("url") or "", group=category,
        tvg_logo=ep.get("logo") or found["cover"] or "",
        kind="series", series=found["title"],
        season=int(ep.get("season") or 0),
        episode=int(ep.get("episode") or 0),
        cover=found["cover"] or "")
        for ep in episodes if ep.get("url")]
    new_ids = target.insert_many(items)
    if series_id and isinstance(new_ids, list) \
            and len(new_ids) == len(items) \
            and hasattr(target, "insert_episode_links"):
        links = [(int(series_id), int(ep.season or 0),
                  int(ep.episode or 0), int(nid))
                 for ep, nid in zip(items, new_ids) if ep.season]
        if links:
            try:
                target.insert_episode_links(links)
            except Exception:
                pass
    if bouquet and series_id \
            and getattr(target, "kind", "") == "xui":
        try:
            target.bouquet_add(bouquet, "bouquet_series",
                               [series_id], as_str=False)
        except Exception:
            pass
    return (series_id or (new_ids[0] if new_ids else None),
            category, len(items))


# ---------------- pedidos ----------------
def _request_public(row):
    return {
        "id": row.id, "title": row.title, "kind": row.kind or "",
        "kind_pref": row.kind_pref, "status": row.status,
        "category": row.category or "",
        "matched_title": row.matched_title or "",
        "episodes": row.episodes or 0, "count": row.count or 1,
        "created_at": row.created_at.isoformat()
        if row.created_at else None,
        "updated_at": row.updated_at.isoformat()
        if row.updated_at else None,
    }


def list_requests(panel_id, limit=100):
    with models.session() as s:
        rows = (s.query(models.ContentRequest)
                .filter_by(panel_id=panel_id)
                .order_by(models.ContentRequest.updated_at.desc(),
                          models.ContentRequest.id.desc())
                .limit(limit).all())
        return [_request_public(r) for r in rows]


def _claim_request(panel_id, title, year, key, base, kind_pref):
    """Cria ou assume o pedido do título. Devolve (id, estado):
    estado 'claimed' = este processo busca/insere agora;
    'done' = já resolvido (exists/added); 'busy' = outro processo
    está resolvendo agora. Repetição soma no contador."""
    now = utcnow()
    with models.session() as s:
        row = (s.query(models.ContentRequest)
               .filter_by(panel_id=panel_id, title_key=key,
                          kind_pref=kind_pref).first())
        if row is None:
            row = models.ContentRequest(
                panel_id=panel_id, title=title[:200], title_key=key,
                base_key=base, year=year, kind_pref=kind_pref,
                status="processing", count=1)
            s.add(row)
            try:
                s.commit()
                return row.id, "claimed"
            except IntegrityError:
                s.rollback()
                row = (s.query(models.ContentRequest)
                       .filter_by(panel_id=panel_id, title_key=key,
                                  kind_pref=kind_pref).first())
        prev_updated = row.updated_at
        row.count = (row.count or 1) + 1
        row.updated_at = now
        if row.status in ("exists", "added"):
            s.commit()
            return row.id, "done"
        if row.status == "processing" and prev_updated \
                and (now - prev_updated) < timedelta(minutes=10):
            s.commit()
            return row.id, "busy"
        # waiting/error (ou processing travado): assume a vez com
        # troca atômica de status, para dois processos não
        # inserirem o mesmo título ao mesmo tempo.
        claimed = (s.query(models.ContentRequest)
                   .filter_by(id=row.id, panel_id=panel_id)
                   .filter(models.ContentRequest.status
                           .in_(("waiting", "error", "processing")))
                   .update({"status": "processing",
                            "updated_at": now},
                           synchronize_session=False))
        s.commit()
        return row.id, ("claimed" if claimed else "busy")


def _finish_request(request_id, panel_id, **fields):
    with models.session() as s:
        row = (s.query(models.ContentRequest)
               .filter_by(id=request_id, panel_id=panel_id).first())
        if row is None:
            return None
        for k, v in fields.items():
            setattr(row, k, v)
        row.updated_at = utcnow()
        if row.status in ("exists", "added"):
            row.resolved_at = utcnow()
        s.commit()
        return _request_public(row)


def _resolve_claimed(panel_id, request_id, target, bouquet):
    """Busca e resolve um pedido já assumido: já existe informa a
    categoria; achou na fonte insere; não achou fica em espera."""
    with models.session() as s:
        row = s.get(models.ContentRequest, request_id)
        title, year = row.title, row.year or 0
        key, base, kind_pref = row.title_key, row.base_key, \
            row.kind_pref
    index = _catalog_index(panel_id, target)
    existing = _match_catalog(index, key, base, year, kind_pref)
    if existing and not is_adult_item(existing.get("name"),
                                      existing.get("category")):
        category = existing.get("category") or "Sem categoria"
        done = _finish_request(
            request_id, panel_id, status="exists",
            kind=existing["kind"], category=category,
            matched_title=existing.get("name") or title,
            episodes=existing.get("episodes") or 0, last_error="")
        return {**done, "result": "exists",
                "message": f"“{existing.get('name') or title}” já "
                           f"está no catálogo, na categoria "
                           f"{category}."}
    found = _match_index(panel_id, key, base, year, kind_pref)
    if not found:
        done = _finish_request(request_id, panel_id,
                               status="waiting", last_error="")
        return {**done, "result": "waiting",
                "message": "Ainda não encontramos esse título nas "
                           "fontes. O pedido ficou registrado e "
                           "será adicionado automaticamente "
                           "quando aparecer."}
    try:
        new_id, category, episodes = _insert_from_index(
            panel_id, target, bouquet, found)
    except Exception as exc:  # noqa: BLE001
        done = _finish_request(
            request_id, panel_id, status="error",
            kind=found["kind"], matched_title=found["title"],
            last_error=_sanitize_error(exc))
        return {**done, "result": "error",
                "message": "Encontramos o título, mas houve uma "
                           "falha ao adicionar. O pedido ficou "
                           "registrado e será tentado de novo."}
    _invalidate_catalog(panel_id)
    done = _finish_request(
        request_id, panel_id, status="added", kind=found["kind"],
        category=category, matched_title=found["title"],
        inserted_id=new_id, episodes=episodes, last_error="")
    label = "série" if found["kind"] == "series" else "filme"
    return {**done, "result": "added",
            "message": f"Pronto! O {label} “{found['title']}” foi "
                       f"adicionado na categoria {category}."}


def handle_public_request(panel_id, title, kind_pref, target,
                          bouquet):
    """Pedido da página pública, ponta a ponta. Devolve o
    resultado público (sem fonte, link ou credencial)."""
    title, year, key, base = parse_query(title)
    if len(title) < 2 or not key:
        raise ValueError("Digite o nome do filme ou da série.")
    if len(title) > MAX_TITLE_LEN:
        raise ValueError("Nome muito longo. Digite só o título.")
    kind_pref = kind_pref if kind_pref in ("movie", "series") \
        else "any"
    request_id, state = _claim_request(
        panel_id, title, year, key, base, kind_pref)
    if state == "done":
        with models.session() as s:
            row = s.get(models.ContentRequest, request_id)
            done = _request_public(row)
        if done["status"] == "exists":
            message = (f"“{done['matched_title'] or title}” já "
                       f"está no catálogo, na categoria "
                       f"{done['category']}.")
        else:
            message = (f"“{done['matched_title'] or title}” já "
                       f"foi adicionado na categoria "
                       f"{done['category']}.")
        return {**done, "result": done["status"],
                "message": message}
    if state == "busy":
        return {"result": "processing", "status": "processing",
                "title": title,
                "message": "Esse pedido já está sendo processado. "
                           "Aguarde um instante e tente de novo."}
    return _resolve_claimed(panel_id, request_id, target, bouquet)


def queue_public_request(panel_id, title, kind_pref):
    """Registra o pedido em espera sem buscar agora (ex.: outra
    função pesada rodando neste painel). Quem chamou agenda o
    processamento para quando o caminho estiver livre."""
    title, year, key, base = parse_query(title)
    if len(title) < 2 or not key:
        raise ValueError("Digite o nome do filme ou da série.")
    if len(title) > MAX_TITLE_LEN:
        raise ValueError("Nome muito longo. Digite só o título.")
    kind_pref = kind_pref if kind_pref in ("movie", "series") \
        else "any"
    request_id, state = _claim_request(
        panel_id, title, year, key, base, kind_pref)
    if state == "done":
        with models.session() as s:
            done = _request_public(s.get(models.ContentRequest,
                                         request_id))
        return {**done, "result": done["status"],
                "message": f"“{done['matched_title'] or title}” "
                           f"já está no catálogo, na categoria "
                           f"{done['category']}."
                if done["status"] == "exists" else
                f"“{done['matched_title'] or title}” já foi "
                f"adicionado na categoria {done['category']}."}
    if state == "busy":
        return {"result": "processing", "status": "processing",
                "title": title,
                "message": "Esse pedido já está sendo processado. "
                           "Aguarde um instante e tente de novo."}
    done = _finish_request(request_id, panel_id, status="waiting",
                           last_error="")
    return {**done, "result": "waiting",
            "message": "Pedido recebido! Estamos processando e, "
                       "se o título estiver disponível, ele entra "
                       "automaticamente no catálogo."}


def process_waiting(panel_id, target, bouquet):
    """Recheca pedidos em espera/erro depois da atualização das
    fontes: quem apareceu numa fonte entra automático."""
    with models.session() as s:
        ids = [r.id for r in
               s.query(models.ContentRequest.id)
               .filter_by(panel_id=panel_id)
               .filter(models.ContentRequest.status
                       .in_(("waiting", "error")))
               .order_by(models.ContentRequest.id).all()]
    results = []
    for request_id in ids:
        with models.session() as s:
            claimed = (s.query(models.ContentRequest)
                       .filter_by(id=request_id, panel_id=panel_id)
                       .filter(models.ContentRequest.status
                               .in_(("waiting", "error")))
                       .update({"status": "processing",
                                "updated_at": utcnow()},
                               synchronize_session=False))
            s.commit()
        if not claimed:
            continue
        try:
            results.append(_resolve_claimed(
                panel_id, request_id, target, bouquet))
        except Exception as exc:  # noqa: BLE001
            _finish_request(request_id, panel_id, status="error",
                            last_error=_sanitize_error(exc))
    return results


# ---------------- limite da página pública ----------------
def check_rate_limit(panel_id, ip_hash):
    """Registra a tentativa e diz se estourou o limite por IP
    (hora/dia) ou o teto diário do painel. Devolve mensagem de
    recusa ou None."""
    now = utcnow()
    with models.session() as s:
        # Limpeza curta: hits com mais de 2 dias não servem mais.
        (s.query(models.PublicRequestHit)
         .filter(models.PublicRequestHit.created_at
                 < now - timedelta(days=2))
         .delete(synchronize_session=False))
        hour = (s.query(func.count(models.PublicRequestHit.id))
                .filter_by(panel_id=panel_id, ip_hash=ip_hash)
                .filter(models.PublicRequestHit.created_at
                        >= now - timedelta(hours=1)).scalar())
        day = (s.query(func.count(models.PublicRequestHit.id))
               .filter_by(panel_id=panel_id, ip_hash=ip_hash)
               .filter(models.PublicRequestHit.created_at
                       >= now - timedelta(days=1)).scalar())
        panel_day = (s.query(func.count(models.PublicRequestHit.id))
                     .filter_by(panel_id=panel_id)
                     .filter(models.PublicRequestHit.created_at
                             >= now - timedelta(days=1)).scalar())
        s.add(models.PublicRequestHit(panel_id=panel_id,
                                      ip_hash=ip_hash))
        s.commit()
    if hour >= RATE_PER_HOUR or day >= RATE_PER_DAY:
        return ("Muitos pedidos seguidos deste aparelho. "
                "Aguarde um pouco e tente de novo.")
    if panel_day >= RATE_PANEL_PER_DAY:
        return ("A página de pedidos atingiu o limite de hoje. "
                "Tente de novo amanhã.")
    return None
