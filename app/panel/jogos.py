"""Ferramenta Jogos do dia.

Usa SOMENTE a programação que já está no SQL do XUI (epg_data). Os
canais de esporte são reconhecidos por categoria e por padrões de nome;
os jogos são detectados nos títulos da programação de hoje
(America/Sao_Paulo), principalmente confrontos "Time x Time" e eventos
esportivos ao vivo. Reprises (VT) e programas de estúdio ficam fora.

Aplicar cria CÓPIAS dos canais originais numa categoria própria, com o
nome do jogo. Os originais nunca são renomeados nem alterados. As
cópias levam um marcador em streams.notes, então rodar de novo (ou
limpar) apaga só as cópias anteriores, sem tocar em canais reais.
"""
import json
import re
import time
from datetime import datetime, time as dtime, timedelta
from zoneinfo import ZoneInfo

from .normalize import normalize, normalize_epg_name

TZ = ZoneInfo("America/Sao_Paulo")
CATEGORY_NAME = "⚽ JOGOS DO DIA"
MARKER = "ALPSYNC_JOGOS_DO_DIA"

# Esportes do seletor da tela. Futebol é o foco e vem marcado.
SPORTS = [
    ("futebol", "Futebol"), ("ufc", "UFC"), ("corrida", "Corrida"),
    ("volei", "Vôlei"), ("basquete", "Basquete"), ("tenis", "Tênis"),
    ("outros", "Outros"),
]
SPORT_LABELS = dict(SPORTS)
DEFAULT_SPORTS = ["futebol"]

# Categorias cujos canais são de esporte (ou passam jogo).
SPORT_CATEGORIES = {
    "canais esportes", "canais espn", "canais sportv", "canais premiere",
    "canais esportes pay per view", "canais caze tv", "canais sporty net",
    "canais dazn apple", "canais ufc", "canais prime videos",
    "canais eventos e novidades",
}
# Canais abertos/gerais que passam jogo: entram só pelo nome do canal,
# e o jogo ainda precisa aparecer no título do EPG.
OPEN_CATEGORIES = {
    "canais abertos", "canais globo sul", "canais globo sudeste",
    "canais globo centro oeste", "canais globo nordeste",
    "canais globo norte", "canais band", "canais record", "canais sbt",
    "canais uhd 4k", "canais paramount",
}

_NAME_PATTERNS = [
    r"\bpremiere\b", r"\bsportv\b", r"\bsport tv\b", r"\bespn\b",
    r"\bband sports\b", r"\bcombate\b", r"\bdazn\b", r"\bcaze\b",
    r"\bsportynet\b", r"\bsporty net\b", r"\bnsports\b", r"\bn sports\b",
    r"\beleven sports\b", r"\btnt sports\b", r"\bufc\b", r"\bppv\b",
    r"pay per view", r"\bprime video\b", r"\bamazon prime\b",
    r"\bparamount plus\b", r"\bparamount\+", r"\bapple tv\b",
    r"\bge futebol\b", r"\bfutebol\b",
]
_OPEN_PATTERNS = [r"\bglobo\b", r"\bband\b", r"\brecord\b", r"\bsbt\b"]
_EXCLUDE_NAME = [
    "globo news", "globoplay", "radio", "record news", "sbt news",
    "band news", "paramount network", "24h", "novelas",
]
_NAME_RES = [re.compile(p) for p in _NAME_PATTERNS]
_OPEN_RES = [re.compile(p) for p in _OPEN_PATTERNS]

# Título de confronto: "Flamengo x Vasco", "NBB: Corinthians x Bauru".
_VERSUS_RE = re.compile(r"^(.{2,}?)\s+(?:x|vs\.?|versus)\s+(.{2,})$", re.I)
# Reprise / conteúdo gravado: nunca é o jogo do dia ao vivo.
_REPLAY_RE = re.compile(
    r"(\bvt\b|reprise|melhores momentos|"
    r"finais classicas|classicos|destaques|programacao|seu servidor favorito)",
    re.I)
# Programa de estúdio/jornalismo esportivo: não é jogo, mesmo "ao vivo".
_STUDIO_RE = re.compile(
    r"(sportscenter|sportv news|redacao|selecao sportv|troca de passes|"
    r"globo esporte|radar|show da rodada|f show|mina de passe|mundo f|"
    r"equipe f|resenha|depois do jogo|sala do esporte|esporte total|"
    r"bandsports news|bola rolando|encontro de craques|olee|"
    r"premier league stories|inside serie a|ecos d|momento|magazine|"
    r"stories|sorteio|pilula|giro da rodada|ta on|sem bloqueio|"
    r"hello la|fifa movies|herois do futuro|olheiros|maria lenk|"
    r"na ponta dos dedos|amazing riders|circuito mundial de surfe - melhores)",
    re.I)
# Evento esportivo sem confronto no título (vale com "ao vivo" ou com
# competição/etapa bem específica no título).
_EVENT_RE = re.compile(
    r"(formula 1|f1:|motogp|tenis|tenis de mesa|futevolei|surfe|"
    r"circuito mundial de surfe|ufc|bare knuckle|knockout|boxe|mma|"
    r"luta|copa do brasil|supercopa|copa do mundo|champions league|"
    r"libertadores|sul americana|brasileirao|nba|nbb|nfl|nhl|wnba|"
    r"soccer championship|atp finals|wta|grand slam|gp de|gp do|"
    r"treino livre|classificacao|corrida|maratona|volei|basquete|"
    r"handebol|futsal|rugby|golfe|skate|ciclismo|natacao|atletismo|"
    r"diamond league)",
    re.I)
_LIVE_RE = re.compile(r"ao vivo", re.I)


def is_sports_channel(name, category):
    """Reconhece canal de esporte por categoria e/ou padrão de nome."""
    nname = normalize(name)
    ncat = normalize(category)
    if any(x in nname for x in _EXCLUDE_NAME):
        # Exceção: categoria esportiva explícita vence a exclusão de
        # nome (ex.: um canal "24H" dentro de ESPORTES continua fora,
        # porque 24h é reprise; news dentro de esporte também fora).
        return False
    if ncat in SPORT_CATEGORIES:
        return True
    if any(r.search(nname) for r in _NAME_RES):
        return True
    if ncat in OPEN_CATEGORIES and any(r.search(nname) for r in _OPEN_RES):
        return True
    return False


def clean_title(title):
    """Nome do jogo a partir do título do EPG: tira o sufixo Ao Vivo e
    espaços repetidos, sem inventar nada."""
    t = re.sub(r"\s+", " ", (title or "").strip())
    t = re.sub(r"\s*-\s*ao vivo\s*$", "", t, flags=re.I)
    t = re.sub(r"\s*\(ao vivo\)\s*$", "", t, flags=re.I)
    return t.strip(" -")


def detect_game(title):
    """Devolve o nome do jogo se o título for um jogo/evento esportivo
    de hoje; senão None. Confronto vale por si; evento sem confronto
    precisa ser ao vivo ou competição/etapa específica. VT (reprise) e
    programa de estúdio nunca entram."""
    raw = (title or "").strip()
    if not raw:
        return None
    norm = normalize(raw)
    if _REPLAY_RE.search(norm):
        return None
    cleaned = clean_title(raw)
    if _VERSUS_RE.match(cleaned) and not _STUDIO_RE.search(norm):
        return cleaned
    if _STUDIO_RE.search(norm):
        return None
    if _EVENT_RE.search(norm) and (_LIVE_RE.search(norm)
                                   or re.search(r"(formula 1|gp d|treino livre|"
                                                r"atp finals|supercopa|"
                                                r"copa do brasil)", norm)):
        return cleaned
    return None


def classify_sport(title):
    """Classifica o evento pelo título do EPG, na ordem: corrida,
    lutas, basquete, vôlei, tênis, outros esportes nomeados, futebol
    (confronto ou competição de futebol) e, por fim, outros."""
    norm = normalize(title)
    if re.search(r"(formula 1|\bf1\b|motogp|stock car|\bgp d|grande premio|"
                 r"treino livre|nascar|indy|formula e|formula 2|formula 3)", norm):
        return "corrida"
    if re.search(r"(ufc|mma|boxe|bare knuckle|knockout|\bluta\b|combate|"
                 r"jiu|kickboxing|muay)", norm):
        return "ufc"
    if re.search(r"(basquete|\bnba\b|\bnbb\b|\bwnba\b|euroliga|euroleague)", norm):
        return "basquete"
    if "futevolei" in norm:
        return "outros"
    if re.search(r"(volei|superliga|liga das nacoes)", norm):
        return "volei"
    if re.search(r"(tenis|\batp\b|\bwta\b|grand slam|wimbledon|roland garros)", norm):
        return "tenis"
    if re.search(r"(surfe|handebol|rugby|golfe|skate|ciclismo|natacao|"
                 r"atletismo|diamond league|maratona|ginastica|judo|"
                 r"esgrima|remo|canoagem|triatlo|beach soccer)", norm):
        return "outros"
    if _VERSUS_RE.match(clean_title(title)) or re.search(
            r"(futebol|soccer|champions league|libertadores|sul americana|"
            r"brasileirao|copa do brasil|copa do mundo|supercopa|premier league|"
            r"la liga|serie a|bundesliga|ligue 1|futsal)", norm):
        return "futebol"
    return "outros"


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


def _channel_score(ch, guide):
    """Desempate entre variantes do mesmo canal (SD/HD/FHD/4K) e entre
    regionais que mostram o mesmo jogo: prefere a melhor qualidade, o
    guia ligado direto no canal (streams.channel_id) e o nome que casa
    exatamente com o guia."""
    score = _quality_rank(ch["name"]) * 100
    if (ch.get("channel_id") or "") == guide:
        score += 40
    if normalize_epg_name(ch["name"]) == normalize_epg_name(guide):
        score += 30
    ncat = normalize(ch.get("category"))
    if ncat in SPORT_CATEGORIES:
        score += 20
    nname = normalize(ch["name"])
    if "globo sp" in nname or nname.startswith("globo 4k"):
        score += 15
    if "[p]" in (ch["name"] or "").lower():
        score -= 5
    # Número menor do canal (ESPN 1 antes de ESPN 5) desempata.
    m = re.search(r"\b(\d{1,2})\b", nname)
    if m:
        score -= int(m.group(1))
    return score


def _today_range(day=None):
    day = day or datetime.now(TZ).date()
    start = datetime.combine(day, dtime.min, TZ)
    return day, start, start + timedelta(days=1)


def jogos_preview(target, day=None, sports=None, server_ids=None):
    """Prévia somente leitura: canais de esporte reconhecidos, jogos de
    hoje detectados no EPG do SQL (só dos esportes selecionados),
    quantas cópias já existem e em quais servidores as cópias serão
    criadas. sports=None traz todos."""
    selected = clean_sports(sports)
    day, start, end = _today_range(day)
    conn = target._conn()
    try:
        with conn.cursor() as cur:
            servers = _server_rows(cur)
            selected_servers = _resolve_servers(cur, server_ids)
            cur.execute(
                "SELECT s.id, s.stream_display_name AS name, s.stream_icon AS icon,"
                " s.epg_id, s.channel_id, c.category_name AS category"
                " FROM streams s LEFT JOIN streams_categories c"
                " ON c.id=CAST(REPLACE(REPLACE(s.category_id,'[',''),']','') AS UNSIGNED)"
                " WHERE s.type=1 ORDER BY s.stream_display_name")
            channels = cur.fetchall()
            cur.execute(
                "SELECT channel_id, title, start, end FROM epg_data"
                " WHERE start>=%s AND start<%s ORDER BY start, channel_id",
                (int(start.timestamp()), int(end.timestamp())))
            programs = cur.fetchall()
            cur.execute("SELECT COUNT(*) AS n FROM streams WHERE type=1"
                        " AND notes LIKE %s", (MARKER + ":%",))
            existing = cur.fetchone()["n"]
    finally:
        target._release(conn)

    sports = [c for c in channels if is_sports_channel(c["name"], c["category"])]
    # Guia (epg_data.channel_id) -> canais de esporte candidatos.
    by_guide = {}
    for ch in sports:
        guides = set()
        if ch.get("channel_id"):
            guides.add(ch["channel_id"])
        by_guide.setdefault(("key", normalize_epg_name(ch["name"])), []).append(ch)
        for g in guides:
            by_guide.setdefault(("exact", g), []).append(ch)

    def candidates(guide):
        out = {}
        for ch in by_guide.get(("exact", guide), []):
            out[ch["id"]] = ch
        for ch in by_guide.get(("key", normalize_epg_name(guide)), []):
            out[ch["id"]] = ch
        return list(out.values())

    # Junta segmentos contíguos do mesmo título no mesmo guia (o EPG
    # fatia alguns eventos em blocos de 1h). O último segmento de cada
    # guia+título fica guardado, porque outros guias se intercalam na
    # ordem por horário.
    merged = []
    last_segment = {}
    for p in programs:
        game = detect_game(p["title"])
        if not game:
            continue
        cands = candidates(p["channel_id"])
        if not cands:
            continue
        key = (p["channel_id"], normalize(game))
        prev = last_segment.get(key)
        if prev is not None and p["start"] <= prev["end"] + 900:
            prev["end"] = max(prev["end"], p["end"] or p["start"])
            continue
        seg = {"guide": p["channel_id"], "title": game,
               "start": p["start"], "end": p["end"] or p["start"],
               "candidates": cands}
        merged.append(seg)
        last_segment[key] = seg

    # Um jogo, uma cópia: mesmo horário + mesmo título em vários guias
    # (regionais da Globo, aliases do guia) vira um item só, no melhor
    # canal. Jogos iguais em horários diferentes continuam separados.
    games = {}
    for m in merged:
        key = (m["start"], normalize(m["title"]))
        best = max(m["candidates"], key=lambda c: _channel_score(c, m["guide"]))
        prev = games.get(key)
        if prev is None or _channel_score(best, m["guide"]) > prev["_score"]:
            games[key] = {
                "time": datetime.fromtimestamp(m["start"], TZ).strftime("%H:%M"),
                "start": m["start"], "end": m["end"],
                "title": m["title"],
                "display_name": f"{datetime.fromtimestamp(m['start'], TZ).strftime('%H:%M')} - {m['title']}",
                "channel_id": best["id"], "channel_name": best["name"],
                "category": best.get("category") or "",
                "guide": m["guide"], "icon": best.get("icon") or "",
                "_score": _channel_score(best, m["guide"]),
            }
    out_games = sorted(games.values(), key=lambda g: (g["start"], g["title"].lower()))
    for g in out_games:
        g.pop("_score", None)
        g["sport"] = classify_sport(g["title"])
        g["sport_label"] = SPORT_LABELS[g["sport"]]
    by_sport = {}
    for g in out_games:
        by_sport[g["sport"]] = by_sport.get(g["sport"], 0) + 1
    out_games = [g for g in out_games if g["sport"] in selected]
    guides_today = {p["channel_id"] for p in programs}
    return {
        "date": day.isoformat(),
        "category_name": CATEGORY_NAME,
        "sports": selected,
        "games_by_sport": by_sport,
        "sports_channels": len(sports),
        "total_channels": len(channels),
        "guides_with_programming": len(guides_today),
        "existing_copies": existing,
        "servers": servers,
        "selected_servers": selected_servers,
        "games": out_games,
        "note": ("Fonte: EPG que já está no SQL do XUI (epg_data). "
                 "Guias genéricos de Premiere/PPV sem título de jogo "
                 "não geram itens."),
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
                allow_empty=False, server_ids=None):
    """Cria a categoria de jogos do dia com cópias renomeadas dos canais
    originais e coloca as cópias no buquê escolhido. As cópias são
    registradas nos servidores escolhidos (principal e/ou
    balanceamentos); sem escolha válida, no servidor principal. Rodar
    de novo apaga só as cópias anteriores e recria a lista do dia. Tudo
    numa transação: se falhar no meio, desfaz tudo.

    allow_empty é usado pelo automático diário: se hoje não houver jogo
    detectado, as cópias de ontem são removidas e a categoria fica vazia,
    em vez de manter uma lista vencida."""
    preview = jogos_preview(target, sports=sports, server_ids=server_ids)
    games = preview["games"]
    if limit:
        games = games[:max(0, int(limit))]
    if not games and not allow_empty:
        raise ValueError("Nenhum jogo detectado hoje no EPG do XUI para os esportes selecionados.")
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
                if cover_url:
                    row["stream_icon"] = cover_url
                row["notes"] = (f"{MARKER}:{preview['date']}:"
                                f"orig={orig['id']}:start={game['start']}")
                row["order"] = next_order + idx
                row["added"] = now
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
                "date": preview["date"], "games": created}
    except Exception:
        try:
            conn.rollback()
        except Exception:
            pass
        raise
    finally:
        conn.close()
