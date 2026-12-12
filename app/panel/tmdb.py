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


def search_tmdb(api_key: str, title: str, year=None, media_type="movie",
                language="pt-BR", timeout=10):
    """Busca o conteúdo no TMDB e devolve o melhor resultado, ou None.
    media_type: 'movie' ou 'tv'."""
    clean, y = clean_title(title)
    if year is None:
        year = y
    if not clean:
        return None
    kind = "movie" if media_type == "movie" else "tv"
    try:
        r = requests.get(
            f"https://api.themoviedb.org/3/search/{kind}",
            params={"api_key": api_key, "language": language or "pt-BR",
                    "query": clean, "include_adult": "false",
                    **({"year": year} if kind == "movie" and year else {}),
                    **({"first_air_date_year": year} if kind == "tv" and year else {})},
            timeout=timeout, headers={"User-Agent": "Painel-XUI-One/1.0 (tmdb)"})
        r.raise_for_status()
        results = (r.json() or {}).get("results") or []
    except Exception:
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


def tmdb_image(path: str, size: str = "w600_and_h900_bestv2") -> str:
    if not path:
        return ""
    return f"https://image.tmdb.org/t/p/{size}{path}"
