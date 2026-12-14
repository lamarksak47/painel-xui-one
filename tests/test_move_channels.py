"""Ferramenta Mover canais.

Alvo falso em memória: categorias inteiras, canais individuais,
tudo, já no destino pulado, on_demand preservado, canal sem
vínculo ganhando vínculo, vários destinos e mais de mil canais
em lotes.
"""
import pytest

from app.panel.move_channels import (available_options, move_overview,
                                     move_preview, run_move_channels)

SERVERS = [
    {"id": 1, "name": "Main Server", "is_main": True, "enabled": True},
    {"id": 16, "name": "LB 1", "is_main": False, "enabled": True},
    {"id": 17, "name": "LB 2", "is_main": False, "enabled": True},
]
CATEGORIES = [
    {"id": 10, "name": "ABERTOS", "is_adult": False},
    {"id": 11, "name": "ESPORTES", "is_adult": False},
    {"id": 12, "name": "FILMES TV", "is_adult": False},
]
LINK_COLUMNS = ["server_stream_id", "stream_id", "server_id",
                "on_demand", "pid", "stream_status", "current_source",
                "ondemand_check"]


def channel(id, name, category_id):
    return {"id": id, "name": name, "category_id": category_id}


def link(pk, stream_id, server_id, on_demand=1):
    return {"server_stream_id": pk, "stream_id": stream_id,
            "server_id": server_id, "on_demand": on_demand,
            "pid": 1234, "stream_status": 1, "current_source": 2,
            "ondemand_check": 1}


class FakeTarget:
    kind = "fake"

    def __init__(self, channels, links):
        self.channels = [dict(c) for c in channels]
        self.links = [dict(l) for l in links]
        self.batches = 0
        self._next_pk = max([l["server_stream_id"] for l in links],
                            default=0) + 1

    def move_snapshot(self):
        return {"servers": [dict(s) for s in SERVERS],
                "categories": [dict(c) for c in CATEGORIES],
                "channels": [dict(c) for c in self.channels],
                "links": [dict(l) for l in self.links],
                "link_columns": list(LINK_COLUMNS)}

    def apply_move_ops(self, ops):
        self.batches += 1
        for upd in ops.get("option_updates", []):
            if upd.get("table") == "streams_servers":
                dest = set(upd.get("destination_ids") or [])
                # Vínculo novo do lote ainda não entrou na lista:
                # guarda para aplicar ao inserir, como a transação
                # do XUI faz (insert antes do update).
                self._pending_link_updates = getattr(
                    self, "_pending_link_updates", []) + [upd]
                for link_row in self.links:
                    if (link_row["stream_id"] in upd["channel_ids"]
                            and link_row["server_id"] in dest):
                        link_row[upd["column"]] = upd["value"]
                continue
            for ch in self.channels:
                if ch["id"] in upd["channel_ids"]:
                    ch[upd["column"]] = upd["value"]
        keys = set(ops["delete_keys"])
        pairs = set(ops["delete_pairs"])
        self.links = [l for l in self.links
                      if l["server_stream_id"] not in keys
                      and (l["stream_id"], l["server_id"]) not in pairs]
        for row in ops["insert_rows"]:
            row = dict(row)
            for upd in getattr(self, "_pending_link_updates", []):
                if (row["stream_id"] in upd["channel_ids"]
                        and row["server_id"] in set(
                            upd.get("destination_ids") or [])):
                    row[upd["column"]] = upd["value"]
            row["server_stream_id"] = self._next_pk
            self._next_pk += 1
            self.links.append(row)

    def servers_of(self, stream_id):
        return sorted(l["server_id"] for l in self.links
                      if l["stream_id"] == stream_id)

    def link_of(self, stream_id, server_id):
        return next(l for l in self.links
                    if l["stream_id"] == stream_id
                    and l["server_id"] == server_id)


class FakeDB:
    def __init__(self):
        self.jobs = {}
        self.logs = []
        self.abort = False

    def save_job(self, job_id, kind, bouquet, status, summary):
        self.jobs[job_id] = {"id": job_id, "kind": kind,
                             "status": status, "summary": summary}

    def log(self, message, level="info", job_id=None):
        self.logs.append(message)

    def abort_requested(self, job_id):
        return self.abort

    def clear_abort(self, job_id):
        self.abort = False


def base_target():
    channels = [
        channel(1, "Globo SP", "[10]"),
        channel(2, "SBT", "[10]"),
        channel(3, "ESPN", "[11]"),
        channel(4, "Premiere", "[11]"),
        channel(5, "Sem servidor", "[12]"),
        channel(6, "Orfão", "[999]"),
    ]
    links = [
        link(1, 1, 1, on_demand=0),
        link(2, 2, 16),
        link(3, 3, 1),
        link(4, 3, 16),
        link(5, 4, 16),
        link(6, 6, 1),
    ]
    return FakeTarget(channels, links)


def test_overview_categorias_e_resumo_de_servidores():
    overview = move_overview(base_target())
    assert overview["total_channels"] == 6
    by_name = {c["name"]: c for c in overview["categories"]}
    assert by_name["ABERTOS"]["count"] == 2
    assert {s["name"]: s["count"]
            for s in by_name["ABERTOS"]["servers"]} == {
                "Main Server": 1, "LB 1": 1}
    assert by_name["FILMES TV"]["without_server"] == 1
    assert by_name["Sem categoria"]["count"] == 1
    espn = next(c for c in overview["channels"] if c["name"] == "ESPN")
    assert espn["server_ids"] == [1, 16]


def test_previa_categoria_individual_exclusao_e_destino():
    target = base_target()
    preview = move_preview(
        target,
        {"category_ids": [11], "channel_ids": [1],
         "excluded_channel_ids": [4]},
        [16])
    # ESPN (categoria) + Globo SP (individual); Premiere excluído.
    assert preview["total_selected"] == 2
    assert preview["destination"] == [{"id": 16, "name": "LB 1"}]
    # ESPN roda em Main+LB1: mover tira do Main. Globo sai do Main.
    assert preview["to_move"] == 2
    assert preview["already_there"] == 0
    assert {c["name"]: c["count"] for c in preview["categories"]} == {
        "ABERTOS": 1, "ESPORTES": 1}
    # Prévia não altera nada.
    assert target.servers_of(1) == [1]
    assert target.servers_of(3) == [1, 16]


def test_previa_sem_selecao_ou_destino_invalido():
    target = base_target()
    with pytest.raises(ValueError):
        move_preview(target, {}, [16])
    with pytest.raises(ValueError):
        move_preview(target, {"all": True}, [])
    with pytest.raises(ValueError):
        move_preview(target, {"all": True}, [999])


def test_mover_categoria_inteira_preserva_on_demand():
    target, db = base_target(), FakeDB()
    result = run_move_channels(db, target, {"category_ids": [10]},
                               [16], "job-1")
    assert result["status"] == "done"
    assert result["moved"] == 1       # Globo SP
    assert result["skipped"] == 1     # SBT já estava no LB 1
    assert target.servers_of(1) == [16]
    moved_link = target.link_of(1, 16)
    assert moved_link["on_demand"] == 0      # preservado do vínculo
    assert moved_link["pid"] is None         # execução zerada
    assert moved_link["stream_status"] == 0
    assert "Globo SP" in result["report_text"]
    assert db.jobs["job-1"]["status"] == "done"


def test_mover_canais_individuais_e_sem_vinculo():
    target, db = base_target(), FakeDB()
    result = run_move_channels(
        db, target, {"channel_ids": [3, 5]}, [17], "job-2")
    assert result["moved"] == 2
    assert result["created_link"] == 1
    assert target.servers_of(3) == [17]      # saiu de Main e LB 1
    assert target.servers_of(5) == [17]      # ganhou vínculo
    assert target.link_of(5, 17)["on_demand"] == 1  # nasce ON DEMAND
    # Quem não foi selecionado não muda.
    assert target.servers_of(1) == [1]
    assert target.servers_of(4) == [16]


def test_mover_tudo_para_varios_destinos():
    target, db = base_target(), FakeDB()
    result = run_move_channels(db, target, {"all": True}, [16, 17],
                               "job-3")
    assert result["total"] == 6
    for stream_id in (1, 2, 3, 4, 5, 6):
        assert target.servers_of(stream_id) == [16, 17]
    # ESPN já tinha LB 1: só ganhou o LB 2 e saiu do Main.
    assert result["moved"] == 6
    assert result["skipped"] == 0


def test_ja_no_destino_pulado_e_duplicado_limpo():
    target = base_target()
    target.links.append(link(50, 2, 16))  # SBT duplicado no destino
    result = run_move_channels(FakeDB(), target,
                               {"channel_ids": [2, 4]}, [16], "job-4")
    # Premiere já exato: pulado. SBT duplicado: limpa o extra.
    assert result["skipped"] == 1
    assert result["moved"] == 1
    assert target.servers_of(2) == [16]
    assert len([l for l in target.links if l["stream_id"] == 2]) == 1


def test_mais_de_mil_canais_em_lotes():
    channels = [channel(i, f"Canal {i}", "[10]")
                for i in range(1, 1501)]
    links = [link(i, i, 1) for i in range(1, 1501)]
    target, db = FakeTarget(channels, links), FakeDB()
    result = run_move_channels(db, target, {"all": True}, [16],
                               "job-5")
    assert result["status"] == "done"
    assert result["moved"] == 1500
    assert result["processed"] == 1500
    assert target.batches == 3  # lotes de 500
    assert all(target.servers_of(i) == [16] for i in (1, 750, 1500))


def test_abortar_entre_lotes():
    channels = [channel(i, f"Canal {i}", "[10]")
                for i in range(1, 1201)]
    links = [link(i, i, 1) for i in range(1, 1201)]
    target, db = FakeTarget(channels, links), FakeDB()

    original = target.apply_move_ops

    def apply_then_abort(ops):
        original(ops)
        db.abort = True

    target.apply_move_ops = apply_then_abort
    result = run_move_channels(db, target, {"all": True}, [16],
                               "job-6")
    assert result["status"] == "aborted"
    assert result["processed"] == 500
    assert result["moved"] == 500


def test_opcoes_ligar_desligar_manter_e_previa():
    target, db = base_target(), FakeDB()
    preview = move_preview(
        target, {"category_ids": [10]}, [16],
        {"generate_pts": 1, "direct_source": 0,
         "on_demand": 0, "restart_on_edit": "on",
         "native_frames": "keep"}, ssh_configured=True)
    assert [(o["label"], o["value"]) for o in preview["options"]] == [
        ("Generate PTS", 1), ("Direct Source", 0),
        ("ON DEMAND", 0)]
    assert preview["restart"]["requested"] is True
    assert preview["restart"]["will_restart"] is True
    assert preview["restart"]["channels"] == 2
    calls = []
    result = run_move_channels(
        db, target, {"category_ids": [10]}, [16], "job-opt",
        {"generate_pts": 1, "direct_source": 0, "on_demand": 0,
         "restart_on_edit": 1, "native_frames": "keep"},
        restarter=lambda sid, pids: calls.append((sid, pids))
        or len(pids), ssh_configured=True)
    assert result["status"] == "done"
    by_id = {c["id"]: c for c in target.channels}
    # Globo moveu e SBT já estava no destino: opção vale nos dois.
    for cid in (1, 2):
        assert by_id[cid]["gen_timestamps"] == 1
        assert by_id[cid]["direct_source"] == 0
        assert "read_native" not in by_id[cid]  # manter
    # Restart chamado uma vez, no destino, com os pids dos selecionados.
    assert calls == [(16, [1234])]
    assert result["restart"]["restarted"] == 1
    assert result["restart"]["servers"] == ["LB 1"]
    assert "Restart on Edit: 1 processo(s)" in result["report_text"]
    assert by_id[3].get("gen_timestamps") is None  # não selecionado
    assert "Generate PTS=ligado" in result["report_text"]
    assert "Direct Source=desligado" in result["report_text"]


def test_sem_opcoes_nao_mexe_em_nada():
    target, db = base_target(), FakeDB()
    result = run_move_channels(db, target, {"category_ids": [10]},
                               [16], "job-noopt")
    assert result["options"] == []
    assert all("gen_timestamps" not in c for c in target.channels)


def test_on_demand_ligar_desligar_no_destino():
    target, db = base_target(), FakeDB()
    # Globo (on_demand=0 no Main) move para LB1 ligando ON DEMAND;
    # SBT já está no LB1 com on_demand=1 e também é ajustado.
    result = run_move_channels(
        db, target, {"category_ids": [10]}, [16], "job-od",
        {"on_demand": 1})
    assert result["status"] == "done"
    assert target.link_of(1, 16)["on_demand"] == 1
    assert target.link_of(2, 16)["on_demand"] == 1
    assert "ON DEMAND=ligado" in result["report_text"]
    # Desligar também vale, inclusive em quem já está no destino.
    result = run_move_channels(
        db, target, {"category_ids": [10]}, [16], "job-od2",
        {"on_demand": 0})
    assert target.link_of(1, 16)["on_demand"] == 0
    assert target.link_of(2, 16)["on_demand"] == 0
    assert "ON DEMAND=desligado" in result["report_text"]


def test_direct_ligado_desativa_outras_opcoes():
    target, db = base_target(), FakeDB()
    preview = move_preview(
        target, {"category_ids": [10]}, [16],
        {"direct_source": 1, "generate_pts": 1, "on_demand": 0,
         "restart_on_edit": 1})
    assert [(o["label"], o["value"]) for o in preview["options"]] == [
        ("Direct Source", 1)]
    result = run_move_channels(
        db, target, {"category_ids": [10]}, [16], "job-direct",
        {"direct_source": 1, "generate_pts": 1, "on_demand": 0,
         "restart_on_edit": 1})
    by_id = {c["id"]: c for c in target.channels}
    for cid in (1, 2):
        assert by_id[cid]["direct_source"] == 1
        assert "gen_timestamps" not in by_id[cid]
        assert "restart_on_edit" not in by_id[cid]  # não é coluna
    # ON DEMAND não foi desligado pela opção descartada:
    # Globo preserva o 0 do vínculo e SBT mantém o 1.
    assert target.link_of(1, 16)["on_demand"] == 0
    assert target.link_of(2, 16)["on_demand"] == 1
    assert "Generate PTS" not in result["report_text"]


def test_restart_sempre_visivel_sem_coluna():
    # XUI sem nenhuma coluna de opção: restart continua na tela.
    snap = {"stream_columns": ["id"], "link_columns": ["stream_id"]}
    keys = [o["key"] for o in available_options(snap)]
    assert keys == ["restart_on_edit"]
    overview = move_overview(base_target())
    assert "restart_on_edit" in [o["key"] for o in overview["options"]]


def test_restart_on_demand_ligado_nao_restarta():
    target, db = base_target(), FakeDB()
    preview = move_preview(target, {"category_ids": [10]}, [16],
                           {"on_demand": 1, "restart_on_edit": 1},
                           ssh_configured=True)
    assert preview["restart"]["requested"] is False
    calls = []
    result = run_move_channels(
        db, target, {"category_ids": [10]}, [16], "job-r-od",
        {"on_demand": 1, "restart_on_edit": 1},
        restarter=lambda sid, pids: calls.append(sid) or len(pids),
        ssh_configured=True)
    assert calls == []
    assert result["restart"]["requested"] is False


def test_restart_direct_ligado_nao_restarta():
    target, db = base_target(), FakeDB()
    preview = move_preview(target, {"category_ids": [10]}, [16],
                           {"direct_source": 1, "restart_on_edit": 1},
                           ssh_configured=True)
    assert preview["restart"]["requested"] is False


def test_restart_sem_ssh_nao_finge():
    target, db = base_target(), FakeDB()
    preview = move_preview(target, {"category_ids": [10]}, [16],
                           {"on_demand": 0, "restart_on_edit": 1},
                           ssh_configured=False)
    assert preview["restart"]["requested"] is True
    assert preview["restart"]["will_restart"] is False
    assert "SSH" in preview["restart"]["warning"]
    result = run_move_channels(
        db, target, {"category_ids": [10]}, [16], "job-r-nssh",
        {"on_demand": 0, "restart_on_edit": 1})
    assert result["status"] == "done"  # mover não é desfeito
    assert result["restart"]["restarted"] == 0
    assert "SSH não configurado" in result["restart"]["error"]
    assert "NÃO executado" in result["report_text"]


def test_restart_falha_reportada_sem_desfazer_mover():
    target, db = base_target(), FakeDB()

    def boom(server_id, pids):
        raise RuntimeError("SSH recusou")

    result = run_move_channels(
        db, target, {"category_ids": [10]}, [16], "job-r-fail",
        {"on_demand": 0, "restart_on_edit": 1},
        restarter=boom, ssh_configured=True)
    assert result["status"] == "done"
    assert target.servers_of(1) == [16]  # moveu mesmo assim
    assert result["restart"]["failures"] == 1
    assert "SSH recusou" in result["restart"]["error"]
    assert "NÃO executado" in result["report_text"]
