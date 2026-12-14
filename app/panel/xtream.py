"""Sincronia via API do provedor (Xtream/XUI player_api.php) — alternativa
a baixar a lista M3U completa. Usa o mesmo host, usuário e senha do link
M3U que o Alan já colou (nada novo é pedido a ele).

- filmes:  action=get_vod_streams     (+ get_vod_categories)
- séries:  action=get_series          (+ get_series_categories)
           episódios via get_series_info&series_id=… (um por série)
- canais:  action=get_live_streams    (+ get_live_categories)
"""
import re
from concurrent.futures import ThreadPoolExecutor, as_completed
from urllib.parse import parse_qs, urlparse

import requests

from .m3u import M3UItem, M3UList
from .normalize import SERIES_EP_RE, series_name_from_title


def parse_api_url(url: str):
    """Do link M3U, tira base + usuário + senha da API. Ex.:
    http://host:80/get.php?username=U&password=P&type=m3u_plus
    -> ("http://host:80", "U", "P") ou None se não der para tirar."""
    try:
        p = urlparse(url)
        q = parse_qs(p.query)
        user = (q.get("username") or [None])[0]
        pw = (q.get("password") or [None])[0]
        if not p.hostname or not user or pw is None:
            return None
        base = f"{p.scheme or 'http'}://{p.hostname}"
        if p.port:
            base += f":{p.port}"
        return base, user, pw
    except Exception:
        return None


def _api_get(session, base, user, pw, action, extra=None, timeout=30):
    params = {"username": user, "password": pw, "action": action}
    if extra:
        params.update(extra)
    r = session.get(f"{base}/player_api.php", params=params, timeout=timeout)
    r.raise_for_status()
    return r.json()


def _stream_url(base, user, pw, kind, stream_id, ext):
    # Formato padrão Xtream: /movie|series|live/usuario/senha/id.extensao
    ext = (ext or "").lstrip(".") or ("ts" if kind == "channel" else "mp4")
    return f"{base}/{kind}/{user}/{pw}/{stream_id}.{ext}"


def fetch_api_catalog(url: str, kind: str, timeout: int = 30):
    """Leitura rápida via API: categorias + contagens, sem baixar episódios.
    Retorna (counts, category_counts, xui_hint)."""
    parsed = parse_api_url(url)
    if not parsed:
        raise ValueError("Não consegui tirar usuário/senha do link para usar a API. Confira o link.")
    base, user, pw = parsed
    s = requests.Session()
    s.headers.update({"User-Agent": "Painel-XUI-One/1.0 (sincronizador API)"})
    if kind == "movie":
        cats = _api_get(s, base, user, pw, "get_vod_categories")
        items = _api_get(s, base, user, pw, "get_vod_streams")
    elif kind == "series":
        cats = _api_get(s, base, user, pw, "get_series_categories")
        items = _api_get(s, base, user, pw, "get_series")
    else:
        cats = _api_get(s, base, user, pw, "get_live_categories")
        items = _api_get(s, base, user, pw, "get_live_streams")
    if not isinstance(cats, list):
        cats = []
    if not isinstance(items, list):
        items = []
    cat_name = {str(c.get("category_id")): c.get("category_name", "") for c in cats if isinstance(c, dict)}
    from collections import Counter
    cc = Counter()
    for it in items:
        if isinstance(it, dict):
            cc[cat_name.get(str(it.get("category_id")), "Sem categoria")] += 1
    if kind == "movie":
        counts = {"total": len(items), "movies": len(items), "series": 0, "episodes": 0, "channels": 0}
    elif kind == "series":
        counts = {"total": len(items), "movies": 0, "series": len(items), "episodes": 0, "channels": 0}
    else:
        counts = {"total": len(items), "movies": 0, "series": 0, "episodes": 0, "channels": len(items)}
    category_counts = [{"name": k, "kind": kind, "count": v} for k, v in sorted(cc.items())]
    return counts, category_counts, cat_name


def fetch_api_catalog_items(url: str, kind: str, timeout: int = 30):
    """Catálogo via API como itens (nome + categoria), sem baixar
    episódios: uma chamada só, para a prévia da mesclagem de fontes
    saber quais séries a fonte tem antes da sincronia. Série vira
    item sem episódio (season/episode 0); os episódios de verdade
    continuam sendo buscados na hora da sincronia."""
    parsed = parse_api_url(url)
    if not parsed:
        raise ValueError("Não consegui tirar usuário/senha do link para usar a API. Confira o link.")
    base, user, pw = parsed
    s = requests.Session()
    s.headers.update({"User-Agent": "Painel-XUI-One/1.0 (sincronizador API)"})
    actions = {"movie": ("get_vod_categories", "get_vod_streams"),
               "series": ("get_series_categories", "get_series"),
               "channel": ("get_live_categories", "get_live_streams")}
    cat_action, item_action = actions[kind]
    cats = _api_get(s, base, user, pw, cat_action, timeout=timeout)
    raw = _api_get(s, base, user, pw, item_action, timeout=timeout)
    if not isinstance(cats, list):
        cats = []
    if not isinstance(raw, list):
        raw = []
    cat_name = {str(c.get("category_id")): c.get("category_name", "")
                for c in cats if isinstance(c, dict)}
    items = []
    for it in raw:
        if not isinstance(it, dict) or not it.get("name"):
            continue
        cover = it.get("cover") or it.get("stream_icon") or ""
        items.append(M3UItem(
            name=it.get("name", ""), url="",
            group=cat_name.get(str(it.get("category_id")), ""),
            tvg_logo=cover, kind=kind,
            series=it.get("name", "") if kind == "series" else "",
            year=_to_int(it.get("year")),
            rating=_to_float(it.get("rating")), cover=cover))
    return M3UList(items)


def _to_int(v):
    try:
        return int(v)
    except Exception:
        return 0


def _to_float(v):
    try:
        return float(v)
    except Exception:
        return 0.0


def fetch_provider_meta(url: str, kind: str):
    """Metadados do provedor (capa, sinopse, elenco, diretor, gênero,
    avaliação, data, trailer) por nome normalizado — uma só chamada à
    API, para o modo M3U, que não traz esses dados na lista.
    Filmes: get_vod_streams. Séries: get_series (por nome da série).
    Devolve {} se a API falhar (o chamador segue sem metadados)."""
    from .normalize import normalize
    parsed = parse_api_url(url)
    if not parsed:
        return {}
    base, user, pw = parsed
    s = requests.Session()
    s.headers.update({"User-Agent": "Painel-XUI-One/1.0 (metadados)"})
    out = {}
    try:
        if kind == "movie":
            streams = _api_get(s, base, user, pw, "get_vod_streams")
            for st in streams or []:
                if not isinstance(st, dict) or not st.get("name"):
                    continue
                icon = st.get("stream_icon", "") or ""
                out.setdefault(normalize(st.get("name")), {
                    "cover": icon, "plot": st.get("plot", "") or "",
                    "cast": st.get("cast", "") or "", "director": st.get("director", "") or "",
                    "genre": st.get("genre", "") or "", "rating": _to_float(st.get("rating")),
                    "release_date": st.get("release_date", "") or "",
                    "trailer": st.get("youtube_trailer", "") or "",
                    "runtime": _to_int(st.get("episode_run_time")),
                    "year": _to_int(st.get("year"))})
        elif kind == "series":
            series_list = _api_get(s, base, user, pw, "get_series")
            for sr in series_list or []:
                if not isinstance(sr, dict) or not sr.get("name"):
                    continue
                out.setdefault(normalize(sr.get("name")), {
                    "cover": sr.get("cover", "") or "", "plot": sr.get("plot", "") or "",
                    "cast": sr.get("cast", "") or "", "director": sr.get("director", "") or "",
                    "genre": sr.get("genre", "") or "", "rating": _to_float(sr.get("rating")),
                    "release_date": sr.get("release_date", "") or "",
                    "trailer": sr.get("youtube_trailer", "") or "",
                    "runtime": _to_int(sr.get("episode_run_time")),
                    "year": _to_int(sr.get("year"))})
    except Exception:
        return {}
    return out


def fetch_api_items(url: str, kind: str, on_progress=None):
    """Baixa os itens via API e monta a mesma M3UList da leitura por link.
    Para séries, busca os episódios com get_series_info (em paralelo)."""
    parsed = parse_api_url(url)
    if not parsed:
        raise ValueError("Não consegui tirar usuário/senha do link para usar a API. Confira o link.")
    base, user, pw = parsed
    s = requests.Session()
    s.headers.update({"User-Agent": "Painel-XUI-One/1.0 (sincronizador API)"})
    items: list[M3UItem] = []
    if kind == "movie":
        cats = _api_get(s, base, user, pw, "get_vod_categories")
        streams = _api_get(s, base, user, pw, "get_vod_streams")
        cat_name = {str(c.get("category_id")): c.get("category_name", "") for c in cats if isinstance(c, dict)}
        for st in streams:
            if not isinstance(st, dict):
                continue
            ext = st.get("container_extension") or "mp4"
            icon = st.get("stream_icon", "") or ""
            items.append(M3UItem(
                name=st.get("name", ""), url=st.get("direct_source") or _stream_url(base, user, pw, "movie", st.get("stream_id"), ext),
                group=cat_name.get(str(st.get("category_id")), ""), tvg_logo=icon, kind="movie",
                year=_to_int(st.get("year")), rating=_to_float(st.get("rating")),
                plot=st.get("plot", "") or "", cast=st.get("cast", "") or "",
                director=st.get("director", "") or "", genre=st.get("genre", "") or "",
                release_date=st.get("release_date", "") or "",
                trailer=st.get("youtube_trailer", "") or "",
                runtime=_to_int(st.get("episode_run_time")), cover=icon))
    elif kind == "channel":
        cats = _api_get(s, base, user, pw, "get_live_categories")
        streams = _api_get(s, base, user, pw, "get_live_streams")
        cat_name = {str(c.get("category_id")): c.get("category_name", "") for c in cats if isinstance(c, dict)}
        for st in streams:
            if not isinstance(st, dict):
                continue
            icon = st.get("stream_icon", "") or ""
            items.append(M3UItem(
                name=st.get("name", ""), url=st.get("direct_source") or _stream_url(base, user, pw, "live", st.get("stream_id"), "ts"),
                group=cat_name.get(str(st.get("category_id")), ""), tvg_id=str(st.get("epg_channel_id") or ""),
                tvg_logo=icon, kind="channel", cover=icon))
    else:  # series
        cats = _api_get(s, base, user, pw, "get_series_categories")
        series_list = _api_get(s, base, user, pw, "get_series")
        cat_name = {str(c.get("category_id")): c.get("category_name", "") for c in cats if isinstance(c, dict)}
        total = len(series_list)
        done = [0]

        def _one(sr):
            try:
                local = requests.Session()
                local.headers.update({"User-Agent": "Painel-XUI-One/1.0 (sincronizador API)"})
                info = _api_get(local, base, user, pw, "get_series_info", {"series_id": sr.get("series_id")})
                out = []
                name = sr.get("name", "")
                grp = cat_name.get(str(sr.get("category_id")), "")
                cover = sr.get("cover", "") or ""
                meta = dict(year=_to_int(sr.get("year")), rating=_to_float(sr.get("rating")),
                            plot=sr.get("plot", "") or "", cast=sr.get("cast", "") or "",
                            director=sr.get("director", "") or "", genre=sr.get("genre", "") or "",
                            release_date=sr.get("release_date", "") or "",
                            trailer=sr.get("youtube_trailer", "") or "",
                            runtime=_to_int(sr.get("episode_run_time")), cover=cover)
                eps = (info or {}).get("episodes") or {}
                for season, eps_list in eps.items():
                    for ep in eps_list or []:
                        if not isinstance(ep, dict):
                            continue
                        epnum = ep.get("episode_num")
                        title = f"{name} S{int(season):02d}E{int(epnum):02d}" if epnum is not None else name
                        out.append(M3UItem(
                            name=title, url=ep.get("direct_source") or _stream_url(base, user, pw, "series", ep.get("id"), ep.get("container_extension") or "mp4"),
                            group=grp, tvg_logo=cover, kind="series",
                            series=name, season=int(season), episode=int(epnum or 0), **meta))
                if not out:  # série sem episódios listados: registra a série em si
                    out.append(M3UItem(name=name, url="", group=grp, tvg_logo=cover, kind="series", series=name, **meta))
                return out
            except Exception:
                return [M3UItem(name=sr.get("name", ""), url="", group=cat_name.get(str(sr.get("category_id")), ""),
                                tvg_logo=sr.get("cover", ""), kind="series", series=sr.get("name", ""))]
            finally:
                done[0] += 1
                if on_progress:
                    on_progress(done[0], total)

        with ThreadPoolExecutor(max_workers=8) as pool:
            futs = [pool.submit(_one, sr) for sr in series_list if isinstance(sr, dict)]
            for f in as_completed(futs):
                items.extend(f.result())
    return M3UList(items)
