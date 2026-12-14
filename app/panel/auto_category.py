"""Categorização automática por plataforma ou gênero (sincronia
Filmes/Séries), alternativa ao mapeamento manual de categorias.

Configuração separada por tipo, guardada na configuração de
sincronia daquele tipo (sync_config_movie / sync_config_series,
campo category_mode): a tela de Filmes só mexe nos filmes e a de
Séries só nas séries. Modos:

- "manual" (padrão, como sempre foi): cada categoria da lista vai
  para a categoria do XUI escolhida no mapeamento.
- "platform": a categoria principal de cada título vira
  "FILMES | NETFLIX" / "SÉRIES | NETFLIX" conforme a plataforma
  de streaming no Brasil informada pelo TMDB (assinatura, grátis
  ou com anúncios — aluguel/compra não conta como plataforma).
- "genre": vira "FILMES | AÇÃO" / "SÉRIES | DRAMA" conforme o
  primeiro gênero informado pelo TMDB.

Regras que este módulo garante:

- Plataforma/gênero vêm do TMDB com a chave já configurada no
  XUI do cliente, lida na hora e nunca gravada (mesma regra da
  sincronia e do Top 10). Sem chave (ou chave recusada), a
  automação NÃO é aplicada: a sincronia segue pelo mapeamento
  manual e avisa no log/relatório.
- Título sem dado de plataforma/gênero no TMDB (não encontrado,
  sem gênero, sem streaming no Brasil) vai para a categoria de
  reserva clara ("FILMES | SEM PLATAFORMA" / "SÉRIES | SEM
  GÊNERO") — nunca por chute de nome, produtora ou categoria da
  lista.
- Conteúdo adulto fica fora: categoria marcada como adulta (ou
  já adulta no XUI) continua no fluxo adulto atual (mapeamento
  manual + buquê adulto), e título marcado adulto pelo TMDB
  também não entra na automação.
- A classificação de cada título fica em cache NO PAINEL (por
  tipo e modo, isolada dos outros painéis), para a sincronia
  diária não consultar o TMDB de novo para o catálogo inteiro:
  gênero vale por meses, plataforma é reconferida de tempos em
  tempos (licenciamento muda), com vencimento espalhado para
  não reconferir tudo no mesmo dia. O cache guarda só o rótulo
  (NETFLIX, AÇÃO...) e o TMDB id — nunca a chave.
- Trocar de modo não apaga filme/série nem categoria antiga:
  quem decide apagar continua sendo o cliente (modo do zero ou
  apagar à mão no XUI). A categoria principal dos itens
  selecionados muda na sincronia; categorias extras (ex.: Top
  10) são preservadas pela fase de correção da sincronia.
"""
import hashlib
import json
import time
from concurrent.futures import ThreadPoolExecutor, as_completed

from .normalize import normalize, normalize_category
from .tmdb import TmdbError

MODES = ("manual", "platform", "genre")
KINDS = ("movie", "series")
PREFIX = {"movie": "FILMES", "series": "SÉRIES"}
RESERVE_LABEL = {"platform": "SEM PLATAFORMA", "genre": "SEM GÊNERO"}
ADULT_LABEL = "__adult__"
MODE_LABELS = {"manual": "Padrão (mapeamento manual)",
               "platform": "Por plataforma",
               "genre": "Por gênero"}
# Ordem sensata das plataformas conhecidas (as demais vêm depois,
# em ordem alfabética; a reserva fica sempre por último).
_PLATFORM_ORDER = [
    "NETFLIX", "PRIME VIDEO", "DISNEY+", "MAX", "HBO MAX",
    "PARAMOUNT+", "APPLE TV+", "GLOBOPLAY", "DISCOVERY+",
    "STAR+", "TELECINE", "MERCADO PLAY", "PLUTO TV", "MUBI",
    "LOOKE", "CLARO VIDEO", "CRUNCHYROLL",
]
_PLATFORM_CANON = {
    "amazon prime video": "PRIME VIDEO",
    "prime video": "PRIME VIDEO",
    "disney plus": "DISNEY+",
    "paramount plus": "PARAMOUNT+",
    "apple tv plus": "APPLE TV+",
    "discovery plus": "DISCOVERY+",
    "star plus": "STAR+",
    "amc plus": "AMC+",
    "lionsgate plus": "LIONSGATE+",
}
# Validade do cache em dias, por modo e resultado.
_CACHE_TTL = {
    ("genre", True): 180, ("genre", False): 30,
    ("platform", True): 30, ("platform", False): 7,
}
_WORKERS = 8


def clean_mode(value, kind=None):
    """Modo válido ou o padrão manual (canais sempre manual)."""
    if kind == "channel":
        return "manual"
    return value if value in MODES else "manual"


def canonical_platform(name):
    """Nome da plataforma como vai na categoria: 'Amazon Prime
    Video' -> 'PRIME VIDEO', 'Disney Plus' -> 'DISNEY+'."""
    raw = " ".join(str(name or "").split()).strip()
    if not raw:
        return ""
    canon = _PLATFORM_CANON.get(normalize(raw))
    if canon:
        return canon
    upper = raw.upper()
    if upper.endswith(" PLUS"):
        upper = upper[:-5].rstrip() + "+"
    return upper[:60].strip(" |")


def canonical_genre(name):
    raw = " ".join(str(name or "").split()).strip()
    return raw.upper()[:60].strip(" |") if raw else ""


def label_from_details(details, mode):
    """Rótulo (plataforma ou gênero) a partir dos detalhes do
    TMDB; '' quando o TMDB não informa — reserva, sem chute.
    Título adulto devolve ADULT_LABEL (fora da automação)."""
    if not details:
        return ""
    if details.get("adult"):
        return ADULT_LABEL
    if mode == "genre":
        genres = details.get("genres") or []
        return canonical_genre(genres[0]) if genres else ""
    return canonical_platform(details.get("platform") or "")


def category_name(kind, mode, label):
    """'FILMES | NETFLIX', 'SÉRIES | SEM GÊNERO' (reserva)."""
    text = (label or "").strip() or RESERVE_LABEL[mode]
    return f"{PREFIX[kind]} | {text}"


def is_reserve_name(kind, mode, name):
    return normalize_category(name) == normalize_category(
        category_name(kind, mode, ""))


def sort_category_names(kind, mode, names):
    """Ordem sensata: plataformas conhecidas na ordem de uso,
    depois as demais em ordem alfabética; gêneros em ordem
    alfabética; a reserva sempre por último."""
    def key(name):
        label = str(name).split("|", 1)[-1].strip().upper()
        if label == RESERVE_LABEL[mode]:
            return (2, 0, label)
        if mode == "platform" and label in _PLATFORM_ORDER:
            return (0, _PLATFORM_ORDER.index(label), label)
        return (1, 0, normalize(label))
    return sorted(names, key=key)


def counts_sorted(kind, mode, counts):
    """{nome: itens} -> [{name, items}] na ordem sensata."""
    return [{"name": name, "items": int(counts[name])}
            for name in sort_category_names(kind, mode, counts)]


# ---------------- cache de classificação (por painel) ----------------
def _cache_key(kind, mode):
    return f"auto_category_cache_{kind}_{mode}"


def _today():
    return int(time.time() // 86400)


def load_cache(db, kind, mode):
    """Entradas do cache deste painel/tipo/modo. Cache ilegível
    vira cache vazio (reclassifica), nunca erro de sincronia."""
    try:
        raw = db.get_setting(_cache_key(kind, mode))
        data = json.loads(raw) if raw else {}
        entries = data.get("entries") if isinstance(data, dict) else {}
        return entries if isinstance(entries, dict) else {}
    except Exception:
        return {}


def save_cache(db, kind, mode, entries):
    try:
        db.set_setting(_cache_key(kind, mode), json.dumps(
            {"v": 1, "entries": entries}, ensure_ascii=False))
    except Exception:
        pass


def _ttl_days(mode, label, cache_key):
    if label == ADULT_LABEL:
        return 180
    base = _CACHE_TTL[(mode, bool(label))]
    # Vencimento espalhado: o catálogo classificado no primeiro
    # dia não vence todo junto na reconferência.
    spread = int(hashlib.sha1(
        cache_key.encode()).hexdigest()[:6], 16) % 7
    return base + spread


def cache_get(entries, cache_key, mode, today=None):
    """(rótulo, tmdb_id) ainda válido, ou None. Rótulo '' é
    resultado válido (reserva), não ausência de cache."""
    entry = (entries or {}).get(cache_key)
    if not isinstance(entry, (list, tuple)) or len(entry) < 2:
        return None
    label, day = str(entry[0] or ""), entry[1]
    tmdb_id = str(entry[2] or "") if len(entry) > 2 else ""
    try:
        age = (today if today is not None else _today()) - int(day)
    except (TypeError, ValueError):
        return None
    if age < 0 or age > _ttl_days(mode, label, cache_key):
        return None
    return label, tmdb_id


def cache_put(entries, cache_key, label, tmdb_id="", today=None):
    entries[cache_key] = [label or "",
                          today if today is not None else _today(),
                          str(tmdb_id or "")]


def title_cache_key(name, year=0):
    digest = hashlib.sha1(
        f"{normalize(name)}|{int(year or 0)}".encode()).hexdigest()
    return f"t:{digest[:24]}"


def id_cache_key(tmdb_id):
    return f"i:{tmdb_id}"


# ---------------- classificação dos títulos ----------------
def _default_search(api_key, name, year, media_type, language):
    from .tmdb import search_tmdb
    return search_tmdb(api_key, name, year=year or None,
                       media_type=media_type, language=language,
                       raise_errors=True)


def _default_details(api_key, tmdb_id, media_type, language):
    from .tmdb import tmdb_classification
    return tmdb_classification(api_key, tmdb_id,
                               media_type=media_type,
                               language=language)


def classify_entries(entries, kind, mode, api_key, language="pt-BR",
                     cache_entries=None, search_fn=None,
                     details_fn=None, progress=None,
                     abort_check=None, today=None):
    """Classifica os títulos únicos da sincronia.

    entries: [{key, name, year, tmdb_id}] (key = título
    normalizado; tmdb_id conhecido da lista ou do XUI, quando
    houver). Devolve {results, stats, fatal, aborted}:
    results[key] = {label, tmdb_id, source} com source em
    cache|tmdb|reserve|adult|error; fatal é o motivo claro para
    NÃO aplicar a automação nesta sincronia (chave recusada,
    limite do TMDB ou TMDB fora do ar para quase tudo) — quem
    chama segue pelo mapeamento manual e avisa. O cache é
    atualizado no lugar (inclusive o progresso parcial), para a
    próxima sincronia retomar de onde parou."""
    cache_entries = cache_entries if cache_entries is not None else {}
    search_fn = search_fn or _default_search
    details_fn = details_fn or _default_details
    media_type = "movie" if kind == "movie" else "tv"
    today = today if today is not None else _today()
    results = {}
    stats = {"titles": len(entries or []), "from_cache": 0,
             "from_tmdb": 0, "reserve": 0, "adult": 0,
             "errors": 0, "attempts": 0}
    fatal = ""
    aborted = False

    def resolve(entry):
        name = entry.get("name") or ""
        year = int(entry.get("year") or 0)
        tmdb_id = str(entry.get("tmdb_id") or "").strip()
        if tmdb_id == "0":
            tmdb_id = ""
        tkey = title_cache_key(name, year)
        # Cache primeiro: pelo TMDB id conhecido ou pelo título.
        if tmdb_id:
            hit = cache_get(cache_entries, id_cache_key(tmdb_id),
                            mode, today)
            if hit is not None:
                return {"label": hit[0], "tmdb_id": tmdb_id,
                        "source": "cache"}
        else:
            hit = cache_get(cache_entries, tkey, mode, today)
            if hit is not None:
                return {"label": hit[0], "tmdb_id": hit[1],
                        "source": "cache"}
        stats["attempts"] += 1
        if not tmdb_id:
            found = search_fn(api_key, name, year, media_type,
                              language)
            if not found or not found.get("tmdb_id"):
                cache_put(cache_entries, tkey, "", "", today)
                return {"label": "", "tmdb_id": "",
                        "source": "reserve"}
            tmdb_id = str(found["tmdb_id"])
            hit = cache_get(cache_entries, id_cache_key(tmdb_id),
                            mode, today)
            if hit is not None:
                cache_put(cache_entries, tkey, hit[0], tmdb_id,
                          today)
                return {"label": hit[0], "tmdb_id": tmdb_id,
                        "source": "cache"}
        details = details_fn(api_key, tmdb_id, media_type, language)
        label = label_from_details(details, mode)
        cache_put(cache_entries, id_cache_key(tmdb_id), label,
                  tmdb_id, today)
        cache_put(cache_entries, tkey, label, tmdb_id, today)
        source = ("adult" if label == ADULT_LABEL
                  else "tmdb" if label else "reserve")
        return {"label": label, "tmdb_id": tmdb_id, "source": source}

    entries = list(entries or [])
    if not entries:
        return {"results": results, "stats": stats, "fatal": "",
                "aborted": False}
    done = 0
    with ThreadPoolExecutor(max_workers=_WORKERS) as pool:
        futures = {pool.submit(resolve, e): e for e in entries}
        for fut in as_completed(futures):
            entry = futures[fut]
            done += 1
            if progress:
                try:
                    progress(done, len(entries))
                except Exception:
                    pass
            if abort_check and abort_check():
                aborted = True
                for other in futures:
                    other.cancel()
                break
            try:
                result = fut.result()
            except TmdbError as exc:
                stats["errors"] += 1
                if exc.status in (401, 403):
                    fatal = (
                        "a chave do TMDB configurada no seu XUI foi "
                        "recusada pelo TMDB")
                elif exc.status == 429:
                    fatal = ("o TMDB pediu para esperar (limite de "
                             "consultas)")
                result = {"label": "", "tmdb_id": "",
                          "source": "error"}
            except Exception:
                stats["errors"] += 1
                result = {"label": "", "tmdb_id": "",
                          "source": "error"}
            results[entry["key"]] = result
            if result["source"] == "cache":
                stats["from_cache"] += 1
            elif result["source"] == "tmdb":
                stats["from_tmdb"] += 1
            elif result["label"] == ADULT_LABEL:
                stats["adult"] += 1
            elif result["source"] == "reserve":
                stats["reserve"] += 1
    if not fatal and stats["errors"] >= 10 \
            and stats["attempts"] \
            and stats["errors"] > stats["attempts"] * 0.2:
        # TMDB fora do ar para quase tudo: mover o catálogo
        # inteiro para a reserva por erro de rede seria pior do
        # que seguir pelo mapeamento manual desta vez.
        fatal = "o TMDB não respondeu para a maioria dos títulos"
    return {"results": results, "stats": stats, "fatal": fatal,
            "aborted": aborted}


def preview_from_catalog(catalog, kind, mode, cache_entries,
                         today=None):
    """Prévia honesta a partir do catálogo atual do XUI e do
    cache deste painel (sem consultar o TMDB): quantas
    categorias e itens já dá para saber, e quantos títulos ainda
    serão identificados na sincronia. Adulto fora da conta."""
    today = today if today is not None else _today()
    counts = {}
    unknown = adult = known = 0
    for item in catalog or []:
        if item.get("adult"):
            adult += 1
            continue
        tmdb_id = str(item.get("tmdb_id") or "").strip()
        hit = None
        if tmdb_id and tmdb_id != "0":
            hit = cache_get(cache_entries, id_cache_key(tmdb_id),
                            mode, today)
        if hit is None:
            hit = cache_get(
                cache_entries,
                title_cache_key(item.get("name") or ""), mode, today)
        if hit is None:
            unknown += 1
            continue
        if hit[0] == ADULT_LABEL:
            adult += 1
            continue
        known += 1
        name = category_name(kind, mode, hit[0])
        counts[name] = counts.get(name, 0) + 1
    return {"categories": counts_sorted(kind, mode, counts),
            "categories_count": len(counts), "known_items": known,
            "unknown_items": unknown, "adult_items": adult,
            "total_items": known + unknown + adult}
