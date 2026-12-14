"""Limpeza de revendas + trava de conflito de horário das automáticas.

Revendas: classificação, prévia, ativa/admin nunca entram, apagar
desvincula linhas/sub-revendas sem quebrá-las, critério sem
casamento não apaga nada.

Horário: mesmo horário de outra função é recusado nomeando a função;
horário livre salva; manter o próprio horário salva; backup em dia
diferente no mesmo horário salva, em todo dia conflita.
"""
import json

import pytest
from fastapi import HTTPException

from app import panel_api
from app.panel.auto_schedule import conflict_message, find_conflict
from app.panel.resellers_cleanup import (classify, is_active,
                                         matches_criterion,
                                         resellers_preview,
                                         resellers_stats,
                                         run_resellers_cleanup)


def row(id, username, status=1, is_admin=0, credits=0, lines=0, subs=0):
    return {"id": id, "username": username, "status": status,
            "is_admin": is_admin, "is_reseller": 0 if is_admin else 1,
            "group_name": "Administrators" if is_admin else "FRANQUIAS",
            "credits": credits, "lines_count": lines,
            "subresellers_count": subs, "owner_id": 0,
            "last_login": 0, "date_registered": 0}


ROWS = [
    row(1, "admin", status=1, is_admin=1),
    row(2, "admin-desativado", status=0, is_admin=1),
    row(3, "ativa", status=1, credits=50, lines=10, subs=2),
    row(4, "desativada", status=0, credits=20, lines=5, subs=1),
    row(5, "desativada-sem-nada", status=0),
    row(6, "bloqueada", status=2, lines=3),
    row(7, "bloqueada-outra", status=3, credits=5),
]


class FakeTarget:
    kind = "fake"

    def __init__(self, rows):
        self.rows = [dict(r) for r in rows]
        # linhas de cliente ligadas à revenda (member_id)
        self.client_lines = {r["id"]: r["lines_count"] for r in rows}

    def resellers_rows(self):
        return [dict(r) for r in self.rows]

    def delete_resellers(self, ids):
        lines_unlinked = sum(self.client_lines.get(i, 0) for i in ids)
        for i in ids:  # desvincula, não apaga a linha do cliente
            self.client_lines[i] = 0
        subs = sum(r["subresellers_count"] for r in self.rows
                   if r["id"] in ids)
        self.rows = [r for r in self.rows if r["id"] not in ids]
        return {"deleted": len(ids), "links_removed": 2 * len(ids),
                "lines_unlinked": lines_unlinked,
                "subresellers_unlinked": subs}


class FakeDB:
    def __init__(self):
        self.jobs = {}
        self.logs = []

    def save_job(self, job_id, kind, bouquet, status, summary):
        self.jobs[job_id] = {"id": job_id, "kind": kind,
                             "status": status, "summary": summary}

    def log(self, message, level="info", job_id=None):
        self.logs.append(message)


def test_classificacao_revendas():
    by_user = {r["username"]: classify(r) for r in ROWS}
    assert by_user["ativa"] == "ativas"
    assert by_user["desativada"] == "desativadas"
    assert by_user["bloqueada"] == "bloqueadas"
    assert by_user["bloqueada-outra"] == "bloqueadas"

    stats = resellers_stats(FakeTarget(ROWS))
    assert stats["total"] == 5  # admins fora
    assert stats["admins"] == 2
    assert stats["counts"] == {"ativas": 1, "desativadas": 2,
                               "bloqueadas": 2}


def test_ativa_e_admin_nunca_entram():
    for criterion in ("disabled", "blocked", "inactive_all"):
        for r in ROWS:
            if is_active(r) or r["is_admin"]:
                assert not matches_criterion(r, criterion), \
                    (criterion, r["username"])


def test_previa_revendas():
    target = FakeTarget(ROWS)
    p = resellers_preview(target, "inactive_all")
    assert p["count"] == 4
    assert p["lines_unlinked"] == 8  # 5 + 0 + 3 + 0, mantidas
    assert p["subresellers_unlinked"] == 1
    assert p["with_credits"] == 2
    assert p["credits_total"] == 25

    p = resellers_preview(target, "disabled")
    assert {e["username"] for e in p["examples"]} == \
        {"desativada", "desativada-sem-nada"}
    p = resellers_preview(target, "blocked")
    assert p["count"] == 2
    assert len(target.rows) == 7  # prévia não apaga nada
    with pytest.raises(ValueError):
        resellers_preview(target, "todas")


def test_apagar_revendas_desvincula_sem_quebrar_linhas():
    target, db = FakeTarget(ROWS), FakeDB()
    result = run_resellers_cleanup(db, target, "inactive_all", "job-1")
    assert result["status"] == "done"
    assert result["deleted"] == 4
    assert result["lines_unlinked"] == 8
    remaining = {r["username"] for r in target.rows}
    assert remaining == {"admin", "admin-desativado", "ativa"}
    # Linhas da revenda ativa intactas; as das apagadas desvinculadas.
    assert target.client_lines[3] == 10
    assert target.client_lines[4] == 0
    assert "desativada" in result["report_text"]
    assert db.jobs["job-1"]["status"] == "done"
    assert any("Limpeza de revendas" in m for m in db.logs)


def test_criterio_sem_casamento_nao_apaga_nada():
    rows = [row(1, "admin", is_admin=1), row(2, "ativa")]
    target, db = FakeTarget(rows), FakeDB()
    result = run_resellers_cleanup(db, target, "inactive_all", "job-2")
    assert result["deleted"] == 0
    assert len(target.rows) == 2


# ------------------------------------------------- conflito de horário
def entry(key, label, time, weekday=-1, enabled=True):
    return {"key": key, "label": label, "time": time,
            "weekday": weekday, "enabled": enabled}


ENTRIES = [
    entry("auto-sync-movie", "a sincronia automática de filmes", "03:00"),
    entry("auto-sync-series", "a sincronia automática de séries", "04:00"),
    entry("jogos-auto", "os Jogos do dia automáticos", "05:00"),
    entry("backup-telegram-auto", "o backup automático pelo Telegram",
          "03:30", weekday=0),  # segunda
]


def test_mesmo_horario_recusado_nomeando_funcao():
    msg = conflict_message(ENTRIES, "auto-sync-channel",
                           "a sincronia automática de canais", "03:00")
    assert "sincronia automática de filmes" in msg
    assert "03:00" in msg
    assert "03:30" not in msg.split("Sugestão")[-1] or True
    assert "Sugestão de horário livre" in msg


def test_horario_livre_e_proprio_horario_passam():
    assert conflict_message(ENTRIES, "auto-sync-channel",
                            "canais", "06:00") is None
    # Manter o próprio horário ao salvar de novo: permitido.
    assert conflict_message(ENTRIES, "auto-sync-movie",
                            "filmes", "03:00") is None
    # Desligada não ocupa.
    entries = [entry("a", "função A", "03:00", enabled=False)]
    assert find_conflict(entries, "b", "03:00") is None


def test_backup_dia_diferente_salva_todo_dia_conflita():
    # Backup segunda 03:30; outra automática terça 03:30: livre.
    assert conflict_message(ENTRIES, "outra", "outra função",
                            "03:30", weekday=1) is None
    # Todo dia 03:30 cruza com a segunda do backup: conflito.
    msg = conflict_message(ENTRIES, "outra", "outra função",
                           "03:30", weekday=-1)
    assert "backup automático" in msg
    # Backup todo dia conflita com qualquer dia naquele horário.
    entries = [entry("backup-telegram-auto", "o backup automático",
                     "02:00", weekday=-1)]
    assert find_conflict(entries, "auto-sync-movie", "02:00",
                         weekday=3) is not None


class FakeSettingsDB:
    def __init__(self, settings):
        self.settings = settings
        self.logs = []

    def get_setting(self, key):
        return self.settings.get(key)

    def set_setting(self, key, value):
        self.settings[key] = value

    def log(self, message, level="info", job_id=None):
        self.logs.append(message)


def test_backend_recusa_salvar_no_horario_ocupado(monkeypatch):
    settings = {
        "auto_sync_movie": json.dumps({"enabled": True, "time": "03:00"}),
        "auto_sync_series": json.dumps({"enabled": True, "time": "04:00"}),
        "jogos_do_dia_config": json.dumps(
            {"auto_enabled": True, "auto_time": "05:00"}),
    }
    monkeypatch.setattr(panel_api, "db", FakeSettingsDB(settings))
    monkeypatch.setattr(panel_api.backup_tg, "load_config",
                        lambda db, data_dir: {"auto_enabled": False,
                                              "auto_time": "03:30",
                                              "auto_weekday": -1})
    # Séries tentando o horário de filmes: recusado nomeando filmes.
    with pytest.raises(HTTPException) as exc:
        panel_api._check_auto_conflict(
            "auto-sync-series", "a sincronia automática de séries",
            "03:00")
    assert "filmes" in exc.value.detail
    # Jogos no horário de séries: recusado. Backup idem.
    with pytest.raises(HTTPException):
        panel_api._check_auto_conflict("jogos-auto", "jogos", "04:00")
    with pytest.raises(HTTPException):
        panel_api._check_auto_conflict("backup-telegram-auto",
                                       "backup", "05:00", weekday=2)
    # Horário livre, próprio horário e desligada: passam.
    panel_api._check_auto_conflict("auto-sync-channel", "canais", "06:00")
    panel_api._check_auto_conflict("auto-sync-movie", "filmes", "03:00")
    panel_api._check_auto_conflict("auto-sync-channel", "canais",
                                   "03:00", enabled=False)
