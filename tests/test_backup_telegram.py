"""Backup pelo Telegram: config separada, dump em fluxo, divisão em
partes de até 49 MB, envio em ordem, erro sem apagar o arquivo e
automático no horário/dia salvos. Telegram e XUI mockados."""
import gzip
import json
import os
import zipfile
from datetime import datetime
from zoneinfo import ZoneInfo

from app.panel import backup_telegram as bt
from app.panel.sync import ABORT_REQUESTS

TZ = ZoneInfo("America/Sao_Paulo")
NOW = datetime(2026, 12, 16, 3, 30, tzinfo=TZ)  # quarta-feira


class FakeDB:
    def __init__(self):
        self.settings = {}
        self.logs = []
        self.jobs = {}

    def get_setting(self, key, default=None):
        return self.settings.get(key, default)

    def set_setting(self, key, value):
        self.settings[key] = value

    def log(self, message, level="info", job_id=None):
        self.logs.append((level, message, job_id))

    def save_job(self, job_id, kind, bouquet, status, summary):
        self.jobs[job_id] = {"id": job_id, "kind": kind,
                             "bouquet": bouquet, "status": status,
                             "summary": json.dumps(summary)}


def _configured_db(tmp_path):
    db = FakeDB()
    bt.save_config(db, str(tmp_path), token="123456:token-secreto-abcd",
                   chat_id="999", auto_enabled=True, auto_time="03:30",
                   auto_weekday=2)
    return db


def test_config_separada_token_mascarado_e_em_branco_mantem(tmp_path):
    db = FakeDB()
    db.set_setting("telegram_bot", '{"chat_id": "111"}')
    st = bt.save_config(db, str(tmp_path), token="123456:token-secreto-abcd",
                        chat_id="999", auto_enabled=True,
                        auto_time="03:30", auto_weekday=2)
    assert st["configured"] is True
    assert st["token_tail"] == "abcd"
    assert "token-secreto" not in json.dumps(st)
    assert "token-secreto" not in db.settings[bt.SETTING_KEY]
    # Bot de aviso de sincronia não foi tocado.
    assert db.settings["telegram_bot"] == '{"chat_id": "111"}'
    # Salvar de novo com token em branco mantém o salvo.
    st2 = bt.save_config(db, str(tmp_path), token="", chat_id="1000",
                         auto_enabled=False, auto_time="04:00",
                         auto_weekday=-1)
    assert st2["configured"] is True
    assert st2["token_tail"] == "abcd"
    assert st2["chat_id"] == "1000"
    assert bt.load_config(db, str(tmp_path))["token"].endswith("abcd")


def test_automatico_no_horario_e_dia_certos(tmp_path):
    db = _configured_db(tmp_path)
    cfg = bt.load_config(db, str(tmp_path))
    assert bt.schedule_due(cfg, NOW) is True  # quarta 03:30
    assert bt.schedule_due(cfg, NOW.replace(hour=3, minute=31)) is False
    assert bt.schedule_due(cfg, NOW.replace(day=17)) is False  # quinta
    cfg["auto_weekday"] = -1
    assert bt.schedule_due(cfg, NOW.replace(day=17)) is True
    cfg["last_auto"] = {"date": "2026-12-16", "status": "done"}
    assert bt.schedule_due(cfg, NOW) is False
    cfg["auto_enabled"] = False
    cfg["last_auto"] = None
    assert bt.schedule_due(cfg, NOW) is False


def test_maybe_start_backup_auto_dispara_uma_vez(tmp_path, monkeypatch):
    from app import panel_api
    from app.tenant_db import CURRENT_PANEL_ID
    db = _configured_db(tmp_path)
    monkeypatch.setattr(panel_api, "db", db)
    monkeypatch.setattr(panel_api, "DATA_DIR", str(tmp_path))
    started = []
    monkeypatch.setattr(
        panel_api, "_start_backup_job",
        lambda automatic=False, now=None: started.append(
            (automatic, now)) or "backup-teste")
    CURRENT_PANEL_ID.set(7)
    try:
        assert panel_api._maybe_start_backup_auto(NOW) is True
        assert started == [(True, NOW)]
        # Fora do horário não dispara.
        assert panel_api._maybe_start_backup_auto(
            NOW.replace(minute=31)) is False
        assert len(started) == 1
    finally:
        CURRENT_PANEL_ID.set(None)


class _FakeCursor:
    def __init__(self, conn):
        self.conn = conn
        self.description = None
        self._rows = []
        self._one = None

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def execute(self, sql):
        self.conn.executed.append(sql)
        if sql == "SHOW FULL TABLES":
            self._rows = [("streams", "BASE TABLE"),
                          ("lines", "BASE TABLE"),
                          ("vw_resumo", "VIEW")]
        elif sql.startswith("SHOW CREATE TABLE `streams`"):
            self._one = ("streams", "CREATE TABLE `streams` "
                                    "(`id` int, `name` varchar(50))")
        elif sql.startswith("SHOW CREATE TABLE `lines`"):
            self._one = ("lines", "CREATE TABLE `lines` (`id` int)")
        elif sql.startswith("SHOW CREATE VIEW"):
            self._one = ("vw_resumo", "CREATE VIEW `vw_resumo` AS "
                                      "SELECT 1 AS id")
        elif sql.startswith("SELECT * FROM `streams`"):
            self.description = [("id",), ("name",), ("blob",),
                                ("created",)]
            self._rows = [(1, "O'Brien\\teste\n", b"\x00\xff",
                           datetime(2026, 12, 12, 10, 0, 0)),
                          (2, None, b"abc", None)]
        elif sql.startswith("SELECT * FROM `lines`"):
            self.description = [("id",)]
            self._rows = [(10,), (11,)]
        else:
            self._rows = []
            self._one = None

    def fetchall(self):
        return list(self._rows)

    def fetchone(self):
        return self._one

    def fetchmany(self, _n):
        rows, self._rows = self._rows, []
        return rows


class _FakeConn:
    def __init__(self):
        self.executed = []
        self.closed = False

    def cursor(self):
        return _FakeCursor(self)

    def close(self):
        self.closed = True


class _FakeTarget:
    cfg = {"host": "192.0.2.1", "port": 3306, "database": "xui",
           "username": "alpsync_x"}
    password = "nao-vai-para-o-dump"


def test_dump_em_fluxo_escapa_valores_e_reservadas(tmp_path):
    conn = _FakeConn()
    out = tmp_path / "xui.sql.gz"
    progress = []
    result = bt.dump_xui_sql_gz(
        _FakeTarget(), str(out),
        progress=lambda **kw: progress.append(kw),
        connect=lambda cfg, password: conn)
    assert result["tables"] == 2
    assert result["rows"] == 4
    assert conn.closed is True
    sql = gzip.open(out, "rt", encoding="utf-8").read()
    assert "DROP TABLE IF EXISTS `lines`;" in sql
    assert "INSERT INTO `streams`" in sql
    assert "O\\'Brien\\\\teste\\n" in sql
    assert "X'00ff'" in sql
    assert "CREATE VIEW `vw_resumo`" in sql
    assert "nao-vai-para-o-dump" not in sql
    assert progress[-1]["tables_done"] == 2


def test_divisao_em_partes_ate_o_limite(tmp_path):
    assert bt.PART_SIZE == 49 * 1024 * 1024
    assert bt.part_plan(49 * 1024 * 1024) == [49 * 1024 * 1024]
    assert bt.part_plan(49 * 1024 * 1024 + 1) == [49 * 1024 * 1024, 1]
    path = tmp_path / "backup.zip"
    data = bytes(range(256)) * 30  # 7680 bytes
    path.write_bytes(data)
    parts = bt.split_file(str(path), part_size=3000)
    assert [p[1] for p in parts] == [
        "backup.zip.parte001-de-003",
        "backup.zip.parte002-de-003",
        "backup.zip.parte003-de-003"]
    assert all(p[2] <= 3000 for p in parts)
    rebuilt = b"".join(open(p[0], "rb").read() for p in parts)
    assert rebuilt == data


def _dump_grande(target, out_path, progress=None, should_abort=None):
    # Incompressível o bastante para o zip final passar de 3 partes
    # com part_size de teste pequeno.
    with open(out_path, "wb") as fh:
        fh.write(os.urandom(9000))
    if progress:
        progress(phase="gerando", tables_total=2, tables_done=2, rows=10)
    return {"tables": 2, "rows": 10, "bytes": 9000}


def test_backup_envia_partes_em_ordem_e_limpa_temporarios(tmp_path):
    db = _configured_db(tmp_path)
    sent = []

    def sender(token, chat_id, path, filename, caption):
        assert token.endswith("abcd")
        assert chat_id == "999"
        sent.append((filename, os.path.getsize(path), caption))

    summary = bt.run_backup(
        db, str(tmp_path), _FakeTarget(), panel_id=7, panel_code="abc123",
        job_id="backup-1", panel_config={"painel": {"codigo": "abc123"},
                                         "senha": "NÃO incluída"},
        sender=sender, dump_func=_dump_grande, part_size=3000, now=NOW)
    assert summary["status"] == "done"
    assert summary["sent"] is True
    assert summary["parts_total"] >= 3
    assert summary["parts_sent"] == summary["parts_total"]
    assert [s[0] for s in sent] == [
        bt.part_filename(summary["filename"], i, summary["parts_total"])
        for i in range(1, summary["parts_total"] + 1)]
    assert all(s[1] <= 3000 for s in sent)
    assert "parte 1 de" in sent[0][2]
    assert f"parte {summary['parts_total']} de" in sent[-1][2]
    final = bt.backup_file_path(str(tmp_path), 7, "backup-1")
    assert os.path.exists(final)
    with zipfile.ZipFile(final) as zf:
        assert set(zf.namelist()) == {"xui.sql.gz", "painel-config.json",
                                      "LEIA-ME.txt"}
        cfg = json.loads(zf.read("painel-config.json"))
        assert cfg["painel"]["codigo"] == "abc123"
    # Temporários (dump + partes) apagados.
    backup_dir = os.path.dirname(final)
    assert not [n for n in os.listdir(backup_dir)
                if n.startswith(".tmp-") or ".parte" in n]


def test_erro_de_envio_nao_apaga_backup_gerado(tmp_path):
    db = _configured_db(tmp_path)
    calls = []

    def sender(token, chat_id, path, filename, caption):
        calls.append(filename)
        if len(calls) == 2:
            raise RuntimeError("Telegram recusou o envio: chat not found")

    summary = bt.run_backup(
        db, str(tmp_path), _FakeTarget(), panel_id=7, panel_code="abc123",
        job_id="backup-2", panel_config={}, sender=sender,
        dump_func=_dump_grande, part_size=3000, now=NOW)
    assert summary["status"] == "error"
    assert summary["parts_sent"] == 1
    assert summary["download_available"] is True
    assert "NÃO foi apagado" in summary["details"][-1]
    final = bt.backup_file_path(str(tmp_path), 7, "backup-2")
    assert os.path.exists(final)
    backup_dir = os.path.dirname(final)
    assert not [n for n in os.listdir(backup_dir)
                if n.startswith(".tmp-") or ".parte" in n]


def test_sem_bot_gera_e_deixa_para_baixar(tmp_path):
    db = FakeDB()
    summary = bt.run_backup(
        db, str(tmp_path), _FakeTarget(), panel_id=7, panel_code="abc123",
        job_id="backup-3", panel_config={}, sender=None,
        dump_func=_dump_grande, part_size=3000, now=NOW)
    assert summary["status"] == "done"
    assert summary["sent"] is False
    assert summary["download_available"] is True
    assert os.path.exists(bt.backup_file_path(str(tmp_path), 7, "backup-3"))


def test_abortar_no_envio_mantem_arquivo(tmp_path):
    db = _configured_db(tmp_path)

    def sender(token, chat_id, path, filename, caption):
        ABORT_REQUESTS.add("backup-4")

    summary = bt.run_backup(
        db, str(tmp_path), _FakeTarget(), panel_id=7, panel_code="abc123",
        job_id="backup-4", panel_config={}, sender=sender,
        dump_func=_dump_grande, part_size=3000, now=NOW)
    assert summary["status"] == "aborted"
    assert summary["parts_sent"] == 1
    assert summary["download_available"] is True
    assert "backup-4" not in ABORT_REQUESTS
