"""Consulta ao TMDB usando a chave já configurada no próprio XUI One
(settings.tmdb_api_key, lida do banco na hora — nunca guardada em
arquivo, código ou log). Serve para identificar o TMDB id do conteúdo
e completar capa/metadados dos filmes e séries que a sincronia insere.
Sem chave, a sincronia usa só os metadados do provedor e registra isso.
"""
import re

import requests

from .normalize import normalize

BRACKET_RE = re.compile(r"\[[^\]]*\]|\([^)]*\)")
YEAR_RE = re.compile(r"\b(19\d{2}|20\d{2})\b")
# Sufixos de qualidade/origem que poluem o nome e atrapalham a busca.
QUALITY_RE = re.compile(
    r"\b(4k|uhd|fhd|hd|sd|blu[\s\-]?ray|bdrip|web[\s\-]?dl|webrip|web|hdtv|"
    r"x264|x265|hevc|aac|ac3|dts|dublado|legendado|dual[\s\-]?audio|nacional|"
    r"remux|proper|repack|extended|director'?s[\s\-]?cut|imax|dolby|vision|"
    r"hdr10|hdr|dv|10bit|8bit|multi|v2)\b",
    re.IGNORECASE)
SEP_RE = re.compile(r"[-–—:|]\s*$")


class TmdbError(Exception):
    """Falha de comunicação/autenticação com o TMDB (diferente de
    'não encontrado', que devolve None). status = HTTP, quando houver."""

    def __init__(self, message, status=None):
        super().__init__(message)
        self.status = status


def clean_title(name: str):
    """'O Menino [Lançamento] 4K' -> ('O Menino', None).
    Devolve (título limpo, ano ou None)."""
    t = (name or "").strip()
    m = YEAR_RE.search(t)
    year = int(m.group(1)) if m else None
    t = BRACKET_RE.sub(" ", t)
    t = YEAR_RE.sub(" ", t)
    t = QUALITY_RE.sub(" ", t)
    t = re.sub(r"\s+", " ", t).strip(" -–—:|.")
    t = SEP_RE.sub("", t).strip()
    return t or (name or "").strip(), year


def _similar_enough(query: str, result: dict) -> bool:
    """Guarda simples contra falso positivo do TMDB: o primeiro termo
    do título buscado tem que aparecer no título (ou original) achado."""
    q = normalize(query).split()
    if not q:
        return False
    first = q[0]
    for key in ("title", "name", "original_title", "original_name"):
        cand = normalize(result.get(key) or "")
        if first in cand.split():
            return True
    return False


def _get_json(api_key, path, params=None, language="pt-BR", timeout=10):
    """GET na API do TMDB; levanta TmdbError em falha HTTP/rede."""
    try:
        r = requests.get(
            f"https://api.themoviedb.org/3{path}",
            params={"api_key": api_key, "language": language or "pt-BR",
                    **(params or {})},
            timeout=timeout, headers={"User-Agent": "Painel-XUI-One/1.0 (tmdb)"})
        r.raise_for_status()
        return r.json() or {}
    except TmdbError:
        raise
    except Exception as exc:
        status = getattr(getattr(exc, "response", None), "status_code", None)
        raise TmdbError(f"TMDB respondeu com erro ({status or exc}).",
                        status=status) from exc


def search_tmdb(api_key: str, title: str, year=None, media_type="movie",
                language="pt-BR", timeout=10, raise_errors=False):
    """Busca o conteúdo no TMDB e devolve o melhor resultado, ou None.
    media_type: 'movie' ou 'tv'. Com raise_errors, falha de comunicação
    levanta TmdbError em vez de virar None (a Correção TMDB precisa
    separar 'não encontrado' de 'erro')."""
    clean, y = clean_title(title)
    if year is None:
        year = y
    if not clean:
        return None
    kind = "movie" if media_type == "movie" else "tv"
    try:
        data = _get_json(
            api_key, f"/search/{kind}",
            params={"query": clean, "include_adult": "false",
                    **({"year": year} if kind == "movie" and year else {}),
                    **({"first_air_date_year": year} if kind == "tv" and year else {})},
            language=language, timeout=timeout)
        results = data.get("results") or []
    except TmdbError:
        if raise_errors:
            raise
        return None
    for res in results[:5]:
        if not isinstance(res, dict):
            continue
        if _similar_enough(clean, res):
            return {
                "tmdb_id": str(res.get("id") or ""),
                "title": res.get("title") or res.get("name") or "",
                "original_title": res.get("original_title") or res.get("original_name") or "",
                "backdrop_path": res.get("backdrop_path") or "",
                "poster_path": res.get("poster_path") or "",
                "release_date": res.get("release_date") or res.get("first_air_date") or "",
                "vote_average": res.get("vote_average") or 0,
                "overview": res.get("overview") or "",
            }
    return None


def _credits(data):
    credits = data.get("credits") or {}
    cast = ", ".join(c.get("name") or "" for c in (credits.get("cast") or [])[:10]
                     if c.get("name"))
    director = ", ".join(c.get("name") or "" for c in (credits.get("crew") or [])
                         if c.get("job") == "Director" and c.get("name"))
    if not director:
        director = ", ".join(c.get("name") or ""
                             for c in (data.get("created_by") or []) if c.get("name"))
    return cast, director


def tmdb_details(api_key: str, tmdb_id, media_type="movie",
                 language="pt-BR", timeout=10):
    """Detalhes completos de um filme/série pelo TMDB id: sinopse,
    elenco, diretor, gênero, duração, nota, capa e data. Devolve dict
    normalizado ou None (id inexistente). Falha de comunicação levanta
    TmdbError."""
    kind = "movie" if media_type == "movie" else "tv"
    try:
        data = _get_json(api_key, f"/{kind}/{tmdb_id}",
                         params={"append_to_response": "credits,videos"},
                         language=language, timeout=timeout)
    except TmdbError as exc:
        if exc.status == 404:
            return None
        raise
    if not data.get("id"):
        return None
    cast, director = _credits(data)
    runtime = data.get("runtime") or 0
    if not runtime and data.get("episode_run_time"):
        runtime = (data["episode_run_time"] or [0])[0] or 0
    trailer = ""
    for v in ((data.get("videos") or {}).get("results") or []):
        if v.get("site") == "YouTube" and v.get("key"):
            trailer = v["key"]
            break
    return {
        "tmdb_id": str(data.get("id") or ""),
        "title": data.get("title") or data.get("name") or "",
        "original_title": data.get("original_title") or data.get("original_name") or "",
        "backdrop_path": data.get("backdrop_path") or "",
        "poster_path": data.get("poster_path") or "",
        "release_date": data.get("release_date") or data.get("first_air_date") or "",
        "vote_average": data.get("vote_average") or 0,
        "overview": data.get("overview") or "",
        "genre": ", ".join(g.get("name") or "" for g in (data.get("genres") or [])
                           if g.get("name")),
        "cast": cast, "director": director,
        "runtime": int(runtime or 0), "trailer": trailer,
    }


def tmdb_season_episodes(api_key: str, series_tmdb_id, season,
                         language="pt-BR", timeout=10):
    """Episódios de uma temporada: {número do episódio: metadados}
    (nome, sinopse, foto, data de exibição, nota, duração). Uma só
    chamada por temporada. Temporada inexistente devolve {}."""
    try:
        data = _get_json(api_key,
                         f"/tv/{series_tmdb_id}/season/{int(season)}",
                         language=language, timeout=timeout)
    except TmdbError as exc:
        if exc.status == 404:
            return {}
        raise
    out = {}
    for ep in data.get("episodes") or []:
        num = ep.get("episode_number")
        if num is None:
            continue
        director = ", ".join(c.get("name") or "" for c in (ep.get("crew") or [])
                             if c.get("job") == "Director" and c.get("name"))
        cast = ", ".join(c.get("name") or "" for c in (ep.get("guest_stars") or [])[:10]
                         if c.get("name"))
        out[int(num)] = {
            "tmdb_id": str(ep.get("id") or ""),
            "name": ep.get("name") or "",
            "overview": ep.get("overview") or "",
            "still_path": ep.get("still_path") or "",
            "air_date": ep.get("air_date") or "",
            "vote_average": ep.get("vote_average") or 0,
            "runtime": int(ep.get("runtime") or 0),
            "director": director, "cast": cast,
        }
    return out


def tmdb_trending(api_key: str, media_type="movie", page=1,
                  language="pt-BR", timeout=15):
    """Uma página do ranking "em alta na semana" do TMDB
    (/trending/movie/week ou /trending/tv/week), já na ordem do
    ranking. É a fonte de popularidade da categoria automática
    Top 10: o TMDB ordena pelo interesse do público nos últimos
    7 dias, e o painel só aproveita quem já existe no catálogo do
    cliente (casamento pelo TMDB id, nunca por chute de nome).
    Título adulto marcado pelo TMDB fica fora aqui mesmo. Falha de
    comunicação levanta TmdbError — quem chama mantém a categoria
    como estava, sem esvaziar nada por erro de rede."""
    kind = "movie" if media_type == "movie" else "tv"
    data = _get_json(api_key, f"/trending/{kind}/week",
                     params={"page": max(1, int(page or 1))},
                     language=language, timeout=timeout)
    out = []
    for res in data.get("results") or []:
        if not isinstance(res, dict) or not res.get("id"):
            continue
        if res.get("adult"):
            continue
        out.append({
            "tmdb_id": str(res["id"]),
            "title": res.get("title") or res.get("name") or "",
            "popularity": res.get("popularity") or 0,
        })
    return out


def tmdb_classification(api_key: str, tmdb_id, media_type="movie",
                        language="pt-BR", timeout=10):
    """Dados de classificação de um filme/série pelo TMDB id, para
    a categorização automática da sincronia: gêneros (na ordem do
    TMDB), plataforma de streaming no Brasil e marca de adulto.

    Uma só chamada aos detalhes com append_to_response=
    watch/providers. Plataforma é onde o título está em streaming
    no Brasil (BR) por assinatura (flatrate), grátis (free) ou
    com anúncios (ads), na ordem de prioridade do TMDB —
    aluguel/compra (rent/buy) não é plataforma do catálogo.
    Sem streaming no Brasil, platform volta vazio e quem chama
    usa a categoria de reserva, sem chute. Id inexistente
    devolve None; falha de comunicação levanta TmdbError (quem
    chama separa chave recusada/limite de erro passageiro)."""
    kind = "movie" if media_type == "movie" else "tv"
    try:
        data = _get_json(
            api_key, f"/{kind}/{tmdb_id}",
            params={"append_to_response": "watch/providers"},
            language=language, timeout=timeout)
    except TmdbError as exc:
        if exc.status == 404:
            return None
        raise
    if not data.get("id"):
        return None
    providers = []
    watch = data.get("watch/providers") or {}
    br = ((watch.get("results") or {}).get("BR") or {})
    for tier, field in enumerate(("flatrate", "free", "ads")):
        for prov in br.get(field) or []:
            if not isinstance(prov, dict) or not prov.get(
                    "provider_name"):
                continue
            try:
                priority = int(prov.get("display_priority") or 999)
            except (TypeError, ValueError):
                priority = 999
            providers.append((tier, priority,
                              str(prov["provider_name"])))
    providers.sort()
    names = []
    for _tier, _priority, name in providers:
        if name not in names:
            names.append(name)
    return {
        "tmdb_id": str(data.get("id") or ""),
        "adult": bool(data.get("adult")),
        "genres": [g.get("name") or ""
                   for g in (data.get("genres") or [])
                   if isinstance(g, dict) and g.get("name")],
        "platform": names[0] if names else "",
        "providers": names,
    }


def tmdb_image(path: str, size: str = "w600_and_h900_bestv2") -> str:
    if not path:
        return ""
    return f"https://image.tmdb.org/t/p/{size}{path}"
