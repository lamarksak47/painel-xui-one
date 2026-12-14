"""Ferramenta Canal de jogos (programação diária em vídeo).

Todo dia, no horário escolhido (ou no botão Gerar agora), o sistema
monta um vídeo MP4 com páginas de programação no estilo dos banners
de jogos do dia — título grande, data e grade de jogos em duas
colunas, cada cartão com os escudos dos times, VS, campeonato,
horário em destaque e canal onde passa — reaproveitando a mesma lista
validada dos Jogos do dia, 100% da API de jogos (sem EPG). A música de
fundo é percussiva, com batida e batuque clima de torcida, gerada
pelo próprio sistema (sem música comercial/direitos). O arquivo
fica hospedado no nosso servidor num endereço não adivinhável por
painel e UM canal no XUI aponta para esse .mp4 (o XUI reconhece
link .mp4 como canal direto). Nas gerações seguintes o arquivo é
substituído no mesmo caminho e o mesmo canal é atualizado — nunca
duplica e nunca mexe em canal que não seja o nosso (marcador em
streams.notes).

Escudos: biblioteca compartilhada e permanente no servidor
(biblioteca-escudos no diretório de dados, com índice por nome e
apelidos): todo escudo encontrado em qualquer geração entra na
biblioteca e é reaproveitado por todos os painéis nas próximas
gerações, sem buscar de novo — a primeira vez demora um pouco,
as próximas são instantâneas. O que faltar é buscado no
TheSportsDB (fonte gratuita) pelo nome do time e salvo na
biblioteca; sem escudo encontrado, entra um escudo simples com
as iniciais do time. Foto de lutador segue o mesmo desenho.
Os principais times são pré-carregados na biblioteca
(app.preload_badges).

Disco: fica só o vídeo atual e o anterior por painel.
"""
import hashlib
import io
import json
import math
import os
import random
import re
import secrets
import shutil
import struct
import subprocess
import tempfile
import time
import urllib.parse
import threading
import urllib.error
import urllib.request
import wave
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from zoneinfo import ZoneInfo

from .. import config
from .jogos import (DEFAULT_SPORTS, clean_leagues, clean_server_ids,
                    clean_sports, default_cover_url, resolve_servers)
from .normalize import normalize, strip_accents

TZ = ZoneInfo("America/Sao_Paulo")
MARKER = "ALPSYNC_CANAL_JOGOS"
SETTING_KEY = "canal_jogos_config"
DEFAULT_NAME = "⚽ PROGRAMAÇÃO DE HOJE"
DEFAULT_CATEGORY = "⚽ JOGOS DO DIA"
WIDTH, HEIGHT, FPS = 1280, 720, 25
OPENING_SECONDS = 3
CLOSING_SECONDS = 3
EMPTY_SECONDS = 6
# Jogos por página do vídeo (grade de duas colunas, 5 linhas):
# vários jogos num banner só, legível em TV, frame fica mais tempo.
GAMES_PER_PAGE = 10
DEFAULT_PAGE_SECONDS = 10

_FONT_CANDIDATES = [
    "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
    "/usr/share/fonts/truetype/liberation/LiberationSans-Bold.ttf",
    "/usr/share/fonts/truetype/noto/NotoSans-Bold.ttf",
    "/usr/share/fonts/TTF/DejaVuSans-Bold.ttf",
]
_TOKEN_RE = re.compile(r"^[A-Za-z0-9_-]{20,64}$")


def valid_time(value, default="06:30"):
    value = str(value or "").strip()
    return value if re.match(r"^([01]\d|2[0-3]):[0-5]\d$", value) else default


def _clamp_int(value, default, lo, hi):
    try:
        return max(lo, min(hi, int(value)))
    except (TypeError, ValueError):
        return default


def clean_config(raw):
    """Configuração salva validada, com padrões seguros. O token do
    endereço do vídeo é gerado uma vez e mantido (endereço estável e
    não adivinhável por painel)."""
    cfg = raw if isinstance(raw, dict) else {}
    token = str(cfg.get("token") or "")
    if not _TOKEN_RE.match(token):
        token = secrets.token_urlsafe(24)
    last = cfg.get("last_run") if isinstance(cfg.get("last_run"), dict) else None
    if last is not None:
        last = {
            "date": str(last.get("date") or "")[:10],
            "time": valid_time(last.get("time"), "00:00"),
            "status": last.get("status") if last.get("status") in (
                "running", "done", "error", "aborted") else "done",
            "games": _clamp_int(last.get("games"), 0, 0, 10000),
            "duration_seconds": _clamp_int(
                last.get("duration_seconds"), 0, 0, 86400),
            "message": str(last.get("message") or "")[:300],
            "automatic": bool(last.get("automatic")),
        }
    try:
        channel_id = int(cfg.get("channel_id") or 0) or None
    except (TypeError, ValueError):
        channel_id = None
    cfg_id = str(cfg.get("id") or "").strip().lower()
    if not re.match(r"^[a-z0-9][a-z0-9-]{0,39}$", cfg_id):
        cfg_id = "principal"
    return {
        # Identidade da configuração: um painel pode ter vários
        # canais (ex.: futebol e um exclusivo de UFC), cada um com
        # seu id, token/link fixo, canal no XUI e automática.
        "id": cfg_id,
        "channel_name": (str(cfg.get("channel_name") or "").strip()
                         or DEFAULT_NAME)[:120],
        "category": (str(cfg.get("category") or "").strip()
                     or DEFAULT_CATEGORY)[:120],
        "bouquet": str(cfg.get("bouquet") or "").strip()[:120],
        "sports": clean_sports(cfg.get("sports")) if cfg.get("sports")
                  else list(DEFAULT_SPORTS),
        # Ligas/campeonatos que entram no vídeo (futebol); sem
        # escolha salva, todas — mesmo filtro do Jogos do dia.
        "leagues": clean_leagues(cfg.get("leagues")),
        # Servidores do XUI onde o canal vai rodar (mesma escolha do
        # Jogos do dia); vazio = só o principal.
        "servers": clean_server_ids(cfg.get("servers")),
        "auto_enabled": bool(cfg.get("auto_enabled")),
        "auto_time": valid_time(cfg.get("auto_time")),
        # Segundos de cada página de jogos na tela.
        "banner_seconds": _clamp_int(
            cfg.get("banner_seconds"), DEFAULT_PAGE_SECONDS, 5, 30),
        "music_enabled": cfg.get("music_enabled") is not False,
        "music_volume": _clamp_int(cfg.get("music_volume"), 35, 0, 100),
        "token": token,
        "channel_id": channel_id,
        "last_run": last,
    }


def load_configs(db):
    """Todas as configurações de canal do painel.

    Formato atual: {"configs": [cfg, ...]}. Formato antigo (uma
    configuração só, dict direto) é lido como a configuração
    "principal", sem perder token, canal nem automática."""
    raw = db.get_setting(SETTING_KEY)
    try:
        data = json.loads(raw) if raw else {}
    except Exception:
        data = {}
    items = data.get("configs") if isinstance(data, dict) else None
    if not isinstance(items, list) or not items:
        items = [data if isinstance(data, dict) else {}]
    configs, seen = [], set()
    for item in items:
        cfg = clean_config(item)
        if cfg["id"] in seen:
            continue
        seen.add(cfg["id"])
        configs.append(cfg)
    return configs or [clean_config({})]


def save_configs(db, configs):
    cleaned, seen = [], set()
    for item in configs or []:
        cfg = clean_config(item)
        if cfg["id"] in seen:
            continue
        seen.add(cfg["id"])
        cleaned.append(cfg)
    if not cleaned:
        cleaned = [clean_config({})]
    db.set_setting(SETTING_KEY, json.dumps(
        {"configs": cleaned}, ensure_ascii=False))
    return cleaned


def load_config(db, config_id=None):
    """Uma configuração pelo id (ou a primeira, sem id). None se o
    id informado não existir."""
    configs = load_configs(db)
    if config_id:
        return next((c for c in configs if c["id"] == config_id), None)
    return configs[0]


def save_config(db, cfg):
    """Salva uma configuração sem apagar as outras do painel."""
    cfg = clean_config(cfg)
    configs = load_configs(db)
    for idx, current in enumerate(configs):
        if current["id"] == cfg["id"]:
            configs[idx] = cfg
            break
    else:
        configs.append(cfg)
    save_configs(db, configs)
    return cfg


def delete_config(db, config_id):
    """Remove uma configuração (o canal já criado no XUI e o vídeo
    ficam como estão). Não remove a última. Devolve as restantes
    ou None se não removeu."""
    configs = load_configs(db)
    if len(configs) <= 1:
        return None
    kept = [c for c in configs if c["id"] != config_id]
    if len(kept) == len(configs):
        return None
    return save_configs(db, kept)


def new_config_id(db):
    existing = {c["id"] for c in load_configs(db)}
    while True:
        cfg_id = f"canal-{secrets.token_hex(3)}"
        if cfg_id not in existing:
            return cfg_id


def public_config(cfg):
    """Configuração para a tela: inclui o endereço público do vídeo
    (é o link que vai no canal), sem nada sensível além dele."""
    return {**cfg, "video_url": video_url(cfg)}


def video_url(cfg):
    return f"{config.PUBLIC_BASE_URL}/canal-jogos/{cfg['token']}.mp4"


def video_dir(data_dir):
    return os.path.join(data_dir, "canal-jogos")


def video_path(data_dir, token):
    return os.path.join(video_dir(data_dir), f"{token}.mp4")


def previous_path(data_dir, token):
    return os.path.join(video_dir(data_dir), f"{token}.anterior.mp4")


def schedule_due(cfg, now=None):
    now = now or datetime.now(TZ)
    if not cfg.get("auto_enabled"):
        return False
    if cfg.get("auto_time") != now.strftime("%H:%M"):
        return False
    last = cfg.get("last_run") or {}
    # Já gerou (ou está gerando) hoje pelo automático: não repete.
    # Geração manual no mesmo dia não bloqueia a automática.
    return not (last.get("automatic")
                and last.get("date") == now.strftime("%Y-%m-%d")
                and last.get("status") in ("running", "done"))


# ---------------- Banners / segmentos do vídeo ----------------

def _clean_video_text(text):
    """Texto do banner: sem emoji (a fonte do servidor não tem) e sem
    espaços repetidos."""
    text = re.sub(r"[\U0001F000-\U0001FAFF☀-➿️]", "", str(text or ""))
    return re.sub(r"\s+", " ", text).strip()


_TEAM_SEP_RE = re.compile(r"\s+(?:x|vs\.?|×)\s+", re.IGNORECASE)


def parse_teams(title):
    """Extrai (time da casa, visitante) do título do jogo, ex.:
    "Brasileirão: Flamengo x Vasco" -> ("Flamengo", "Vasco").
    Sem confronto reconhecido (UFC, corrida etc.), devolve None."""
    text = _clean_video_text(title)
    match = _TEAM_SEP_RE.search(text)
    if not match:
        return None
    home = text[:match.start()].strip(" -–—:")
    away = text[match.end():].strip(" -–—:")
    # Prefixo de campeonato/evento antes dos dois-pontos sai fora.
    if ":" in home:
        home = home.rsplit(":", 1)[-1].strip()
    # Sufixo depois do visitante (": clássico...", "(ao vivo)") sai.
    away = re.split(r"\s*[:(\[]", away)[0].strip(" -–—")
    away = re.split(r"\s+-\s+", away)[0].strip()
    if not home or not away or len(home) > 40 or len(away) > 40:
        return None
    return home, away


def team_initials(name):
    words = [w for w in re.split(r"[^A-Za-zÀ-ÿ0-9]+", str(name or ""))
             if w and w.lower() not in ("de", "do", "da", "dos", "das",
                                        "e", "fc", "ec", "sc", "ac")]
    if not words:
        return "?"
    if len(words) == 1:
        return words[0][:3].upper()
    return "".join(w[0] for w in words[:3]).upper()


_WEEKDAYS = ["SEGUNDA", "TERÇA", "QUARTA", "QUINTA", "SEXTA",
             "SÁBADO", "DOMINGO"]


def theme_for(cfg):
    """Tema do vídeo pelos esportes da configuração: canal só de
    UFC usa o tema de luta (uma luta por frame, foto dos lutadores);
    qualquer outro (futebol ou misto) usa o tema de jogos (grade
    com escudos, cartões adaptados para os outros esportes)."""
    sports = [str(s).lower() for s in (cfg.get("sports") or [])]
    return "luta" if sports == ["ufc"] else "jogos"


def parse_fight(title):
    """(evento, lutador 1, lutador 2) de um título de luta, ex.:
    "UFC Fight Night: Charles Oliveira x Diego Lopes". Sem
    confronto reconhecido, lutadores vêm vazios."""
    text = _clean_video_text(title)
    parsed = parse_teams(text)
    event = ""
    if ":" in text:
        event = text.split(":", 1)[0].strip()
    if not parsed:
        return event or text, "", ""
    return event, parsed[0], parsed[1]


def build_segments(games, cfg, day=None, banner_seconds=None):
    """Segmentos do vídeo na ordem: abertura, páginas de programação
    com vários jogos em grade (ordem de horário, como veio da
    prévia) e encerramento. Sem jogos, um aviso no lugar das
    páginas. banner_seconds é o tempo de cada página na tela."""
    day = day or datetime.now(TZ).date()
    date_label = f"{_WEEKDAYS[day.weekday()]} • {day.strftime('%d/%m')}"
    page_seconds = (banner_seconds if banner_seconds is not None
                    else _clamp_int(cfg.get("banner_seconds"),
                                    DEFAULT_PAGE_SECONDS, 5, 30))
    channel_title = _clean_video_text(
        cfg.get("channel_name") or DEFAULT_NAME).upper()
    theme = theme_for(cfg)
    if theme == "luta" and channel_title == _clean_video_text(
            DEFAULT_NAME).upper():
        channel_title = "LUTAS DO DIA"
    segments = [{
        "kind": "abertura", "duration": OPENING_SECONDS,
        "theme": theme,
        "title": channel_title, "date_label": date_label,
        "total_games": len(games or []),
    }]
    if games and theme == "luta":
        # Poucas lutas: uma por frame, caprichado, frame mais tempo.
        for game in games:
            event, fighter1, fighter2 = parse_fight(game.get("title"))
            segments.append({
                "kind": "luta", "duration": page_seconds,
                "theme": "luta", "date_label": date_label,
                "event": event, "fighter1": fighter1,
                "fighter2": fighter2,
                "time": game.get("time") or "",
                "channel": _clean_video_text(
                    game.get("channel_name") or ""),
                "title": _clean_video_text(game.get("title")),
            })
    elif games:
        pages = [games[i:i + GAMES_PER_PAGE]
                 for i in range(0, len(games), GAMES_PER_PAGE)]
        for idx, page_games in enumerate(pages, 1):
            segments.append({
                "kind": "pagina", "duration": page_seconds,
                "theme": "jogos",
                "title": "JOGOS DE HOJE", "date_label": date_label,
                "page": idx, "pages": len(pages),
                "games": [dict(g) for g in page_games],
            })
    else:
        segments.append({
            "kind": "sem-jogos", "duration": EMPTY_SECONDS,
            "theme": theme,
            "title": "LUTAS DE HOJE" if theme == "luta"
                     else "JOGOS DE HOJE",
            "date_label": date_label,
            "total_games": 0,
        })
    segments.append({
        "kind": "encerramento", "duration": CLOSING_SECONDS,
        "theme": theme,
        "title": channel_title, "date_label": date_label,
        "total_games": len(games or []),
    })
    return segments


def segments_duration(segments):
    return sum(s["duration"] for s in segments)


# ---------------- Escudos dos times (TheSportsDB + cache) ----------------

_BADGE_API = "https://www.thesportsdb.com/api/v1/json/123/searchteams.php?t="
_BADGE_NEGATIVE_TTL = 7 * 24 * 3600
# O vídeo é gerado uma vez por dia: não tem pressa. A busca de
# escudos anda devagar e insistente — ritmo controlado para não
# tomar limite/bloqueio da fonte gratuita, novas tentativas com
# espera crescente e variações do nome do time. Falha temporária
# (rede, limite, timeout) NUNCA vira cache negativo: só grava
# "não existe" depois de insistir e a fonte responder que não tem.
_BADGE_MIN_INTERVAL = 0.8      # segundos entre chamadas à fonte
_BADGE_ATTEMPTS = 3            # tentativas por variação de nome
_BADGE_BACKOFF = (2, 6, 15)    # espera entre tentativas
_BADGE_DEADLINE_SECONDS = 25 * 60
_badge_pace_lock = threading.Lock()
_badge_last_call = [0.0]


class _BadgeTransient(Exception):
    """Falha temporária na fonte de escudos (não é 'não existe')."""


# Apelidos/variações comuns: o nome que vem no EPG nem sempre é o
# nome que a fonte conhece (sufixo de estado, nome comercial...).
_TEAM_ALIASES = {
    "bragantino": ["Red Bull Bragantino", "Bragantino"],
    "athletico pr": ["Athletico Paranaense"],
    "atletico pr": ["Athletico Paranaense"],
    "atletico mg": ["Atlético Mineiro", "Atletico Mineiro"],
    "atletico go": ["Atlético Goianiense", "Atletico Goianiense"],
    "america mg": ["América Mineiro", "America Mineiro"],
    "america rn": ["América de Natal", "America de Natal"],
    "vasco": ["Vasco da Gama"],
    "gremio": ["Grêmio", "Gremio"],
    "sao paulo": ["São Paulo", "Sao Paulo"],
    "botafogo rj": ["Botafogo"],
    "fluminense rj": ["Fluminense"],
    "santos sp": ["Santos"],
    "corinthians": ["Corinthians", "Sport Club Corinthians Paulista"],
    "palmeiras": ["Palmeiras", "Sociedade Esportiva Palmeiras"],
    "flamengo": ["Flamengo", "CR Flamengo"],
    "internacional": ["Internacional", "SC Internacional"],
    "cruzeiro": ["Cruzeiro", "Cruzeiro EC"],
    "bahia": ["Bahia", "EC Bahia"],
    "fortaleza": ["Fortaleza", "Fortaleza EC"],
    "ceara": ["Ceará", "Ceara"],
    "sport": ["Sport Recife", "Sport"],
    "nautico": ["Náutico", "Nautico"],
    "goias": ["Goiás", "Goias"],
    "cuiaba": ["Cuiabá", "Cuiaba"],
    "juventude": ["Juventude", "EC Juventude"],
    "criciuma": ["Criciúma", "Criciuma"],
    "vitoria": ["Vitória", "Vitoria"],
    "ponte preta": ["Ponte Preta"],
    "guarani": ["Guarani"],
    "coritiba": ["Coritiba"],
    "parana": ["Paraná Clube", "Parana Clube"],
    "avai": ["Avaí", "Avai"],
    "figueirense": ["Figueirense"],
    "chapecoense": ["Chapecoense"],
    "paysandu": ["Paysandu"],
    "remo": ["Remo", "Clube do Remo"],
    "sampaio correa": ["Sampaio Corrêa", "Sampaio Correa"],
    "crb": ["CRB"],
    "csa": ["CSA"],
    "operario pr": ["Operário Ferroviário", "Operario Ferroviario"],
    "londrina": ["Londrina"],
    "novorizontino": ["Novorizontino"],
    "mirassol": ["Mirassol"],
    "volta redonda": ["Volta Redonda"],
    "athletic": ["Athletic Club"],
    "ferroviaria": ["Ferroviária", "Ferroviaria"],
    "botafogo sp": ["Botafogo-SP", "Botafogo SP"],
    "ituano": ["Ituano"],
    "sao bernardo": ["São Bernardo", "Sao Bernardo"],
    "al nassr": ["Al Nassr", "Al-Nassr"],
    "al gharafa": ["Al Gharafa", "Al-Gharafa"],
    "al hilal": ["Al Hilal", "Al-Hilal"],
    "al ittihad": ["Al Ittihad", "Al-Ittihad"],
    "al ahli": ["Al Ahli Saudi", "Al-Ahli", "Al Ahli"],
    "inter miami": ["Inter Miami"],
    "manchester city": ["Manchester City", "Man City"],
    "manchester united": ["Manchester United", "Man United"],
    "atletico de madrid": ["Atlético Madrid", "Atletico Madrid"],
    "real madrid": ["Real Madrid"],
    "barcelona": ["Barcelona", "FC Barcelona"],
    "psg": ["Paris Saint Germain", "Paris Saint-Germain", "PSG"],
    "tigres": ["Tigres UANL", "Tigres"],
    "the strongest": ["Strongest", "The Strongest"],
    "bayern": ["Bayern Munich", "Bayern München"],
    "borussia dortmund": ["Borussia Dortmund"],
    "inter de milao": ["Inter Milan", "Internazionale"],
    "milan": ["AC Milan", "Milan"],
    "napoli": ["Napoli"],
    "juventus": ["Juventus"],
    "porto": ["FC Porto", "Porto"],
    "benfica": ["Benfica", "SL Benfica"],
    "sporting": ["Sporting CP", "Sporting Lisbon"],
    "betis": ["Real Betis"],
    "athletic bilbao": ["Athletic Club"],
    "roma": ["AS Roma", "Roma"],
    "lazio": ["SS Lazio", "Lazio"],
    "ajax": ["AFC Ajax", "Ajax"],
    "psv": ["PSV Eindhoven", "PSV"],
    "marseille": ["Olympique Marseille", "Marseille"],
    "lyon": ["Olympique Lyonnais", "Lyon"],
    "monaco": ["AS Monaco", "Monaco"],
    "lille": ["LOSC Lille", "Lille"],
    "newcastle": ["Newcastle United", "Newcastle"],
    "tottenham": ["Tottenham Hotspur", "Tottenham"],
    "west ham": ["West Ham United", "West Ham"],
    "leeds": ["Leeds United", "Leeds"],
    "junior barranquilla": ["Junior", "Atlético Junior"],
    "barcelona sc": ["Barcelona SC"],
    "al sadd": ["Al Sadd", "Al-Sadd"],
}
_UF_SUFFIX = re.compile(
    r"[-/ ]+(AC|AL|AP|AM|BA|CE|DF|ES|GO|MA|MT|MS|MG|PA|PB|PR|PE|PI|"
    r"RJ|RN|RS|RO|RR|SC|SP|SE|TO)$", re.IGNORECASE)


def team_name_variants(team):
    """Variações do nome para procurar o escudo: nome original,
    apelidos conhecidos, sem sufixo de estado (-MG, -PR...), sem
    acento e com hífen virando espaço. Sem repetir."""
    team = (team or "").strip()
    variants = []

    def add(name):
        name = re.sub(r"\s+", " ", (name or "")).strip(" -")
        # Dedup pelo texto exato: "Al-Nassr" e "Al Nassr" são
        # buscas diferentes na fonte, idem com/sem acento.
        if name and name.lower() not in [v.lower() for v in variants]:
            variants.append(name)

    add(team)
    for alias in _TEAM_ALIASES.get(normalize(team), []):
        add(alias)
    base = _UF_SUFFIX.sub("", team).strip()
    if base != team:
        add(base)
        for alias in _TEAM_ALIASES.get(normalize(base), []):
            add(alias)
    add(team.replace("-", " "))
    add(strip_accents(team))
    add(strip_accents(base))
    return variants


def _badge_cache_paths(cache_dir, team):
    key = hashlib.sha1(normalize(team).encode()).hexdigest()[:20]
    return (os.path.join(cache_dir, f"{key}.png"),
            os.path.join(cache_dir, f"{key}.none"))


# ---------------- Biblioteca de escudos (compartilhada) ----------------
# Uma biblioteca só para o sistema inteiro, permanente no diretório
# de dados: escudo achado por qualquer painel/cliente fica salvo e
# as próximas gerações de todo mundo reaproveitam sem buscar fora.
# O índice (indice.json) guarda nome/apelidos -> arquivo, para
# "Atlético-MG" e "Atlético Mineiro" caírem no mesmo escudo.
BADGE_LIBRARY_DIRNAME = "biblioteca-escudos"
_LEGACY_BADGE_DIRNAME = "escudos-times"
_library_lock = threading.Lock()


def badge_library_dir(data_dir):
    """Pasta da biblioteca de escudos, migrando o cache antigo
    (escudos-times) para dentro dela sem perder nada já guardado.
    O cache antigo fica no lugar como reserva."""
    library = os.path.join(data_dir, BADGE_LIBRARY_DIRNAME)
    os.makedirs(library, exist_ok=True)
    legacy = os.path.join(data_dir, _LEGACY_BADGE_DIRNAME)
    if os.path.isdir(legacy) and os.path.abspath(legacy) != \
            os.path.abspath(library):
        for name in os.listdir(legacy):
            if not name.endswith((".png", ".none")):
                continue
            src = os.path.join(legacy, name)
            dst = os.path.join(library, name)
            if os.path.isfile(src) and not os.path.exists(dst):
                try:
                    shutil.copy2(src, dst)
                except OSError:
                    pass
    return library


def _library_index_path(cache_dir):
    return os.path.join(cache_dir, "indice.json")


def _load_library_index(cache_dir):
    try:
        with open(_library_index_path(cache_dir),
                  encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _register_in_library(cache_dir, team, png_path):
    """Registra o escudo no índice pelo nome e por todos os
    apelidos/variações, para qualquer forma do nome reaproveitar."""
    kind = "lutador" if team.startswith("lutador:") else "escudo"
    names = [team] if kind == "lutador" else \
        [team] + team_name_variants(team)
    with _library_lock:
        index = _load_library_index(cache_dir)
        for name in names:
            index[normalize(name)] = {
                "nome": name, "arquivo": os.path.basename(png_path),
                "tipo": kind, "atualizado": int(time.time())}
        tmp = _library_index_path(cache_dir) + ".tmp"
        try:
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(index, f, ensure_ascii=False, sort_keys=True)
            os.replace(tmp, _library_index_path(cache_dir))
        except OSError:
            _remove_quiet(tmp)


def _library_lookup(cache_dir, team):
    """Escudo já salvo na biblioteca (pelo nome ou apelido), sem
    nenhuma chamada externa. None = ainda não está na biblioteca."""
    if not team or not cache_dir:
        return None
    png_path, _none = _badge_cache_paths(cache_dir, team)
    if os.path.exists(png_path) and os.path.getsize(png_path) > 500:
        return png_path
    names = [team] if team.startswith("lutador:") else \
        [team] + team_name_variants(team)
    index = _load_library_index(cache_dir)
    for name in names:
        entry = index.get(normalize(name)) or {}
        filename = entry.get("arquivo") or ""
        # Só arquivo simples dentro da biblioteca, nada de caminho.
        if filename and os.path.basename(filename) == filename:
            path = os.path.join(cache_dir, filename)
            if os.path.exists(path) and os.path.getsize(path) > 500:
                return path
    return None


def badge_library_stats(cache_dir):
    """Quantos escudos/fotos a biblioteca guarda hoje."""
    stats = {"arquivos": 0, "escudos": 0, "lutadores": 0}
    if not cache_dir or not os.path.isdir(cache_dir):
        return stats
    stats["arquivos"] = sum(
        1 for name in os.listdir(cache_dir)
        if name.endswith(".png")
        and os.path.getsize(os.path.join(cache_dir, name)) > 500)
    seen = set()
    for entry in _load_library_index(cache_dir).values():
        filename = (entry or {}).get("arquivo")
        if not filename or filename in seen:
            continue
        seen.add(filename)
        if entry.get("tipo") == "lutador":
            stats["lutadores"] += 1
        else:
            stats["escudos"] += 1
    # Arquivo migrado do cache antigo ainda sem índice conta como
    # escudo guardado (ele entra no índice no primeiro uso).
    stats["escudos"] = max(stats["escudos"],
                           stats["arquivos"] - stats["lutadores"])
    return stats


def _http_get(url, timeout=12):
    req = urllib.request.Request(
        url, headers={"User-Agent": "AlpSync/1.0 (canal de jogos)"})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return resp.read(2_000_000)


def _paced_http_get(url, timeout=12, sleep=time.sleep):
    """GET respeitando o ritmo mínimo entre chamadas à fonte."""
    with _badge_pace_lock:
        wait = _BADGE_MIN_INTERVAL - (time.time() - _badge_last_call[0])
        if wait > 0:
            sleep(wait)
        _badge_last_call[0] = time.time()
    return _http_get(url, timeout=timeout)


def _pick_badge_url(teams, variants, searched=None):
    """Escolhe o escudo certo entre os resultados: casamento exato
    (nome ou nome alternativo) com alguma variação, preferindo o
    casamento com o nome que foi buscado agora. Nada de chute por
    pedaço do nome — escudo errado é pior que iniciais."""
    def _match(wanted):
        for item in teams:
            names = [item.get("strTeam") or ""]
            names += [a for a in (item.get("strTeamAlternate") or "")
                      .split(",") if a.strip()]
            badge = item.get("strBadge") or item.get("strTeamBadge")
            if badge and any(normalize(n) in wanted for n in names):
                return badge
        return None

    if searched:
        badge = _match({normalize(searched)})
        if badge:
            return badge
    return _match({normalize(v) for v in variants})


def _fetch_badge_bytes(team, sleep=time.sleep):
    """Busca o escudo do time no TheSportsDB (gratuito), sem pressa:
    tenta cada variação do nome, com novas tentativas e espera
    crescente quando a fonte falha. Devolve os bytes, None quando a
    fonte respondeu e realmente não conhece o time, e levanta
    _BadgeTransient quando só houve falha temporária."""
    variants = team_name_variants(team)
    transient = False
    for variant in variants:
        badge_url = None
        answered = False
        for attempt in range(_BADGE_ATTEMPTS):
            try:
                data = json.loads(_paced_http_get(
                    _BADGE_API + urllib.parse.quote(variant),
                    sleep=sleep))
                answered = True
                badge_url = _pick_badge_url(
                    data.get("teams") or [], variants, searched=variant)
                break
            except Exception:
                transient = True
                if attempt < _BADGE_ATTEMPTS - 1:
                    sleep(_BADGE_BACKOFF[attempt])
        if badge_url:
            for attempt in range(_BADGE_ATTEMPTS):
                try:
                    raw = _paced_http_get(badge_url, sleep=sleep)
                    if len(raw) > 500:
                        return raw
                    break
                except Exception:
                    transient = True
                    if attempt < _BADGE_ATTEMPTS - 1:
                        sleep(_BADGE_BACKOFF[attempt])
        if answered and not badge_url:
            continue  # fonte respondeu: tenta a próxima variação
    if transient:
        raise _BadgeTransient(team)
    return None


def badge_path(team, cache_dir, fetch=None, negative_ttl=None):
    """Escudo do time na biblioteca compartilhada: primeiro o que
    já está salvo (instantâneo, sem chamada externa, vale para
    todos os painéis); só o que faltar é buscado fora, com calma,
    e salvo na biblioteca para as próximas gerações. None = sem
    escudo (a tela usa as iniciais). Cache negativo de 7 dias só
    para time que a fonte respondeu não conhecer — falha
    temporária não grava nada e tenta de novo na próxima."""
    if not team or not cache_dir:
        return None
    try:
        os.makedirs(cache_dir, exist_ok=True)
        saved = _library_lookup(cache_dir, team)
        if saved:
            # Arquivo migrado do cache antigo entra no índice agora.
            if normalize(team) not in _load_library_index(cache_dir):
                _register_in_library(cache_dir, team, saved)
            return saved
        png_path, none_path = _badge_cache_paths(cache_dir, team)
        if os.path.exists(none_path) and \
                time.time() - os.path.getmtime(none_path) \
                < (negative_ttl or _BADGE_NEGATIVE_TTL):
            return None
        try:
            raw = (fetch or _fetch_badge_bytes)(team)
        except Exception:
            return None  # temporário: sem cache negativo
        if raw:
            tmp = png_path + f".tmp{secrets.token_hex(4)}"
            with open(tmp, "wb") as f:
                f.write(raw)
            os.replace(tmp, png_path)
            _remove_quiet(none_path)
            _register_in_library(cache_dir, team, png_path)
            return png_path
        with open(none_path, "w") as f:
            f.write(str(int(time.time())))
        return None
    except Exception:
        return None


def collect_badges(games, cache_dir, fetch=None, progress_cb=None,
                   abort_cb=None):
    """Resolve os escudos de todos os times dos jogos, um a um e
    sem pressa (uma vez por dia), na ordem em que aparecem — os
    primeiros jogos ganham escudo primeiro. Quem falhar por motivo
    temporário ganha uma segunda rodada no fim. progress_cb(
    resolvidos, total, encontrados). Devolve {time: caminho|None}."""
    teams = []
    for game in games or []:
        parsed = parse_teams(game.get("title"))
        if parsed:
            for team in parsed:
                if team not in teams:
                    teams.append(team)
    if not teams or not cache_dir:
        return {}
    results = {}
    deadline = time.time() + _BADGE_DEADLINE_SECONDS
    pending = list(teams)
    for round_no in (1, 2):
        still = []
        for team in pending:
            if abort_cb and abort_cb():
                raise VideoAborted("Geração do vídeo abortada.")
            if time.time() > deadline:
                results.setdefault(team, None)
                continue
            path = badge_path(team, cache_dir, fetch=fetch)
            results[team] = path
            if not path and round_no == 1 and not _has_negative_cache(
                    cache_dir, team):
                still.append(team)  # temporário: tenta de novo depois
            if progress_cb:
                progress_cb(len(results), len(teams),
                            sum(1 for v in results.values() if v))
        pending = still
        if not pending:
            break
        time.sleep(5)  # respiro para a fonte antes da segunda rodada
    return results


def _has_negative_cache(cache_dir, team):
    try:
        _png, none_path = _badge_cache_paths(cache_dir, team)
        return os.path.exists(none_path)
    except Exception:
        return False


_PLAYER_API = ("https://www.thesportsdb.com/api/v1/json/123/"
               "searchplayers.php?p=")
_WIKI_API = "https://en.wikipedia.org/w/api.php?"
# Foto de lutador: cache negativo curto (1 dia). Card de UFC muda e
# a fonte pode passar a conhecer o lutador; 7 dias era tempo demais
# com silhueta. Falha temporária nunca grava cache negativo.
_FIGHTER_NEGATIVE_TTL = 24 * 3600


def fighter_name_variants(name):
    """Variações do nome do lutador para procurar a foto: original,
    sem acento/apelido entre parênteses, primeiro+último nome (sem
    nome do meio) e hífen virando espaço. Sem repetir."""
    base = re.sub(r"\([^)]*\)", " ", str(name or "")).strip()
    base = re.sub(r"\s+", " ", base)
    variants = []
    def add(v):
        v = re.sub(r"\s+", " ", str(v or "")).strip()
        if v and normalize(v) not in [normalize(x) for x in variants]:
            variants.append(v)
    add(base)
    add(base.replace("-", " "))
    words = base.replace("-", " ").split()
    if len(words) > 2:
        add(f"{words[0]} {words[-1]}")
    # Sem acento: normalize já tira, mas a busca externa recebe a
    # forma limpa também.
    add(normalize(base).title())
    return variants


def _pick_fighter_photo(players, name):
    """Foto certa entre os resultados: só esporte de luta (nome
    igual de jogador de futebol não entra, ex. Diego Lopes) e nome
    igual ao procurado ou a uma variação dele."""
    wanted = {normalize(v) for v in fighter_name_variants(name)}
    best = None
    for item in players or []:
        if normalize(item.get("strSport") or "") not in (
                "fighting", "mma", "boxing", "kickboxing"):
            continue
        photo = item.get("strCutout") or item.get("strThumb")
        if not photo:
            continue
        pname = normalize(item.get("strPlayer") or "")
        if pname in wanted:
            return photo
        if best is None and any(w in pname or pname in w
                                for w in wanted if len(w) > 5):
            best = photo
    return best


def _fetch_fighter_wikipedia(name, sleep=time.sleep):
    """Segunda fonte da foto: Wikipédia (foto livre do lutador).
    Só aceita página cujo título é o nome do lutador (com ou sem
    "(fighter)") e cujo texto diz que é lutador de MMA/UFC — foto
    de homônimo de outro esporte não entra. None = não achou;
    falha temporária levanta _BadgeTransient."""
    query = urllib.parse.urlencode({
        "action": "query", "format": "json",
        "generator": "search",
        "gsrsearch": f"{name} mixed martial artist UFC",
        "gsrlimit": 5, "prop": "pageimages|extracts",
        "exintro": 1, "explaintext": 1, "exchars": 400,
        "piprop": "thumbnail", "pithumbsize": 600})
    data = json.loads(_paced_http_get(_WIKI_API + query, sleep=sleep))
    pages = ((data.get("query") or {}).get("pages") or {}).values()
    wanted = {normalize(v) for v in fighter_name_variants(name)}
    for page in pages:
        title = re.sub(r"\([^)]*\)", " ", page.get("title") or "")
        if normalize(title) not in wanted:
            continue
        extract = normalize(page.get("extract") or "")
        if not any(k in extract for k in (
                "mixed martial", "ufc", "fighter", "boxer",
                "kickbox")):
            continue
        thumb = (page.get("thumbnail") or {}).get("source")
        if thumb:
            raw = _paced_http_get(thumb, sleep=sleep)
            if len(raw) > 500:
                return raw
    return None


def _fetch_fighter_bytes(name, sleep=time.sleep):
    """Foto do lutador com capricho, igual ao escudo dos times:
    biblioteca primeiro (quem chama), aqui a busca fora — cada
    variação do nome no TheSportsDB com novas tentativas e espera
    crescente, e a Wikipédia como segunda fonte. None só quando
    as fontes responderam e realmente não têm o lutador; falha
    temporária levanta _BadgeTransient (sem cache negativo)."""
    transient = False
    for variant in fighter_name_variants(name):
        photo_url = None
        for attempt in range(_BADGE_ATTEMPTS):
            try:
                data = json.loads(_paced_http_get(
                    _PLAYER_API + urllib.parse.quote(variant),
                    sleep=sleep))
                photo_url = _pick_fighter_photo(
                    data.get("player") or [], name)
                break
            except Exception:
                transient = True
                if attempt < _BADGE_ATTEMPTS - 1:
                    sleep(_BADGE_BACKOFF[attempt])
        if photo_url:
            for attempt in range(_BADGE_ATTEMPTS):
                try:
                    raw = _paced_http_get(photo_url, sleep=sleep)
                    if len(raw) > 500:
                        return raw
                    break
                except Exception:
                    transient = True
                    if attempt < _BADGE_ATTEMPTS - 1:
                        sleep(_BADGE_BACKOFF[attempt])
    # Segunda fonte antes de desistir para a silhueta.
    for attempt in range(_BADGE_ATTEMPTS):
        try:
            raw = _fetch_fighter_wikipedia(name, sleep=sleep)
            if raw:
                return raw
            break
        except Exception:
            transient = True
            if attempt < _BADGE_ATTEMPTS - 1:
                sleep(_BADGE_BACKOFF[attempt])
    if transient:
        raise _BadgeTransient(name)
    return None


def fighter_photo_path(name, cache_dir, fetch=None):
    """Foto do lutador na biblioteca compartilhada (mesma pasta dos
    escudos, prefixo próprio): salvo reaproveita na hora, faltando
    busca com capricho e salva para as próximas gerações. None =
    sem foto (a tela usa silhueta/iniciais)."""
    if not name or not cache_dir:
        return None
    return badge_path(f"lutador:{name}", cache_dir,
                      fetch=fetch or (lambda _n: _fetch_fighter_bytes(name)),
                      negative_ttl=_FIGHTER_NEGATIVE_TTL)


def collect_fighter_photos(games, cache_dir, fetch=None,
                           progress_cb=None, abort_cb=None):
    """Resolve as fotos de todos os lutadores, um a um e sem
    pressa (gera uma vez por dia), biblioteca primeiro. Quem
    falhar por motivo temporário ganha segunda rodada no fim,
    igual aos escudos. progress_cb(resolvidos, total, com foto)."""
    fighters = []
    for game in games or []:
        _event, f1, f2 = parse_fight(game.get("title"))
        for name in (f1, f2):
            if name and name not in fighters:
                fighters.append(name)
    if not fighters or not cache_dir:
        return {}
    results = {}
    deadline = time.time() + _BADGE_DEADLINE_SECONDS
    pending = list(fighters)
    for round_no in (1, 2):
        still = []
        for name in pending:
            if abort_cb and abort_cb():
                raise VideoAborted("Geração do vídeo abortada.")
            if time.time() > deadline:
                results.setdefault(name, None)
                continue
            path = fighter_photo_path(name, cache_dir, fetch=fetch)
            results[name] = path
            if not path and round_no == 1 and not _has_negative_cache(
                    cache_dir, f"lutador:{name}"):
                still.append(name)
            if progress_cb:
                progress_cb(len(results), len(fighters),
                            sum(1 for v in results.values() if v))
        pending = still
        if not pending:
            break
        time.sleep(5)  # respiro para a fonte antes da segunda rodada
    return results


# Principais times para pré-carregar na biblioteca: brasileiros
# (séries A/B e estaduais grandes), sul-americanos de Libertadores/
# Sul-Americana e europeus das principais ligas. Quem a fonte não
# conhecer segue sem travar — a biblioteca cresce com o uso.
PRELOAD_TEAMS = [
    # Brasil
    "Flamengo", "Palmeiras", "Corinthians", "São Paulo", "Santos",
    "Grêmio", "Internacional", "Atlético-MG", "Cruzeiro", "Botafogo",
    "Fluminense", "Vasco", "Bahia", "Vitória", "Fortaleza", "Ceará",
    "Sport", "Náutico", "Santa Cruz", "Athletico-PR", "Coritiba",
    "Paraná", "Goiás", "Atlético-GO", "Vila Nova", "Cuiabá",
    "Juventude", "Criciúma", "Chapecoense", "Avaí", "Figueirense",
    "Bragantino", "Mirassol", "Novorizontino", "Ponte Preta",
    "Guarani", "Ituano", "Botafogo-SP", "São Bernardo",
    "Operário-PR", "Londrina", "Paysandu", "Remo", "Sampaio Corrêa",
    "CRB", "CSA", "América-MG", "América-RN", "ABC", "Ferroviária",
    "Volta Redonda", "Athletic", "Amazonas", "Brusque",
    # América do Sul (Libertadores/Sul-Americana)
    "River Plate", "Boca Juniors", "Racing Club", "Independiente",
    "San Lorenzo", "Estudiantes", "Vélez Sarsfield", "Talleres",
    "Rosario Central", "Newell's Old Boys", "Peñarol", "Nacional",
    "Olimpia", "Cerro Porteño", "Libertad", "Colo-Colo",
    "Universidad de Chile", "Universidad Católica",
    "Atlético Nacional", "Millonarios", "América de Cali",
    "Junior Barranquilla", "Independiente del Valle", "LDU Quito",
    "Barcelona SC", "Emelec", "Alianza Lima", "Universitario",
    "Sporting Cristal", "Bolívar", "The Strongest",
    "Deportivo Táchira", "Caracas",
    # Europa (principais ligas)
    "Real Madrid", "Barcelona", "Atlético de Madrid", "Sevilla",
    "Valencia", "Villarreal", "Real Sociedad", "Athletic Bilbao",
    "Betis", "Manchester City", "Manchester United", "Liverpool",
    "Arsenal", "Chelsea", "Tottenham", "Newcastle", "Aston Villa",
    "West Ham", "Everton", "Leicester City", "Leeds",
    "Bayern", "Borussia Dortmund", "RB Leipzig", "Bayer Leverkusen",
    "Schalke 04", "Eintracht Frankfurt", "PSG", "Marseille",
    "Monaco", "Lyon", "Lille", "Inter de Milão", "Milan",
    "Juventus", "Napoli", "Roma", "Lazio", "Atalanta", "Fiorentina",
    "Porto", "Benfica", "Sporting", "Braga", "Ajax", "PSV",
    "Feyenoord", "Celtic", "Rangers", "Galatasaray", "Fenerbahçe",
    "Besiktas",
    # Outros que aparecem na grade
    "Inter Miami", "LA Galaxy", "Tigres", "Monterrey", "Cruz Azul",
    "Pumas", "Al-Nassr", "Al-Hilal", "Al-Ahli", "Al-Ittihad",
    "Al-Gharafa", "Al Sadd",
]


def preload_badge_library(cache_dir, fetch=None, progress_cb=None,
                          teams=None):
    """Pré-carrega os principais times na biblioteca, com a mesma
    busca paciente da geração (um por vez, ritmo controlado, sem
    travar em quem não for encontrado). Quem já está na biblioteca
    não é buscado de novo. progress_cb(feitos, total, com_escudo).
    Devolve o resumo com o tamanho final da biblioteca."""
    teams = list(teams or PRELOAD_TEAMS)
    os.makedirs(cache_dir, exist_ok=True)
    ja_estavam = com_escudo = sem_escudo = 0
    for done, team in enumerate(teams, 1):
        if _library_lookup(cache_dir, team):
            ja_estavam += 1
            com_escudo += 1
        elif badge_path(team, cache_dir, fetch=fetch):
            com_escudo += 1
        else:
            sem_escudo += 1
        if progress_cb:
            progress_cb(done, len(teams), com_escudo)
    return {"total": len(teams), "com_escudo": com_escudo,
            "sem_escudo": sem_escudo, "ja_estavam": ja_estavam,
            "biblioteca": badge_library_stats(cache_dir)}


# ---------------- Desenho das páginas (Pillow) ----------------

_TEAL = (20, 184, 166)
_TEAL_LIGHT = (94, 234, 212)
_WHITE = (240, 246, 252)
_MUTED = (148, 167, 189)


def _font(size, bold=True):
    from PIL import ImageFont
    candidates = _FONT_CANDIDATES if bold else [
        c.replace("-Bold", "") for c in _FONT_CANDIDATES]
    for candidate in candidates:
        if os.path.exists(candidate):
            return ImageFont.truetype(candidate, size)
    return ImageFont.load_default()


def _text_width(draw, text, font):
    box = draw.textbbox((0, 0), text, font=font)
    return box[2] - box[0]


def _fit_font(draw, text, max_width, start_size, bold=True, min_size=14):
    size = start_size
    while size > min_size:
        font = _font(size, bold)
        if _text_width(draw, text, font) <= max_width:
            return font
        size -= 2
    return _font(min_size, bold)


def _truncate(draw, text, font, max_width):
    if _text_width(draw, text, font) <= max_width:
        return text
    while text and _text_width(draw, text + "…", font) > max_width:
        text = text[:-1]
    return text.rstrip() + "…"



_STADIUM_BG = os.path.join(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
    "static", "fundo-estadio-jogos.jpg")


def _background():
    """Fundo do tema jogos: foto de estádio à noite (refletores,
    arquibancada e gramado) enviada pelo Alan, cobrindo a tela sem
    distorcer e escurecida na medida — o estádio aparece, mas
    título, cartões e textos continuam bem legíveis. Se a imagem
    faltar, cai para o fundo desenhado."""
    try:
        from PIL import Image, ImageDraw, ImageEnhance
        src = Image.open(_STADIUM_BG).convert("RGB")
        scale = max(WIDTH / src.width, HEIGHT / src.height)
        resized = src.resize(
            (round(src.width * scale), round(src.height * scale)),
            Image.LANCZOS)
        left = (resized.width - WIDTH) // 2
        top = (resized.height - HEIGHT) // 2
        img = resized.crop(
            (left, top, left + WIDTH, top + HEIGHT)).convert("RGBA")
        img = ImageEnhance.Color(img.convert("RGB")).enhance(
            0.82).convert("RGBA")
        # Véu escuro geral + reforço no topo (título) e no rodapé.
        veil = Image.new("RGBA", (WIDTH, HEIGHT), (2, 6, 12, 92))
        img = Image.alpha_composite(img, veil)
        shade = Image.new("RGBA", (WIDTH, HEIGHT), (0, 0, 0, 0))
        sd = ImageDraw.Draw(shade)
        for y in range(HEIGHT):
            if y < 190:
                alpha = int(150 * (1 - y / 190))
            elif y > HEIGHT - 90:
                alpha = int(130 * (y - (HEIGHT - 90)) / 90)
            else:
                continue
            sd.line([(0, y), (WIDTH, y)], fill=(0, 0, 0, alpha))
        return Image.alpha_composite(img, shade)
    except Exception:
        return _background_drawn()


def _background_drawn():
    """Fundo desenhado de reserva: preto escuro de estádio, com
    feixes de luz vindos dos cantos superiores."""
    from PIL import Image, ImageDraw, ImageFilter
    img = Image.new("RGB", (WIDTH, HEIGHT), (5, 5, 7))
    draw = ImageDraw.Draw(img, "RGBA")
    # Base quase preta, levemente mais clara no centro.
    for y in range(HEIGHT):
        t = abs(y - HEIGHT * 0.42) / HEIGHT
        v = int(13 - 8 * min(1.0, t * 1.6))
        draw.line([(0, y), (WIDTH, y)], fill=(v, v, v + 3))
    glow = Image.new("RGBA", (WIDTH, HEIGHT), (0, 0, 0, 0))
    gd = ImageDraw.Draw(glow)
    # Brilho de refletores nos cantos e halo atrás do título.
    for cx in (-60, WIDTH + 60):
        gd.ellipse([cx - 340, -300, cx + 340, 260],
                   fill=(220, 232, 245, 38))
    gd.ellipse([WIDTH // 2 - 520, -260, WIDTH // 2 + 520, 240],
               fill=(200, 214, 230, 24))
    gd.ellipse([WIDTH // 2 - 640, HEIGHT - 260,
                WIDTH // 2 + 640, HEIGHT + 300], fill=(120, 140, 165, 26))
    img = Image.alpha_composite(
        img.convert("RGBA"), glow.filter(ImageFilter.GaussianBlur(60)))
    # Feixes de luz diagonais bem discretos, como nos banners.
    beams = Image.new("RGBA", (WIDTH, HEIGHT), (0, 0, 0, 0))
    bd = ImageDraw.Draw(beams)
    for x0, direction in ((0, 1), (WIDTH, -1)):
        for offset, alpha in ((0, 20), (150, 13), (330, 8)):
            x = x0 + direction * offset
            bd.polygon([(x, 0), (x + direction * 90, 0),
                        (x + direction * 560, HEIGHT),
                        (x + direction * 430, HEIGHT)],
                       fill=(215, 230, 245, alpha))
    img = Image.alpha_composite(
        img, beams.filter(ImageFilter.GaussianBlur(18)))
    draw = ImageDraw.Draw(img, "RGBA")
    # Poeira/luzinhas de estádio espalhadas, bem fracas.
    rng = random.Random(11)
    for _ in range(130):
        x, y = rng.randrange(WIDTH), rng.randrange(HEIGHT)
        r = rng.choice((1, 1, 2))
        draw.ellipse([x, y, x + r, y + r],
                     fill=(225, 235, 245, rng.randrange(10, 42)))
    # Vinheta nas bordas.
    vignette = Image.new("RGBA", (WIDTH, HEIGHT), (0, 0, 0, 0))
    vd = ImageDraw.Draw(vignette)
    vd.ellipse([-WIDTH * 0.25, -HEIGHT * 0.35,
                WIDTH * 1.25, HEIGHT * 1.35], fill=(0, 0, 0, 0))
    # (escurece os cantos desenhando o inverso com blur)
    corners = Image.new("RGBA", (WIDTH, HEIGHT), (0, 0, 0, 150))
    cd = ImageDraw.Draw(corners)
    cd.ellipse([-WIDTH * 0.18, -HEIGHT * 0.30,
                WIDTH * 1.18, HEIGHT * 1.30], fill=(0, 0, 0, 0))
    img = Image.alpha_composite(
        img, corners.filter(ImageFilter.GaussianBlur(90)))
    return img


_DISPLAY_FONT_CANDIDATES = [
    "/usr/share/fonts/truetype/noto/NotoSans-CondensedBlackItalic.ttf",
    "/usr/share/fonts/truetype/noto/NotoSans-CondensedExtraBoldItalic.ttf",
    "/usr/share/fonts/truetype/liberation/LiberationSans-BoldItalic.ttf",
    "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
]


def _display_font(size):
    """Fonte de pôster esportivo: condensada, pesada e itálica."""
    from PIL import ImageFont
    for candidate in _DISPLAY_FONT_CANDIDATES:
        if os.path.exists(candidate):
            return ImageFont.truetype(candidate, size)
    return _font(size)


def _fit_display_font(draw, text, max_width, start_size, min_size=20):
    size = start_size
    while size > min_size:
        font = _display_font(size)
        if _text_width(draw, text, font) <= max_width:
            return font
        size -= 2
    return _display_font(min_size)


_TIME_FONT_CANDIDATES = [
    "/usr/share/fonts/truetype/liberation/LiberationSans-BoldItalic.ttf",
    "/usr/share/fonts/truetype/noto/NotoSans-BoldItalic.ttf",
    "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
]


def _time_font(size):
    """Fonte do horário: esportiva e legível, com o zero normal
    (com furo no meio). A condensada black do título fechava o
    zero no tamanho do cartão, por isso o horário usa outra."""
    from PIL import ImageFont
    for candidate in _TIME_FONT_CANDIDATES:
        if os.path.exists(candidate):
            return ImageFont.truetype(candidate, size)
    return _font(size)


def _fit_time_font(draw, text, max_width, start_size, min_size=26):
    size = start_size
    while size > min_size:
        font = _time_font(size)
        if _text_width(draw, text, font) <= max_width:
            return font
        size -= 2
    return _time_font(min_size)


def _metal_text(img, text, center_x, top_y, font, light=False,
                stroke_width=2):
    """Texto metálico prateado estilo pôster: gradiente cromado
    (branco → prata → cinza escuro → prata clara), contorno escuro
    e sombra. Devolve (largura, altura) do texto."""
    from PIL import Image, ImageDraw
    draw = ImageDraw.Draw(img)
    box = draw.textbbox((0, 0), text, font=font,
                        stroke_width=stroke_width)
    width, height = box[2] - box[0], box[3] - box[1]
    x = int(center_x - width / 2 - box[0])
    y = int(top_y - box[1])
    # Sombra + contorno escuro.
    shadow = Image.new("RGBA", (WIDTH, HEIGHT), (0, 0, 0, 0))
    sd = ImageDraw.Draw(shadow)
    sd.text((x + 3, y + 5), text, font=font, fill=(0, 0, 0, 190),
            stroke_width=stroke_width + 1,
            stroke_fill=(0, 0, 0, 190))
    if img.mode != "RGBA":
        img.paste(Image.alpha_composite(
            img.convert("RGBA"), shadow).convert("RGB"), (0, 0))
    else:
        img.alpha_composite(shadow)
    mask = Image.new("L", (WIDTH, HEIGHT), 0)
    md = ImageDraw.Draw(mask)
    md.text((x, y), text, font=font, fill=255,
            stroke_width=stroke_width)
    gradient = Image.new("RGBA", (WIDTH, HEIGHT))
    gd = ImageDraw.Draw(gradient)
    # Faixas de cromo: claro no topo, escuro no meio, claro embaixo.
    stops = ([(0.0, (255, 255, 255)), (0.45, (232, 238, 246)),
              (0.58, (172, 184, 200)), (0.7, (226, 233, 242)),
              (1.0, (255, 255, 255))] if light else
             [(0.0, (255, 255, 255)), (0.38, (214, 222, 232)),
              (0.52, (96, 106, 120)), (0.62, (168, 178, 192)),
              (1.0, (240, 244, 248))])
    for yy in range(HEIGHT):
        t = max(0.0, min(1.0, (yy - top_y) / max(1, height)))
        for (t0, c0), (t1, c1) in zip(stops, stops[1:]):
            if t0 <= t <= t1:
                f = (t - t0) / max(0.001, t1 - t0)
                color = tuple(int(c0[i] + (c1[i] - c0[i]) * f)
                              for i in range(3))
                break
        gd.line([(0, yy), (WIDTH, yy)], fill=color + (255,))
    img.paste(gradient, (0, 0), mask)
    return width, height


def _gradient_title(img, text, center_y, size=76):
    """Título bem grande em letras metálicas prateadas, estilo
    pôster esportivo, com risco prateado curvo embaixo."""
    from PIL import ImageDraw
    draw = ImageDraw.Draw(img)
    font = _fit_display_font(draw, text, WIDTH - 200, size)
    width, height = _metal_text(img, text, WIDTH // 2, center_y, font)
    draw = ImageDraw.Draw(img, "RGBA")
    # Risco curvo prateado sob o título, afinando nas pontas.
    line_y = center_y + height + 14
    half = min(width // 2 + 30, WIDTH // 2 - 90)
    for i in range(2 * half):
        t = i / max(1, 2 * half - 1)
        x = WIDTH // 2 - half + i
        curve = int(10 * (1 - (2 * t - 1) ** 2))
        thick = max(1, int(5 * (1 - abs(2 * t - 1))))
        shade = int(150 + 90 * (1 - abs(2 * t - 1)))
        draw.line([(x, line_y + curve), (x, line_y + curve + thick)],
                  fill=(shade, shade + 6, shade + 14, 255))
    return line_y + 12

def _initials_badge(team, size=64):
    """Escudo simples com as iniciais, quando a fonte não conhece
    o time: escudo preto com borda prateada, no padrão do cartão."""
    from PIL import Image, ImageDraw
    img = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    draw = ImageDraw.Draw(img)
    m = 3
    draw.polygon([(m, m + 6), (size - m, m + 6), (size - m, size * 0.52),
                  (size // 2, size - m), (m, size * 0.52)],
                 fill=(16, 17, 20, 255), outline=(196, 206, 218, 255), width=3)
    initials = team_initials(team)
    font = _fit_font(draw, initials, size - 18, 26)
    width = _text_width(draw, initials, font)
    draw.text(((size - width) / 2, size * 0.30), initials,
              font=font, fill=_WHITE + (255,))
    return img


def _badge_image(team, badges, size=64):
    path = (badges or {}).get(team)
    if path:
        try:
            from PIL import Image
            img = Image.open(path).convert("RGBA")
            img.thumbnail((size, size), Image.LANCZOS)
            canvas = Image.new("RGBA", (size, size), (0, 0, 0, 0))
            canvas.paste(img, ((size - img.width) // 2,
                               (size - img.height) // 2), img)
            return canvas
        except Exception:
            pass
    return _initials_badge(team, size)



def _card_polygon(x, y, w, h):
    """Cartão preto de cantos cortados, como nos banners de
    programação: chanfros nos quatro cantos, ponta à direita."""
    return [(x + 18, y), (x + w - 36, y), (x + w, y + 24),
            (x + w, y + h - 24), (x + w - 36, y + h), (x + 18, y + h),
            (x, y + h - 18), (x, y + 18)]


def _draw_game_card(img, draw, x, y, w, h, game, badges, date_short=""):
    """Cartão no formato da referência: nomes dos times em branco
    acima dos escudos, escudo da casa grande, VS metálico, escudo
    do visitante; à direita campeonato em letra pequena, horário
    bem grande e embaixo canal + data."""
    from PIL import ImageDraw
    poly = _card_polygon(x, y, w, h)
    draw.polygon(poly, fill=(9, 10, 13, 242),
                 outline=(150, 162, 178, 190), width=2)
    # Brilho fino na borda superior do cartão.
    draw.line([(x + 20, y + 2), (x + w - 38, y + 2)],
              fill=(235, 242, 250, 90), width=2)
    time_label = (game.get("time") or "").replace(":", "H")
    league = _clean_video_text(game.get("league_label") or
                               game.get("sport_label") or "").upper()
    channel = _clean_video_text(game.get("channel_name") or "").upper()
    parsed = parse_teams(game.get("title"))
    # Bloco da direita (campeonato / horário / canal + data)
    # alinhado à direita do cartão, sempre na mesma margem.
    right_edge = x + w - 38
    right_x = x + 282
    right_w = right_edge - right_x
    if league:
        league_font = _fit_font(draw, league, right_w, 16, min_size=12)
        label = _truncate(draw, league, league_font, right_w)
        draw.text((right_edge - _text_width(draw, label, league_font),
                   y + 4), label, font=league_font,
                  fill=(205, 214, 226, 255))
    if time_label:
        time_font = _fit_time_font(draw, time_label, right_w, 44,
                                   min_size=28)
        _metal_text(img, time_label,
                    right_edge - _text_width(draw, time_label,
                                             time_font) / 2,
                    y + 26, time_font, light=True, stroke_width=0)
        draw = ImageDraw.Draw(img, "RGBA")
    sub = " • ".join(p for p in (channel, date_short) if p)
    if sub:
        sub_font = _fit_font(draw, sub, right_w, 17, min_size=12)
        label = _truncate(draw, sub, sub_font, right_w)
        draw.text((right_edge - _text_width(draw, label, sub_font),
                   y + h - 24), label, font=sub_font,
                  fill=(225, 232, 240, 255))
    if parsed:
        home, away = parsed
        badge_size = 58
        badge_y = y + h - badge_size - 5
        # Centros simétricos: nome centrado sobre o escudo e VS
        # exatamente no meio dos dois.
        centers = (x + 80, x + 202)
        for team, cx in zip((home, away), centers):
            name_font = _fit_font(draw, team, 118, 17, min_size=12)
            label = _truncate(draw, team, name_font, 118)
            draw.text((cx - _text_width(draw, label, name_font) / 2,
                       y + 6), label, font=name_font,
                      fill=_WHITE + (255,))
            badge = _badge_image(team, badges, badge_size)
            img.paste(badge, (cx - badge_size // 2, badge_y), badge)
        draw = ImageDraw.Draw(img, "RGBA")
        vs_font = _display_font(27)
        _metal_text(img, "VS", (centers[0] + centers[1]) / 2,
                    badge_y + 17, vs_font, light=True)
    else:
        # Evento sem "A x B" (ex.: "Copa do Brasil de Futebol
        # Sub-20"): nome do evento em destaque, centrado na área
        # dos escudos — nada de buraco no cartão.
        names = _clean_video_text(game.get("title"))
        area_cx = x + 141
        area_w = 248
        name_font = _fit_font(draw, names, area_w, 25, min_size=14)
        words, lines, current = names.split(), [], ""
        for word in words:
            trial = f"{current} {word}".strip()
            if _text_width(draw, trial, name_font) <= area_w \
                    or not current:
                current = trial
            else:
                lines.append(current)
                current = word
        if current:
            lines.append(current)
        lines = lines[:3]
        ly = y + max(6, (h - len(lines) * 30) // 2)
        for line in lines:
            label = _truncate(draw, line, name_font, area_w)
            draw.text((area_cx - _text_width(draw, label, name_font) / 2,
                       ly), label, font=name_font,
                      fill=_WHITE + (255,))
            ly += 30

_GOLD = (245, 197, 66)
_GOLD_LIGHT = (255, 224, 130)


_OCTAGON_BG = os.path.join(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
    "static", "fundo-octogono-ufc.jpg")


def _fight_background():
    """Fundo do tema luta: foto do octógono vazio com grade, fumaça
    e refletores, enviada pelo Alan, cobrindo a tela sem distorcer
    e escurecida na medida para lutadores, nomes, VS, horário e
    canal continuarem bem legíveis. Se a imagem faltar, cai para o
    fundo desenhado."""
    try:
        from PIL import Image, ImageDraw, ImageEnhance
        src = Image.open(_OCTAGON_BG).convert("RGB")
        scale = max(WIDTH / src.width, HEIGHT / src.height)
        resized = src.resize(
            (round(src.width * scale), round(src.height * scale)),
            Image.LANCZOS)
        left = (resized.width - WIDTH) // 2
        top = (resized.height - HEIGHT) // 2
        img = resized.crop(
            (left, top, left + WIDTH, top + HEIGHT)).convert("RGBA")
        img = ImageEnhance.Color(img.convert("RGB")).enhance(
            0.85).convert("RGBA")
        veil = Image.new("RGBA", (WIDTH, HEIGHT), (4, 4, 8, 105))
        img = Image.alpha_composite(img, veil)
        shade = Image.new("RGBA", (WIDTH, HEIGHT), (0, 0, 0, 0))
        sd = ImageDraw.Draw(shade)
        for y in range(HEIGHT):
            if y < 210:
                alpha = int(165 * (1 - y / 210))
            elif y > HEIGHT - 190:
                alpha = int(175 * (y - (HEIGHT - 190)) / 190)
            else:
                continue
            sd.line([(0, y), (WIDTH, y)], fill=(0, 0, 0, alpha))
        img = Image.alpha_composite(img, shade)
        draw = ImageDraw.Draw(img, "RGBA")
        draw.rectangle([0, 0, WIDTH, 6], fill=_GOLD + (255,))
        draw.rectangle([0, HEIGHT - 6, WIDTH, HEIGHT],
                       fill=_GOLD + (255,))
        return img
    except Exception:
        return _fight_background_drawn()


def _fight_background_drawn():
    """Fundo de luta desenhado de reserva: grade do octógono com
    luzes douradas."""
    from PIL import Image, ImageDraw, ImageFilter
    img = Image.new("RGB", (WIDTH, HEIGHT), (10, 8, 4))
    draw = ImageDraw.Draw(img, "RGBA")
    for y in range(HEIGHT):
        t = y / HEIGHT
        draw.line([(0, y), (WIDTH, y)], fill=(
            int(16 + 26 * t), int(12 + 18 * t), int(6 + 6 * t)))
    glow = Image.new("RGBA", (WIDTH, HEIGHT), (0, 0, 0, 0))
    gd = ImageDraw.Draw(glow)
    for cx in (140, WIDTH // 2, WIDTH - 140):
        gd.ellipse([cx - 300, -220, cx + 300, 240],
                   fill=(245, 197, 66, 70))
    gd.ellipse([WIDTH // 2 - 480, HEIGHT - 300,
                WIDTH // 2 + 480, HEIGHT + 220], fill=(245, 160, 40, 46))
    img = Image.alpha_composite(
        img.convert("RGBA"), glow.filter(ImageFilter.GaussianBlur(55)))
    draw = ImageDraw.Draw(img, "RGBA")
    # Grade do octógono (losangos).
    step = 84
    for x in range(-HEIGHT, WIDTH + HEIGHT, step):
        draw.line([(x, 0), (x + HEIGHT, HEIGHT)],
                  fill=(230, 200, 130, 34), width=2)
        draw.line([(x + HEIGHT, 0), (x, HEIGHT)],
                  fill=(230, 200, 130, 34), width=2)
    # Fileira de luzes no topo.
    for cx in range(90, WIDTH, 120):
        draw.ellipse([cx - 13, 26, cx + 13, 52],
                     fill=(255, 232, 160, 235))
    lights = Image.new("RGBA", (WIDTH, HEIGHT), (0, 0, 0, 0))
    ld = ImageDraw.Draw(lights)
    for cx in range(90, WIDTH, 120):
        ld.ellipse([cx - 46, 0, cx + 46, 92], fill=(255, 210, 90, 60))
    img = Image.alpha_composite(
        img, lights.filter(ImageFilter.GaussianBlur(22)))
    draw = ImageDraw.Draw(img, "RGBA")
    draw.rectangle([0, 0, WIDTH, 6], fill=_GOLD + (255,))
    draw.rectangle([0, HEIGHT - 6, WIDTH, HEIGHT], fill=_GOLD + (255,))
    return img


def _fighter_image(name, photos, box_w, box_h):
    """Foto do lutador recortada para a caixa, ou silhueta com as
    iniciais quando a fonte não conhece o lutador."""
    from PIL import Image, ImageDraw
    path = (photos or {}).get(name)
    if path:
        try:
            img = Image.open(path).convert("RGBA")
            img.thumbnail((box_w, box_h), Image.LANCZOS)
            canvas = Image.new("RGBA", (box_w, box_h), (0, 0, 0, 0))
            canvas.paste(img, ((box_w - img.width) // 2,
                               box_h - img.height), img)
            return canvas
        except Exception:
            pass
    img = Image.new("RGBA", (box_w, box_h), (0, 0, 0, 0))
    draw = ImageDraw.Draw(img)
    cx = box_w // 2
    head_r = int(box_w * 0.15)
    head_y = int(box_h * 0.34)
    # Ombros/torso arredondados, pescoço e cabeça: silhueta de lutador.
    draw.rounded_rectangle(
        [cx - box_w * 0.40, head_y + head_r + 34,
         cx + box_w * 0.40, box_h + 60], radius=90,
        fill=(28, 24, 18, 255), outline=_GOLD + (200,), width=3)
    draw.rectangle([cx - 26, head_y + head_r - 8, cx + 26,
                    head_y + head_r + 44], fill=(28, 24, 18, 255))
    draw.ellipse([cx - head_r, head_y - head_r,
                  cx + head_r, head_y + head_r], fill=(28, 24, 18, 255),
                 outline=_GOLD + (200,), width=3)
    initials = team_initials(name)
    font = _fit_font(draw, initials, box_w - 60, 64)
    draw.text(((box_w - _text_width(draw, initials, font)) / 2,
               box_h * 0.62), initials, font=font,
              fill=_GOLD_LIGHT + (255,))
    return img


def _render_fight_segment(segment, photos):
    from PIL import ImageDraw
    img = _fight_background()
    draw = ImageDraw.Draw(img, "RGBA")
    event = (segment.get("event") or "LUTAS DO DIA").upper()
    event_font = _fit_font(draw, event, WIDTH - 220, 58)
    draw.text(((WIDTH - _text_width(draw, event, event_font)) / 2, 66),
              event, font=event_font, fill=_WHITE + (255,))
    date_font = _font(30)
    date_label = segment["date_label"]
    draw.text(((WIDTH - _text_width(draw, date_label, date_font)) / 2,
               136), date_label, font=date_font, fill=_GOLD_LIGHT + (255,))
    f1, f2 = segment.get("fighter1"), segment.get("fighter2")
    if f1 and f2:
        box_w, box_h, top = 470, 400, 182
        left = _fighter_image(f1, photos, box_w, box_h)
        img.paste(left, (36, top), left)
        right = _fighter_image(f2, photos, box_w, box_h)
        img.paste(right, (WIDTH - 36 - box_w, top), right)
        draw = ImageDraw.Draw(img, "RGBA")
        # VS grande no meio, em placa dourada.
        vs_w, vs_h = 150, 104
        vx, vy = (WIDTH - vs_w) // 2, 330
        draw.rounded_rectangle([vx, vy, vx + vs_w, vy + vs_h], radius=14,
                               fill=(20, 16, 8, 245),
                               outline=_GOLD + (255,), width=4)
        vs_font = _font(72)
        draw.text(((WIDTH - _text_width(draw, "VS", vs_font)) / 2,
                   vy + 12), "VS", font=vs_font, fill=_GOLD_LIGHT + (255,))
        # Nomes grandes embaixo de cada lutador.
        for name, cx in ((f1, 36 + box_w // 2),
                         (f2, WIDTH - 36 - box_w // 2)):
            label = name.upper()
            font = _fit_font(draw, label, box_w + 30, 46, min_size=24)
            draw.text((cx - _text_width(draw, label, font) / 2, 592),
                      label, font=font, fill=_WHITE + (255,))
    else:
        title = segment.get("title") or event
        font = _fit_font(draw, title.upper(), WIDTH - 180, 64,
                         min_size=30)
        draw.text(((WIDTH - _text_width(draw, title.upper(), font)) / 2,
                   320), title.upper(), font=font, fill=_WHITE + (255,))
    # Horário e canal em destaque no rodapé central.
    time_label = (segment.get("time") or "").replace(":", "H")
    pill = "  •  ".join(p for p in (time_label, segment.get("channel"))
                        if p)
    if pill:
        pill_font = _fit_font(draw, pill, 560, 36)
        pill_w = _text_width(draw, pill, pill_font) + 56
        px = (WIDTH - pill_w) // 2
        draw.rounded_rectangle([px, HEIGHT - 66, px + pill_w,
                                HEIGHT - 14], radius=26,
                               fill=(20, 16, 8, 240),
                               outline=_GOLD + (255,), width=3)
        draw.text(((WIDTH - _text_width(draw, pill, pill_font)) / 2,
                   HEIGHT - 58), pill, font=pill_font,
                  fill=_GOLD_LIGHT + (255,))
    brand_font = _font(21)
    draw.text((30, HEIGHT - 44), "AlpSync", font=brand_font,
              fill=_GOLD_LIGHT + (220,))
    return img


def render_segment_image(segment, badges=None):
    """Desenha a página do segmento (abertura, grade de jogos, luta,
    sem jogos ou encerramento) e devolve a imagem PIL 1280x720.
    badges traz escudos (tema jogos) ou fotos (tema luta)."""
    from PIL import ImageDraw
    if segment["kind"] == "luta":
        return _render_fight_segment(segment, badges)
    if segment.get("theme") == "luta":
        img = _fight_background()
        draw = ImageDraw.Draw(img, "RGBA")
        title = segment["title"]
        if segment["kind"] == "sem-jogos":
            lines = [segment["date_label"], "",
                     "Nenhuma luta detectada na programação de hoje."]
            title_y = 210
        elif segment["kind"] == "encerramento":
            title = "BOA LUTA!"
            lines = ["Programação atualizada todo dia no AlpSync."]
            title_y = 250
        else:
            total = segment.get("total_games") or 0
            lines = [segment["date_label"],
                     f"{total} lutas na programação de hoje" if total
                     else ""]
            title_y = 230
        font = _fit_font(draw, title, WIDTH - 160, 92)
        draw.text(((WIDTH - _text_width(draw, title, font)) / 2, title_y),
                  title, font=font, fill=_WHITE + (255,))
        draw.rounded_rectangle(
            [WIDTH // 2 - 210, title_y + 112, WIDTH // 2 + 210,
             title_y + 117], radius=3, fill=_GOLD + (255,))
        y = title_y + 140
        for line in lines:
            if not line:
                y += 22
                continue
            line_font = _fit_font(draw, line, WIDTH - 200, 36)
            draw.text(((WIDTH - _text_width(draw, line, line_font)) / 2, y),
                      line, font=line_font, fill=_GOLD_LIGHT + (255,))
            y += 52
        brand_font = _font(24)
        draw.text(((WIDTH - _text_width(draw, "AlpSync", brand_font)) / 2,
                   HEIGHT - 52), "AlpSync", font=brand_font,
                  fill=_GOLD_LIGHT + (255,))
        return img
    img = _background()
    draw = ImageDraw.Draw(img, "RGBA")
    kind = segment["kind"]
    if kind == "pagina":
        # Título metálico grande + data em branco, como na referência.
        line_y = _gradient_title(img, segment["title"], 10, size=72)
        draw = ImageDraw.Draw(img, "RGBA")
        date_font = _display_font(34)
        date_w = _text_width(draw, segment["date_label"], date_font)
        draw.text(((WIDTH - date_w) / 2, line_y + 8),
                  segment["date_label"], font=date_font,
                  fill=_WHITE + (255,))
        if segment["pages"] > 1:
            page_label = f"{segment['page']}/{segment['pages']}"
            pf = _font(24)
            draw.text((WIDTH - 34 - _text_width(draw, page_label, pf),
                       26), page_label, font=pf, fill=_MUTED + (255,))
        # Marca pequena nos cantos superiores, em selo escuro
        # discreto (Alp branco + Sync teal), como nas referências.
        brand_font = _font(17)
        alp_w = _text_width(draw, "Alp", brand_font)
        sync_w = _text_width(draw, "Sync", brand_font)
        for bx in (24, WIDTH - 24 - alp_w - sync_w - 24):
            draw.rounded_rectangle(
                [bx, 18, bx + alp_w + sync_w + 24, 48], radius=15,
                fill=(4, 10, 14, 165),
                outline=_TEAL + (110,), width=1)
            draw.text((bx + 12, 23), "Alp", font=brand_font,
                      fill=_WHITE + (235,))
            draw.text((bx + 12 + alp_w, 23), "Sync",
                      font=brand_font, fill=_TEAL_LIGHT + (235,))
        date_short = segment["date_label"].rsplit(" ", 1)[-1]
        top = line_y + 56
        margin, gap_x, gap_y = 28, 16, 9
        card_w = (WIDTH - margin * 2 - gap_x) // 2
        rows = math.ceil(len(segment["games"]) / 2)
        card_h = min(96, (HEIGHT - top - 30 - gap_y * (rows - 1)) // rows)
        for idx, game in enumerate(segment["games"]):
            col, row = idx % 2, idx // 2
            _draw_game_card(
                img, draw, margin + col * (card_w + gap_x),
                top + row * (card_h + gap_y), card_w, card_h,
                game, badges, date_short)
            draw = ImageDraw.Draw(img, "RGBA")
        brand_font = _font(20)
        brand = "AlpSync • programação atualizada todo dia"
        draw.text(((WIDTH - _text_width(draw, brand, brand_font)) / 2,
                   HEIGHT - 29), brand, font=brand_font,
                  fill=(190, 200, 214, 220))
        return img
    # Abertura / sem jogos / encerramento: título central grande.
    title = segment["title"]
    if kind == "sem-jogos":
        line_y = _gradient_title(img, title, 150, size=84)
        draw = ImageDraw.Draw(img, "RGBA")
        lines = [segment["date_label"], "",
                 "Nenhum jogo detectado na programação de hoje."]
    elif kind == "encerramento":
        line_y = _gradient_title(img, "BOM JOGO!", 190, size=96)
        draw = ImageDraw.Draw(img, "RGBA")
        lines = ["Programação atualizada todo dia no AlpSync."]
    else:
        line_y = _gradient_title(img, title, 170, size=84)
        draw = ImageDraw.Draw(img, "RGBA")
        total = segment.get("total_games") or 0
        lines = [segment["date_label"],
                 f"{total} jogos na programação de hoje" if total else ""]
    y = line_y + 34
    for line in lines:
        if not line:
            y += 22
            continue
        font = _fit_font(draw, line, WIDTH - 200, 36)
        draw.text(((WIDTH - _text_width(draw, line, font)) / 2, y),
                  line, font=font, fill=_WHITE + (255,))
        y += 52
    brand_font = _font(24)
    draw.text(((WIDTH - _text_width(draw, "AlpSync", brand_font)) / 2,
               HEIGHT - 52), "AlpSync", font=brand_font,
              fill=_TEAL_LIGHT + (255,))
    return img


# ---------------- Música de fundo (gerada pelo sistema) ----------------

def synth_music_wav(path, seconds=16, sample_rate=22050,
                    style="futebol"):
    """Loop eletrizante de futebol, sintetizado aqui mesmo (sem
    música comercial/direitos): batuque de torcida com surdo grave
    marcando, tamborim em semicolcheias, caixa, chocalho, palmas no
    contratempo, riff de baixo e torcida ao fundo com apito de vez
    em quando. 140 bpm, pensado para emendar em loop.
    style="luta": batida pesada de entrada de lutador, sem batuque."""
    if style == "luta":
        return _synth_fight_music_wav(path, seconds, sample_rate)
    rng = random.Random(20261212)
    bpm = 140
    beat = sample_rate * 60 // bpm
    step = beat // 4  # semicolcheia
    total = int(seconds * sample_rate)
    # Riff de baixo em Lá menor, um compasso de 16 semicolcheias.
    bass_notes = [55.0, 0, 55.0, 0, 65.41, 0, 55.0, 0,
                  49.0, 0, 49.0, 0, 73.42, 0, 82.41, 0]
    frames = bytearray()
    crowd = 0.0
    for i in range(total):
        t = i / sample_rate
        step_idx = (i // step) % 16
        bar = (i // (step * 16)) % 4
        step_pos = (i % step) / step
        beat_pos = (i % beat) / beat
        sample = 0.0
        # Surdo: grave marcante nos tempos 1 e 3, resposta no "e" do 4.
        if step_idx in (0, 8) or (step_idx == 14 and bar % 2 == 1):
            freq = 82 - 34 * step_pos
            sample += 0.85 * math.sin(
                2 * math.pi * freq * (i % step) / sample_rate) * \
                math.exp(-5.5 * step_pos)
        # Tamborim: semicolcheias com acento no contratempo.
        accent = 1.0 if step_idx % 4 == 2 else 0.45
        if step_idx % 2 == 0 or bar >= 2:
            sample += 0.16 * accent * (rng.random() * 2 - 1) * \
                math.exp(-16 * step_pos)
            sample += 0.10 * accent * math.sin(
                2 * math.pi * 620 * (i % step) / sample_rate) * \
                math.exp(-18 * step_pos)
        # Caixa nos tempos 2 e 4.
        if step_idx in (4, 12):
            sample += 0.42 * (rng.random() * 2 - 1) * \
                math.exp(-11 * step_pos)
            sample += 0.18 * math.sin(
                2 * math.pi * 190 * (i % step) / sample_rate) * \
                math.exp(-13 * step_pos)
        # Palmas junto com a caixa.
        if step_idx in (4, 12):
            for slap in (0.0, 0.012, 0.026):
                pos = step_pos - slap * sample_rate / step
                if pos >= 0:
                    sample += 0.13 * (rng.random() * 2 - 1) * \
                        math.exp(-26 * pos)
        # Chocalho contínuo em semicolcheias.
        sample += 0.045 * (rng.random() * 2 - 1) * \
            (0.4 + 0.6 * abs(math.sin(math.pi * step_pos)))
        # Riff de baixo elétrico (dente de serra filtrada no envelope).
        bass_freq = bass_notes[step_idx]
        if bass_freq:
            phase = (bass_freq * (i % step) / sample_rate) % 1.0
            sample += 0.30 * (2 * phase - 1) * math.exp(-2.2 * step_pos)
            sample += 0.16 * math.sin(
                2 * math.pi * bass_freq * (i % step) / sample_rate) * \
                math.exp(-2.2 * step_pos)
        # Torcida ao fundo, respirando com o compasso.
        crowd = crowd * 0.985 + (rng.random() * 2 - 1) * 0.03
        swell = 0.6 + 0.4 * math.sin(2 * math.pi * t / (seconds / 2))
        sample += crowd * 0.5 * swell
        # Apito curto no começo de cada volta do loop.
        loop_pos = i % (step * 64)
        if loop_pos < sample_rate // 3:
            whistle_t = loop_pos / sample_rate
            sample += 0.05 * math.sin(
                2 * math.pi * (2350 + 180 * math.sin(
                    2 * math.pi * 28 * whistle_t)) * whistle_t) * \
                math.sin(math.pi * whistle_t / (1 / 3)) ** 2
        # Saturação suave para colar a percussão sem estourar.
        sample = math.tanh(sample * 1.15)
        edge = min(1.0, i / (sample_rate * 0.25),
                   (total - i) / (sample_rate * 0.25))
        value = int(max(-1.0, min(1.0, sample * edge)) * 32767)
        frames += struct.pack("<h", value)
    with wave.open(path, "wb") as wav:
        wav.setnchannels(1)
        wav.setsampwidth(2)
        wav.setframerate(sample_rate)
        wav.writeframes(bytes(frames))
    return path


def _synth_fight_music_wav(path, seconds=16, sample_rate=22050):
    """Loop de luta, sintetizado aqui mesmo: batida pesada e lenta
    clima de entrada de lutador — bumbo grave com cauda longa,
    caixa seca, chimbal com viradas, drone grave tenso, impactos
    de sino de ringue e torcida ao fundo. 100 bpm em meio tempo."""
    rng = random.Random(20261213)
    bpm = 100
    beat = sample_rate * 60 // bpm
    step = beat // 4
    total = int(seconds * sample_rate)
    frames = bytearray()
    crowd = 0.0
    for i in range(total):
        step_idx = (i // step) % 16
        bar = (i // (step * 16)) % 4
        step_pos = (i % step) / step
        sample = 0.0
        # Bumbo pesado: tempos 1 e o "e" do 3, cauda longa.
        if step_idx in (0, 10) or (step_idx == 7 and bar % 2 == 1):
            pos = (i % step) / sample_rate
            sample += 1.0 * math.sin(
                2 * math.pi * (64 - 26 * step_pos) * pos) * \
                math.exp(-3.2 * step_pos)
        # Caixa seca e alta no tempo 3 (meio tempo).
        if step_idx == 8:
            sample += 0.55 * (rng.random() * 2 - 1) * \
                math.exp(-9 * step_pos)
            sample += 0.25 * math.sin(
                2 * math.pi * 210 * (i % step) / sample_rate) * \
                math.exp(-11 * step_pos)
        # Chimbal: colcheias e virada rápida no fim do compasso.
        if step_idx % 2 == 0 or step_idx >= 13:
            sample += 0.09 * (rng.random() * 2 - 1) * \
                math.exp(-18 * step_pos)
        # Drone grave tenso (Lá) com quinta, respirando.
        t = i / sample_rate
        drone_env = 0.55 + 0.45 * math.sin(2 * math.pi * t / 4)
        sample += 0.16 * drone_env * math.sin(2 * math.pi * 55 * t)
        sample += 0.07 * drone_env * math.sin(2 * math.pi * 82.41 * t)
        sample += 0.05 * math.sin(2 * math.pi * 110 * t) * \
            (0.5 + 0.5 * math.sin(2 * math.pi * t / 2))
        # Sino do ringue no começo de cada volta (4 compassos).
        loop_pos = i % (step * 64)
        if loop_pos < sample_rate:
            bell_t = loop_pos / sample_rate
            for freq, amp in ((1568, 0.10), (2093, 0.06), (2637, 0.04)):
                sample += amp * math.sin(2 * math.pi * freq * bell_t) * \
                    math.exp(-3.5 * bell_t)
        # Impacto grave junto com o sino.
        if loop_pos < sample_rate // 2:
            pos = loop_pos / sample_rate
            sample += 0.5 * math.sin(2 * math.pi * 48 * pos) * \
                math.exp(-4 * pos)
        crowd = crowd * 0.985 + (rng.random() * 2 - 1) * 0.03
        sample += crowd * 0.45
        sample = math.tanh(sample * 1.2)
        edge = min(1.0, i / (sample_rate * 0.25),
                   (total - i) / (sample_rate * 0.25))
        value = int(max(-1.0, min(1.0, sample * edge)) * 32767)
        frames += struct.pack("<h", value)
    with wave.open(path, "wb") as wav:
        wav.setnchannels(1)
        wav.setsampwidth(2)
        wav.setframerate(sample_rate)
        wav.writeframes(bytes(frames))
    return path


# ---------------- Geração do vídeo (FFmpeg) ----------------

def find_ffmpeg():
    return shutil.which("ffmpeg")


def find_font():
    for candidate in _FONT_CANDIDATES:
        if os.path.exists(candidate):
            return candidate
    return None


class VideoAborted(Exception):
    pass


def _run_ffmpeg(cmd, abort_cb, deadline, tmp_out=None):
    """Roda um FFmpeg curto respeitando aborto e prazo. Devolve o
    stderr; levanta VideoAborted/RuntimeError em falha."""
    proc = subprocess.Popen(cmd, stdout=subprocess.PIPE,
                            stderr=subprocess.PIPE)
    while proc.poll() is None:
        if abort_cb and abort_cb():
            proc.kill()
            proc.wait()
            if tmp_out:
                _remove_quiet(tmp_out)
            raise VideoAborted("Geração do vídeo abortada.")
        if time.time() > deadline:
            proc.kill()
            proc.wait()
            if tmp_out:
                _remove_quiet(tmp_out)
            raise RuntimeError("A geração do vídeo demorou demais e "
                               "foi interrompida.")
        time.sleep(0.25)
    stderr = proc.stderr.read().decode(errors="replace") if proc.stderr \
        else ""
    if proc.returncode != 0:
        if tmp_out:
            _remove_quiet(tmp_out)
        raise RuntimeError(
            "O FFmpeg não conseguiu gerar o vídeo: "
            + (stderr.strip()[-400:] or "erro desconhecido"))
    return stderr


def generate_video(games, cfg, out_path, day=None, abort_cb=None,
                   banner_seconds=None, badge_cache_dir=None,
                   badge_fetch=None, progress_cb=None):
    """Gera o MP4 (H.264 + AAC, 720p) com as páginas de programação
    (vários jogos por página, com escudos) na ordem de horário.
    Devolve {duration_seconds, segments, size_bytes}. abort_cb()
    verdadeiro mata o FFmpeg e levanta VideoAborted.

    Cada página é desenhada como imagem e virada um trechinho MP4
    separado; os trechos são juntados pelo demuxer concat (cópia,
    sem re-codificar). Nada de comando gigante: com muitos jogos o
    argumento passava do limite do sistema (Errno 7). Assim aguenta
    100+ jogos sem estourar argumento nem memória."""
    ffmpeg = find_ffmpeg()
    if not ffmpeg:
        raise RuntimeError(
            "FFmpeg não encontrado no servidor — sem ele não dá para "
            "gerar o vídeo do canal de jogos.")
    segments = build_segments(games, cfg, day=day,
                              banner_seconds=banner_seconds)
    duration = segments_duration(segments)
    os.makedirs(os.path.dirname(out_path) or ".", exist_ok=True)
    tmp_dir = tempfile.mkdtemp(prefix="canal-jogos-")
    deadline = time.time() + max(180, duration * 20)
    try:
        theme = theme_for(cfg)
        music_path = None
        if cfg.get("music_enabled", True) and cfg.get("music_volume", 35) > 0:
            music_path = os.path.join(tmp_dir, "musica.wav")
            synth_music_wav(music_path, style=theme)
        # Escudos dos times ou fotos dos lutadores (cache no
        # servidor; falha vira iniciais/silhueta, nunca trava).
        def _badge_progress(done, total, found):
            if progress_cb:
                what = "fotos dos lutadores" if theme == "luta" \
                    else "escudos dos times"
                progress_cb(
                    f"Buscando {what} com capricho… "
                    f"{done}/{total} ({found} encontrados)", done, total)
        if theme == "luta":
            badges = collect_fighter_photos(
                games, badge_cache_dir, fetch=badge_fetch,
                progress_cb=_badge_progress, abort_cb=abort_cb)
        else:
            badges = collect_badges(
                games, badge_cache_dir, fetch=badge_fetch,
                progress_cb=_badge_progress, abort_cb=abort_cb)
        # Um trechinho por página: comando pequeno, memória baixa.
        part_paths = []
        for idx, segment in enumerate(segments):
            if abort_cb and abort_cb():
                raise VideoAborted("Geração do vídeo abortada.")
            image_path = os.path.join(tmp_dir, f"pagina{idx:04d}.png")
            render_segment_image(segment, badges).convert("RGB").save(
                image_path)
            part = os.path.join(tmp_dir, f"parte{idx:04d}.mp4")
            fade_out = max(0.0, segment["duration"] - 0.35)
            cmd = [ffmpeg, "-y", "-v", "error",
                   "-loop", "1", "-t", str(segment["duration"]),
                   "-i", image_path,
                   "-vf", f"fps={FPS},fade=t=in:st=0:d=0.3,"
                          f"fade=t=out:st={fade_out:.2f}:d=0.35,"
                          "format=yuv420p",
                   "-an", "-c:v", "libx264", "-preset", "veryfast",
                   "-crf", "23", "-pix_fmt", "yuv420p", "-r", str(FPS),
                   "-video_track_timescale", "12800",
                   "-t", str(segment["duration"]), part]
            _run_ffmpeg(cmd, abort_cb, deadline, tmp_out=part)
            if not os.path.exists(part) or os.path.getsize(part) < 1000:
                raise RuntimeError(
                    "O FFmpeg não conseguiu gerar uma das páginas do "
                    "vídeo.")
            part_paths.append(part)
        # Junta os trechos pela lista do demuxer concat (arquivo, não
        # linha de comando) copiando o vídeo e codificando só o áudio.
        list_path = os.path.join(tmp_dir, "partes.txt")
        with open(list_path, "w", encoding="utf-8") as f:
            for part in part_paths:
                f.write(f"file '{part}'\n")
        if music_path:
            audio_input = ["-stream_loop", "-1", "-i", music_path]
            volume = _clamp_int(cfg.get("music_volume"), 35, 0, 100) / 100.0
            fade_start = max(0.0, duration - 1.5)
            audio_filter = (
                f"atrim=0:{duration},asetpts=N/SR/TB,"
                f"volume={volume:.2f},afade=t=in:st=0:d=0.8,"
                f"afade=t=out:st={fade_start:.2f}:d=1.5,"
                "aformat=sample_fmts=fltp:channel_layouts=stereo")
        else:
            audio_input = ["-f", "lavfi", "-t", str(duration),
                           "-i",
                           "anullsrc=channel_layout=stereo:sample_rate=44100"]
            audio_filter = f"atrim=0:{duration}"
        tmp_out = out_path + ".gerando.mp4"
        cmd = [ffmpeg, "-y", "-v", "error",
               "-f", "concat", "-safe", "0", "-i", list_path,
               *audio_input,
               "-map", "0:v", "-map", "1:a", "-af", audio_filter,
               "-c:v", "copy",
               "-c:a", "aac", "-b:a", "96k", "-ar", "44100",
               "-movflags", "+faststart", "-t", str(duration), tmp_out]
        _run_ffmpeg(cmd, abort_cb, deadline, tmp_out=tmp_out)
        if not os.path.exists(tmp_out) \
                or os.path.getsize(tmp_out) < 10000:
            _remove_quiet(tmp_out)
            raise RuntimeError(
                "O FFmpeg não conseguiu gerar o vídeo: arquivo final "
                "vazio ou incompleto.")
        os.replace(tmp_out, out_path)
        return {"duration_seconds": duration, "segments": len(segments),
                "size_bytes": os.path.getsize(out_path)}
    finally:
        shutil.rmtree(tmp_dir, ignore_errors=True)


def _remove_quiet(path):
    try:
        os.remove(path)
    except OSError:
        pass


def rotate_video(data_dir, token, generated_path):
    """Coloca o vídeo recém-gerado como atual, guardando o anterior
    e apagando qualquer outro arquivo do painel (só atual+anterior)."""
    os.makedirs(video_dir(data_dir), exist_ok=True)
    current = video_path(data_dir, token)
    previous = previous_path(data_dir, token)
    if os.path.abspath(generated_path) != os.path.abspath(current):
        if os.path.exists(current):
            os.replace(current, previous)
        os.replace(generated_path, current)
    for name in os.listdir(video_dir(data_dir)):
        if name.startswith(token) and name not in (
                os.path.basename(current), os.path.basename(previous)):
            _remove_quiet(os.path.join(video_dir(data_dir), name))
    return current


# ---------------- Canal no XUI (criar uma vez, atualizar depois) ----------------

def _ensure_live_category(cur, name):
    cur.execute("SELECT id, category_name FROM streams_categories"
                " WHERE category_type='live'")
    for row in cur.fetchall():
        if normalize(row["category_name"]) == normalize(name):
            return row["id"], False
    if normalize(name) == normalize(DEFAULT_CATEGORY):
        order = 0  # mesma categoria dos Jogos do dia: no topo
    else:
        cur.execute("SELECT COALESCE(MAX(cat_order),0) AS mx"
                    " FROM streams_categories WHERE category_type='live'")
        order = int(cur.fetchone()["mx"] or 0) + 1
    cur.execute(
        "INSERT INTO streams_categories(category_type, category_name,"
        " parent_id, cat_order, is_adult) VALUES('live',%s,0,%s,0)",
        (name, order))
    return cur.lastrowid, True


def _sync_server_links(cur, stream_id, chosen):
    """Deixa o canal rodando nos servidores ESCOLHIDOS na tela (a
    mesma escolha do Jogos do dia): registra em streams_servers nos
    escolhidos que faltam e tira dos que saíram da escolha, sem
    duplicar canal. O canal NÃO é direct source (direct_source=0,
    sem container marcado): só fica ON DEMAND nos servidores
    escolhidos — é o on_demand do vínculo
    em streams_servers que o XUI mostra como ON DEMAND (a stream em
    si não tem esse campo). Vínculo novo nasce ON DEMAND clonando a
    linha de um canal existente naquele servidor, e vínculo que já
    existia tem o on_demand garantido em 1 a cada geração. Sem
    escolha salva, só o servidor principal. Devolve os servidores
    escolhidos resolvidos."""
    servers = resolve_servers(cur, chosen)
    if not servers:
        return servers
    cur.execute("SHOW COLUMNS FROM streams_servers")
    cols = [r["Field"] for r in cur.fetchall()
            if r["Field"] != "server_stream_id"]
    if not cols:
        return servers
    cur.execute("SELECT * FROM streams_servers WHERE stream_id=%s",
                (stream_id,))
    existing = cur.fetchall()
    wanted = {srv["id"] for srv in servers}
    have = {r.get("server_id") for r in existing}
    for row in existing:
        if row.get("server_id") not in wanted:
            cur.execute("DELETE FROM streams_servers"
                        " WHERE stream_id=%s AND server_id=%s",
                        (stream_id, row.get("server_id")))
        elif "on_demand" in cols and row.get("on_demand") != 1:
            cur.execute("UPDATE streams_servers SET on_demand=1"
                        " WHERE stream_id=%s AND server_id=%s",
                        (stream_id, row.get("server_id")))
    for srv in servers:
        if srv["id"] in have:
            continue
        cur.execute("SELECT * FROM streams_servers WHERE server_id=%s"
                    " LIMIT 1", (srv["id"],))
        base = cur.fetchone() or (existing[0] if existing else {})
        row = {c: base.get(c) for c in cols}
        row["stream_id"] = stream_id
        if "server_id" in row:
            row["server_id"] = srv["id"]
        if "on_demand" in row:
            row["on_demand"] = 1
        for col in ("pid", "monitor_pid", "aes_pid", "delay_pid",
                    "stream_started", "stream_info", "bitrate",
                    "progress_info", "cc_info"):
            if col in row:
                row[col] = None
        if "stream_status" in row:
            row["stream_status"] = 0
        if "current_source" in row:
            row["current_source"] = 0
        if "ondemand_check" in row:
            row["ondemand_check"] = 0
        cols_sql = ",".join(f"`{c}`" for c in cols)
        placeholders = ",".join(["%s"] * len(cols))
        cur.execute(f"INSERT INTO streams_servers({cols_sql})"
                    f" VALUES({placeholders})", [row[c] for c in cols])
    return servers


def upsert_channel_conn(conn, cfg, url, day=None):
    """Cria o canal de jogos no XUI ou atualiza o nosso canal já
    existente (marcador em notes). Nunca toca em canal sem o
    marcador. Devolve {channel_id, created, category, bouquet}."""
    day = day or datetime.now(TZ).date()
    bouquet = (cfg.get("bouquet") or "").strip()
    if not bouquet:
        raise ValueError("Escolha o buquê onde o canal de jogos vai entrar.")
    with conn.cursor() as cur:
        cur.execute("SELECT id, bouquet_channels FROM bouquets"
                    " WHERE bouquet_name=%s", (bouquet,))
        bq = cur.fetchone()
        if not bq:
            raise ValueError(f"Buquê não encontrado: {bouquet}")
        cat_id, _created_cat = _ensure_live_category(
            cur, cfg.get("category") or DEFAULT_CATEGORY)
        cur.execute("SHOW COLUMNS FROM streams")
        stream_cols = {r["Field"] for r in cur.fetchall()}
        cur.execute("SELECT id, notes FROM streams WHERE type=1"
                    " AND notes LIKE %s ORDER BY id", (MARKER + "%",))
        cfg_id = clean_config(cfg)["id"]
        own_prefix = f"{MARKER}:{cfg_id}:"
        # Canal desta configuração: marcador com o id dela. A
        # configuração principal também reconhece o marcador antigo
        # (sem id, só a data), de antes dos vários canais.
        marked = [r["id"] for r in cur.fetchall()
                  if str(r.get("notes") or "").startswith(own_prefix)
                  or (cfg_id == "principal" and re.match(
                      rf"^{MARKER}:\d{{4}}-\d{{2}}-\d{{2}}",
                      str(r.get("notes") or "")))]
        channel_id = None
        if cfg.get("channel_id") in marked:
            channel_id = cfg["channel_id"]
        elif marked:
            channel_id = marked[0]
        # Duplicados nossos de uma geração antiga com defeito saem,
        # para ficar um canal só. Canal sem marcador nunca é tocado.
        for extra_id in marked:
            if extra_id != channel_id:
                cur.execute("DELETE FROM streams_servers WHERE stream_id=%s",
                            (extra_id,))
                cur.execute("DELETE FROM streams WHERE id=%s AND notes LIKE %s",
                            (extra_id, MARKER + "%"))
        values = {
            "type": 1,
            "category_id": f"[{cat_id}]",
            "stream_display_name": cfg.get("channel_name") or DEFAULT_NAME,
            "stream_source": json.dumps([url]),
            "stream_icon": default_cover_url(),
            "notes": f"{MARKER}:{cfg_id}:{day.isoformat()}",
            # Sem direct e sem container: só ON DEMAND no servidor
            # escolhido (pedido do Alan). Canal nosso já existente
            # com direct marcado é corrigido aqui na atualização.
            "direct_source": 0,
            "target_container": "",
        }
        values = {k: v for k, v in values.items() if k in stream_cols}
        created = channel_id is None
        if created:
            if "order" in stream_cols:
                cur.execute("SELECT COALESCE(MAX(`order`),0) AS mx"
                            " FROM streams WHERE type=1")
                values["order"] = int(cur.fetchone()["mx"] or 0) + 1
            if "added" in stream_cols:
                values["added"] = int(time.time())
            cols = list(values)
            cols_sql = ",".join(f"`{c}`" for c in cols)
            placeholders = ",".join(["%s"] * len(cols))
            cur.execute(f"INSERT INTO streams({cols_sql})"
                        f" VALUES({placeholders})",
                        [values[c] for c in cols])
            channel_id = cur.lastrowid
        else:
            assignments = ",".join(f"`{c}`=%s" for c in values)
            cur.execute(f"UPDATE streams SET {assignments}"
                        " WHERE id=%s AND notes LIKE %s",
                        [*values.values(), channel_id, MARKER + "%"])
        # Servidores escolhidos na tela: vale na criação e em toda
        # atualização — mudar a escolha muda os vínculos do mesmo
        # canal, sem duplicar.
        servers = _sync_server_links(cur, channel_id, cfg.get("servers"))
        # Buquê: entra uma vez só, no fim da lista.
        try:
            current = json.loads(bq["bouquet_channels"] or "[]")
        except Exception:
            current = []
        have = {int(v) for v in current if str(v).isdigit()}
        # Tira duplicados nossos removidos acima do buquê.
        current = [v for v in current
                   if not (str(v).isdigit() and int(v) in marked
                           and int(v) != channel_id)]
        if channel_id not in have:
            current.append(channel_id)
        cur.execute("UPDATE bouquets SET bouquet_channels=%s WHERE id=%s",
                    (json.dumps(current), bq["id"]))
    conn.commit()
    return {"channel_id": channel_id, "created": created,
            "category": cfg.get("category") or DEFAULT_CATEGORY,
            "bouquet": bouquet, "servers": servers}


def upsert_channel(target, cfg, url, day=None):
    from .xui import connect
    conn = connect(target.cfg, target.password)
    try:
        return upsert_channel_conn(conn, cfg, url, day=day)
    except Exception:
        try:
            conn.rollback()
        except Exception:
            pass
        raise
    finally:
        conn.close()
