"""Ferramenta Jogos do dia.

Os jogos vêm 100% da API de jogos (app/fut_api.py, token no admin
em Integrações) — decisão do Alan em 2026-12-12, depois de o EPG
capturar reprise (VT) com título limpo: EPG não é mais fonte desta
ferramenta nem do Canal de jogos. A ferramenta EPG de inserir guia
nos canais é outra coisa e continua intacta.

A API traz o jogo de hoje (America/Sao_Paulo), o campeonato e o
canal brasileiro de transmissão; aqui o broadcast casa com o canal
ao vivo correspondente do XUI do cliente (número manda: ESPN 4 só
casa ESPN 4). Aplicar cria CÓPIAS dos canais originais numa
categoria própria, com o nome do jogo. Os originais nunca são
renomeados nem alterados. As cópias levam um marcador em
streams.notes, então rodar de novo (ou limpar) apaga só as cópias
anteriores, sem tocar em canais reais.
"""
import json
import re
import time
from datetime import datetime
from zoneinfo import ZoneInfo

from .. import config
from .normalize import normalize

TZ = ZoneInfo("America/Sao_Paulo")
CATEGORY_NAME = "⚽ JOGOS DO DIA"
MARKER = "ALPSYNC_JOGOS_DO_DIA"
DEFAULT_COVER_PATH = "/static/capa-jogos-do-dia.png?v=20261212-capa-branca"


def default_cover_url():
    """URL pública da capa padrão, baixável pelo player sem login."""
    return f"{config.PUBLIC_BASE_URL}{DEFAULT_COVER_PATH}"

# Esportes do seletor da tela. Futebol é o foco e vem marcado.
SPORTS = [
    ("futebol", "Futebol"), ("ufc", "UFC"), ("corrida", "Corrida"),
    ("volei", "Vôlei"), ("basquete", "Basquete"), ("tenis", "Tênis"),
    ("outros", "Outros"),
]
SPORT_LABELS = dict(SPORTS)
DEFAULT_SPORTS = ["futebol"]

# Ligas/campeonatos do filtro (vale para o futebol). O Alan pode
# desmarcar o que não interessa (jogo do outro lado do mundo) e
# aqueles jogos não viram canal nem entram no vídeo do Canal de
# jogos. Padrão: tudo marcado, comportamento de quem já usa.
# Ordem de exibição pedida pelo Alan: campeonatos brasileiros
# primeiro (Brasileirão, Copa do Brasil e estaduais), depois os
# da Conmebol (Libertadores e Sul-Americana), depois os outros
# das principais para as menos principais, com Outros por último.
# Só a ordem muda — as chaves salvas na configuração são as mesmas.
LEAGUES = [
    ("brasileirao-a", "Brasileirão Série A"),
    ("brasileirao-b", "Brasileirão Série B"),
    ("brasileirao-c", "Brasileirão Série C"),
    ("copa-do-brasil", "Copa do Brasil"),
    ("carioca", "Carioca"),
    ("paulista", "Paulista"),
    ("mineiro", "Mineiro"),
    ("gaucho", "Gaúcho"),
    ("paranaense", "Paranaense"),
    ("baiano", "Baiano"),
    ("pernambucano", "Pernambucano"),
    ("cearense", "Cearense"),
    ("goiano", "Goiano"),
    ("outros-estaduais", "Outros estaduais/regionais"),
    ("libertadores", "Libertadores"),
    ("sul-americana", "Sul-Americana"),
    ("champions", "Champions League"),
    ("europa-league", "Europa/Conference League"),
    ("premier-league", "Premier League"),
    ("la-liga", "La Liga"),
    ("serie-a-italia", "Serie A (Itália)"),
    ("bundesliga", "Bundesliga"),
    ("ligue-1", "Ligue 1"),
    ("selecoes", "Seleções/Copa do Mundo"),
    ("amistosos", "Amistosos"),
    ("outros", "Outros"),
]
LEAGUE_LABELS = dict(LEAGUES)
DEFAULT_LEAGUES = [key for key, _ in LEAGUES]

# Detecção pelo nome da competição (API) normalizado,
# na ordem: o primeiro padrão que casar vence. Título ambíguo ou sem
# campeonato cai em "outros" — nunca chutar liga errada (ex.: "Serie
# A" sozinho pode ser Brasil ou Itália, então não casa com nenhuma).
_LEAGUE_PATTERNS = [
    ("sul-americana", r"sul ?americana|conmebol sul"),
    ("libertadores", r"libertadores"),
    ("copa-do-brasil", r"copa( \w+){0,2} do brasil|supercopa do brasil|"
                       r"supercopa rei"),
    ("brasileirao-b", r"(brasileirao|campeonato brasileiro) serie b|"
                      r"serie b do (brasileirao|campeonato brasileiro)|"
                      r"brasileirao b\b"),
    ("brasileirao-c", r"(brasileirao|campeonato brasileiro) serie [cd]|"
                      r"serie [cd] do (brasileirao|campeonato brasileiro)|"
                      r"brasileirao [cd]\b"),
    ("brasileirao-a", r"brasileirao|campeonato brasileiro"),
    ("carioca", r"\bcarioca\b|campeonato do rio"),
    ("paulista", r"paulistao|campeonato paulista"),
    ("mineiro", r"campeonato mineiro|\bmineiro\b"),
    ("gaucho", r"gauchao|campeonato gaucho"),
    ("paranaense", r"campeonato paranaense|\bparanaense\b"),
    ("baiano", r"baianao|campeonato baiano"),
    ("pernambucano", r"campeonato pernambucano|\bpernambucano\b"),
    ("cearense", r"campeonato cearense|\bcearense\b"),
    ("goiano", r"campeonato goiano|\bgoiano\b"),
    ("outros-estaduais",
     r"campeonato (catarinense|paraense|potiguar|alagoano|sergipano|"
     r"maranhense|piauiense|amazonense|brasiliense|capixaba|"
     r"matogrossense|sul matogrossense|rondoniense|acreano|"
     r"amapaense|roraimense|tocantinense|paraibano)|"
     r"candanga\w*|copa do nordeste|copa verde|copa paulista|"
     r"estadual"),
    ("champions", r"champions league|liga dos campeoes|uefa champions"),
    ("europa-league", r"europa league|liga europa|conference league|"
                      r"liga conferencia"),
    ("premier-league", r"premier league|campeonato ingles|"
                       r"english premier"),
    ("la-liga", r"\bla ?liga\b|campeonato espanhol"),
    ("serie-a-italia", r"serie a italiana|campeonato italiano|"
                       r"italian serie a|serie a tim|\bcalcio\b"),
    ("bundesliga", r"bundesliga|campeonato alemao|german bundesliga"),
    ("ligue-1", r"ligue 1|campeonato frances|french ligue"),
    ("selecoes", r"copa do mundo|eliminatorias|copa america|eurocopa|"
                 r"liga das nacoes|data fifa|selecao brasileira|"
                 r"mundial sub ?\d+|copa do mundo sub"),
    ("amistosos", r"amistoso"),
]
_LEAGUE_RES = [(key, re.compile(p)) for key, p in _LEAGUE_PATTERNS]


def classify_league(title, description=""):
    """Liga/campeonato pelo nome da competição da API (ex.:
    "Campeonato Inglês", "Brasileirão Série A", "Libertadores").
    Sem nome reconhecido, devolve "outros" — o jogo continua
    entrando se "Outros" estiver marcado, sem inventar liga."""
    norm = normalize(f"{title or ''} {description or ''}")
    for key, pattern in _LEAGUE_RES:
        if pattern.search(norm):
            return key
    return "outros"


def clean_leagues(leagues):
    """Valida a seleção de ligas. None (configuração antiga/sem
    escolha) = todas marcadas, mantendo o comportamento atual.
    Lista informada vale como está (só chaves válidas, sem repetir),
    inclusive vazia — quem chama decide se exige ao menos uma."""
    if leagues is None:
        return list(DEFAULT_LEAGUES)
    out = []
    for key in leagues if isinstance(leagues, (list, tuple)) else []:
        if key in LEAGUE_LABELS and key not in out:
            out.append(key)
    return out


# Esportes que a API de jogos cobre (ver app/fut_api.py). Vôlei,
# tênis e "outros" continuam no seletor por compatibilidade da
# configuração salva, mas a API não os cobre: voltam vazios com
# aviso, sem voltar para o EPG (decisão do Alan, 2026-12-12).
API_SPORTS = {"futebol", "ufc", "basquete", "corrida"}


def clean_sports(sports):
    """Valida a seleção de esportes; vazia/inválida cai no padrão
    (só futebol). None significa todos (uso interno/teste)."""
    if sports is None:
        return [s for s, _ in SPORTS]
    out = [s for s in sports if s in SPORT_LABELS]
    return out or list(DEFAULT_SPORTS)


def clean_server_ids(value):
    """Valida a seleção de servidores salva/informada: lista de ids
    inteiros positivos, sem repetir, na ordem informada. Qualquer
    outra coisa vira lista vazia (= usar o servidor principal)."""
    out = []
    if isinstance(value, (list, tuple)):
        for v in value:
            try:
                sid = int(v)
            except (TypeError, ValueError):
                continue
            if sid > 0 and sid not in out:
                out.append(sid)
    return out


def _server_rows(cur):
    cur.execute("SELECT id, server_name, is_main, enabled FROM servers"
                " ORDER BY is_main DESC, id")
    return [{"id": int(r["id"]), "name": r["server_name"] or f"Servidor {r['id']}",
             "is_main": bool(r["is_main"]),
             "enabled": bool(r["enabled"]) if r["enabled"] is not None else True}
            for r in cur.fetchall()]


def jogos_servers(target):
    """Servidores registrados no XUI conectado (principal e
    balanceamentos), para o seletor da tela. Somente leitura."""
    conn = target._conn()
    try:
        with conn.cursor() as cur:
            return _server_rows(cur)
    finally:
        target._release(conn)


def _resolve_servers(cur, chosen):
    """Servidores onde as cópias vão rodar: os escolhidos que ainda
    existem no XUI; sem escolha (configuração antiga) ou nenhum
    válido, o servidor principal (ou o primeiro, se não houver
    principal marcado)."""
    rows = _server_rows(cur)
    if not rows:
        return []
    by_id = {r["id"]: r for r in rows}
    picked = [by_id[sid] for sid in clean_server_ids(chosen) if sid in by_id]
    if picked:
        return picked
    main = next((r for r in rows if r["is_main"]), rows[0])
    return [main]


# Nome público para reaproveitar a mesma regra no Canal de jogos.
resolve_servers = _resolve_servers


def _quality_rank(name):
    """Prefere FHD/HD para a cópia do jogo (qualidade com
    compatibilidade); 4K só quando não há variante menor, SD por último."""
    n = normalize(name)
    if "fhd" in n or "fullhd" in n:
        return 4
    if re.search(r"\bhd\b", n):
        return 3
    if "4k" in n or "uhd" in n:
        return 2
    if re.search(r"\bsd\b", n):
        return 0
    return 1


# ---------------- casamento broadcast (API) -> canal do XUI ----------------
# O número manda: ESPN 4 só casa ESPN 4, Premiere 4 só Premiere 4,
# SporTV 3 só SporTV 3. As únicas equivalências sem número são as
# consagradas no Brasil (ESPN = ESPN 1, SporTV = SporTV 1) e a Globo
# genérica, que só casa a Globo genérica/SP — nunca uma regional
# errada. Streaming só entra se existir canal correspondente no XUI.
_CHANNEL_ALIASES = {
    "cazetv": "caze", "caze tv": "caze", "caze": "caze",
    "sport tv": "sportv", "sportv": "sportv",
    "sportynet": "sportynet", "sporty net": "sportynet",
    "nsports": "n sports", "n sports": "n sports",
    "bandsports": "bandsports", "band sports": "bandsports",
    "tv globo": "globo", "rede globo": "globo", "globo": "globo",
    "ge globo": "ge tv", "ge": "ge tv", "ge tv": "ge tv",
    "disney": "disney plus", "disney plus": "disney plus",
    "paramount": "paramount plus",
    "paramount plus": "paramount plus",
    "amazon prime": "prime video", "prime video": "prime video",
    "apple tv plus": "apple tv", "apple tv": "apple tv",
    "rede band": "band", "band": "band",
    "goat": "goat", "canal goat": "goat",
    "xsports": "xsports", "x sports": "xsports",
    "premiere fc": "premiere fc",
    "premiere clubes": "premiere clubes",
    "ufc fight pass": "ufc fight pass",
    "combate": "combate",
    "tnt sports": "tnt sports", "tnt": "tnt",
    "dazn": "dazn", "youtube": "youtube",
    "onefootball": "onefootball", "one football": "onefootball",
    "record": "record", "rede record": "record",
    "sbt": "sbt", "space": "space",
    "fox sports": "fox sports",
    "nosso futebol": "nosso futebol",
    "nosso futebol plus": "nosso futebol plus",
}
# Canais que nunca são o canal do jogo, mesmo parecendo pelo nome.
_EXCLUDE_CHANNEL = (
    "globo news", "globonews", "globoplay", "record news",
    "sbt news", "band news", "paramount network", "radio",
    "novelas", "24h", "sportv news", "premiere clubes",
    "universal premiere",
)
_QUALITY_TOKENS = {"hd", "sd", "fhd", "fullhd", "uhd", "4k", "8k",
                   "hdtv", "720p", "1080p", "2160p", "hevc", "h265",
                   "h264", "leg", "legendado"}


def canonical_channel_key(name):
    """Chave canônica de canal para casar broadcast da API com o
    canal cadastrado no XUI: sem qualidade (HD/FHD/4K), sem
    marcador entre colchetes e com apelidos consagrados. O número
    do canal é preservado — ele é a identidade (ESPN 4 != ESPN)."""
    text = re.sub(r"\[[^\]]*\]|\([^)]*\)", " ", str(name or ""))
    tokens = [t for t in normalize(text).split()
              if t not in _QUALITY_TOKENS]
    # "ESPN4" grudado / "PREMIERE4": separa o número do nome.
    split_tokens = []
    for tok in tokens:
        match = re.match(r"^([a-z]{3,})(\d{1,2})$", tok)
        if match:
            split_tokens.extend(match.groups())
        else:
            split_tokens.append(tok)
    key = " ".join(split_tokens).strip()
    if key in _CHANNEL_ALIASES:
        return _CHANNEL_ALIASES[key]
    # Com número: apelido da base + número ("sport tv 3" -> sportv 3).
    match = re.match(r"^(.*\D)\s+(\d{1,2})$", key)
    if match and match.group(1).strip() in _CHANNEL_ALIASES:
        return f"{_CHANNEL_ALIASES[match.group(1).strip()]} {match.group(2)}"
    return key


def _channel_candidates(channels, broadcast):
    """Canais do XUI que podem ser o broadcast informado, do melhor
    para o pior. Lista vazia = sem canal correspondente."""
    wanted = canonical_channel_key(broadcast)
    if not wanted:
        return []
    # Chaves aceitas além da exata (equivalências sem número).
    accepted = {wanted}
    if wanted == "espn":
        accepted.add("espn 1")
    elif wanted == "espn 1":
        accepted.add("espn")
    elif wanted == "sportv":
        accepted.add("sportv 1")
    elif wanted == "sportv 1":
        accepted.add("sportv")
    elif wanted == "globo":
        # Globo genérica: só a genérica ou a de São Paulo.
        accepted.add("globo sp")
    scored = []
    for ch in channels:
        nname = normalize(ch.get("name"))
        # Premiere Clubes é canal de reprise: nunca é o Premiere do
        # jogo, nem quando o broadcast é só "Premiere".
        if any(x in nname for x in _EXCLUDE_CHANNEL):
            if not (wanted == "premiere clubes"
                    and "premiere clubes" in nname):
                continue
        key = canonical_channel_key(ch.get("name"))
        if key not in accepted:
            continue
        score = _quality_rank(ch.get("name")) * 100
        if key == wanted:
            score += 40
        if wanted == "globo" and key == "globo sp":
            score += 30
        if "[p]" in str(ch.get("name") or "").lower():
            score -= 5
        scored.append((score, ch))
    scored.sort(key=lambda item: -item[0])
    return [ch for _score, ch in scored]


# Preferência de broadcast para a cópia: TV numerada/aberta antes de
# streaming, mantendo a ordem da API dentro do mesmo nível.
def _broadcast_rank(name):
    key = canonical_channel_key(name)
    if re.match(r"^(premiere|espn|sportv|combate|tnt sports|"
                r"bandsports|fox sports|dazn)( \d{1,2})?$", key):
        return 0
    if key in ("globo", "band", "record", "sbt") or \
            key.startswith("globo "):
        return 1
    if key in ("caze", "goat", "xsports", "sportynet", "n sports",
               "ge tv", "space", "premiere clubes", "premiere fc",
               "nosso futebol", "nosso futebol plus",
               "ufc fight pass"):
        return 2
    return 3  # streaming e demais


def match_broadcast_channel(channels, broadcasts):
    """Melhor (broadcast, canal do XUI) para um jogo, ou (None, None)
    se nenhum broadcast casar com canal do XUI."""
    ordered = sorted(enumerate(broadcasts or []),
                     key=lambda item: (_broadcast_rank(item[1]),
                                       item[0]))
    for _idx, broadcast in ordered:
        candidates = _channel_candidates(channels, broadcast)
        if candidates:
            return broadcast, candidates[0]
    return None, None


def jogos_preview(target, day=None, sports=None, server_ids=None,
                  leagues=None, api_games=None, api_fetcher=None):
    """Prévia somente leitura dos jogos de hoje, 100% pela API de
    jogos (app/fut_api.py) — sem EPG do XUI e sem grade externa.

    Devolve todos os jogos com transmissão conhecida dos esportes
    selecionados (filtro de ligas aplicado ao futebol). Cada jogo
    traz o canal de transmissão da API e, quando existe canal
    correspondente no XUI, channel_id/channel_name do XUI e
    mappable=True (é esse que vira cópia na categoria). Jogo sem
    canal no XUI continua na lista para o Canal de jogos exibir
    onde passa, marcado mappable=False.

    api_games/api_fetcher são injetáveis para teste. Falha da API
    sem cache levanta FutApiError antes de qualquer escrita.
    """
    selected = clean_sports(sports)
    selected_leagues = clean_leagues(leagues)
    day = day or datetime.now(TZ).date()

    if api_games is not None:
        api_result = {"games": list(api_games), "stale": False,
                      "fetched_at": None,
                      "unsupported": [s for s in selected
                                      if s not in API_SPORTS],
                      "errors": {}, "counts": {}}
    else:
        from .. import fut_api
        api_result = fut_api.games_for_day(
            day, selected, fetcher=api_fetcher)

    conn = target._conn()
    try:
        with conn.cursor() as cur:
            servers = _server_rows(cur)
            selected_servers = _resolve_servers(cur, server_ids)
            cur.execute(
                "SELECT s.id, s.stream_display_name AS name,"
                " s.stream_icon AS icon, c.category_name AS category"
                " FROM streams s LEFT JOIN streams_categories c"
                " ON c.id=CAST(REPLACE(REPLACE(s.category_id,'[',''),']','')"
                " AS UNSIGNED)"
                " WHERE s.type=1 ORDER BY s.stream_display_name")
            channels = cur.fetchall()
            cur.execute("SELECT COUNT(*) AS n FROM streams WHERE type=1"
                        " AND notes LIKE %s", (MARKER + ":%",))
            existing = cur.fetchone()["n"]
    finally:
        target._release(conn)

    out_games = []
    matched_channel_ids = set()
    for game in api_result["games"]:
        sport = game.get("sport")
        if sport not in selected:
            continue
        league = (classify_league(game.get("competition") or "")
                  if sport == "futebol" else None)
        if league is not None and league not in selected_leagues:
            continue
        broadcasts = list(game.get("broadcasts") or [])
        broadcast, channel = match_broadcast_channel(
            channels, broadcasts)
        display_broadcast = broadcast or (
            sorted(broadcasts,
                   key=lambda b: _broadcast_rank(b))[0]
            if broadcasts else "")
        if channel is not None:
            matched_channel_ids.add(channel["id"])
        out_games.append({
            "time": game.get("time") or datetime.fromtimestamp(
                game["start"], TZ).strftime("%H:%M"),
            "start": game["start"],
            "end": game.get("end") or game["start"] + 2 * 3600,
            "title": game["title"],
            "display_name": f"{game.get('time') or ''} - "
                            f"{game['title']}".strip(" -"),
            "channel_id": channel["id"] if channel else None,
            "channel_name": display_broadcast,
            "xui_channel_name": channel["name"] if channel else "",
            "category": (channel.get("category") or "")
                        if channel else "",
            "icon": (channel.get("icon") or "") if channel else "",
            "mappable": channel is not None,
            "broadcasts": broadcasts,
            "competition": game.get("competition") or "",
            "status": game.get("status") or "",
            "featured": bool(game.get("featured")),
            "source": "api_fut",
            "source_label": "API de jogos",
            "sport": sport,
            "sport_label": SPORT_LABELS.get(sport, sport),
            "league": league,
            "league_label": LEAGUE_LABELS.get(league, ""),
        })
    out_games.sort(key=lambda g: (g["start"], g["title"].lower()))
    by_sport, by_league = {}, {}
    for g in out_games:
        by_sport[g["sport"]] = by_sport.get(g["sport"], 0) + 1
        if g["league"]:
            by_league[g["league"]] = by_league.get(g["league"], 0) + 1
    mappable = [g for g in out_games if g["mappable"]]
    unsupported = [s for s in selected if s not in API_SPORTS]
    note = ("Fonte: API de jogos (API Fut) — jogos de hoje com "
            "transmissão conhecida. A categoria copia só os jogos "
            "com canal correspondente no seu XUI.")
    if api_result.get("stale"):
        note += (" A API não respondeu agora; usando a última "
                 "resposta boa guardada.")
    if unsupported:
        labels = ", ".join(SPORT_LABELS[s] for s in unsupported)
        note += (f" A API não cobre {labels}: esses esportes não "
                 "trazem jogos.")
    if api_result.get("errors"):
        failed = ", ".join(
            SPORT_LABELS.get(s, s) for s in api_result["errors"])
        note += f" Não foi possível consultar agora: {failed}."
    return {
        "date": day.isoformat(),
        "category_name": CATEGORY_NAME,
        "sports": selected,
        "games_by_sport": by_sport,
        "leagues": selected_leagues,
        "league_options": [{"key": k, "label": v} for k, v in LEAGUES],
        "games_by_league": by_league,
        "sports_channels": len(matched_channel_ids),
        "total_channels": len(channels),
        "existing_copies": existing,
        "api_games": len(out_games),
        "mappable_games": len(mappable),
        "unmapped_games": len(out_games) - len(mappable),
        "unsupported_sports": unsupported,
        "api_stale": bool(api_result.get("stale")),
        "api_errors": api_result.get("errors") or {},
        "servers": servers,
        "selected_servers": selected_servers,
        "games": out_games,
        "note": note,
    }


def _remove_copies(cur):
    """Apaga só as cópias marcadas da ferramenta: tira os ids de todos
    os buquês, apaga o vínculo com servidor e os streams. Devolve
    quantas cópias foram removidas."""
    cur.execute("SELECT id FROM streams WHERE type=1 AND notes LIKE %s",
                (MARKER + ":%",))
    ids = [r["id"] for r in cur.fetchall()]
    if not ids:
        return 0
    idset = set(ids)
    cur.execute("SELECT id, bouquet_channels FROM bouquets")
    for b in cur.fetchall():
        try:
            current = json.loads(b["bouquet_channels"] or "[]")
        except Exception:
            current = []
        kept = [v for v in current
                if not (str(v).isdigit() and int(v) in idset)]
        if len(kept) != len(current):
            cur.execute("UPDATE bouquets SET bouquet_channels=%s WHERE id=%s",
                        (json.dumps(kept), b["id"]))
    for i in range(0, len(ids), 1000):
        chunk = ids[i:i + 1000]
        ph = ",".join(["%s"] * len(chunk))
        cur.execute(f"DELETE FROM streams_servers WHERE stream_id IN ({ph})", chunk)
        cur.execute(f"DELETE FROM streams WHERE id IN ({ph})", chunk)
    return len(ids)


def jogos_clear(target):
    """Remove os jogos criados pela ferramenta (só as cópias marcadas)."""
    from .xui import connect
    conn = connect(target.cfg, target.password)
    try:
        with conn.cursor() as cur:
            removed = _remove_copies(cur)
        conn.commit()
        return {"removed": removed, "category_name": CATEGORY_NAME}
    except Exception:
        try:
            conn.rollback()
        except Exception:
            pass
        raise
    finally:
        conn.close()


def jogos_apply(target, bouquet, cover_url="", limit=None, sports=None,
                allow_empty=False, server_ids=None, leagues=None,
                api_games=None, api_fetcher=None):
    """Cria a categoria de jogos do dia com cópias renomeadas dos canais
    originais e coloca as cópias no buquê escolhido. As cópias são
    registradas nos servidores escolhidos (principal e/ou
    balanceamentos); sem escolha válida, no servidor principal. Rodar
    de novo apaga só as cópias anteriores e recria a lista do dia. Tudo
    numa transação: se falhar no meio, desfaz tudo.

    allow_empty é usado pelo automático diário: se hoje não houver
    jogo com canal correspondente no XUI, as cópias de ontem são
    removidas e a categoria fica vazia, em vez de manter uma lista
    vencida. Falha da API sem cache levanta erro na prévia, antes de
    qualquer escrita: as cópias existentes ficam como estão."""
    preview = jogos_preview(target, sports=sports, server_ids=server_ids,
                            leagues=leagues, api_games=api_games,
                            api_fetcher=api_fetcher)
    # Só jogo com canal correspondente no XUI vira cópia.
    games = [g for g in preview["games"]
             if g.get("mappable", g.get("channel_id") is not None)]
    if limit:
        games = games[:max(0, int(limit))]
    if not games and not allow_empty:
        raise ValueError(
            "Nenhum jogo de hoje na API com canal correspondente "
            "no seu XUI para os esportes selecionados.")
    from .xui import connect
    conn = connect(target.cfg, target.password)
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT id, bouquet_name, bouquet_channels FROM bouquets"
                        " WHERE bouquet_name=%s", (bouquet,))
            bq = cur.fetchone()
            if not bq:
                raise ValueError(f"Buquê não encontrado: {bouquet}")
            chosen_servers = _resolve_servers(cur, server_ids)
            removed = _remove_copies(cur)
            cur.execute("SELECT id, cat_order FROM streams_categories"
                        " WHERE category_type='live' AND category_name=%s"
                        " ORDER BY cat_order, id LIMIT 1", (CATEGORY_NAME,))
            cat = cur.fetchone()
            if cat:
                cat_id = cat["id"]
                category_created = False
            else:
                # cat_order 0: a categoria nasce no topo das categorias
                # de canais (a base atual começa em 1).
                cur.execute(
                    "INSERT INTO streams_categories(category_type, category_name,"
                    " parent_id, cat_order, is_adult) VALUES('live',%s,0,0,0)",
                    (CATEGORY_NAME,))
                cat_id = cur.lastrowid
                category_created = True
            cur.execute("SHOW COLUMNS FROM streams")
            stream_cols = [r["Field"] for r in cur.fetchall()
                           if r["Field"] not in ("id", "updated")]
            cur.execute("SHOW COLUMNS FROM streams_servers")
            server_cols = [r["Field"] for r in cur.fetchall()
                           if r["Field"] != "server_stream_id"]
            cur.execute("SELECT COALESCE(MAX(`order`),0) AS mx FROM streams WHERE type=1")
            next_order = int(cur.fetchone()["mx"] or 0) + 1
            now = int(time.time())
            created = []
            for idx, game in enumerate(games):
                cur.execute("SELECT * FROM streams WHERE id=%s AND type=1",
                            (game["channel_id"],))
                orig = cur.fetchone()
                if not orig:
                    continue
                row = {c: orig.get(c) for c in stream_cols}
                row["type"] = 1
                row["category_id"] = f"[{cat_id}]"
                row["stream_display_name"] = game["display_name"]
                # Capa: link customizado quando preenchido; campo vazio
                # usa a capa padrão do sistema (não a do canal original).
                row["stream_icon"] = ((cover_url or "").strip()
                                      or default_cover_url())
                row["notes"] = (f"{MARKER}:{preview['date']}:"
                                f"orig={orig['id']}:start={game['start']}")
                row["order"] = next_order + idx
                row["added"] = now
                # Cópia sem direct: só ON DEMAND no servidor
                # escolhido, mesmo se o original tiver direct.
                if "direct_source" in row:
                    row["direct_source"] = 0
                if "target_container" in row:
                    row["target_container"] = ""
                row["custom_sid"] = None
                row["uuid"] = None
                cols_sql = ",".join(f"`{c}`" for c in stream_cols)
                ph = ",".join(["%s"] * len(stream_cols))
                cur.execute(f"INSERT INTO streams({cols_sql}) VALUES({ph})",
                            [row[c] for c in stream_cols])
                new_id = cur.lastrowid
                # Vínculo com servidor: todo canal ao vivo tem uma linha
                # em streams_servers. A cópia é registrada nos servidores
                # ESCOLHIDOS na tela (principal e/ou balanceamentos), não
                # mais só nos do canal original — é o cliente quem decide
                # em qual máquina o jogo roda. A linha clona a do original
                # (a do mesmo servidor, se houver) com o estado de
                # execução zerado, e nasce ON DEMAND sempre (mesmo se o
                # original não for): é assim que o XUI mostra ON DEMAND e
                # o canal starta no clique do cliente; sem isso a cópia
                # fica STOPPED.
                cur.execute("SELECT * FROM streams_servers WHERE stream_id=%s",
                            (orig["id"],))
                orig_rows = cur.fetchall()
                for srv_info in chosen_servers:
                    base = next((r for r in orig_rows
                                 if r.get("server_id") == srv_info["id"]),
                                orig_rows[0] if orig_rows else {})
                    srow = {c: base.get(c) for c in server_cols}
                    srow["stream_id"] = new_id
                    if "server_id" in srow:
                        srow["server_id"] = srv_info["id"]
                    if "on_demand" in srow:
                        srow["on_demand"] = 1
                    for c in ("pid", "monitor_pid", "aes_pid", "delay_pid",
                              "stream_started", "stream_info", "bitrate",
                              "progress_info", "cc_info"):
                        if c in srow:
                            srow[c] = None
                    if "stream_status" in srow:
                        srow["stream_status"] = 0
                    if "current_source" in srow:
                        srow["current_source"] = 0
                    if "ondemand_check" in srow:
                        srow["ondemand_check"] = 0
                    cols_sql = ",".join(f"`{c}`" for c in server_cols)
                    ph = ",".join(["%s"] * len(server_cols))
                    cur.execute(f"INSERT INTO streams_servers({cols_sql}) VALUES({ph})",
                                [srow[c] for c in server_cols])
                created.append({**game, "copy_id": new_id})
            # Buquê escolhido: acrescenta as cópias no fim da lista.
            cur.execute("SELECT bouquet_channels FROM bouquets WHERE id=%s",
                        (bq["id"],))
            try:
                current = json.loads(cur.fetchone()["bouquet_channels"] or "[]")
            except Exception:
                current = []
            have = {int(v) for v in current if str(v).isdigit()}
            added = 0
            for g in created:
                if g["copy_id"] not in have:
                    current.append(g["copy_id"])
                    have.add(g["copy_id"])
                    added += 1
            cur.execute("UPDATE bouquets SET bouquet_channels=%s WHERE id=%s",
                        (json.dumps(current), bq["id"]))
        conn.commit()
        return {"created": len(created), "removed_previous": removed,
                "category_name": CATEGORY_NAME, "category_id": cat_id,
                "category_created": category_created,
                "bouquet": bouquet, "bouquet_added": added,
                "servers": chosen_servers,
                "sports": preview["sports"],
                "leagues": preview.get("leagues", clean_leagues(leagues)),
                "date": preview["date"], "games": created}
    except Exception:
        try:
            conn.rollback()
        except Exception:
            pass
        raise
    finally:
        conn.close()
