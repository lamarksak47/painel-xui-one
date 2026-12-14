"""Distância mínima de 30 minutos entre funções automáticas.

Regra do Alan: sincronia às 03:00, outra automática às 03:20 não
vai; só a partir de 30 minutos de diferença, como tempo de
segurança. Vale antes e depois, inclusive na virada da meia-noite.
"""
import json

import pytest
from fastapi import HTTPException

from app import panel_api
from app.panel.auto_schedule import (conflict_message, find_conflict,
                                     suggest_free_time)


def entry(key, label, time, weekday=-1, enabled=True):
    return {"key": key, "label": label, "time": time,
            "weekday": weekday, "enabled": enabled}


FILMES = [entry("auto-sync-movie",
                "a sincronia automática de filmes", "03:00")]


def test_20_minutos_depois_recusa_nomeando_e_sugerindo():
    msg = conflict_message(FILMES, "auto-sync-series",
                           "a sincronia automática de séries", "03:20")
    assert "filmes" in msg
    assert "03:00" in msg
    assert "30 minutos" in msg
    # Livre mais próximo respeitando os 30 min: 03:30.
    assert "Sugestão de horário livre próximo: 03:30" in msg


def test_exatamente_30_minutos_aceita():
    assert conflict_message(FILMES, "auto-sync-series",
                            "séries", "03:30") is None
    assert conflict_message(FILMES, "auto-sync-series",
                            "séries", "02:30") is None


def test_15_minutos_antes_recusa():
    msg = conflict_message(FILMES, "auto-sync-series",
                           "séries", "02:45")
    assert "filmes" in msg and "03:00" in msg
    # Mais próximo livre: 02:30 (15 min para trás).
    assert "Sugestão de horário livre próximo: 02:30" in msg


def test_mesmo_horario_continua_recusado():
    msg = conflict_message(FILMES, "auto-sync-series",
                           "séries", "03:00")
    assert "Horário ocupado" in msg and "filmes" in msg


def test_virada_de_meia_noite():
    entries = [entry("jogos-auto", "os Jogos do dia automáticos",
                     "23:50")]
    # 00:10 está a 20 minutos de 23:50, virando o dia: recusa.
    msg = conflict_message(entries, "auto-sync-movie",
                           "filmes", "00:10")
    assert "Jogos do dia" in msg and "23:50" in msg
    # 00:20 está exatamente a 30 minutos: aceita.
    assert conflict_message(entries, "auto-sync-movie",
                            "filmes", "00:20") is None
    # Sugestão a partir de 00:10 respeita a virada: 00:20.
    assert suggest_free_time(entries, "auto-sync-movie",
                             "00:10") == "00:20"


def test_propria_funcao_reeditar_e_desligada_nao_bloqueia():
    # Reeditar a mesma função mantendo o horário: salva.
    assert conflict_message(FILMES, "auto-sync-movie",
                            "filmes", "03:00") is None
    # Automática desligada não ocupa nem exige distância.
    entries = [entry("a", "função A", "03:00", enabled=False)]
    assert find_conflict(entries, "b", "03:10") is None


def test_backup_semanal_so_mesmo_dia_diario_qualquer_dia():
    # Backup segunda 03:00; outra automática terça 03:20: livre.
    semanal = [entry("backup-telegram-auto",
                     "o backup automático pelo Telegram", "03:00",
                     weekday=0)]
    assert conflict_message(semanal, "outra", "outra função",
                            "03:20", weekday=1) is None
    # Na segunda, a 20 minutos: recusa nomeando o backup.
    msg = conflict_message(semanal, "outra", "outra função",
                           "03:20", weekday=0)
    assert "backup automático" in msg
    # Backup diário conflita com qualquer dia a menos de 30 min.
    diario = [entry("backup-telegram-auto",
                    "o backup automático pelo Telegram", "03:00",
                    weekday=-1)]
    assert find_conflict(diario, "outra", "03:20",
                         weekday=3) is not None


def test_horarios_do_alan_continuam_validos():
    # Filmes 03:00, séries 04:00, Jogos do dia 05:00: 1h de
    # distância, nada quebra ao reeditar qualquer uma delas.
    entries = [
        entry("auto-sync-movie", "filmes", "03:00"),
        entry("auto-sync-series", "séries", "04:00"),
        entry("jogos-auto", "jogos", "05:00"),
    ]
    for key, label, time in (("auto-sync-movie", "filmes", "03:00"),
                             ("auto-sync-series", "séries", "04:00"),
                             ("jogos-auto", "jogos", "05:00")):
        assert conflict_message(entries, key, label, time) is None


class FakeSettingsDB:
    def __init__(self, settings):
        self.settings = settings

    def get_setting(self, key):
        return self.settings.get(key)

    def set_setting(self, key, value):
        self.settings[key] = value

    def log(self, message, level="info", job_id=None):
        pass


def test_backend_recusa_a_menos_de_30_minutos(monkeypatch):
    settings = {
        "auto_sync_movie": json.dumps(
            {"enabled": True, "time": "03:00"}),
        "auto_sync_series": json.dumps(
            {"enabled": True, "time": "04:00"}),
        "jogos_do_dia_config": json.dumps(
            {"auto_enabled": True, "auto_time": "05:00"}),
    }
    monkeypatch.setattr(panel_api, "db", FakeSettingsDB(settings))
    monkeypatch.setattr(
        panel_api.backup_tg, "load_config",
        lambda db, data_dir: {"auto_enabled": False,
                              "auto_time": "03:30",
                              "auto_weekday": -1})
    # Canais às 03:20, a 20 min de filmes: recusado.
    with pytest.raises(HTTPException) as exc:
        panel_api._check_auto_conflict(
            "auto-sync-channel",
            "a sincronia automática de canais", "03:20")
    assert "filmes" in exc.value.detail
    assert "30 minutos" in exc.value.detail
    # Exatamente 30 min de filmes e de séries: passa.
    panel_api._check_auto_conflict("auto-sync-channel", "canais",
                                   "03:30")
    # Reeditar filmes no próprio horário: passa.
    panel_api._check_auto_conflict("auto-sync-movie", "filmes",
                                   "03:00")
    # Desligada a menos de 30 min: passa.
    panel_api._check_auto_conflict("auto-sync-channel", "canais",
                                   "03:20", enabled=False)
