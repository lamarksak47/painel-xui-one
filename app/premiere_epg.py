"""Fonte externa de EPG (grade BrazilTVEPG, XMLTV).

Dois usos:
- Jogos do dia: os canais Premiere numerados, cujo guia no XUI
  costuma ser genérico ("Esportes PPV"), ganham o título real do
  evento (validado em 2026-12-12: "PREMIERE 6 HD" com NFL e vôlei
  nomeados; sem evento, bloco genérico "Com o PREMIERE dá jogo!",
  que a detecção descarta).
- Ferramenta EPG: cadastrar as duas grades no XUI do cliente como
  fontes "AlpSync EPG 1" (claro.xml) e "AlpSync EPG 2" (epg.xml), com o
  link na source — o próprio XUI baixa e atualiza no cron dele —
  sem tocar na fonte que o cliente já tem.

O download é central (um só para todos os painéis), com cache em
disco: no máximo uma busca a cada CACHE_TTL_SECONDS, e qualquer
falha devolve o cache velho ou vazio — nada quebra para o cliente.
"""
import fcntl
import json
import os
import re
import time
import urllib.request
import xml.etree.ElementTree as ET
from datetime import datetime

from . import config

SOURCES = [
    "https://raw.githubusercontent.com/limaalef/BrazilTVEPG/main/claro.xml",
    "https://raw.githubusercontent.com/limaalef/BrazilTVEPG/main/epg.xml",
]
# Fontes cadastradas no XUI do cliente (tela de EPG's: nome + source
# com o link; o cron do XUI baixa e mantém a grade atualizada).
NAMED_SOURCES = [
    ("AlpSync EPG 1", SOURCES[0]),
    ("AlpSync EPG 2", SOURCES[1]),
]
# Nome da fonte criada pela importação anterior; migra para AlpSync EPG 1.
LEGACY_SOURCE_NAME = "AlpSync EPG"
CACHE_TTL_SECONDS = 6 * 3600
_DOWNLOAD_TIMEOUT = 60
_MAX_BYTES = 64 * 1024 * 1024
_PREMIERE_RE = re.compile(r"^premiere\s+(\d{1,2})\s*(hd|fhd|sd)?$", re.I)
_TIME_RE = re.compile(r"^(\d{14})\s*([+-]\d{4})?$")


def _cache_path(slug=""):
    name = f"external-epg-cache{slug}.json"
    return os.path.join(config.DATA_DIR, name)


def _parse_time(value):
    m = _TIME_RE.match((value or "").strip())
    if not m:
        return None
    fmt = "%Y%m%d%H%M%S%z" if m.group(2) else "%Y%m%d%H%M%S"
    try:
        dt = datetime.strptime(m.group(1) + (m.group(2) or ""), fmt)
    except ValueError:
        return None
    if dt.tzinfo is None:
        from zoneinfo import ZoneInfo
        dt = dt.replace(tzinfo=ZoneInfo("America/Sao_Paulo"))
    return int(dt.timestamp())


def parse_xmltv_guide(data: bytes):
    """Grade inteira de um XMLTV: canais e programas.

    Devolve {"channels": [{"id", "name"}], "programmes":
    [{"channel", "title", "description", "start", "end"}]} com
    start/end em epoch (o XMLTV traz o fuso, ex.: -0300)."""
    root = ET.fromstring(data)
    channels = []
    seen = set()
    for ch in root.iter("channel"):
        cid = (ch.get("id") or "").strip()
        if not cid or cid in seen:
            continue
        seen.add(cid)
        name = (ch.findtext("display-name") or cid).strip() or cid
        channels.append({"id": cid, "name": name})
    programmes = []
    for prog in root.iter("programme"):
        cid = (prog.get("channel") or "").strip()
        title = (prog.findtext("title") or "").strip()
        start = _parse_time(prog.get("start"))
        if not cid or not title or start is None:
            continue
        programmes.append({
            "channel": cid, "title": title,
            "description": (prog.findtext("desc") or "").strip(),
            "start": start,
            "end": _parse_time(prog.get("stop")) or start})
    programmes.sort(key=lambda p: (p["start"], p["channel"]))
    return {"channels": channels, "programmes": programmes}


def premiere_from_guide(guide):
    """Só os programas dos Premiere numerados (2..7), no formato que
    os Jogos do dia consomem. Clubes (reprise) e Universal Premiere
    (filmes) ficam fora."""
    out = []
    for prog in (guide or {}).get("programmes", []):
        m = _PREMIERE_RE.match((prog.get("channel") or "").strip())
        if not m:
            continue
        out.append({"number": int(m.group(1)), "title": prog["title"],
                    "description": prog.get("description") or "",
                    "start": prog["start"], "end": prog["end"]})
    return out


def _download(url):
    req = urllib.request.Request(
        url, headers={"User-Agent": "AlpSync-EPG/1.0"})
    with urllib.request.urlopen(req, timeout=_DOWNLOAD_TIMEOUT) as resp:
        data = resp.read(_MAX_BYTES + 1)
    if len(data) > _MAX_BYTES:
        raise ValueError("grade externa grande demais")
    return data


def _read_cache(slug=""):
    try:
        with open(_cache_path(slug), encoding="utf-8") as fh:
            cache = json.load(fh)
        guide = cache.get("guide") or {}
        if isinstance(guide.get("programmes"), list) and guide["programmes"]:
            return cache
    except Exception:
        pass
    return None


def _write_cache(guide, source_url, slug=""):
    os.makedirs(config.DATA_DIR, exist_ok=True)
    path = _cache_path(slug)
    tmp = f"{path}.{os.getpid()}.tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump({"fetched_at": int(time.time()), "source": source_url,
                   "guide": guide}, fh)
    os.replace(tmp, path)


def external_guide(now=None, fetcher=None, force=False):
    """Grade externa completa, com cache central.

    Nunca levanta exceção: fonte fora do ar devolve o cache (mesmo
    vencido) ou grade vazia. force=True ignora o TTL (importação
    manual do EPG quer a grade mais nova), mas ainda respeita a
    trava de um download por vez. fetcher é injetável para teste.
    Devolve {"channels", "programmes", "source", "fetched_at"}.
    """
    now = int(now if now is not None else time.time())
    cache = _read_cache()
    if (cache and not force
            and now - int(cache.get("fetched_at") or 0) < CACHE_TTL_SECONDS):
        return {**cache["guide"], "source": cache.get("source", ""),
                "fetched_at": cache.get("fetched_at")}
    lock_fh = None
    try:
        os.makedirs(config.DATA_DIR, exist_ok=True)
        lock_fh = open(_cache_path() + ".lock", "a+")
        try:
            fcntl.flock(lock_fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            cache = _read_cache() or cache
            if cache:
                return {**cache["guide"], "source": cache.get("source", ""),
                        "fetched_at": cache.get("fetched_at")}
            return {"channels": [], "programmes": [], "source": "",
                    "fetched_at": None}
        if not force:
            cache = _read_cache()
            if (cache and now - int(cache.get("fetched_at") or 0)
                    < CACHE_TTL_SECONDS):
                return {**cache["guide"], "source": cache.get("source", ""),
                        "fetched_at": cache.get("fetched_at")}
        fetch = fetcher or _download
        for url in SOURCES:
            try:
                guide = parse_xmltv_guide(fetch(url))
            except Exception:
                continue
            if guide["programmes"]:
                _write_cache(guide, url)
                return {**guide, "source": url, "fetched_at": now}
    except Exception:
        pass
    finally:
        if lock_fh is not None:
            lock_fh.close()
    if cache:
        return {**cache["guide"], "source": cache.get("source", ""),
                "fetched_at": cache.get("fetched_at")}
    return {"channels": [], "programmes": [], "source": "",
            "fetched_at": None}


def external_guides(now=None, fetcher=None, force=False):
    """As duas grades nomeadas (AlpSync EPG 1 e AlpSync EPG 2), cada uma do
    seu link, para cadastrar como fontes no XUI do cliente.

    Nunca levanta exceção: link fora do ar devolve o cache daquela
    fonte ou grade vazia — o cadastro da fonte no XUI acontece do
    mesmo jeito, e o cron do XUI baixa pelo link depois.
    Devolve [{"name", "source", "channels", "programmes",
    "fetched_at"}] na ordem de NAMED_SOURCES.
    """
    now = int(now if now is not None else time.time())
    fetch = fetcher or _download
    out = []
    for idx, (name, url) in enumerate(NAMED_SOURCES):
        slug = f"-alp{idx + 1}"
        cache = _read_cache(slug)
        # Cache antigo (fonte única) serve de reserva para o ALP 1.
        if cache is None and idx == 0:
            cache = _read_cache()
        fresh = (cache and not force
                 and now - int(cache.get("fetched_at") or 0)
                 < CACHE_TTL_SECONDS)
        if fresh:
            out.append({"name": name, "source": url,
                        **cache["guide"],
                        "fetched_at": cache.get("fetched_at")})
            continue
        try:
            guide = parse_xmltv_guide(fetch(url))
            if not guide["programmes"]:
                raise ValueError("grade vazia")
            _write_cache(guide, url, slug)
            out.append({"name": name, "source": url, **guide,
                        "fetched_at": now})
        except Exception:
            if cache:
                out.append({"name": name, "source": url,
                            **cache["guide"],
                            "fetched_at": cache.get("fetched_at")})
            else:
                out.append({"name": name, "source": url,
                            "channels": [], "programmes": [],
                            "fetched_at": None})
    return out


def premiere_programmes(now=None, fetcher=None):
    """Programas Premiere numerados para os Jogos do dia."""
    return premiere_from_guide(external_guide(now=now, fetcher=fetcher))
