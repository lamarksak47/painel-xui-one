"""Ferramenta Organizar canais.

Alvo falso em memória: ordem do buquê é a lista JSON de ids; salvar
só o trecho da categoria preserva as outras, ordem natural coloca
Premiere Clube antes do 1 e 10 depois do 9, mudança no meio é
recusada e desfazer volta a ordem anterior.
"""
import json

import pytest

from app.panel.organize_channels import (natural_key,
                                         organize_channels_list,
                                         organize_overview,
                                         organize_save, organize_undo,
                                         sort_natural)

CATEGORIES = [
    {"id": 10, "category_name": "PREMIERE", "is_adult": 0},
    {"id": 11, "category_name": "ABERTOS", "is_adult": 0},
]


def channel(id, name, cat):
    return {"id": id, "name": name, "category_id": f"[{cat}]"}


class FakeTarget:
    kind = "fake"

    def __init__(self, channels, order):
        self.channels = [dict(c) for c in channels]
        self.order = list(order)

    def organize_snapshot(self):
        return {
            "bouquets": [{"id": 1, "bouquet_name": "CANAIS",
                          "bouquet_channels": json.dumps(self.order)}],
            "categories": [dict(c) for c in CATEGORIES],
            "channels": [dict(c) for c in self.channels],
        }

    def apply_bouquet_order(self, bouquet_id, order):
        assert bouquet_id == 1
        self.order = list(order)


def premiere_target():
    channels = [
        channel(1, "PREMIERE CLUBE", 10),
        channel(2, "PREMIERE 1", 10),
        channel(3, "PREMIERE 2", 10),
        channel(4, "PREMIERE 3", 10),
        channel(5, "PREMIERE 4", 10),
        channel(6, "PREMIERE 5", 10),
        channel(7, "PREMIERE 6", 10),
        channel(8, "PREMIERE 7", 10),
        channel(9, "PREMIERE 10", 10),
        channel(10, "PREMIERE 9", 10),
        channel(100, "GLOBO", 11),
        channel(101, "SBT", 11),
    ]
    # Bagunçado e intercalado com outra categoria, como vem da fonte.
    order = [100, 5, 2, 101, 1, 9, 4, 3, 8, 7, 6, 10]
    return FakeTarget(channels, order)


def test_natural_key_clube_antes_do_1_e_10_depois_do_9():
    names = ["PREMIERE 10", "PREMIERE 2", "PREMIERE CLUBE",
             "PREMIERE 1", "PREMIERE 9"]
    assert sorted(names, key=natural_key) == [
        "PREMIERE CLUBE", "PREMIERE 1", "PREMIERE 2",
        "PREMIERE 9", "PREMIERE 10"]


def test_overview_e_lista_na_ordem_do_buque():
    target = premiere_target()
    overview = organize_overview(target)
    assert overview["bouquets"] == [
        {"id": 1, "name": "CANAIS", "count": 12}]
    listed = organize_channels_list(target, 1, 10)
    assert [c["id"] for c in listed["channels"]] == [
        5, 2, 1, 9, 4, 3, 8, 7, 6, 10]
    counts = {c["id"]: c["count"] for c in listed["categories"]}
    assert counts == {10: 10, 11: 2}


def test_salvar_so_o_trecho_preserva_outras_categorias():
    target = premiere_target()
    listed = organize_channels_list(target, 1, 10)
    ordered = [c["id"] for c in sort_natural(listed["channels"])]
    assert ordered == [1, 2, 3, 4, 5, 6, 7, 8, 10, 9]
    result = organize_save(target, 1, 10, ordered)
    assert result["changed"] > 0
    # Posições da outra categoria intactas; trecho na ordem nova.
    assert target.order[0] == 100
    assert target.order[3] == 101
    assert [i for i in target.order if i < 100] == ordered
    assert sorted(target.order) == sorted(
        [100, 5, 2, 101, 1, 9, 4, 3, 8, 7, 6, 10])


def test_desfazer_volta_ordem_anterior():
    target = premiere_target()
    before = list(target.order)
    listed = organize_channels_list(target, 1, 10)
    ordered = [c["id"] for c in sort_natural(listed["channels"])]
    result = organize_save(target, 1, 10, ordered)
    assert target.order != before
    organize_undo(target, {"bouquet_id": 1,
                           "order": result["previous_order"],
                           "category_name": "PREMIERE"})
    assert target.order == before


def test_mudanca_no_meio_recusa_sem_sobrescrever():
    target = premiere_target()
    listed = organize_channels_list(target, 1, 10)
    ordered = [c["id"] for c in listed["channels"]]
    # Canal novo da categoria entrou no buquê depois da tela abrir.
    target.channels.append(channel(11, "PREMIERE 8", 10))
    target.order.append(11)
    before = list(target.order)
    with pytest.raises(ValueError, match="mudaram"):
        organize_save(target, 1, 10, ordered)
    assert target.order == before


def test_ids_como_texto_preservam_tipo():
    target = premiere_target()
    target.order = [str(i) for i in target.order]
    listed = organize_channels_list(target, 1, 10)
    ordered = [c["id"] for c in sort_natural(listed["channels"])]
    organize_save(target, 1, 10, ordered)
    assert all(isinstance(i, str) for i in target.order)
    assert [int(i) for i in target.order if int(i) < 100] == ordered


def test_escala_tres_mil_canais():
    channels = [channel(i, f"CANAL {i}", 10) for i in range(1, 3001)]
    channels.append(channel(9000, "GLOBO", 11))
    order = [9000] + list(range(3000, 0, -1))
    target = FakeTarget(channels, order)
    listed = organize_channels_list(target, 1, 10)
    ordered = [c["id"] for c in sort_natural(listed["channels"])]
    assert ordered == list(range(1, 3001))
    organize_save(target, 1, 10, ordered)
    assert target.order == [9000] + list(range(1, 3001))
