"""Cliente central da API Fut (jogos do dia).

Fonte única dos Jogos do dia e do Canal de jogos desde 2026-12-12
(decisão do Alan: EPG fora dessas duas ferramentas; a ferramenta EPG
de inserir guia nos canais continua intacta e não passa por aqui).

Contrato verificado ao vivo em 2026-12-12:
- GET /calendar?date=YYYY-MM-DD -> {data: [jogos de futebol do dia
  BRT], meta}; kickoffAt em UTC, status
  scheduled/in_play/halftime/finished/unknown, competition.name
  (PT nas ligas grandes), homeTeam/awayTeam.name e broadcasts com o
  canal brasileiro ({name, slug, type, countryCode}).
- GET /mma/today -> eventos com name/dateUtc/localDate/status e
  broadcasts como lista de strings.
- GET /nba/today -> scheduledAtUtc/status/broadcasts no formato
  americano ({market, names}).
- GET /f1/today -> lista (vazia no dia da verificação; o parse é
  defensivo e esse formato segue não confirmado com evento real).
- GET /channels -> canais brasileiros conhecidos (teste de conexão).
Não usamos /live nem /results: na verificação traziam itens velhos
e datas futuras inconsistentes. /today deu timeout uma vez, por
isso timeout + nova tentativa paciente + cache central.

O token fica na configuração do sistema (admin > Integrações,
criptografado) e vai só no header X-API-Key — nunca em URL, log ou
resposta. O cache é central (um só para todos os painéis), em disco
no diretório de dados, com TTL curto para os broadcasts atualizarem
durante o dia; se a API falhar, serve o último cache bom do mesmo
dia/esporte (dado da API, nunca EPG). Sem token e sem cache, erro
claro para o administrador configurar o token.
"""
import fcntl
import json
import os
import re
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone
from zoneinfo import ZoneInfo

from . import config, services
from .panel.normalize import normalize

TZ = ZoneInfo("America/Sao_Paulo")
DEFAULT_BASE_URL = "https://apifut.vr766.com/api/v1"
CACHE_TTL_SECONDS = 30 * 60
_TIMEOUT_SECONDS = 20
_ATTEMPTS = 2
_MAX_BYTES = 8 * 1024 * 1024

# Esportes do seletor que a API cobre. Vôlei, tênis e "outros" não
# têm fonte na API: voltam vazios com aviso honesto, sem EPG.
SUPPORTED_SPORTS = {"futebol", "ufc", "basquete", "corrida"}
UNSUPPORTED_SPORTS = {"volei", "tenis", "outros"}

_CANCELLED = {"cancelled", "canceled", "postponed", "adiado",
              "cancelado", "suspended"}


class FutApiError(ValueError):
    """Erro da API de jogos com mensagem pronta para a tela/log."""


def _settings():
    token = ""
    base = DEFAULT_BASE_URL
    try:
        token = services.get_secret_setting("fut_api_token") or ""
    except Exception:
        token = ""
    try:
        base = (services.get_plain_setting("fut_api_base_url")
                or DEFAULT_BASE_URL)
    except Exception:
        base = DEFAULT_BASE_URL
    return token.strip(), base.strip().rstrip("/") or DEFAULT_BASE_URL


def token_configured() -> bool:
    return bool(_settings()[0])


# ---------------- cache central ----------------

def _cache_path():
    return os.path.join(config.DATA_DIR, "fut-api-cache.json")


def _read_cache():
    try:
        with open(_cache_path(), encoding="utf-8") as fh:
            data = json.load(fh)
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _write_cache_entry(key, payload, fetched_at):
    try:
        os.makedirs(config.DATA_DIR, exist_ok=True)
        lock_path = _cache_path() + ".lock"
        with open(lock_path, "a+") as lock_fh:
            fcntl.flock(lock_fh, fcntl.LOCK_EX)
            cache = _read_cache()
            cache[key] = {"fetched_at": fetched_at, "payload": payload}
            # Cache pequeno: guarda só as chaves recentes (dias e
            # esportes), sem crescer sem limite.
            if len(cache) > 40:
                for old in sorted(
                        cache, key=lambda k: cache[k].get("fetched_at", 0)
                )[:len(cache) - 40]:
                    cache.pop(old, None)
            tmp = f"{_cache_path()}.{os.getpid()}.tmp"
            with open(tmp, "w", encoding="utf-8") as fh:
                json.dump(cache, fh, ensure_ascii=False)
            os.replace(tmp, _cache_path())
    except Exception:
        pass  # cache é otimização; falhar nele não quebra a busca


def _http_get(base, token, path):
    url = base + path
    last_error = None
    for attempt in range(_ATTEMPTS):
        req = urllib.request.Request(url, headers={
            "X-API-Key": token,
            "Accept": "application/json",
            "User-Agent": "AlpSync/1.0 (jogos do dia)",
        })
        try:
            with urllib.request.urlopen(
                    req, timeout=_TIMEOUT_SECONDS) as resp:
                body = resp.read(_MAX_BYTES + 1)
            if len(body) > _MAX_BYTES:
                raise FutApiError(
                    "A API de jogos devolveu uma resposta grande "
                    "demais.")
            payload = json.loads(body.decode("utf-8", "replace"))
            if not isinstance(payload, dict) or "data" not in payload:
                raise FutApiError(
                    "A API de jogos devolveu um formato inesperado.")
            return payload
        except urllib.error.HTTPError as exc:
            if exc.code in (401, 403):
                raise FutApiError(
                    "A API de jogos recusou o token configurado. "
                    "Confira o token no administrador, em "
                    "Integrações > API de jogos (API Fut).")
            last_error = FutApiError(
                f"A API de jogos respondeu HTTP {exc.code}.")
        except FutApiError:
            raise
        except Exception as exc:  # rede, timeout, JSON inválido
            last_error = FutApiError(
                "Não foi possível falar com a API de jogos "
                f"({type(exc).__name__}).")
        if attempt + 1 < _ATTEMPTS:
            time.sleep(2)
    raise last_error or FutApiError("Falha ao consultar a API de jogos.")


def fetch(path, cache_key, fetcher=None, now=None, force=False):
    """Payload da API com cache central.

    Devolve {"payload", "stale", "fetched_at"}. fetcher injetável
    para teste: callable(path) -> payload dict, sem rede nem cache.
    """
    now = int(now if now is not None else time.time())
    if fetcher is not None:
        return {"payload": fetcher(path), "stale": False,
                "fetched_at": now}
    cache = _read_cache()
    entry = cache.get(cache_key) if isinstance(cache, dict) else None
    if (entry and not force
            and now - int(entry.get("fetched_at") or 0)
            < CACHE_TTL_SECONDS):
        return {"payload": entry["payload"], "stale": False,
                "fetched_at": int(entry.get("fetched_at") or now)}
    token, base = _settings()
    if not token:
        if entry:
            return {"payload": entry["payload"], "stale": True,
                    "fetched_at": int(entry.get("fetched_at") or now)}
        raise FutApiError(
            "Token da API de jogos não configurado. O administrador "
            "do sistema precisa cadastrar o token em Integrações > "
            "API de jogos (API Fut).")
    try:
        payload = _http_get(base, token, path)
    except FutApiError:
        if entry:
            # Falha transitória nunca vira lista vazia: serve o
            # último dado bom da API para o mesmo dia/esporte.
            return {"payload": entry["payload"], "stale": True,
                    "fetched_at": int(entry.get("fetched_at") or now)}
        raise
    _write_cache_entry(cache_key, payload, now)
    return {"payload": payload, "stale": False, "fetched_at": now}


def test_connection(fetcher=None):
    """Botão testar conexão do admin: chamada leve, sem ecoar token."""
    result = fetch("/channels", "channels", fetcher=fetcher, force=True)
    data = result["payload"].get("data") or []
    count = len(data) if isinstance(data, list) else 0
    return {"ok": True, "channels": count,
            "message": f"Conexão com a API de jogos funcionando — "
                       f"{count} canais conhecidos."}


# ---------------- normalização dos jogos ----------------

def _parse_dt(value):
    text = str(value or "").strip()
    if not text:
        return None
    try:
        dt = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt


def parse_broadcasts(raw):
    """Nomes de canal dos broadcasts, nos formatos verificados:
    [{name,...}] (futebol), ["Paramount+"] (MMA) e
    [{market, names:[...]}] (NBA). Sem repetir, ordem da API."""
    out = []
    for item in raw or []:
        names = []
        if isinstance(item, dict):
            if item.get("name"):
                names = [str(item["name"])]
            elif isinstance(item.get("names"), list):
                names = [str(n) for n in item["names"] if n]
        elif isinstance(item, str) and item.strip():
            names = [item.strip()]
        for name in names:
            name = re.sub(r"\s+", " ", name).strip()
            if name and name not in out:
                out.append(name)
    return out


def _game(sport, title, start_dt, broadcasts, competition="",
          status="", api_id="", home="", away="", featured=False,
          duration_seconds=2 * 3600):
    start = int(start_dt.timestamp())
    local = start_dt.astimezone(TZ)
    return {
        "api_id": str(api_id or ""),
        "sport": sport,
        "title": re.sub(r"\s+", " ", str(title or "")).strip(),
        "home": home or "",
        "away": away or "",
        "competition": competition or "",
        "status": str(status or ""),
        "featured": bool(featured),
        "start": start,
        "end": start + duration_seconds,
        "time": local.strftime("%H:%M"),
        "broadcasts": broadcasts,
    }


def _football_games(payload, day):
    items = payload.get("data") or []
    games = []
    for item in items if isinstance(items, list) else []:
        if not isinstance(item, dict):
            continue
        status = str(item.get("status") or "").lower()
        if status in _CANCELLED:
            continue
        start_dt = _parse_dt(item.get("kickoffAt"))
        if start_dt is None:
            continue
        if start_dt.astimezone(TZ).date() != day:
            continue
        home = str((item.get("homeTeam") or {}).get("name") or "").strip()
        away = str((item.get("awayTeam") or {}).get("name") or "").strip()
        if not home or not away:
            continue
        broadcasts = parse_broadcasts(item.get("broadcasts"))
        if not broadcasts:
            # Sem transmissão conhecida não há canal para copiar nem
            # onde o cliente assistir: fica fora da lista do dia.
            continue
        competition = str(
            (item.get("competition") or {}).get("name") or "").strip()
        games.append(_game(
            "futebol", f"{home} x {away}", start_dt, broadcasts,
            competition=competition, status=status,
            api_id=item.get("id"), home=home, away=away,
            featured=item.get("isFeatured")))
    return _dedupe_football(games)


def _dedupe_football(games):
    """A API às vezes duplica o mesmo jogo (fontes diferentes, canais
    diferentes). Mesmo confronto em horário próximo vira um só, com
    os broadcasts fundidos."""
    out = []
    for game in sorted(games, key=lambda g: (g["start"], g["title"])):
        key = (normalize(game["home"]), normalize(game["away"]))
        prev = next(
            (g for g in out
             if (normalize(g["home"]), normalize(g["away"])) == key
             and abs(g["start"] - game["start"]) <= 3 * 3600), None)
        if prev is None:
            out.append(game)
            continue
        for name in game["broadcasts"]:
            if name not in prev["broadcasts"]:
                prev["broadcasts"].append(name)
        prev["featured"] = prev["featured"] or game["featured"]
        # Título com acento é o mais legível (Málaga > Malaga).
        if (re.search(r"[à-ÿ]", game["title"], re.I)
                and not re.search(r"[à-ÿ]", prev["title"], re.I)):
            prev["title"] = game["title"]
            prev["home"], prev["away"] = game["home"], game["away"]
        # Nome de competição em português é o mais legível na tela.
        if (game["competition"] and
                re.search(r"[à-ÿ]|campeonato", game["competition"],
                          re.I)
                and not re.search(r"[à-ÿ]|campeonato",
                                  prev["competition"], re.I)):
            prev["competition"] = game["competition"]
    return out


def _mma_games(payload, day):
    items = payload.get("data") or []
    games = []
    for item in items if isinstance(items, list) else []:
        if not isinstance(item, dict):
            continue
        status = str(item.get("status") or "").lower()
        if status in _CANCELLED:
            continue
        local_date = str(item.get("localDate") or "")[:10]
        start_dt = _parse_dt(item.get("dateUtc"))
        if start_dt is None:
            continue
        if local_date and local_date != day.isoformat():
            continue
        if not local_date and start_dt.astimezone(TZ).date() != day:
            continue
        name = str(item.get("name") or "").strip()
        if not name:
            continue
        broadcasts = parse_broadcasts(item.get("broadcasts"))
        if not broadcasts:
            continue
        promotion = str(
            (item.get("promotion") or {}).get("name") or "UFC").strip()
        games.append(_game(
            "ufc", name, start_dt, broadcasts,
            competition=promotion, status=status,
            api_id=item.get("id"), duration_seconds=4 * 3600))
    return games


def _nba_games(payload, day):
    items = payload.get("data") or []
    games = []
    for item in items if isinstance(items, list) else []:
        if not isinstance(item, dict):
            continue
        status = str(item.get("status") or "").lower()
        if status in _CANCELLED:
            continue
        start_dt = _parse_dt(item.get("scheduledAtUtc"))
        if start_dt is None or start_dt.astimezone(TZ).date() != day:
            continue
        home = str((item.get("homeTeam") or {}).get("name") or "").strip()
        away = str((item.get("awayTeam") or {}).get("name") or "").strip()
        if not home or not away:
            continue
        broadcasts = parse_broadcasts(item.get("broadcasts"))
        if not broadcasts:
            continue
        games.append(_game(
            "basquete", f"{home} x {away}", start_dt, broadcasts,
            competition="NBA", status=status, api_id=item.get("id"),
            home=home, away=away, duration_seconds=3 * 3600))
    return games


def _f1_games(payload, day):
    """F1: endpoint vazio no dia da verificação. Parse defensivo dos
    campos prováveis; formato com evento real segue não confirmado."""
    items = payload.get("data") or []
    if isinstance(items, dict):
        items = items.get("items") or items.get("events") or []
    games = []
    for item in items if isinstance(items, list) else []:
        if not isinstance(item, dict):
            continue
        status = str(item.get("status") or "").lower()
        if status in _CANCELLED:
            continue
        start_dt = None
        for field in ("scheduledAtUtc", "dateUtc", "startAt",
                      "startsAt", "date", "datetime"):
            start_dt = _parse_dt(item.get(field))
            if start_dt is not None:
                break
        if start_dt is None or start_dt.astimezone(TZ).date() != day:
            continue
        name = str(item.get("name") or item.get("title")
                   or item.get("eventName") or "").strip()
        if not name:
            grand_prix = item.get("grandPrix") or item.get("race") or {}
            if isinstance(grand_prix, dict):
                name = str(grand_prix.get("name") or "").strip()
        if not name:
            name = "Fórmula 1"
        session = str(item.get("session") or item.get("type")
                      or "").strip()
        title = f"{name} — {session}" if session else name
        broadcasts = parse_broadcasts(item.get("broadcasts"))
        if not broadcasts:
            continue
        games.append(_game(
            "corrida", title, start_dt, broadcasts,
            competition="Fórmula 1", status=status,
            api_id=item.get("id"), duration_seconds=2 * 3600))
    return games


_ENDPOINTS = {
    "futebol": ("/calendar?date={day}", "calendar:{day}",
                _football_games),
    "ufc": ("/mma/today", "mma:{day}", _mma_games),
    "basquete": ("/nba/today", "nba:{day}", _nba_games),
    "corrida": ("/f1/today", "f1:{day}", _f1_games),
}


def games_for_day(day, sports, fetcher=None, now=None):
    """Jogos do dia (data BRT) dos esportes pedidos, só da API.

    Devolve {"games": [...], "stale": bool, "fetched_at": epoch|None,
    "unsupported": [esportes sem cobertura], "errors": {esporte: msg},
    "counts": {esporte: n}}. Se todos os esportes com cobertura
    falharem (sem cache), levanta FutApiError — quem chama não apaga
    nada nem finge sucesso. Esporte só sem cobertura devolve vazio
    com aviso, sem chamar a API.
    """
    selected = [s for s in (sports or []) if s in SUPPORTED_SPORTS]
    unsupported = [s for s in (sports or [])
                   if s in UNSUPPORTED_SPORTS]
    games, errors, counts = [], {}, {}
    stale = False
    fetched_at = None
    for sport in selected:
        path_template, key_template, parser = _ENDPOINTS[sport]
        path = path_template.format(day=day.isoformat())
        key = key_template.format(day=day.isoformat())
        try:
            result = fetch(path, key, fetcher=fetcher, now=now)
        except FutApiError as exc:
            errors[sport] = str(exc)
            counts[sport] = 0
            continue
        parsed = parser(result["payload"], day)
        counts[sport] = len(parsed)
        games.extend(parsed)
        stale = stale or result["stale"]
        if result["fetched_at"]:
            fetched_at = (result["fetched_at"] if fetched_at is None
                          else min(fetched_at, result["fetched_at"]))
    if selected and len(errors) == len(selected):
        # Mensagem do futebol (foco) ou a primeira, sem esconder que
        # foi a API que falhou.
        raise FutApiError(errors.get("futebol")
                          or next(iter(errors.values())))
    games.sort(key=lambda g: (g["start"], g["title"].lower()))
    return {"games": games, "stale": stale, "fetched_at": fetched_at,
            "unsupported": unsupported, "errors": errors,
            "counts": counts}
