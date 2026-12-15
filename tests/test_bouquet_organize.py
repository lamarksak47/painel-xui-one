"""Ferramenta Organizar buquês.

Alvo falso em memória: mover sai da origem e entra no fim do
destino sem duplicar nem bagunçar a ordem, só adicionar mantém a
origem, origem Todos, já no destino pulado, prévia com números
certos e isolamento (alvo de um painel não enxerga o outro).
"""
import json

import pytest

from app.panel.bouquet_organize import (bouquet_overview,
                                        bouquet_preview,
                                        run_bouquet_organize)

CATEGORIES = [
    {"id": 10, "name": "ABERTOS", "is_adult": False},
    {"id": 11, "name": "ADULTO", "is_adult": True},
]


class FakeTarget:
    kind = "fake"

    def __init__(self):
        # Buquê 1 normal, buquê 2 adulto, buquê 3 filmes TV.
        # Canal 3 é adulto no meio do normal; canal 4 já está nos
        # dois; canal 5 não está em buquê nenhum.
        self.bouquets = [
            {"id": 1, "name": "NORMAL",
             "order": [1, 2, 3, 4]},
            {"id": 2, "name": "ADULTO",
             "order": [4, 6]},
            {"id": 3, "name": "FILMES TV",
             "order": [2, 7]},
        ]
        self.channels = [
            {"id": 1, "name": "Globo", "category_id": "[10]"},
            {"id": 2, "name": "SBT", "category_id": "[10]"},
            {"id": 3, "name": "Adulto X", "category_id": "[11]"},
            {"id": 4, "name": "Adulto Y", "category_id": "[11]"},
            {"id": 5, "name": "Solto", "category_id": "[10]"},
            {"id": 6, "name": "Adulto Z", "category_id": "[11]"},
            {"id": 7, "name": "Cinema", "category_id": "[10]"},
        ]
        self.applied = []

    def bouquet_snapshot(self):
        return {
            "bouquets": [{"id": b["id"], "bouquet_name": b["name"],
                          "bouquet_channels": json.dumps(b["order"])}
                         for b in self.bouquets],
            "categories": [dict(c) for c in CATEGORIES],
            "channels": [dict(c) for c in self.channels],
        }

    def apply_bouquet_lists(self, lists):
        self.applied.append(dict(lists))
        for bouquet in self.bouquets:
            if bouquet["id"] in lists:
                bouquet["order"] = list(lists[bouquet["id"]])

    def order(self, bouquet_id):
        return next(b["order"] for b in self.bouquets
                    if b["id"] == bouquet_id)


class FakeDB:
    def __init__(self):
        self.jobs = {}
        self.logs = []

    def save_job(self, job_id, kind, bouquet, status, summary):
        self.jobs[job_id] = {"kind": kind, "status": status,
                             "summary": summary}

    def log(self, message, level="info", job_id=None):
        self.logs.append(message)


def test_overview_conta_buques_e_canais():
    out = bouquet_overview(FakeTarget())
    counts = {b["name"]: b["count"] for b in out["bouquets"]}
    assert counts == {"NORMAL": 4, "ADULTO": 2, "FILMES TV": 2}
    ch3 = next(c for c in out["channels"] if c["id"] == 3)
    assert ch3["bouquet_ids"] == [1]


def test_mover_adulto_sai_da_origem_e_entra_no_fim_do_destino():
    target, db = FakeTarget(), FakeDB()
    result = run_bouquet_organize(
        db, target, {"channel_ids": [3]}, 1, 2, "move", "job-1")
    assert result["status"] == "done"
    assert result["changed"] == 1 and result["added"] == 1
    assert result["removed"] == 1
    assert target.order(1) == [1, 2, 4]
    # Entra no fim, ordem de quem já estava intacta.
    assert target.order(2) == [4, 6, 3]
    assert target.order(3) == [2, 7]
    assert db.logs and "Organizar buquês" in db.logs[0]


def test_mover_quem_ja_esta_nos_dois_so_sai_da_origem():
    target, db = FakeTarget(), FakeDB()
    result = run_bouquet_organize(
        db, target, {"channel_ids": [4]}, 1, 2, "move", "job-2")
    assert result["changed"] == 1 and result["added"] == 0
    assert target.order(1) == [1, 2, 3]
    assert target.order(2) == [4, 6]  # sem duplicar


def test_so_adicionar_mantem_origem():
    target, db = FakeTarget(), FakeDB()
    result = run_bouquet_organize(
        db, target, {"category_ids": [11]}, 1, 2, "add", "job-3")
    # Categoria adulto dentro do NORMAL: canais 3 e 4; 4 já está.
    assert result["total"] == 2
    assert result["changed"] == 1 and result["skipped"] == 1
    assert target.order(1) == [1, 2, 3, 4]
    assert target.order(2) == [4, 6, 3]


def test_origem_todos_mover_fica_so_no_destino():
    target, db = FakeTarget(), FakeDB()
    # Canal 2 está no NORMAL e no FILMES TV; canal 5 em nenhum.
    result = run_bouquet_organize(
        db, target, {"channel_ids": [2, 5]}, 0, 3, "move", "job-4")
    assert result["changed"] == 2
    assert target.order(1) == [1, 3, 4]
    assert target.order(3) == [2, 7, 5]
    assert target.order(2) == [4, 6]


def test_ja_so_no_destino_nao_e_tocado():
    target, db = FakeTarget(), FakeDB()
    result = run_bouquet_organize(
        db, target, {"channel_ids": [6]}, 0, 2, "move", "job-5")
    assert result["changed"] == 0 and result["skipped"] == 1
    assert target.applied == []
    assert target.order(2) == [4, 6]


def test_previa_numeros_e_aviso_todos():
    target = FakeTarget()
    preview = bouquet_preview(
        target, {"all": True}, 0, 2, "move")
    assert preview["total_selected"] == 7
    # Só o 6 já está só no destino; os outros 6 mudam.
    assert preview["to_change"] == 6
    assert preview["unchanged"] == 1
    assert preview["already_in_destination"] == 2  # 4 e 6
    assert preview["warning"] and "Todos os canais" in preview["warning"]
    removed = {r["name"]: r["count"] for r in preview["removed_from"]}
    assert removed == {"NORMAL": 4, "FILMES TV": 2}
    # Prévia não altera nada.
    assert target.applied == []


def test_destino_igual_origem_e_sem_selecao_recusam():
    target = FakeTarget()
    with pytest.raises(ValueError):
        bouquet_preview(target, {"all": True}, 1, 1, "move")
    with pytest.raises(ValueError):
        bouquet_preview(target, {}, 1, 2, "move")
    with pytest.raises(ValueError):
        bouquet_preview(target, {"all": True}, 1, 99, "move")


def test_selecao_fora_da_origem_nao_entra():
    # Canal 6 não está no NORMAL: selecionar ele com origem NORMAL
    # não seleciona nada (isolamento de escopo).
    with pytest.raises(ValueError):
        bouquet_preview(FakeTarget(), {"channel_ids": [6]}, 1, 2,
                        "move")


def test_isolamento_entre_paineis():
    painel_a, painel_b = FakeTarget(), FakeTarget()
    run_bouquet_organize(FakeDB(), painel_a, {"channel_ids": [3]},
                         1, 2, "move", "job-a")
    assert painel_a.order(2) == [4, 6, 3]
    assert painel_b.order(1) == [1, 2, 3, 4]
    assert painel_b.order(2) == [4, 6]
    assert painel_b.applied == []
