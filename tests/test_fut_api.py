"""API de jogos (API Fut): fonte única de Jogos do dia e Canal de
jogos. Fixtures no formato verificado ao vivo em 2026-12-12, sem
token nenhum."""
import json
from datetime import date, datetime, time as dtime, timedelta
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pytest

from app import fut_api, models, services
from app.panel import jogos

TZ = ZoneInfo("America/Sao_Paulo")
DAY = date(2026, 12, 12)


def _utc(hh, mm=0):
    """Horário BRT do dia de teste como ISO UTC, igual ao kickoffAt."""
    dt = datetime.combine(DAY, dtime(hh, mm), TZ)
    return dt.astimezone(ZoneInfo("UTC")).strftime("%Y-%m-%dT%H:%M:%S.000Z")


CALENDAR = {"data": [
    {"id": "1", "status": "finished", "kickoffAt": _utc(14),
     "competition": {"name": "intercontinental FIFA"},
     "homeTeam": {"name": "Palmeiras"},
     "awayTeam": {"name": "Mamelodi Sundowns"},
     "broadcasts": [{"name": "Globo"}, {"name": "SporTV"},
                    {"name": "CazéTV"}],
     "isFeatured": True},
    {"id": "2", "status": "scheduled", "kickoffAt": _utc(16),
     "competition": {"name": "Brasileirão Série A"},
     "homeTeam": {"name": "Flamengo"}, "awayTeam": {"name": "Vasco"},
     "broadcasts": [{"name": "Premiere 4"}], "isFeatured": True},
    # Duplicado da API (mesmo jogo, outra fonte/canal): funde.
    {"id": "3", "status": "scheduled", "kickoffAt": _utc(14, 30),
     "competition": {"name": "Spanish LALIGA"},
     "homeTeam": {"name": "Málaga"}, "awayTeam": {"name": "Barcelona"},
     "broadcasts": [{"name": "ESPN"}], "isFeatured": False},
    {"id": "4", "status": "finished", "kickoffAt": _utc(14, 30),
     "competition": {"name": "Campeonato Espanhol"},
     "homeTeam": {"name": "Malaga"}, "awayTeam": {"name": "Barcelona"},
     "broadcasts": [{"name": "CazéTV"}], "isFeatured": False},
    {"id": "5", "status": "scheduled", "kickoffAt": _utc(12),
     "competition": {"name": "Campeonato Inglês"},
     "homeTeam": {"name": "Liverpool"}, "awayTeam": {"name": "Leeds"},
     "broadcasts": [{"name": "ESPN 4"}, {"name": "Disney+"}],
     "isFeatured": True},
    # Sem transmissão conhecida: fora.
    {"id": "6", "status": "scheduled", "kickoffAt": _utc(10),
     "competition": {"name": "FA Trophy"},
     "homeTeam": {"name": "Time A"}, "awayTeam": {"name": "Time B"},
     "broadcasts": [], "isFeatured": False},
    # Cancelado: fora mesmo com canal.
    {"id": "7", "status": "cancelled", "kickoffAt": _utc(18),
     "competition": {"name": "Campeonato Alemão"},
     "homeTeam": {"name": "Bayern"}, "awayTeam": {"name": "Dortmund"},
     "broadcasts": [{"name": "SporTV 3"}], "isFeatured": False},
    # Outro dia BRT: fora.
    {"id": "8", "status": "scheduled",
     "kickoffAt": "2026-12-13T03:30:00.000Z",
     "competition": {"name": "Campeonato Italiano"},
     "homeTeam": {"name": "Inter"}, "awayTeam": {"name": "Milan"},
     "broadcasts": [{"name": "ESPN"}], "isFeatured": False},
], "meta": {"source": "live"}}

MMA = {"data": [
    {"id": "53", "name": "UFC 335: Oliveira vs. Lopes",
     "dateUtc": _utc(19), "localDate": "2026-12-12",
     "status": "scheduled", "promotion": {"name": "UFC"},
     "broadcasts": ["Paramount+"]},
], "meta": {}}

NBA = {"data": [
    {"id": "9", "scheduledAtUtc": _utc(21), "status": "pre",
     "homeTeam": {"name": "Memphis Grizzlies"},
     "awayTeam": {"name": "Milwaukee Bucks"},
     "broadcasts": [{"market": "national", "names": ["NBA TV"]}]},
], "meta": {}}

F1 = {"data": [
    {"id": "10", "name": "GP de São Paulo", "session": "Corrida",
     "scheduledAtUtc": _utc(14), "status": "scheduled",
     "broadcasts": [{"name": "Band"}]},
], "meta": {}}


def _fetcher(path):
    if path.startswith("/calendar"):
        return CALENDAR
    if path == "/mma/today":
        return MMA
    if path == "/nba/today":
        return NBA
    if path == "/f1/today":
        return F1
    if path == "/channels":
        return {"data": [{"name": "Premiere 4"}, {"name": "ESPN"}]}
    raise AssertionError(path)


# ---- parse / contrato ----

def test_calendar_parse_dedupe_e_filtros():
    result = fut_api.games_for_day(DAY, ["futebol"], fetcher=_fetcher)
    games = result["games"]
    assert [(g["time"], g["title"]) for g in games] == [
        ("12:00", "Liverpool x Leeds"),
        ("14:00", "Palmeiras x Mamelodi Sundowns"),
        ("14:30", "Málaga x Barcelona"),
        ("16:00", "Flamengo x Vasco"),
    ]
    malaga = games[2]
    assert sorted(malaga["broadcasts"]) == ["CazéTV", "ESPN"]
    assert malaga["competition"] == "Campeonato Espanhol"
    # VT/reprise não existe na API: Flamengo x Grêmio não está no dia.
    assert not any("Grêmio" in g["title"] for g in games)


def test_mma_nba_f1_parse():
    result = fut_api.games_for_day(
        DAY, ["ufc", "basquete", "corrida"], fetcher=_fetcher)
    by_sport = {g["sport"]: g for g in result["games"]}
    assert by_sport["ufc"]["title"] == "UFC 335: Oliveira vs. Lopes"
    assert by_sport["ufc"]["broadcasts"] == ["Paramount+"]
    assert by_sport["ufc"]["time"] == "19:00"
    assert by_sport["basquete"]["broadcasts"] == ["NBA TV"]
    assert by_sport["corrida"]["title"] == "GP de São Paulo — Corrida"


def test_esporte_sem_cobertura_nao_chama_api():
    def boom(path):  # pragma: no cover
        raise AssertionError("não devia chamar a API")
    result = fut_api.games_for_day(DAY, ["volei", "tenis"],
                                   fetcher=boom)
    assert result["games"] == []
    assert result["unsupported"] == ["volei", "tenis"]


def test_ligas_pt_da_api():
    casos = [("Campeonato Inglês", "premier-league"),
             ("Campeonato Alemão", "bundesliga"),
             ("Campeonato Espanhol", "la-liga"),
             ("Spanish LALIGA", "la-liga"),
             ("Campeonato Italiano", "serie-a-italia"),
             ("Campeonato Francês", "ligue-1"),
             ("Brasileirão Série A", "brasileirao-a"),
             ("Brasileirão Série B", "brasileirao-b"),
             ("Copa do Brasil", "copa-do-brasil"),
             ("Libertadores", "libertadores"),
             ("Campeonato Saudita", "outros"),
             ("intercontinental FIFA", "outros")]
    for competition, expected in casos:
        assert jogos.classify_league(competition) == expected, competition


# ---- casamento broadcast -> canal do XUI ----

def _ch(cid, name, category="CANAIS ESPORTES"):
    return {"id": cid, "name": name, "icon": "", "category": category}


CHANNELS = [
    _ch(1, "ESPN HD"), _ch(2, "ESPN 4 SD"), _ch(3, "ESPN 4 FHD"),
    _ch(4, "PREMIERE 4 FHD"), _ch(5, "PREMIERE CLUBES FHD"),
    _ch(6, "SPORTV 3 HD"), _ch(7, "GLOBO RJ HD"),
    _ch(8, "GLOBO SP FHD"), _ch(9, "CAZE TV FHD"),
    _ch(10, "GLOBO NEWS HD"), _ch(11, "PARAMOUNT+ FHD"),
    _ch(12, "DISNEY+ HD"),
]


def test_casamento_numerado_exato_e_qualidade():
    broadcast, channel = jogos.match_broadcast_channel(
        CHANNELS, ["ESPN 4", "Disney+"])
    assert broadcast == "ESPN 4"
    assert channel["id"] == 3  # FHD vence SD; ESPN genérico não casa
    broadcast, channel = jogos.match_broadcast_channel(
        CHANNELS, ["Premiere 4"])
    assert channel["id"] == 4  # nunca o Premiere Clubes (reprise)
    broadcast, channel = jogos.match_broadcast_channel(
        CHANNELS, ["SporTV 3"])
    assert channel["id"] == 6


def test_casamento_globo_generica_e_regional():
    _b, channel = jogos.match_broadcast_channel(CHANNELS, ["Globo"])
    assert channel["id"] == 8  # SP, nunca RJ nem Globo News
    _b, channel = jogos.match_broadcast_channel(CHANNELS, ["Globo RJ"])
    assert channel["id"] == 7
    # Só regional errada no XUI: não casa.
    only_rj = [_ch(7, "GLOBO RJ HD")]
    assert jogos.match_broadcast_channel(only_rj, ["Globo"]) == \
        (None, None)


def test_streaming_so_se_existir_canal():
    broadcast, channel = jogos.match_broadcast_channel(
        CHANNELS, ["Disney+"])
    assert channel["id"] == 12
    assert jogos.match_broadcast_channel(
        CHANNELS, ["YouTube", "OneFootball"]) == (None, None)
    # Streaming sem canal cai para o próximo broadcast que casar.
    broadcast, channel = jogos.match_broadcast_channel(
        CHANNELS, ["YouTube", "CazéTV"])
    assert broadcast == "CazéTV" and channel["id"] == 9


# ---- prévia completa (sem EPG) ----

class _Cursor:
    def __init__(self):
        self._rows = []
        self.queries = []

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def execute(self, sql, params=None):
        s = " ".join(sql.split())
        self.queries.append(s)
        if s.startswith("SELECT id, server_name"):
            self._rows = [{"id": 1, "server_name": "Main",
                           "is_main": 1, "enabled": 1}]
        elif "FROM streams s LEFT JOIN" in s:
            self._rows = CHANNELS
        elif "COUNT(*) AS n FROM streams" in s:
            self._rows = [{"n": 0}]
        else:  # pragma: no cover
            raise AssertionError(f"query inesperada: {s}")

    def fetchone(self):
        return self._rows[0] if self._rows else None

    def fetchall(self):
        return self._rows


def _target(cursor):
    conn = SimpleNamespace(cursor=lambda: cursor)
    return SimpleNamespace(_conn=lambda: conn, _release=lambda c: None)


def test_preview_api_sem_consultar_epg():
    cursor = _Cursor()
    result = jogos.jogos_preview(
        _target(cursor), day=DAY,
        sports=["futebol", "ufc", "basquete", "volei"],
        api_fetcher=_fetcher)
    assert not any("epg_data" in q for q in cursor.queries)
    titles = {g["title"]: g for g in result["games"]}
    assert titles["Flamengo x Vasco"]["mappable"] is True
    assert titles["Flamengo x Vasco"]["channel_name"] == "Premiere 4"
    assert titles["Flamengo x Vasco"]["xui_channel_name"] == \
        "PREMIERE 4 FHD"
    assert titles["Palmeiras x Mamelodi Sundowns"]["channel_name"] == \
        "Globo"
    # UFC casa pelo Paramount+; NBA (canal americano) fica sem cópia,
    # mas continua na lista para o Canal de jogos exibir.
    assert titles["UFC 335: Oliveira vs. Lopes"]["mappable"] is True
    nba = titles["Memphis Grizzlies x Milwaukee Bucks"]
    assert nba["mappable"] is False and nba["channel_id"] is None
    assert result["unsupported_sports"] == ["volei"]
    assert "não cobre" in result["note"]


def test_apply_so_copia_mapeavel_e_falha_api_nao_apaga(monkeypatch):
    # Prévia injetada: 1 mapeável + 1 sem canal. O apply usa a mesma
    # lista e só copia o mapeável (o restante do apply já é coberto
    # pelos testes de on-demand/servidores com prévia falsa).
    preview = {"date": DAY.isoformat(), "sports": ["futebol"],
               "leagues": jogos.DEFAULT_LEAGUES,
               "games": [
                   {"title": "A x B", "mappable": True,
                    "channel_id": 1, "start": 1,
                    "display_name": "10:00 - A x B"},
                   {"title": "C x D", "mappable": False,
                    "channel_id": None, "start": 2,
                    "display_name": "11:00 - C x D"}]}
    monkeypatch.setattr(jogos, "jogos_preview",
                        lambda *a, **k: preview)
    copied = {}

    class FakeConn:
        def cursor(self):
            return FakeCursor()

        def commit(self):
            copied["committed"] = True

        def rollback(self):
            copied["rollback"] = True

        def close(self):
            pass

    class FakeCursor:
        lastrowid = 99

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def execute(self, sql, params=None):
            s = " ".join(sql.split())
            self._sql = s
            if s.startswith("SELECT id, bouquet_name"):
                self._row = {"id": 1, "bouquet_name": "CANAIS",
                             "bouquet_channels": "[]"}
            elif s.startswith("SELECT id FROM streams WHERE type=1"):
                self._rows = []
            elif s.startswith("SELECT id, cat_order"):
                self._row = {"id": 5, "cat_order": 0}
            elif s.startswith("SHOW COLUMNS FROM streams_servers"):
                self._rows = [{"Field": "stream_id"},
                              {"Field": "server_id"},
                              {"Field": "on_demand"}]
            elif s.startswith("SHOW COLUMNS FROM streams"):
                self._rows = [{"Field": "type"},
                              {"Field": "category_id"},
                              {"Field": "stream_display_name"},
                              {"Field": "stream_icon"},
                              {"Field": "notes"}, {"Field": "order"},
                              {"Field": "added"},
                              {"Field": "custom_sid"},
                              {"Field": "uuid"}]
            elif "MAX(`order`)" in s:
                self._row = {"mx": 10}
            elif s.startswith("SELECT * FROM streams WHERE id="):
                copied.setdefault("orig_ids", []).append(params[0])
                self._row = {"id": params[0], "type": 1}
            elif s.startswith("SELECT * FROM streams_servers"):
                self._rows = [{"stream_id": 1, "server_id": 1,
                               "on_demand": 0}]
            elif s.startswith("SELECT id, server_name"):
                self._rows = [{"id": 1, "server_name": "Main",
                               "is_main": 1, "enabled": 1}]
            elif s.startswith("SELECT bouquet_channels"):
                self._row = {"bouquet_channels": "[]"}
            else:
                self._rows, self._row = [], None

        def fetchone(self):
            return getattr(self, "_row", None)

        def fetchall(self):
            return getattr(self, "_rows", [])

    import app.panel.xui as xui_mod
    monkeypatch.setattr(xui_mod, "connect",
                        lambda cfg, password: FakeConn())
    target = SimpleNamespace(cfg={}, password="x")
    result = jogos.jogos_apply(target, "CANAIS", sports=["futebol"])
    assert result["created"] == 1
    assert copied["orig_ids"] == [1]

    # Falha da API na prévia: erro antes de qualquer escrita.
    def broken_preview(*a, **k):
        raise fut_api.FutApiError("API fora do ar")
    monkeypatch.setattr(jogos, "jogos_preview", broken_preview)
    with pytest.raises(fut_api.FutApiError):
        jogos.jogos_apply(target, "CANAIS", sports=["futebol"],
                          allow_empty=True)


# ---- cache / token / falha ----

def test_cache_velho_em_falha_e_erro_sem_cache(tmp_path, monkeypatch):
    monkeypatch.setattr(fut_api.config, "DATA_DIR", str(tmp_path))
    monkeypatch.setattr(fut_api, "_settings",
                        lambda: ("token-de-teste", fut_api.DEFAULT_BASE_URL))
    calls = []

    def ok_http(base, token, path):
        calls.append(path)
        return CALENDAR

    monkeypatch.setattr(fut_api, "_http_get", ok_http)
    first = fut_api.fetch("/calendar?date=2026-12-12",
                          "calendar:2026-12-12", now=1000)
    assert first["stale"] is False and len(calls) == 1
    # Dentro do TTL: cache, sem nova chamada.
    fut_api.fetch("/calendar?date=2026-12-12",
                  "calendar:2026-12-12", now=1100)
    assert len(calls) == 1

    def broken_http(base, token, path):
        raise fut_api.FutApiError("API fora do ar")

    monkeypatch.setattr(fut_api, "_http_get", broken_http)
    stale = fut_api.fetch(
        "/calendar?date=2026-12-12", "calendar:2026-12-12",
        now=1000 + fut_api.CACHE_TTL_SECONDS + 1)
    assert stale["stale"] is True
    assert stale["payload"] == CALENDAR
    # Outro dia sem cache: erro claro, nada inventado.
    with pytest.raises(fut_api.FutApiError):
        fut_api.fetch("/calendar?date=2026-12-13",
                      "calendar:2026-12-13",
                      now=1000 + fut_api.CACHE_TTL_SECONDS + 1)


def test_sem_token_erro_claro(tmp_path, monkeypatch):
    monkeypatch.setattr(fut_api.config, "DATA_DIR", str(tmp_path))
    monkeypatch.setattr(fut_api, "_settings",
                        lambda: ("", fut_api.DEFAULT_BASE_URL))
    with pytest.raises(fut_api.FutApiError, match="Token da API"):
        fut_api.games_for_day(DAY, ["futebol"])


def test_token_mascarado_e_secao_propria():
    models.init_db()
    assert "fut_api_token" in services.SECRET_SETTINGS
    assert services.SETTINGS_SECTIONS["fut_api"] == {
        "fut_api_token", "fut_api_base_url"}
    assert services.DEFAULT_PLAIN_SETTINGS["fut_api_base_url"] == \
        "https://apifut.vr766.com/api/v1"
    services.save_system_settings(
        {"fut_api_token": "token-de-teste-9876",
         "fut_api_base_url": "https://apifut.vr766.com/api/v1"})
    settings = services.get_system_settings()
    assert settings["fut_api_token"]["configured"] is True
    assert settings["fut_api_token"]["masked"] == "••••9876"
    assert "token-de-teste" not in json.dumps(settings)
    # Em branco mantém o token salvo (troca só quando colar outro).
    services.save_system_settings({"fut_api_token": ""})
    assert services.get_secret_setting("fut_api_token") == \
        "token-de-teste-9876"
