"""Canal de jogos: vídeo diário com banners na ordem, caminho fixo
sobrescrito no lugar, canal criado uma vez e atualizado sem duplicar,
automática no horário com conflito recusado e trava entre funções."""
import json
import os
import shutil
import subprocess
from datetime import date, datetime
from zoneinfo import ZoneInfo

import pytest
from fastapi import HTTPException

from app import panel_api
from app.panel import canal_jogos as cj

TZ = ZoneInfo("America/Sao_Paulo")
GAMES = [
    {"time": "16:00", "title": "Flamengo x Vasco",
     "channel_name": "PREMIERE 2 FHD", "sport_label": "Futebol"},
    {"time": "19:30", "title": "Corinthians x Palmeiras: clássico do "
                             "campeonato brasileiro com nome bem longo",
     "channel_name": "GLOBO SP HD", "sport_label": "Futebol"},
]


def test_config_padrao_e_token_estavel():
    cfg = cj.clean_config({})
    assert cfg["channel_name"] == cj.DEFAULT_NAME
    assert cfg["category"] == cj.DEFAULT_CATEGORY
    assert cfg["auto_time"] == "06:30"
    assert cfg["banner_seconds"] == 10
    assert cfg["music_enabled"] is True
    # token gerado uma vez é mantido (caminho fixo do vídeo)
    again = cj.clean_config(cfg)
    assert again["token"] == cfg["token"]
    assert cj.video_url(cfg).endswith(f"/canal-jogos/{cfg['token']}.mp4")
    # limites seguros
    clamped = cj.clean_config({"banner_seconds": 99, "music_volume": -5})
    assert clamped["banner_seconds"] == 30
    assert clamped["music_volume"] == 0


def test_segmentos_paginas_na_ordem_e_sem_jogos():
    cfg = cj.clean_config({"banner_seconds": 12})
    segments = cj.build_segments(GAMES, cfg, day=date(2026, 12, 12))
    # vários jogos numa página só (grade de duas colunas)
    assert [s["kind"] for s in segments] == [
        "abertura", "pagina", "encerramento"]
    assert segments[0]["date_label"] == "SÁBADO • 12/12"
    page = segments[1]
    assert page["title"] == "JOGOS DE HOJE"
    assert [g["time"] for g in page["games"]] == ["16:00", "19:30"]
    assert page["duration"] == 12
    assert cj.segments_duration(segments) == 3 + 12 + 3
    # 25 jogos = 3 páginas de 10/10/5, na ordem
    many = [{"time": f"{i:02d}:00", "title": f"A{i} x B{i}",
             "channel_name": "X", "sport_label": "Futebol"}
            for i in range(25)]
    pages = [s for s in cj.build_segments(many, cfg,
                                          day=date(2026, 12, 12))
             if s["kind"] == "pagina"]
    assert [len(p["games"]) for p in pages] == [10, 10, 5]
    assert pages[0]["games"][0]["title"] == "A0 x B0"
    assert pages[2]["games"][-1]["title"] == "A24 x B24"
    empty = cj.build_segments([], cfg, day=date(2026, 12, 12))
    assert [s["kind"] for s in empty] == [
        "abertura", "sem-jogos", "encerramento"]


def test_parse_times_e_iniciais():
    assert cj.parse_teams("Brasileirão: Flamengo x Vasco") == (
        "Flamengo", "Vasco")
    assert cj.parse_teams(
        "Corinthians x Palmeiras: clássico do campeonato") == (
        "Corinthians", "Palmeiras")
    assert cj.parse_teams("UFC Fight Night: Poatan vs Ankalaev") == (
        "Poatan", "Ankalaev")
    assert cj.parse_teams("Corrida de Fórmula 1") is None
    assert cj.team_initials("Atlético Mineiro") == "AM"
    assert cj.team_initials("Flamengo") == "FLA"


def test_escudo_cache_e_fallback_iniciais(tmp_path):
    cache = str(tmp_path / "escudos")
    calls = []

    def fake_fetch(team):
        calls.append(team)
        return b"\x89PNG" + b"x" * 600 if team == "Flamengo" else None

    path = cj.badge_path("Flamengo", cache, fetch=fake_fetch)
    assert path and os.path.getsize(path) > 500
    # segunda vez vem do cache, sem buscar de novo
    assert cj.badge_path("Flamengo", cache, fetch=fake_fetch) == path
    assert calls == ["Flamengo"]
    # sem escudo: None (iniciais na tela) e cache negativo
    assert cj.badge_path("Time Desconhecido", cache,
                         fetch=fake_fetch) is None
    assert cj.badge_path("Time Desconhecido", cache,
                         fetch=fake_fetch) is None
    assert calls == ["Flamengo", "Time Desconhecido"]
    # página desenha com escudo inválido e com iniciais, sem quebrar
    cfg = cj.clean_config({})
    segment = cj.build_segments(GAMES, cfg, day=date(2026, 12, 12))[1]
    img = cj.render_segment_image(segment, {"Flamengo": path})
    assert img.size == (1280, 720)


def test_tema_luta_so_ufc_e_musica(tmp_path):
    cfg = cj.clean_config({"sports": ["ufc"]})
    assert cj.theme_for(cfg) == "luta"
    assert cj.theme_for(cj.clean_config({})) == "jogos"
    assert cj.theme_for(cj.clean_config(
        {"sports": ["futebol", "ufc"]})) == "jogos"
    fights = [{"time": "23:00",
               "title": "UFC Fight Night: Charles Oliveira x Diego Lopes",
               "channel_name": "UFC FIGHT PASS", "sport_label": "UFC"}]
    segments = cj.build_segments(fights, cfg, day=date(2026, 12, 12))
    assert [s["kind"] for s in segments] == [
        "abertura", "luta", "encerramento"]
    assert segments[0]["title"] == "LUTAS DO DIA"
    luta = segments[1]
    assert (luta["event"], luta["fighter1"], luta["fighter2"]) == (
        "UFC Fight Night", "Charles Oliveira", "Diego Lopes")
    assert luta["duration"] == 10
    # desenha com silhueta quando não há foto
    img = cj.render_segment_image(luta, {})
    assert img.size == (1280, 720)
    # músicas geradas nos dois estilos, com energia de verdade
    import struct as _struct
    import wave as _wave
    for style in ("futebol", "luta"):
        out = str(tmp_path / f"musica-{style}.wav")
        cj.synth_music_wav(out, seconds=4, style=style)
        with _wave.open(out) as wav:
            frames = wav.getnframes()
            data = _struct.unpack(f"<{frames}h", wav.readframes(frames))
        rms = (sum(v * v for v in data) / frames) ** 0.5
        assert rms > 800


def test_foto_lutador_ignora_jogador_de_futebol(monkeypatch):
    payload = {"player": [
        {"strPlayer": "Diego Lopes", "strSport": "Soccer",
         "strThumb": "https://exemplo/futebol.jpg"}]}
    monkeypatch.setattr(cj, "_http_get",
                        lambda url, timeout=5: json.dumps(payload).encode())
    assert cj._fetch_fighter_bytes("Diego Lopes") is None
    payload = {"player": [
        {"strPlayer": "Charles Oliveira", "strSport": "Fighting",
         "strCutout": "https://exemplo/charles.png"}]}
    monkeypatch.setattr(
        cj, "_http_get",
        lambda url, timeout=5: json.dumps(payload).encode()
        if "searchplayers" in url else b"\x89PNG" + b"x" * 600)
    assert cj._fetch_fighter_bytes("Charles Oliveira")


@pytest.mark.skipif(not shutil.which("ffmpeg"),
                    reason="FFmpeg não instalado")
def test_gera_video_real_curto(tmp_path):
    cfg = cj.clean_config({})
    out = str(tmp_path / "video.mp4")
    result = cj.generate_video(GAMES, cfg, out, day=date(2026, 12, 12),
                               banner_seconds=1)
    assert os.path.getsize(out) > 10000
    assert result["duration_seconds"] == 3 + 1 + 3
    probe = subprocess.run(
        ["ffprobe", "-v", "error", "-show_entries",
         "format=duration:stream=codec_name,width,height",
         "-of", "json", out], capture_output=True, text=True)
    info = json.loads(probe.stdout)
    codecs = {s["codec_name"] for s in info["streams"]}
    assert codecs == {"h264", "aac"}
    video = next(s for s in info["streams"] if s["codec_name"] == "h264")
    assert (video["width"], video["height"]) == (1280, 720)
    assert abs(float(info["format"]["duration"]) - 7) < 1.0


@pytest.mark.skipif(not shutil.which("ffmpeg"),
                    reason="FFmpeg não instalado")
def test_gera_video_sem_jogos_e_sem_musica(tmp_path):
    cfg = cj.clean_config({"music_enabled": False})
    out = str(tmp_path / "vazio.mp4")
    result = cj.generate_video([], cfg, out, day=date(2026, 12, 12))
    assert result["duration_seconds"] == 3 + 6 + 3
    assert os.path.getsize(out) > 10000


@pytest.mark.skipif(not shutil.which("ffmpeg"),
                    reason="FFmpeg não instalado")
def test_gera_video_com_muitos_jogos_sem_estourar_argumento(tmp_path):
    # Regressão: com 88 jogos o -filter_complex único passava do
    # limite de argumento do sistema (Errno 7) e a geração quebrava.
    games = [{"time": f"{8 + i % 14:02d}:{(i * 7) % 60:02d}",
              "title": f"Time {i} x Adversário {i} pelo campeonato",
              "channel_name": f"PREMIERE {2 + i % 6} FHD",
              "sport_label": "Futebol"} for i in range(150)]
    cfg = cj.clean_config({})
    out = str(tmp_path / "muitos.mp4")
    result = cj.generate_video(games, cfg, out, day=date(2026, 12, 12),
                               banner_seconds=1)
    assert result["segments"] == 17  # abertura + 15 páginas + fim
    assert result["duration_seconds"] == 3 + 15 + 3
    assert os.path.getsize(out) > 10000
    probe = subprocess.run(
        ["ffprobe", "-v", "error", "-show_entries", "format=duration",
         "-of", "json", out], capture_output=True, text=True)
    duration = float(json.loads(probe.stdout)["format"]["duration"])
    assert abs(duration - result["duration_seconds"]) < 2.0


def test_rotate_mantem_so_atual_e_anterior(tmp_path):
    token = cj.clean_config({})["token"]
    data_dir = str(tmp_path)
    os.makedirs(cj.video_dir(data_dir))
    first = tmp_path / "novo1.mp4"
    first.write_bytes(b"primeiro")
    cj.rotate_video(data_dir, token, str(first))
    assert open(cj.video_path(data_dir, token), "rb").read() == b"primeiro"
    # lixo de geração antiga é limpo
    junk = os.path.join(cj.video_dir(data_dir), f"{token}.velho.mp4")
    open(junk, "wb").write(b"lixo")
    second = tmp_path / "novo2.mp4"
    second.write_bytes(b"segundo")
    cj.rotate_video(data_dir, token, str(second))
    # mesmo caminho/nome de sempre, conteúdo novo; anterior guardado
    assert open(cj.video_path(data_dir, token), "rb").read() == b"segundo"
    assert open(cj.previous_path(data_dir, token), "rb").read() == b"primeiro"
    assert not os.path.exists(junk)


def test_automatica_no_horario():
    cfg = cj.clean_config({"auto_enabled": True, "auto_time": "06:30"})
    assert cj.schedule_due(cfg, datetime(2026, 12, 12, 6, 30, tzinfo=TZ))
    assert not cj.schedule_due(cfg, datetime(2026, 12, 12, 6, 31, tzinfo=TZ))
    done = cj.clean_config({
        **cfg, "last_run": {"date": "2026-12-12", "time": "06:30",
                            "status": "done", "automatic": True}})
    assert not cj.schedule_due(done, datetime(2026, 12, 12, 6, 30, tzinfo=TZ))
    # geração manual no mesmo dia não bloqueia a automática
    manual = cj.clean_config({
        **cfg, "last_run": {"date": "2026-12-12", "time": "01:00",
                            "status": "done", "automatic": False}})
    assert cj.schedule_due(manual, datetime(2026, 12, 12, 6, 30, tzinfo=TZ))


# ---- Canal no XUI com conexão falsa ----

class FakeCursor:
    def __init__(self, db):
        self.db = db
        self._rows = []
        self.lastrowid = None

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def execute(self, sql, params=None):
        params = list(params or [])
        db = self.db
        db.sql.append((sql, params))
        s = " ".join(sql.split())
        if s.startswith("SELECT id, bouquet_channels FROM bouquets"):
            self._rows = [{"id": 1, "bouquet_channels": json.dumps(
                db.bouquet_channels)}] if params[0] == "CANAIS" else []
        elif "FROM streams_categories" in s and s.startswith("SELECT id"):
            self._rows = list(db.categories)
        elif "MAX(cat_order)" in s:
            self._rows = [{"mx": 7}]
        elif s.startswith("INSERT INTO streams_categories"):
            self.lastrowid = db.next_id()
            db.categories.append({"id": self.lastrowid,
                                  "category_name": params[0]})
            self._rows = []
        elif s.startswith("SHOW COLUMNS FROM streams_servers"):
            self._rows = [{"Field": c} for c in
                          ("server_stream_id", "stream_id", "server_id",
                           "on_demand", "stream_status", "pid")]
        elif s.startswith("SHOW COLUMNS FROM streams"):
            self._rows = [{"Field": c} for c in
                          ("id", "type", "category_id",
                           "stream_display_name", "stream_source",
                           "stream_icon", "notes", "direct_source",
                           "target_container", "order", "added")]
        elif "FROM streams WHERE type=1 AND notes LIKE" in s:
            self._rows = [{"id": sid, "notes": row.get("notes")}
                          for sid, row in db.streams.items()
                          if str(row.get("notes") or "").startswith(
                              cj.MARKER)]
        elif s.startswith("DELETE FROM streams_servers"):
            if "AND server_id=%s" in s:
                db.servers = [r for r in db.servers
                              if not (r["stream_id"] == params[0]
                                      and r["server_id"] == params[1])]
            else:
                db.servers = [r for r in db.servers
                              if r["stream_id"] != params[0]]
            self._rows = []
        elif s.startswith("DELETE FROM streams"):
            db.streams.pop(params[0], None)
            self._rows = []
        elif "MAX(`order`)" in s:
            self._rows = [{"mx": 100}]
        elif s.startswith("INSERT INTO streams("):
            cols = [c.strip("`") for c in
                    s[s.index("(") + 1:s.index(")")].split(",")]
            self.lastrowid = db.next_id()
            db.streams[self.lastrowid] = dict(zip(cols, params))
            self._rows = []
        elif s.startswith("UPDATE streams SET"):
            cols = [part.split("=")[0].strip("`")
                    for part in s[len("UPDATE streams SET "):
                                  s.index(" WHERE")].split(",")]
            row = db.streams[params[len(cols)]]
            row.update(dict(zip(cols, params[:len(cols)])))
            self._rows = []
        elif "COUNT(*) AS n FROM streams_servers" in s:
            self._rows = [{"n": sum(1 for r in db.servers
                                    if r["stream_id"] == params[0])}]
        elif s.startswith("SELECT id, server_name, is_main, enabled"
                          " FROM servers"):
            self._rows = [dict(r) for r in db.xui_servers]
        elif s.startswith("SELECT * FROM streams_servers"):
            if "WHERE stream_id=%s" in s:
                self._rows = [dict(r) for r in db.servers
                              if r["stream_id"] == params[0]]
            else:
                self._rows = [dict(r) for r in db.servers
                              if r["server_id"] == params[0]][:1]
        elif s.startswith("UPDATE streams_servers SET on_demand=1"):
            for r in db.servers:
                if r["stream_id"] == params[0] and \
                        r["server_id"] == params[1]:
                    r["on_demand"] = 1
            self._rows = []
        elif s.startswith("INSERT INTO streams_servers"):
            cols = [c.strip("`") for c in
                    s[s.index("(") + 1:s.index(")")].split(",")]
            db.servers.append(dict(zip(cols, params)))
            self._rows = []
        elif s.startswith("UPDATE bouquets"):
            db.bouquet_channels = json.loads(params[0])
            self._rows = []
        else:  # pragma: no cover - SQL inesperado no teste
            raise AssertionError(f"SQL não esperado: {s}")

    def fetchone(self):
        return self._rows[0] if self._rows else None

    def fetchall(self):
        return self._rows


class FakeConn:
    def __init__(self):
        self.categories = [{"id": 10, "category_name": "⚽ JOGOS DO DIA"}]
        self.streams = {55: {"stream_display_name": "GLOBO HD",
                             "notes": None}}  # canal do cliente
        self.servers = [{"stream_id": 55, "server_id": 1,
                         "on_demand": 0, "stream_status": 1, "pid": 123},
                        {"stream_id": 56, "server_id": 2,
                         "on_demand": 0, "stream_status": 1, "pid": 456}]
        self.xui_servers = [
            {"id": 1, "server_name": "Main Server", "is_main": 1,
             "enabled": 1},
            {"id": 2, "server_name": "LB 1", "is_main": 0,
             "enabled": 1}]
        self.bouquet_channels = [55]
        self.sql = []
        self._next = 100
        self.commits = 0

    def next_id(self):
        self._next += 1
        return self._next

    def cursor(self):
        return FakeCursor(self)

    def commit(self):
        self.commits += 1

    def rollback(self):
        pass

    def close(self):
        pass


def test_canal_criado_uma_vez_e_atualizado_sem_duplicar():
    conn = FakeConn()
    cfg = cj.clean_config({"bouquet": "CANAIS"})
    url = cj.video_url(cfg)
    first = cj.upsert_channel_conn(conn, cfg, url, day=date(2026, 12, 12))
    assert first["created"] is True
    channel_id = first["channel_id"]
    row = conn.streams[channel_id]
    assert row["stream_display_name"] == cj.DEFAULT_NAME
    assert json.loads(row["stream_source"]) == [url]
    assert row["category_id"] == "[10]"
    assert row["direct_source"] == 0
    assert row["target_container"] == ""
    assert row["notes"].startswith(cj.MARKER)
    assert conn.bouquet_channels == [55, channel_id]
    server_row = next(r for r in conn.servers
                      if r["stream_id"] == channel_id)
    assert server_row["on_demand"] == 1
    assert server_row["server_id"] == 1

    # dia seguinte: mesmo canal, mesmo link, sem duplicar nada
    cfg2 = {**cfg, "channel_id": channel_id}
    second = cj.upsert_channel_conn(conn, cfg2, url, day=date(2026, 12, 13))
    assert second == {**first, "created": False}
    assert conn.bouquet_channels == [55, channel_id]
    assert len([r for r in conn.streams.values()
                if str(r.get("notes") or "").startswith(cj.MARKER)]) == 1
    # canal do cliente intacto
    assert conn.streams[55]["stream_display_name"] == "GLOBO HD"


def test_canal_sem_buque_recusa():
    conn = FakeConn()
    with pytest.raises(ValueError):
        cj.upsert_channel_conn(conn, cj.clean_config({}), "https://x/v.mp4")


# ---- Trava entre funções + conflito de horário ----

class FakeDB:
    def __init__(self, jobs=None, settings=None):
        self.jobs = jobs or []
        self.settings = settings or {}
        self.logs = []

    def running_jobs(self):
        return [j for j in self.jobs if j["status"] == "running"]

    def get_job(self, job_id):
        return next((j for j in self.jobs if j["id"] == job_id), None)

    def log(self, message, level="info", job_id=None):
        self.logs.append(message)

    def get_setting(self, key):
        return self.settings.get(key)

    def set_setting(self, key, value):
        self.settings[key] = value


def test_trava_entre_funcoes_cobre_canal_de_jogos(monkeypatch):
    db = FakeDB(jobs=[{"id": "j1", "kind": "movie", "status": "running",
                       "started_at": "2026-12-12T12:00:00"}])
    monkeypatch.setattr(panel_api, "db", db)
    with pytest.raises(HTTPException) as exc:
        panel_api._guard_heavy({}, panel_api._heavy_label("canal-jogos"),
                               hard_kinds=("canal-jogos",))
    assert exc.value.detail["code"] == "heavy_running"
    assert "sincronia de filmes" in exc.value.detail["message"]
    # duplicado do próprio canal de jogos: recusado direto
    db.jobs = [{"id": "j2", "kind": "canal-jogos", "status": "running",
                "started_at": "2026-12-12T12:00:00"}]
    with pytest.raises(HTTPException) as exc:
        panel_api._guard_heavy({"confirm_heavy": True},
                               panel_api._heavy_label("canal-jogos"),
                               hard_kinds=("canal-jogos",))
    assert "canal de jogos" in exc.value.detail


def test_conflito_de_horario_da_automatica(monkeypatch):
    # Jogos do dia automático já ocupa 05:00 neste painel.
    settings = {"jogos_do_dia_config": json.dumps(
        {"bouquet": "CANAIS", "auto_enabled": True, "auto_time": "05:00"})}
    db = FakeDB(settings=settings)
    monkeypatch.setattr(panel_api, "db", db)
    monkeypatch.setattr(panel_api.backup_tg, "load_config",
                        lambda db_, data_dir: {"auto_time": "03:30",
                                               "auto_weekday": -1,
                                               "auto_enabled": False})
    with pytest.raises(HTTPException) as exc:
        panel_api._check_auto_conflict(
            "canal-jogos-auto", "o canal de jogos automático", "05:00")
    assert "Jogos do dia" in exc.value.detail
    # horário livre passa; desligada não ocupa
    panel_api._check_auto_conflict(
        "canal-jogos-auto", "o canal de jogos automático", "06:30")
    panel_api._check_auto_conflict(
        "canal-jogos-auto", "o canal de jogos automático", "05:00",
        enabled=False)


def test_canal_nos_servidores_escolhidos_e_mudanca_de_escolha():
    conn = FakeConn()
    cfg = cj.clean_config({"bouquet": "CANAIS", "servers": [2, 2, "x", -1]})
    # escolha salva validada: sem repetir, só ids positivos
    assert cfg["servers"] == [2]
    url = cj.video_url(cfg)
    first = cj.upsert_channel_conn(conn, cfg, url, day=date(2026, 12, 12))
    channel_id = first["channel_id"]
    assert [s["id"] for s in first["servers"]] == [2]
    links = [r for r in conn.servers if r["stream_id"] == channel_id]
    assert [(r["server_id"], r["on_demand"]) for r in links] == [(2, 1)]

    # muda a escolha para principal + balanceamento: mesmo canal,
    # vínculos atualizados sem duplicar
    cfg2 = {**cfg, "channel_id": channel_id, "servers": [1, 2]}
    second = cj.upsert_channel_conn(conn, cfg2, url, day=date(2026, 12, 13))
    assert second["channel_id"] == channel_id
    assert second["created"] is False
    links = [r for r in conn.servers if r["stream_id"] == channel_id]
    assert sorted(r["server_id"] for r in links) == [1, 2]
    assert all(r["on_demand"] == 1 for r in links)

    # vínculo existente fora de ON DEMAND volta para ON DEMAND
    for r in conn.servers:
        if r["stream_id"] == channel_id:
            r["on_demand"] = 0
    # volta para só o principal: o vínculo do balanceamento sai,
    # o canal continua um só e o do cliente intacto
    cfg3 = {**cfg, "channel_id": channel_id, "servers": []}
    third = cj.upsert_channel_conn(conn, cfg3, url, day=date(2026, 12, 14))
    assert [s["id"] for s in third["servers"]] == [1]
    links = [r for r in conn.servers if r["stream_id"] == channel_id]
    assert [(r["server_id"], r["on_demand"]) for r in links] == [(1, 1)]
    assert len([r for r in conn.streams.values()
                if str(r.get("notes") or "").startswith(cj.MARKER)]) == 1
    assert {r["stream_id"] for r in conn.servers} >= {55, 56}


def test_variacoes_de_nome_do_time():
    assert "Athletico Paranaense" in cj.team_name_variants("Athletico-PR")
    assert "Atlético Mineiro" in cj.team_name_variants("Atlético-MG")
    assert "Red Bull Bragantino" in cj.team_name_variants("Bragantino")
    assert "Al Nassr" in cj.team_name_variants("Al-Nassr")
    assert "Sao Paulo" in cj.team_name_variants("São Paulo")


def test_escudo_falha_temporaria_nao_vira_cache_negativo(tmp_path):
    cache = str(tmp_path / "escudos")
    calls = []

    def flaky(team):
        calls.append(team)
        if len(calls) == 1:
            raise cj._BadgeTransient(team)
        return b"\x89PNG" + b"x" * 600

    # primeira vez falha (temporário): sem escudo e SEM cache negativo
    assert cj.badge_path("Fluminense", cache, fetch=flaky) is None
    assert not cj._has_negative_cache(cache, "Fluminense")
    # segunda vez busca de novo e encontra
    assert cj.badge_path("Fluminense", cache, fetch=flaky)
    assert calls == ["Fluminense", "Fluminense"]


def test_collect_badges_segunda_rodada_e_progresso(tmp_path):
    cache = str(tmp_path / "escudos")
    attempts = {}

    def flaky(team):
        attempts[team] = attempts.get(team, 0) + 1
        if team == "Santos" and attempts[team] == 1:
            raise cj._BadgeTransient(team)
        return b"\x89PNG" + b"x" * 600

    games = [{"title": "Santos x Botafogo"},
             {"title": "Cruzeiro x Internacional"}]
    progress = []
    cj.time.sleep = lambda _s: None
    try:
        results = cj.collect_badges(
            games, cache, fetch=flaky,
            progress_cb=lambda d, t, f: progress.append((d, t, f)))
    finally:
        import time as _time
        cj.time.sleep = _time.sleep
    assert all(results.values()) and len(results) == 4
    assert attempts["Santos"] == 2
    assert progress and progress[-1][1] == 4


def test_biblioteca_escudos_reaproveita_sem_buscar_fora(tmp_path):
    library = str(tmp_path / "biblioteca-escudos")
    calls = []

    def fetch(team):
        calls.append(team)
        return b"\x89PNG" + b"x" * 600

    path = cj.badge_path("Atlético-MG", library, fetch=fetch)
    assert path and calls == ["Atlético-MG"]
    # próxima geração (qualquer painel): instantâneo, sem chamada
    # externa — inclusive pelo apelido e pelo nome sem acento
    def proibido(team):
        raise AssertionError("não pode buscar fora")
    assert cj.badge_path("Atlético-MG", library, fetch=proibido) == path
    assert cj.badge_path("Atlético Mineiro", library,
                         fetch=proibido) == path
    assert cj.badge_path("atletico mg", library, fetch=proibido) == path
    # foto de lutador mora na mesma biblioteca
    photo = cj.fighter_photo_path(
        "Charles do Bronx", library,
        fetch=lambda _n: b"\x89PNG" + b"y" * 600)
    assert photo and cj.fighter_photo_path(
        "Charles do Bronx", library, fetch=proibido) == photo
    stats = cj.badge_library_stats(library)
    assert stats["escudos"] == 1 and stats["lutadores"] == 1


def test_biblioteca_migra_cache_antigo_sem_perder(tmp_path):
    legacy = tmp_path / "escudos-times"
    legacy.mkdir()
    png, _none = cj._badge_cache_paths(str(legacy), "Flamengo")
    with open(png, "wb") as f:
        f.write(b"\x89PNG" + b"x" * 600)
    library = cj.badge_library_dir(str(tmp_path))
    assert library.endswith("biblioteca-escudos")
    # escudo antigo reaproveitado sem buscar fora e entra no índice
    def proibido(team):
        raise AssertionError("não pode buscar fora")
    assert cj.badge_path("Flamengo", library, fetch=proibido)
    assert cj.badge_path("CR Flamengo", library, fetch=proibido)
    assert cj.badge_library_stats(library)["escudos"] == 1
    # cache antigo continua no lugar como reserva
    assert os.path.exists(png)


def test_precarga_biblioteca_conta_e_nao_rebusca(tmp_path):
    library = str(tmp_path / "biblioteca-escudos")
    calls = []

    def fetch(team):
        calls.append(team)
        if team == "Time Inventado":
            return None
        return b"\x89PNG" + b"x" * 600

    teams = ["Flamengo", "Palmeiras", "Time Inventado"]
    result = cj.preload_badge_library(library, fetch=fetch, teams=teams)
    assert result["total"] == 3 and result["com_escudo"] == 2
    assert result["sem_escudo"] == 1 and result["ja_estavam"] == 0
    assert result["biblioteca"]["escudos"] == 2
    # rodar de novo: quem já está na biblioteca não é rebuscado
    calls.clear()
    again = cj.preload_badge_library(library, fetch=fetch, teams=teams)
    assert again["ja_estavam"] == 2 and "Flamengo" not in calls
    # lista de pré-carga cobre Brasil, América do Sul e Europa
    assert len(cj.PRELOAD_TEAMS) > 120
    assert "Flamengo" in cj.PRELOAD_TEAMS
    assert "River Plate" in cj.PRELOAD_TEAMS
    assert "Real Madrid" in cj.PRELOAD_TEAMS


def test_foto_lutador_variacoes_e_wikipedia(monkeypatch):
    # Variações: sem apelido, primeiro+último, sem acento.
    assert cj.fighter_name_variants("Charles do Bronx Oliveira")[0] == \
        "Charles do Bronx Oliveira"
    assert "Charles Oliveira" in cj.fighter_name_variants(
        "Charles do Bronx Oliveira")
    # TheSportsDB só conhece o homônimo do futebol; a Wikipédia
    # (página do lutador) salva a foto.
    def fake_get(url, timeout=12):
        if "searchplayers" in url:
            return json.dumps({"player": [
                {"strPlayer": "Diego Lopes", "strSport": "Soccer",
                 "strThumb": "https://exemplo/futebol.jpg"}]}).encode()
        if "wikipedia" in url:
            return json.dumps({"query": {"pages": {"1": {
                "title": "Diego Lopes (fighter)",
                "extract": "Diego Lopes is a Brazilian professional "
                           "mixed martial artist in the UFC.",
                "thumbnail": {"source": "https://exemplo/diego.jpg"}}}}
            }).encode()
        return b"\xff\xd8\xff" + b"x" * 600
    monkeypatch.setattr(cj, "_http_get", fake_get)
    assert cj._fetch_fighter_bytes("Diego Lopes", sleep=lambda s: None)


def test_fotos_lutadores_segunda_rodada(tmp_path):
    games = [{"title": "UFC Fight Night: Charles Oliveira x Diego Lopes"}]
    calls = []
    def fetch(name):
        calls.append(name)
        if calls.count(name) == 1:
            raise cj._BadgeTransient(name)  # falha temporária
        return b"\x89PNG" + b"x" * 600
    monkeypatch_sleep = cj.time.sleep
    cj.time.sleep = lambda s: None
    try:
        results = cj.collect_fighter_photos(
            games, str(tmp_path), fetch=fetch)
    finally:
        cj.time.sleep = monkeypatch_sleep
    assert all(results.values()) and len(results) == 2
