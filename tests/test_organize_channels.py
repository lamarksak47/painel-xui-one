"""Ferramenta Organizar canais.

Alvo falso em memória: ordem do buquê é a lista JSON de ids; salvar
só o trecho da categoria preserva as outras, ordem natural coloca
Premiere Clube antes do 1 e 10 depois do 9, mudança no meio é
recusada e desfazer volta a ordem anterior.
"""
import json

import pytest

from pathlib import Path

from app.panel.organize_channels import (bouquet_categories,
                                         bouquet_move_apply,
                                         bouquet_move_preview,
                                         bouquet_move_undo, natural_key,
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


class MultiKindTarget:
    """Alvo falso com os três tipos, cada um com sua ordem de buquê,
    para provar que organizar um tipo não toca nos outros."""

    kind = "fake"

    def __init__(self):
        self.data = {
            "channel": {
                "categories": [
                    {"id": 10, "category_name": "PREMIERE",
                     "is_adult": 0},
                    {"id": 11, "category_name": "ABERTOS",
                     "is_adult": 0}],
                "items": [channel(1, "PREMIERE CLUBE", 10),
                          channel(2, "PREMIERE 1", 10),
                          channel(3, "PREMIERE 2", 10),
                          channel(100, "GLOBO", 11)],
                "order": [100, 3, 1, 2],
                "column": "bouquet_channels",
                "bouquet_name": "CANAIS",
            },
            "movie": {
                "categories": [
                    {"id": 20, "category_name": "AÇÃO",
                     "is_adult": 0},
                    {"id": 21, "category_name": "DRAMA",
                     "is_adult": 0}],
                "items": [channel(201, "VELOZES E FURIOSOS 10", 20),
                          channel(202, "VELOZES E FURIOSOS 2", 20),
                          channel(203, "VELOZES E FURIOSOS 1", 20),
                          channel(204, "VELOZES E FURIOSOS 9", 20),
                          channel(300, "UM DRAMA", 21)],
                "order": [300, 201, 204, 202, 203],
                "column": "bouquet_movies",
                "bouquet_name": "FILMES",
            },
            "series": {
                "categories": [
                    {"id": 30, "category_name": "SÉRIES AÇÃO",
                     "is_adult": 0},
                    {"id": 31, "category_name": "SÉRIES DRAMA",
                     "is_adult": 0}],
                # category_id de série vem como id puro no XUI.
                "items": [{"id": 401, "name": "TEMPORADA 10",
                           "category_id": "30"},
                          {"id": 402, "name": "TEMPORADA 2",
                           "category_id": "30"},
                          {"id": 403, "name": "TEMPORADA 1",
                           "category_id": "30"},
                          {"id": 500, "name": "DRAMA LONGO",
                           "category_id": "31"}],
                "order": [500, 401, 403, 402],
                "column": "bouquet_series",
                "bouquet_name": "SERIES",
            },
        }
        self.applied = []

    def organize_snapshot(self, kind="channel"):
        d = self.data[kind]
        return {
            "bouquets": [{"id": 1,
                          "bouquet_name": d["bouquet_name"],
                          d["column"]: json.dumps(d["order"])}],
            "categories": [dict(c) for c in d["categories"]],
            "items": [dict(i) for i in d["items"]],
        }

    def apply_bouquet_order(self, bouquet_id, order, kind="channel"):
        assert bouquet_id == 1
        self.applied.append((kind, list(order)))
        self.data[kind]["order"] = list(order)


def test_tres_tipos_filtram_buque_categoria_e_itens():
    target = MultiKindTarget()
    for kind, count, cat_counts in (
            ("channel", 4, {10: 3, 11: 1}),
            ("movie", 5, {20: 4, 21: 1}),
            ("series", 4, {30: 3, 31: 1})):
        overview = organize_overview(target, kind)
        assert overview["kind"] == kind
        assert overview["bouquets"][0]["count"] == count
        listed = organize_channels_list(target, 1, kind=kind)
        assert {c["id"]: c["count"]
                for c in listed["categories"]} == cat_counts


def test_filmes_ordem_natural_sem_tocar_outros_tipos():
    target = MultiKindTarget()
    before = {k: list(v["order"]) for k, v in target.data.items()}
    listed = organize_channels_list(target, 1, 20, kind="movie")
    ordered = [i["id"] for i in sort_natural(listed["items"])]
    assert ordered == [203, 202, 204, 201]  # 1, 2, 9, 10
    result = organize_save(target, 1, 20, ordered, kind="movie")
    assert result["changed"] > 0
    assert target.data["movie"]["order"] == [300] + ordered
    assert target.data["channel"]["order"] == before["channel"]
    assert target.data["series"]["order"] == before["series"]
    assert [k for k, _ in target.applied] == ["movie"]


def test_series_ordem_natural_e_desfazer_do_tipo():
    target = MultiKindTarget()
    before = list(target.data["series"]["order"])
    listed = organize_channels_list(target, 1, 30, kind="series")
    ordered = [i["id"] for i in sort_natural(listed["items"])]
    assert ordered == [403, 402, 401]  # 1, 2, 10
    result = organize_save(target, 1, 30, ordered, kind="series")
    assert target.data["series"]["order"] == [500] + ordered
    organize_undo(target, {"kind": "series", "bouquet_id": 1,
                           "order": result["previous_order"],
                           "category_name": "SÉRIES AÇÃO"})
    assert target.data["series"]["order"] == before
    assert target.data["movie"]["order"] == [300, 201, 204, 202, 203]


def test_tipo_invalido_recusado():
    target = MultiKindTarget()
    with pytest.raises(ValueError, match="Tipo inválido"):
        organize_overview(target, "radio")


def test_mover_categorias_para_buque_sem_duplicar_e_desfazer():
    target = premiere_target()
    # Só GLOBO e PREMIERE 1 já estão no buquê.
    target.order = [100, 2]
    cats = bouquet_categories(target, 1)
    by_id = {c["id"]: c for c in cats["categories"]}
    assert by_id[10]["total"] == 10
    assert by_id[10]["in_bouquet"] == 1
    assert by_id[11]["total"] == 2
    assert by_id[11]["in_bouquet"] == 1
    preview = bouquet_move_preview(target, 1, [10])
    assert preview["entering"] == 9
    assert preview["already"] == 1
    assert "removing" not in preview
    assert target.order == [100, 2]  # prévia não altera
    result = bouquet_move_apply(target, 1, [10])
    assert result["added"] == 9
    assert "removed" not in result
    # Ordem atual preservada, novos no fim em ordem natural,
    # desmarcada (ABERTOS/GLOBO) continua no buquê.
    assert target.order == [100, 2, 1, 3, 4, 5, 6, 7, 8, 10, 9]
    assert len(target.order) == len(set(target.order))
    bouquet_move_undo(target, {
        "kind": "channel", "bouquet_id": 1,
        "previous_order": result["previous_order"],
        "added_ids": result["added_ids"],
        "removed_ids": []})
    assert target.order == [100, 2]


def test_mover_desmarcados_continuam_no_buque():
    target = premiere_target()
    target.order = [100, 2, 101]
    preview = bouquet_move_preview(target, 1, [10])
    assert "removing" not in preview
    result = bouquet_move_apply(target, 1, [10])
    assert "removed" not in result
    assert 100 in target.order and 101 in target.order
    bouquet_move_undo(target, {
        "kind": "channel", "bouquet_id": 1,
        "previous_order": result["previous_order"],
        "added_ids": result["added_ids"],
        "removed_ids": []})
    assert target.order == [100, 2, 101]


def test_sem_confirmacao_forte_nem_opcao_remover_desmarcados():
    root = Path(__file__).resolve().parents[1]
    ui = (root / "app/static/panel/app.js").read_text()
    api = (root / "app/panel_api.py").read_text()
    core = (root / "app/panel/organize_channels.py").read_text()
    for text in (ui, api, core):
        assert "EXCLUSIVO" not in text
        assert "remove_unmarked" not in text
        assert "confirm_exclusive" not in text
        assert "confirm_remove" not in text
    assert "Também remover do buquê" not in ui


def test_mover_tres_tipos_e_escala():
    target = MultiKindTarget()
    for kind, cat in (("channel", 10), ("movie", 20),
                      ("series", 30)):
        cats = bouquet_categories(target, 1, kind)
        assert {c["id"] for c in cats["categories"]}
        result = bouquet_move_apply(target, 1, [cat], kind=kind)
        assert result["added"] == 0  # todos já estão no buquê
    big = FakeTarget(
        [channel(i, f"CANAL {i}", 10 if i % 2 else 11)
         for i in range(1, 3001)], [])
    result = bouquet_move_apply(big, 1, [10, 11])
    assert result["added"] == 3000
    assert len(big.order) == 3000
    assert len(set(big.order)) == 3000


class ExclusiveTarget:
    """Vários buquês por tipo para provar a exclusividade."""

    kind = "fake"

    def __init__(self):
        self.data = {}
        specs = {
            "channel": (10, 11, "bouquet_channels", "CANAIS"),
            "movie": (20, 21, "bouquet_movies", "FILMES"),
            "series": (30, 31, "bouquet_series", "SERIES"),
        }
        for kind, (cat, other_cat, column, name) in specs.items():
            base = cat * 10
            self.data[kind] = {
                "column": column,
                "categories": [
                    {"id": cat, "category_name": "MARCADA",
                     "is_adult": 0},
                    {"id": other_cat, "category_name": "OUTRA",
                     "is_adult": 0}],
                "items": [
                    channel(base + 1, "ITEM 1", cat),
                    channel(base + 2, "ITEM 2", cat),
                    channel(base + 3, "ITEM 3", cat),
                    channel(base + 100, "OUTRO ITEM", other_cat),
                    channel(base + 101, "MAIS UM", other_cat)],
                # Destino 1: outro item, item 2 já dentro e mais um.
                # Buquê 2 e 3 também têm itens marcados, intercalados
                # com itens de outra categoria que devem ficar.
                "bouquets": {
                    1: (name, [base + 100, base + 2, base + 101]),
                    2: ("OUTRO BUQUÊ",
                        [base + 1, base + 100, base + 2]),
                    3: ("TERCEIRO", [base + 101, base + 3]),
                },
            }

    def organize_snapshot(self, kind="channel"):
        d = self.data[kind]
        return {
            "bouquets": [
                {"id": bid, "bouquet_name": name,
                 d["column"]: json.dumps(order)}
                for bid, (name, order) in d["bouquets"].items()],
            "categories": [dict(c) for c in d["categories"]],
            "items": [dict(i) for i in d["items"]],
        }

    def apply_bouquet_order(self, bouquet_id, order, kind="channel"):
        name, _old = self.data[kind]["bouquets"][bouquet_id]
        self.data[kind]["bouquets"][bouquet_id] = (name, list(order))

    def order(self, kind, bouquet_id):
        return self.data[kind]["bouquets"][bouquet_id][1]


def test_exclusivo_filme_sai_dos_outros_buques_e_desfazer_restaura():
    target = ExclusiveTarget()
    before = {bid: list(target.order("movie", bid))
              for bid in (1, 2, 3)}
    preview = bouquet_move_preview(target, 1, [20], kind="movie")
    assert preview["entering"] == 2       # 201 e 203
    assert preview["already"] == 1        # 202 já no destino
    assert preview["already_exclusive"] == 0
    assert preview["leaving_items"] == 3
    assert preview["leaving_total"] == 3
    assert preview["leaving_by_bouquet"] == [
        {"id": 2, "name": "OUTRO BUQUÊ", "count": 2},
        {"id": 3, "name": "TERCEIRO", "count": 1}]
    assert {bid: target.order("movie", bid)
            for bid in (1, 2, 3)} == before  # prévia não altera


    result = bouquet_move_apply(target, 1, [20], kind="movie")
    assert result["added"] == 2
    assert result["leaving_total"] == 3
    # Destino preserva a ordem e recebe os novos no fim.
    assert target.order("movie", 1) == [300, 202, 301, 201, 203]
    # Outros buquês perdem só os marcados, na mesma ordem.
    assert target.order("movie", 2) == [300]
    assert target.order("movie", 3) == [301]
    # Nenhum filme marcado ficou fora do destino.
    for bid in (2, 3):
        assert not ({201, 202, 203} & set(target.order("movie", bid)))

    bouquet_move_undo(target, {
        "kind": "movie", "bouquet_id": 1,
        "previous_order": result["previous_order"],
        "previous_orders": result["previous_orders"],
        "added_ids": result["added_ids"],
        "removed_ids": [],
        "exclusive_removed_ids_by_bouquet":
            result["exclusive_removed_ids_by_bouquet"]})
    assert {bid: target.order("movie", bid)
            for bid in (1, 2, 3)} == before


def test_exclusivo_vale_para_canais_filmes_e_series():
    target = ExclusiveTarget()
    for kind, cat in (("channel", 10), ("movie", 20),
                      ("series", 30)):
        base = cat * 10
        result = bouquet_move_apply(
            target, 1, [cat], kind=kind, )
        assert result["leaving_total"] == 3
        assert {base + 1, base + 2, base + 3} <= set(
            target.order(kind, 1))
        for bid in (2, 3):
            assert not ({base + 1, base + 2, base + 3}
                        & set(target.order(kind, bid)))


def test_exclusivo_escala_tres_mil_itens_em_varios_buques():
    target = ExclusiveTarget()
    items = [channel(i, f"FILME {i}", 20 if i % 2 else 21)
             for i in range(1, 3001)]
    target.data["movie"]["items"] = items
    target.data["movie"]["bouquets"] = {
        1: ("FILMES", [2]),
        2: ("OUTRO", list(range(1, 3001))),
        3: ("TERCEIRO", list(range(3000, 0, -1))),
    }
    preview = bouquet_move_preview(target, 1, [20], kind="movie")
    assert preview["entering"] == 1500
    assert preview["leaving_total"] == 3000
    result = bouquet_move_apply(target, 1, [20], kind="movie")
    assert result["added"] == 1500
    assert len(target.order("movie", 1)) == 1501
    assert target.order("movie", 2) == list(range(2, 3001, 2))
    assert target.order("movie", 3) == list(range(3000, 0, -2))
    bouquet_move_undo(target, {
        "kind": "movie", "bouquet_id": 1,
        "previous_order": result["previous_order"],
        "previous_orders": result["previous_orders"],
        "added_ids": result["added_ids"],
        "removed_ids": []})
    assert target.order("movie", 1) == [2]
    assert target.order("movie", 2) == list(range(1, 3001))
    assert target.order("movie", 3) == list(range(3000, 0, -1))
