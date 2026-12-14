"""Ferramenta de limpeza de linhas.

Banco alvo mockado: classificação das cinco categorias, prévia por
critério, linha ativa/válida nunca entra, apagar limpa vínculos e
critério sem casamento não apaga nada.
"""
import time

import pytest

from app.panel.lines_cleanup import (classify, is_active_valid,
                                     lines_preview, lines_stats,
                                     matches_criterion,
                                     run_lines_cleanup)

NOW = 1_800_000_000  # instante fixo p/ teste determinístico
DAY = 86400


def row(id, username, enabled=1, admin_enabled=1, exp=None, trial=0):
    return {"id": id, "username": username, "enabled": enabled,
            "admin_enabled": admin_enabled, "exp_date": exp,
            "is_trial": trial, "created_at": NOW - 900 * DAY}


ROWS = [
    row(1, "ativa", exp=NOW + 30 * DAY),
    row(2, "ativa-sem-vencimento", exp=None),
    row(3, "desativada", enabled=0, exp=NOW + 30 * DAY),
    row(4, "desativada-admin", admin_enabled=0, exp=NOW + 30 * DAY),
    row(5, "vencida-recente", exp=NOW - 10 * DAY),
    row(6, "vencida-antiga", exp=NOW - 400 * DAY),
    row(7, "vencida-desativada", enabled=0, exp=NOW - 500 * DAY),
    row(8, "teste-ativo", exp=NOW + DAY, trial=1),
    row(9, "teste-vencido", exp=NOW - DAY, trial=1),
    row(10, "teste-desativado", enabled=0, exp=NOW + DAY, trial=1),
]


class FakeTarget:
    kind = "fake"

    def __init__(self, rows):
        self.rows = [dict(r) for r in rows]
        self.links = {r["id"]: 3 for r in rows}  # atividade/logs

    def lines_rows(self):
        return [dict(r) for r in self.rows]

    def delete_lines(self, ids):
        removed_links = sum(self.links.pop(i, 0) for i in ids)
        self.rows = [r for r in self.rows if r["id"] not in ids]
        return removed_links


class FakeDB:
    def __init__(self):
        self.jobs = {}
        self.logs = []

    def save_job(self, job_id, kind, bouquet, status, summary):
        self.jobs[job_id] = {"id": job_id, "kind": kind,
                             "status": status, "summary": summary}

    def log(self, message, level="info", job_id=None):
        self.logs.append(message)


def test_classificacao_cinco_categorias():
    by_user = {r["username"]: classify(r, NOW) for r in ROWS}
    assert by_user["ativa"] == "ativas"
    assert by_user["ativa-sem-vencimento"] == "ativas"
    assert by_user["desativada"] == "desativadas"
    assert by_user["desativada-admin"] == "desativadas"
    assert by_user["vencida-recente"] == "vencidas"
    assert by_user["vencida-antiga"] == "vencidas"
    assert by_user["vencida-desativada"] == "vencidas"
    assert by_user["teste-ativo"] == "testes_ativos"
    assert by_user["teste-vencido"] == "testes_desativados"
    assert by_user["teste-desativado"] == "testes_desativados"

    stats = lines_stats(FakeTarget(ROWS), now=NOW)
    assert stats["total"] == 10
    assert stats["counts"] == {"ativas": 2, "desativadas": 2,
                               "vencidas": 3, "testes_ativos": 1,
                               "testes_desativados": 2}


def test_linha_ativa_valida_nunca_entra():
    for criterion in ("expired_days", "trials_dead", "disabled"):
        for r in ROWS:
            if is_active_valid(r, NOW):
                assert not matches_criterion(r, criterion, 1, NOW), \
                    (criterion, r["username"])


def test_previa_por_criterio():
    target = FakeTarget(ROWS)
    p = lines_preview(target, "expired_days", 365, now=NOW)
    assert p["count"] == 2  # vencida-antiga + vencida-desativada
    assert {e["username"] for e in p["examples"]} == \
        {"vencida-antiga", "vencida-desativada"}

    p = lines_preview(target, "expired_days", 5, now=NOW)
    assert p["count"] == 3

    p = lines_preview(target, "trials_dead", 365, now=NOW)
    assert p["count"] == 2
    assert set(p["usernames"]) == {"teste-vencido", "teste-desativado"}

    p = lines_preview(target, "disabled", 365, now=NOW)
    assert p["count"] == 3  # desativada, desativada-admin, vencida-desativada
    # Prévia não apaga nada.
    assert len(target.rows) == 10


def test_criterio_invalido():
    with pytest.raises(ValueError):
        lines_preview(FakeTarget(ROWS), "todas", 365, now=NOW)
    with pytest.raises(ValueError):
        lines_preview(FakeTarget(ROWS), "expired_days", -1, now=NOW)


def test_apagar_limpa_vinculos_e_mantem_ativas():
    target, db = FakeTarget(ROWS), FakeDB()
    result = run_lines_cleanup(db, target, "expired_days", 365,
                               "job-1", now=NOW)
    assert result["status"] == "done"
    assert result["deleted"] == 2
    assert result["links_removed"] == 6  # 3 registros por linha
    remaining = {r["username"] for r in target.rows}
    assert "ativa" in remaining and "teste-ativo" in remaining
    assert "vencida-antiga" not in remaining
    assert "vencida-recente" in remaining  # venceu há só 10 dias
    assert "vencida-antiga" in result["report_text"]
    assert db.jobs["job-1"]["status"] == "done"
    assert any("Limpeza de linhas" in m for m in db.logs)


def test_apagar_testes_mortos():
    target, db = FakeTarget(ROWS), FakeDB()
    result = run_lines_cleanup(db, target, "trials_dead", 365,
                               "job-2", now=NOW)
    assert result["deleted"] == 2
    remaining = {r["username"] for r in target.rows}
    assert "teste-ativo" in remaining
    assert "teste-vencido" not in remaining


def test_criterio_sem_casamento_nao_apaga_nada():
    rows = [row(1, "ativa", exp=NOW + 30 * DAY),
            row(2, "teste-ativo", exp=NOW + DAY, trial=1)]
    target, db = FakeTarget(rows), FakeDB()
    result = run_lines_cleanup(db, target, "disabled", 365,
                               "job-3", now=NOW)
    assert result["deleted"] == 0
    assert len(target.rows) == 2
    assert result["status"] == "done"


def test_exp_date_formatos():
    # epoch como texto, datetime e zero (sem vencimento)
    assert classify(row(1, "a", exp=str(NOW - DAY)), NOW) == "vencidas"
    assert classify(row(2, "b", exp=0), NOW) == "ativas"
    from datetime import datetime, timezone
    dt = datetime.fromtimestamp(NOW - DAY, timezone.utc)
    assert classify(row(3, "c", exp=dt), NOW) == "vencidas"


def test_vencidas_zero_e_um_dia():
    # 0 dias = todas as vencidas nao-teste; 1 dia protege quem
    # venceu ontem (cliente pode voltar), como o Alan pediu.
    rows = ROWS + [row(11, "venceu-ontem", exp=NOW - 12 * 3600),
                   row(12, "sem-data", exp=None, enabled=0)]
    p = lines_preview(FakeTarget(rows), "expired_days", 0, now=NOW)
    assert set(p["usernames"]) == {"vencida-recente", "vencida-antiga",
                                   "vencida-desativada", "venceu-ontem"}
    p = lines_preview(FakeTarget(rows), "expired_days", 1, now=NOW)
    assert "venceu-ontem" not in p["usernames"]
    assert p["count"] == 3
