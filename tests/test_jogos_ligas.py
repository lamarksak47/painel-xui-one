"""Filtro por ligas/campeonatos (Jogos do dia + Canal de jogos) e
várias configurações de canal por painel (ex.: futebol e um canal
exclusivo de UFC, com categoria digitável criada se não existir)."""
import json
from datetime import date, datetime, time as dtime, timedelta
from types import SimpleNamespace
from zoneinfo import ZoneInfo

from app import panel_api
from app.panel import canal_jogos as cj
from app.panel import jogos

TZ = ZoneInfo("America/Sao_Paulo")


# ---- Detecção de liga pelo título/descrição ----

def test_detecta_ligas_principais():
    casos = [
        ("Brasileirão: Flamengo x Vasco", "", "brasileirao-a"),
        ("Campeonato Brasileiro Série A: Palmeiras x Santos", "",
         "brasileirao-a"),
        ("Brasileirão Série B: Sport x Ceará", "", "brasileirao-b"),
        ("Série C do Brasileirão: Remo x Paysandu", "", "brasileirao-c"),
        ("Copa do Brasil: Corinthians x Grêmio", "", "copa-do-brasil"),
        ("Libertadores: Botafogo x Peñarol", "", "libertadores"),
        ("Copa Sul-Americana: Fortaleza x Boca Juniors", "",
         "sul-americana"),
        ("Flamengo x Fluminense", "Campeonato Carioca - semifinal",
         "carioca"),
        ("Paulistão: São Paulo x Palmeiras", "", "paulista"),
        ("Campeonato Mineiro: Atlético-MG x Cruzeiro", "", "mineiro"),
        ("Gauchão: Grêmio x Internacional", "", "gaucho"),
        ("Campeonato Paranaense: Athletico x Coritiba", "",
         "paranaense"),
        ("Baianão: Bahia x Vitória", "", "baiano"),
        ("Campeonato Pernambucano: Sport x Náutico", "",
         "pernambucano"),
        ("Campeonato Cearense: Ceará x Fortaleza", "", "cearense"),
        ("Campeonato Goiano: Goiás x Vila Nova", "", "goiano"),
        ("Campeonato Catarinense: Avaí x Figueirense", "",
         "outros-estaduais"),
        ("Copa do Nordeste: Bahia x Ceará", "", "outros-estaduais"),
        ("Champions League: Real Madrid x Manchester City", "",
         "champions"),
        ("Liga Europa: Roma x Sevilla", "", "europa-league"),
        ("Premier League: Arsenal x Liverpool", "", "premier-league"),
        ("La Liga: Barcelona x Atlético de Madrid", "", "la-liga"),
        ("Serie A Italiana: Inter x Milan", "", "serie-a-italia"),
        ("Bundesliga: Bayern x Dortmund", "", "bundesliga"),
        ("Ligue 1: PSG x Marseille", "", "ligue-1"),
        ("Brasil x Argentina", "Eliminatórias da Copa do Mundo",
         "selecoes"),
        ("Amistoso: Brasil x México", "", "amistosos"),
    ]
    for title, description, expected in casos:
        assert jogos.classify_league(title, description) == expected, title


def test_sem_liga_reconhecida_vai_para_outros():
    # Título só com o confronto, sem campeonato nomeado.
    assert jogos.classify_league("Al Hilal x Al Nassr") == "outros"
    assert jogos.classify_league("Flamengo x Vasco") == "outros"
    # "Serie A" sozinho é ambíguo (Brasil ou Itália): não chuta.
    assert jogos.classify_league("Serie A: Inter x Milan") == "outros"
    assert jogos.classify_league("") == "outros"


def test_clean_leagues_padrao_tudo_marcado():
    assert jogos.clean_leagues(None) == jogos.DEFAULT_LEAGUES
    assert jogos.clean_leagues(["carioca", "carioca", "x"]) == ["carioca"]
    assert jogos.clean_leagues([]) == []


# ---- Prévia com filtro (XUI falso, somente leitura) ----

class _Cursor:
    def __init__(self, conn):
        self.conn = conn
        self._rows = []

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def execute(self, sql, params=None):
        s = " ".join(sql.split())
        if s.startswith("SELECT id, server_name"):
            self._rows = [{"id": 1, "server_name": "Main",
                           "is_main": 1, "enabled": 1}]
        elif "FROM streams s LEFT JOIN" in s:
            self._rows = [
                {"id": 10, "name": "PREMIERE 2 FHD", "icon": "",
                 "category": "CANAIS PREMIERE"},
                {"id": 11, "name": "ESPN HD", "icon": "",
                 "category": "CANAIS ESPN"},
                {"id": 12, "name": "COMBATE HD", "icon": "",
                 "category": "CANAIS UFC"},
            ]
        elif "COUNT(*) AS n FROM streams" in s:
            self._rows = [{"n": 0}]
        else:  # pragma: no cover - prévia não consulta mais EPG
            raise AssertionError(f"query inesperada: {s}")

    def fetchone(self):
        return self._rows[0] if self._rows else None

    def fetchall(self):
        return self._rows


class _Conn:
    def cursor(self):
        return _Cursor(self)


class _Target:
    def _conn(self):
        return _Conn()

    def _release(self, conn):
        pass


def _api_game(hour, title, competition, broadcasts, sport="futebol"):
    day = datetime.combine(date(2026, 12, 12), dtime.min, TZ)
    start = int((day + timedelta(hours=hour)).timestamp())
    return {"sport": sport, "title": title, "competition": competition,
            "broadcasts": broadcasts, "start": start,
            "end": start + 7200, "time": f"{hour:02d}:00",
            "status": "scheduled", "featured": False}


API_GAMES = [
    _api_game(16, "Flamengo x Vasco", "Brasileirão Série A",
              ["Premiere 2"]),
    _api_game(17, "Real Madrid x City", "Champions League", ["ESPN"]),
    _api_game(19, "Al Hilal x Al Nassr", "Campeonato Saudita",
              ["ESPN"]),
    _api_game(22, "UFC Fight Night", "UFC", ["Combate"], sport="ufc"),
]


def _preview(**kwargs):
    return jogos.jogos_preview(
        _Target(), day=date(2026, 12, 12),
        sports=kwargs.pop("sports", ["futebol", "ufc"]),
        api_games=API_GAMES, **kwargs)


def test_preview_padrao_traz_tudo_com_liga():
    result = _preview()
    titles = {g["title"]: g for g in result["games"]}
    assert len(result["games"]) == 4
    assert titles["Flamengo x Vasco"]["league"] == "brasileirao-a"
    assert titles["Flamengo x Vasco"]["league_label"] == \
        "Brasileirão Série A"
    assert titles["Flamengo x Vasco"]["channel_id"] == 10
    assert titles["Al Hilal x Al Nassr"]["league"] == "outros"
    assert result["games_by_league"] == {
        "brasileirao-a": 1, "champions": 1, "outros": 1}
    assert result["leagues"] == jogos.DEFAULT_LEAGUES
    assert result["mappable_games"] == 4


def test_preview_liga_desmarcada_exclui():
    result = _preview(leagues=["brasileirao-a", "champions"])
    titles = [g["title"] for g in result["games"]]
    # "Outros" desmarcado: o jogo sem liga reconhecida fica fora.
    assert "Al Hilal x Al Nassr" not in titles
    assert "Flamengo x Vasco" in titles
    # UFC não é futebol: o filtro de ligas não o exclui.
    assert "UFC Fight Night" in titles


def test_preview_so_ufc_nao_pega_futebol():
    result = _preview(sports=["ufc"])
    assert [g["title"] for g in result["games"]] == ["UFC Fight Night"]


# ---- Configuração salva (Jogos do dia) ----

class _FakeDB:
    def __init__(self, settings=None):
        self.settings = settings or {}
        self.logs = []

    def get_setting(self, key):
        return self.settings.get(key)

    def set_setting(self, key, value):
        self.settings[key] = value

    def log(self, message, level="info", job_id=None):
        self.logs.append(message)


def test_config_jogos_ligas_salva_e_recarrega(monkeypatch):
    db = _FakeDB()
    monkeypatch.setattr(panel_api, "db", db)
    # Configuração antiga sem ligas: tudo marcado.
    assert panel_api._jogos_config()["leagues"] == \
        jogos.DEFAULT_LEAGUES
    panel_api._jogos_save_cfg("CANAIS", "", ["futebol"],
                              leagues=["brasileirao-a", "carioca"])
    assert panel_api._jogos_config()["leagues"] == [
        "brasileirao-a", "carioca"]
    # Salvar outra coisa sem informar ligas não apaga a escolha.
    panel_api._jogos_save_cfg("CANAIS", "", ["futebol"])
    assert panel_api._jogos_config()["leagues"] == [
        "brasileirao-a", "carioca"]


# ---- Várias configurações de canal (futebol + UFC) ----

def test_canal_configs_independentes_e_legado():
    db = _FakeDB()
    # Formato antigo (uma configuração só) vira a principal.
    db.settings[cj.SETTING_KEY] = json.dumps(
        {"bouquet": "CANAIS", "channel_name": "⚽ PROGRAMAÇÃO DE HOJE"})
    configs = cj.load_configs(db)
    assert [c["id"] for c in configs] == ["principal"]
    assert configs[0]["leagues"] == jogos.DEFAULT_LEAGUES

    ufc = cj.clean_config({
        "id": "canal-ufc", "channel_name": "⚽ UFC", "category": "UFC",
        "bouquet": "CANAIS", "sports": ["ufc"],
        "auto_enabled": True, "auto_time": "07:00"})
    cj.save_config(db, ufc)
    configs = cj.load_configs(db)
    assert [c["id"] for c in configs] == ["principal", "canal-ufc"]
    # Link fixo próprio de cada um, sem misturar.
    assert configs[0]["token"] != configs[1]["token"]
    assert cj.video_url(configs[0]) != cj.video_url(configs[1])
    assert cj.load_config(db, "canal-ufc")["sports"] == ["ufc"]
    assert cj.load_config(db, "nao-existe") is None
    # Salvar uma não apaga a outra; excluir mantém a última.
    cj.save_config(db, {**configs[0], "auto_time": "06:00"})
    assert len(cj.load_configs(db)) == 2
    kept = cj.delete_config(db, "canal-ufc")
    assert [c["id"] for c in kept] == ["principal"]
    assert cj.delete_config(db, "principal") is None


def test_canal_automatica_de_cada_config_no_conflito(monkeypatch):
    db = _FakeDB()
    monkeypatch.setattr(panel_api, "db", db)
    cj.save_config(db, cj.clean_config({
        "id": "canal-ufc", "channel_name": "⚽ UFC", "bouquet": "CANAIS",
        "sports": ["ufc"], "auto_enabled": True, "auto_time": "07:00"}))
    entries = {e["key"]: e for e in panel_api._auto_schedule_entries()
               if e["key"].startswith("canal-jogos-auto")}
    assert entries["canal-jogos-auto:canal-ufc"]["enabled"] is True
    assert entries["canal-jogos-auto:canal-ufc"]["time"] == "07:00"
    # Outro canal automático no mesmo horário é recusado nomeando o UFC.
    try:
        panel_api._check_auto_conflict(
            "canal-jogos-auto:principal",
            "o canal de jogos automático (⚽ PROGRAMAÇÃO DE HOJE)",
            "07:00")
        raise AssertionError("devia recusar o conflito")
    except Exception as exc:
        assert "UFC" in str(getattr(exc, "detail", exc))


# ---- Categoria digitável + canal só UFC no XUI falso ----

from test_canal_jogos import FakeConn  # noqa: E402


def test_categoria_nova_criada_uma_vez_e_reaproveitada():
    conn = FakeConn()
    cfg = cj.clean_config({"id": "canal-ufc", "channel_name": "⚽ UFC",
                           "category": "UFC", "bouquet": "CANAIS",
                           "sports": ["ufc"]})
    first = cj.upsert_channel_conn(conn, cfg, cj.video_url(cfg),
                                  day=date(2026, 12, 12))
    assert first["created"] is True
    assert first["category"] == "UFC"
    ufc_cats = [c for c in conn.categories
                if c["category_name"] == "UFC"]
    assert len(ufc_cats) == 1
    row = conn.streams[first["channel_id"]]
    assert row["category_id"] == f"[{ufc_cats[0]['id']}]"
    assert row["notes"].startswith(f"{cj.MARKER}:canal-ufc:")

    # Geração seguinte: mesma categoria (não duplica), mesmo canal.
    cfg2 = {**cfg, "channel_id": first["channel_id"]}
    second = cj.upsert_channel_conn(conn, cfg2, cj.video_url(cfg),
                                   day=date(2026, 12, 13))
    assert second["channel_id"] == first["channel_id"]
    assert second["created"] is False
    assert len([c for c in conn.categories
                if c["category_name"] == "UFC"]) == 1


def test_canais_futebol_e_ufc_nao_se_misturam():
    conn = FakeConn()
    futebol = cj.clean_config({"bouquet": "CANAIS"})
    ufc = cj.clean_config({"id": "canal-ufc", "channel_name": "⚽ UFC",
                           "category": "UFC", "bouquet": "CANAIS",
                           "sports": ["ufc"]})
    f = cj.upsert_channel_conn(conn, futebol, cj.video_url(futebol),
                               day=date(2026, 12, 12))
    u = cj.upsert_channel_conn(conn, ufc, cj.video_url(ufc),
                               day=date(2026, 12, 12))
    assert f["channel_id"] != u["channel_id"]
    # Regerar o de futebol não apaga nem reaproveita o do UFC.
    f2 = cj.upsert_channel_conn(
        conn, {**futebol, "channel_id": f["channel_id"]},
        cj.video_url(futebol), day=date(2026, 12, 13))
    assert f2["channel_id"] == f["channel_id"]
    assert u["channel_id"] in conn.streams
    assert conn.streams[u["channel_id"]]["stream_display_name"] == "⚽ UFC"
    assert set(conn.bouquet_channels) >= {f["channel_id"],
                                          u["channel_id"]}
    # Canal do cliente intacto.
    assert conn.streams[55]["stream_display_name"] == "GLOBO HD"
