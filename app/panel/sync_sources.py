"""Mesclagem de fontes com prioridade (sincronia de Filmes e Séries).

Mais de uma fonte M3U/API por tipo, em ordem de prioridade: a
Fonte 1 entra inteira e cada fonte seguinte só adiciona o que ainda
não existe nas anteriores. O critério é o nome normalizado — sem
acento, sem diferença de caixa e sem marca de qualidade (4K, Full
HD, cinema etc.): o mesmo título em qualidades diferentes conta
como o mesmo item aqui, e fica a versão da fonte de maior
prioridade. É mesclagem de entrada, não faxina: nada que já está no
XUI é apagado por esta regra, e variantes dentro da MESMA fonte
continuam entrando como sempre entraram. O ano, quando informado,
diferencia títulos iguais (remake não some na mesclagem). Em
séries a comparação é episódio a episódio: episódio novo de uma
série que já veio da Fonte 1, vindo da Fonte 2, entra normalmente.

A configuração continua sendo uma só por painel e por tipo
(sync_config_movie / sync_config_series): quem tinha uma fonte só
migra como Fonte 1, sem precisar reconfigurar. Os campos antigos
url/source seguem gravados espelhando a Fonte 1, para tudo que já
lia a configuração continuar funcionando.
"""
import hashlib
import json
import re
from functools import lru_cache
from urllib.parse import urlparse

from .m3u import M3UList
from .normalize import SERIES_EP_RE, normalize, normalize_channel, \
    series_name_from_title

MAX_SOURCES = 10
METHODS = ("m3u", "api")

# Marcas de qualidade/formato ignoradas no nome ao comparar fontes.
_QUALITY_TOKENS = {
    "hd", "sd", "fhd", "fullhd", "uhd", "4k", "8k", "hdtv",
    "720p", "1080p", "2160p", "4320p", "480p",
    "hdr", "hdr10", "hevc", "h265", "h264", "x264", "x265",
    "bluray", "webrip", "webdl", "hdrip", "dvdrip",
}
# Só no fim do nome (no meio podem ser parte do título, ex.:
# "Cinema Paradiso"): variante de captação exibida como sufixo.
_QUALITY_SUFFIX = {"cinema", "cam", "hdcam", "hdts", "ts"}
_GLUED_SUFFIXES = ("fullhd", "2160p", "1080p", "720p", "uhd", "fhd",
                   "4k", "8k", "hd", "sd")
_YEAR_RE = re.compile(r"^(19\d{2}|20\d{2})$")


def host_of(url):
    """Só o host do link — link de fonte costuma trazer usuário e
    senha, que nunca vão para tela, log ou relatório."""
    try:
        return urlparse(url or "").hostname or ""
    except Exception:
        return ""


def clean_sources(raw_sources, legacy_url="", legacy_source="m3u",
                  kind=None):
    """Lista de fontes saneada: [{url, source}] na ordem dada.

    Aceita o formato novo (sources) e o antigo (url + source único,
    que vira a Fonte 1). Linhas vazias são ignoradas; método
    inválido vira M3U. Canais continuam com fonte única (montar
    canais de várias fontes é a ferramenta Montar canais)."""
    out = []
    if isinstance(raw_sources, list):
        for entry in raw_sources:
            if not isinstance(entry, dict):
                continue
            url = str(entry.get("url") or "").strip()
            if not url:
                continue
            method = entry.get("source") or entry.get("method") or "m3u"
            out.append({"url": url,
                        "source": method if method in METHODS else "m3u"})
    if not out and (legacy_url or "").strip():
        out.append({"url": legacy_url.strip(),
                    "source": legacy_source if legacy_source in METHODS
                    else "m3u"})
    if kind == "channel":
        out = out[:1]
    return out[:MAX_SOURCES]


def validate_sources(sources, kind=None):
    """Valida as fontes para salvar/ler/sincronizar. Levanta
    ValueError com mensagem clara (sem expor o link) se algo estiver
    errado. Devolve a lista validada."""
    # Conta antes de sanear: clean_sources corta no máximo e uma
    # fonte a mais sumiria em silêncio, sem o cliente saber.
    if kind != "channel" and isinstance(sources, list):
        filled = [s for s in sources if isinstance(s, dict)
                  and str(s.get("url") or "").strip()]
        if len(filled) > MAX_SOURCES:
            raise ValueError(
                f"No máximo {MAX_SOURCES} fontes por tipo. "
                "Remova as fontes a mais.")
    sources = clean_sources(sources, kind=kind)
    if not sources:
        raise ValueError("Informe o link de pelo menos uma fonte "
                         "(a Fonte 1).")
    seen = {}
    for idx, src in enumerate(sources, 1):
        if not src["url"].lower().startswith(("http://", "https://")):
            raise ValueError(
                f"O link da Fonte {idx} precisa começar com "
                "http:// ou https://.")
        key = (src["url"], src["source"])
        if key in seen:
            raise ValueError(
                f"A Fonte {idx} repete o link e o método da "
                f"Fonte {seen[key]}. Remova a repetida ou troque "
                "o método (M3U/API).")
        seen[key] = idx
    return sources


def sources_fingerprint(sources):
    """Impressão digital das fontes (ordem + link + método), para
    saber se a leitura guardada ainda vale para a configuração
    atual sem guardar o link de novo em outro lugar."""
    payload = json.dumps(
        [[s["url"], s["source"]] for s in clean_sources(sources)],
        ensure_ascii=False)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def config_with_sources(cfg, kind=None):
    """Configuração salva com as fontes sempre presentes: config
    antiga (url/source únicos) ganha sources=[Fonte 1]; config nova
    mantém url/source espelhando a Fonte 1."""
    cfg = dict(cfg or {})
    sources = clean_sources(cfg.get("sources"), cfg.get("url") or "",
                            cfg.get("source") or "m3u", kind=kind)
    cfg["sources"] = sources
    if sources:
        cfg["url"] = sources[0]["url"]
        cfg["source"] = sources[0]["source"]
    return cfg


def _strip_quality(name):
    tokens = normalize(name).split()
    out = []
    i = 0
    while i < len(tokens):
        tok = tokens[i]
        # "full hd" é marca de qualidade; "full" sozinho é título.
        if tok == "full" and i + 1 < len(tokens) \
                and tokens[i + 1] == "hd":
            i += 2
            continue
        if tok in _QUALITY_TOKENS:
            i += 1
            continue
        # Qualidade grudada no nome: "filme4k" -> "filme".
        for suf in _GLUED_SUFFIXES:
            if tok.endswith(suf) and len(tok) > len(suf) + 1 \
                    and not tok[: -len(suf)].isdigit():
                tok = tok[: -len(suf)]
                break
        out.append(tok)
        i += 1
    while out and out[-1] in _QUALITY_SUFFIX:
        out.pop()
    return out


@lru_cache(maxsize=65536)
def title_key(name, year=0):
    """Chave de comparação de um título entre fontes: nome sem
    acento/caixa/qualidade; o ano diferencia quando informado (no
    nome ou no campo do item). Com cache: numa lista de séries o
    mesmo nome se repete em centenas de milhares de episódios."""
    tokens = _strip_quality(name)
    if not tokens:
        return ""
    # Ano no nome e ano no campo do item geram a mesma chave.
    tokens = [f"ano{t}" if _YEAR_RE.match(t) else t for t in tokens]
    key = " ".join(tokens)
    try:
        year = int(year or 0)
    except Exception:
        year = 0
    if year and f"ano{year}" not in tokens \
            and not any(t.startswith("ano") and _YEAR_RE.match(t[3:])
                        for t in tokens):
        key = f"{key} ano{year}"
    return key


def _series_parts(item):
    """(chave da série, temporada, episódio) de um item de série."""
    name = item.series or series_name_from_title(item.name) or ""
    season = int(item.season or 0)
    episode = int(item.episode or 0)
    if not season and not episode:
        m = SERIES_EP_RE.search(item.name or "")
        if m:
            season, episode = int(m.group(1)), int(m.group(2))
    return title_key(name, getattr(item, "year", 0)), season, episode


def _item_keys(item):
    """Chaves de mesclagem de um item: (chave do título/série,
    chave do item, é item de catálogo). Item de catálogo é a série
    sem episódio (leitura via API ou série sem episódios listados):
    representa a série inteira. Item sem nome não é deduplicado
    (chaves vazias sempre entram — melhor entrar a mais do que
    sumir)."""
    if item.kind == "series":
        skey, season, episode = _series_parts(item)
        if not skey:
            return "", "", False
        if season or episode:
            return skey, (skey, season, episode), False
        return skey, (skey, 0, 0), True
    if item.kind == "channel":
        key = normalize_channel(item.name)
        return key, key, False
    key = title_key(item.name, getattr(item, "year", 0))
    return key, key, False


def merged_counts(items):
    """Contagens da lista mesclada: séries pelo nome normalizado
    (não pelo texto exato) e episódios só os de verdade (item de
    catálogo sem episódio não conta como episódio)."""
    movies = channels = episodes = 0
    series_keys = set()
    for item in items:
        if item.kind == "movie":
            movies += 1
        elif item.kind == "channel":
            channels += 1
        elif item.kind == "series":
            skey, season, episode = _series_parts(item)
            if skey:
                series_keys.add(skey)
            if season or episode:
                episodes += 1
    return {"total": len(items), "movies": movies,
            "series": len(series_keys), "episodes": episodes,
            "channels": channels}


def merge_lists(lists, kind, source_meta=None):
    """Mescla as listas na ordem de prioridade.

    Devolve (lista mesclada, estatísticas por fonte, estatísticas
    do total). As estatísticas olham só o tipo da tela (kind) e
    nunca trazem o link — só host e método. Dentro da mesma fonte
    nada é deduplicado: a Fonte 1 entra inteira, e uma fonte
    seguinte mantém as variantes dela mesma do que é novo."""
    source_meta = source_meta or []
    merged = []
    stats = []
    seen_items = set()    # (kind, chave do item) das fontes anteriores
    seen_titles = set()   # (kind, chave do título/série) anteriores
    seen_kind_titles = set()
    for idx, lst in enumerate(lists):
        items = list(getattr(lst, "items", lst) or [])
        meta = source_meta[idx] if idx < len(source_meta) else {}
        # Chaves calculadas uma só vez por item (lista grande não
        # pode pagar normalização repetida nas estatísticas).
        keys = [_item_keys(i) for i in items]
        kept = []
        duplicates = 0
        kind_count = kind_episodes = kept_kind_count = 0
        kept_episodes = 0
        kind_titles = set()
        kept_titles = set()
        kind_categories = set()
        for item, (tkey, ikey, placeholder) in zip(items, keys):
            if item.kind == kind:
                kind_count += 1
                if tkey:
                    kind_titles.add(tkey)
                kind_categories.add(item.group or "Sem categoria")
                if kind == "series" and not placeholder:
                    kind_episodes += 1
            if ikey:
                if placeholder:
                    # Série já presente (com ou sem episódios) nas
                    # fontes anteriores: o item de catálogo não entra.
                    if (item.kind, tkey) in seen_titles:
                        if item.kind == kind:
                            duplicates += 1
                        continue
                elif (item.kind, ikey) in seen_items:
                    if item.kind == kind:
                        duplicates += 1
                    continue
            kept.append(item)
            if item.kind == kind:
                kept_kind_count += 1
                if kind == "series" and not placeholder:
                    kept_episodes += 1
                if tkey:
                    kept_titles.add(tkey)
        # As chaves desta fonte só passam a bloquear as PRÓXIMAS:
        # variantes dentro da mesma fonte não se anulam.
        for item, (tkey, ikey, placeholder) in zip(items, keys):
            if tkey:
                seen_titles.add((item.kind, tkey))
            if ikey and not placeholder:
                seen_items.add((item.kind, ikey))
        merged.extend(kept)
        stats.append({
            "index": idx + 1,
            "method": meta.get("method") or meta.get("source") or "m3u",
            "host": meta.get("host") or "",
            "items": kind_count,
            "titles": len(kind_titles),
            "episodes": kind_episodes,
            "episodes_pending": bool(meta.get("episodes_pending")),
            "kept_items": kept_kind_count,
            "kept_episodes": kept_episodes,
            "kept_titles": len(kept_titles),
            # Títulos que só esta fonte trouxe (Fonte 1: todos).
            "new_titles": len(kept_titles - seen_kind_titles),
            "duplicates_skipped": duplicates,
            "categories": len(kind_categories),
        })
        seen_kind_titles |= kept_titles
    total = {
        "items": sum(s["kept_items"] for s in stats),
        "titles": len(seen_kind_titles),
        "episodes": sum(s["kept_episodes"] for s in stats)
        if kind == "series" else 0,
        "duplicates_skipped": sum(s["duplicates_skipped"]
                                  for s in stats),
        "sources": len(lists),
    }
    return M3UList(merged), stats, total
