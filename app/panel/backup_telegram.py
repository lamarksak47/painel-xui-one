"""Backup do XUI One com envio pelo Telegram.

Ferramenta separada da notificação de sincronia: o cliente cria um bot
próprio para backup (@BotFather), salva token/chat aqui e o sistema
gera um dump SQL do banco XUI conectado (em fluxo, tabela a tabela,
sem carregar o banco inteiro na memória), junta as configurações não
sensíveis do painel, compacta e envia pelo bot. Backup maior que o
limite prático do bot é dividido em partes de até 49 MB, enviadas em
ordem (parte 1 de N, 2 de N...).

Segurança: o token fica criptografado com Fernet (como o outro bot),
nunca aparece inteiro na tela nem no log. Senhas do XUI/SSH/Telegram e
links M3U com credencial NÃO entram no arquivo de configurações.
Sem restauração nesta entrega: só gerar, enviar e baixar.
"""
import gzip
import json
import math
import os
import re
import shutil
import time
import zipfile
from datetime import date, datetime, time as dtime
from decimal import Decimal
from zoneinfo import ZoneInfo

import requests

from .db import get_fernet

SETTING_KEY = "backup_telegram"
API_BASE = "https://api.telegram.org"
# Limite de documento de bot é 50 MB; usamos 49 MB por parte para ter
# folga (pedido do Alan: cliente sem Telegram Premium).
PART_SIZE = 49 * 1024 * 1024
TZ = ZoneInfo("America/Sao_Paulo")
WEEKDAYS = ("segunda-feira", "terça-feira", "quarta-feira",
            "quinta-feira", "sexta-feira", "sábado", "domingo")


class BackupAborted(Exception):
    pass


# ------------------------------------------------------------ configuração
def _clean_time(value, default="03:30"):
    value = str(value or "").strip()
    return value if re.match(r"^([01]\d|2[0-3]):[0-5]\d$", value) else default


def _clean_weekday(value):
    """-1 = todo dia; 0..6 = segunda..domingo."""
    try:
        value = int(value)
    except Exception:
        return -1
    return value if -1 <= value <= 6 else -1


def load_config(db, data_dir):
    raw = db.get_setting(SETTING_KEY)
    cfg = {"token": "", "chat_id": "", "auto_enabled": False,
           "auto_time": "03:30", "auto_weekday": -1, "last_auto": None}
    if not raw:
        return cfg
    try:
        saved = json.loads(raw)
    except Exception:
        return cfg
    cfg["chat_id"] = (saved.get("chat_id") or "").strip()
    cfg["auto_enabled"] = bool(saved.get("auto_enabled"))
    cfg["auto_time"] = _clean_time(saved.get("auto_time"))
    cfg["auto_weekday"] = _clean_weekday(saved.get("auto_weekday", -1))
    cfg["last_auto"] = saved.get("last_auto") or None
    token_enc = saved.get("token_enc") or ""
    if token_enc:
        try:
            cfg["token"] = get_fernet(data_dir).decrypt(
                token_enc.encode()).decode()
        except Exception:
            cfg["token"] = ""
    return cfg


def save_config(db, data_dir, token=None, chat_id=None, auto_enabled=None,
                auto_time=None, auto_weekday=None, last_auto=None):
    """Grava mesclando com o salvo. Token em branco/None mantém o
    token já salvo; token novo vai criptografado para o banco."""
    current = load_config(db, data_dir)
    token_enc = ""
    raw = db.get_setting(SETTING_KEY)
    if raw:
        try:
            token_enc = json.loads(raw).get("token_enc") or ""
        except Exception:
            token_enc = ""
    if token:
        token_enc = get_fernet(data_dir).encrypt(
            token.strip().encode()).decode()
    saved = {
        "token_enc": token_enc,
        "chat_id": (chat_id if chat_id is not None
                    else current["chat_id"]).strip(),
        "auto_enabled": (current["auto_enabled"] if auto_enabled is None
                         else bool(auto_enabled)),
        "auto_time": _clean_time(auto_time if auto_time is not None
                                 else current["auto_time"]),
        "auto_weekday": _clean_weekday(
            auto_weekday if auto_weekday is not None
            else current["auto_weekday"]),
        "last_auto": (current["last_auto"] if last_auto is None
                      else last_auto),
    }
    db.set_setting(SETTING_KEY, json.dumps(saved, ensure_ascii=False))
    return status(db, data_dir)


def status(db, data_dir):
    cfg = load_config(db, data_dir)
    token = cfg["token"]
    return {"configured": bool(token and cfg["chat_id"]),
            "chat_id": cfg["chat_id"],
            "token_tail": token[-4:] if token else "",
            "auto_enabled": cfg["auto_enabled"],
            "auto_time": cfg["auto_time"],
            "auto_weekday": cfg["auto_weekday"],
            "last_auto": cfg["last_auto"]}


def schedule_due(cfg, now):
    """O automático deve disparar neste minuto? (now em Brasília)."""
    if not cfg.get("auto_enabled"):
        return False
    if cfg.get("auto_time") != now.strftime("%H:%M"):
        return False
    weekday = _clean_weekday(cfg.get("auto_weekday", -1))
    if weekday >= 0 and now.weekday() != weekday:
        return False
    last = cfg.get("last_auto") or {}
    return last.get("date") != now.strftime("%Y-%m-%d")


# ---------------------------------------------------------------- Telegram
def _post(token, method, **kwargs):
    url = f"{API_BASE}/bot{token}/{method}"
    try:
        resp = requests.post(url, **kwargs)
    except Exception as exc:
        # A URL contém o token: nunca deixar a exceção crua ir ao log.
        raise RuntimeError(
            f"não foi possível falar com o Telegram ({type(exc).__name__})"
        ) from None
    try:
        payload = resp.json()
    except Exception:
        payload = {}
    if not resp.ok or not payload.get("ok"):
        desc = (payload.get("description")
                or f"HTTP {resp.status_code}").strip()
        err = RuntimeError(f"Telegram recusou o envio: {desc}")
        err.status_code = resp.status_code
        err.retry_after = ((payload.get("parameters") or {})
                           .get("retry_after"))
        raise err
    return payload


def send_message(token, chat_id, text):
    _post(token, "sendMessage", timeout=20,
          json={"chat_id": chat_id, "text": text})


def send_document_file(token, chat_id, path, filename, caption=""):
    """Envia um arquivo do disco (streaming pelo requests, sem ler o
    arquivo inteiro na memória)."""
    with open(path, "rb") as fh:
        _post(token, "sendDocument", timeout=(20, 600),
              data={"chat_id": chat_id, "caption": caption[:1024]},
              files={"document": (filename, fh)})


def send_test(db, data_dir, token=None, chat_id=None):
    cfg = load_config(db, data_dir)
    use_token = (token or "").strip() or cfg["token"]
    use_chat = (chat_id or "").strip() or cfg["chat_id"]
    if not use_token or not use_chat:
        return False, ("Configure o token do bot de backup e o chat ID "
                       "antes de testar.")
    try:
        send_message(use_token, use_chat,
                     "Bot de backup AlpSync conectado ✅")
    except Exception as exc:
        return False, str(exc)
    return True, "Mensagem de teste enviada — confira no Telegram."


# ------------------------------------------------------------------- dump
def _ident(name):
    return "`" + str(name).replace("`", "``") + "`"


def sql_literal(value):
    if value is None:
        return "NULL"
    if isinstance(value, bool):
        return "1" if value else "0"
    if isinstance(value, (bytes, bytearray, memoryview)):
        return "X'" + bytes(value).hex() + "'"
    if isinstance(value, (int, Decimal)):
        return str(value)
    if isinstance(value, float):
        if math.isnan(value) or math.isinf(value):
            return "NULL"
        return repr(value)
    if isinstance(value, datetime):
        value = value.strftime("%Y-%m-%d %H:%M:%S.%f").rstrip("0").rstrip(".")
    elif isinstance(value, date):
        value = value.isoformat()
    elif isinstance(value, dtime):
        value = value.isoformat()
    text = str(value)
    text = (text.replace("\\", "\\\\").replace("'", "\\'")
            .replace("\x00", "\\0").replace("\n", "\\n")
            .replace("\r", "\\r").replace("\x1a", "\\Z"))
    return "'" + text + "'"


def _connect_xui(cfg, password):
    import pymysql
    from pymysql.cursors import SSCursor
    return pymysql.connect(
        host=cfg["host"], port=int(cfg.get("port") or 3306),
        user=cfg["username"], password=password,
        database=cfg.get("database") or "xui",
        connect_timeout=15, read_timeout=600, write_timeout=60,
        charset="utf8mb4", cursorclass=SSCursor, autocommit=True)


def dump_xui_sql_gz(target, out_path, progress=None, should_abort=None,
                    connect=None):
    """Dump SQL do banco XUI conectado, em fluxo, direto para .sql.gz.

    Lê tabela a tabela com cursor streaming (SSCursor) e escreve os
    INSERTs em lotes: o banco de referência tem centenas de milhares
    de linhas e nunca é carregado inteiro na memória. Somente leitura.
    Devolve {tables, rows, bytes}."""
    progress = progress or (lambda **_kw: None)
    should_abort = should_abort or (lambda: False)
    cfg = dict(getattr(target, "cfg", {}) or {})
    password = getattr(target, "password", "")
    conn = connect(cfg, password) if connect else _connect_xui(cfg, password)
    database = cfg.get("database") or "xui"
    tables_done = 0
    rows_total = 0
    try:
        # Snapshot consistente quando o motor permite (InnoDB); se não
        # der, segue sem transação — o dump continua válido.
        try:
            with conn.cursor() as cur:
                cur.execute("SET SESSION TRANSACTION ISOLATION LEVEL "
                            "REPEATABLE READ")
                cur.execute("START TRANSACTION WITH CONSISTENT SNAPSHOT")
        except Exception:
            pass
        with conn.cursor() as cur:
            cur.execute("SHOW FULL TABLES")
            objects = [(r[0], (r[1] or "").upper()) for r in cur.fetchall()]
        tables = [name for name, kind in objects if kind == "BASE TABLE"]
        views = [name for name, kind in objects if kind == "VIEW"]
        progress(phase="gerando", tables_total=len(tables),
                 tables_done=0, rows=0, current_table="")
        with gzip.open(out_path, "wt", encoding="utf-8",
                       newline="\n") as out:
            out.write("-- Backup AlpSync do banco XUI One\n")
            out.write(f"-- Banco: {database}\n")
            out.write(f"-- Gerado em: {datetime.now(TZ).isoformat()}\n")
            out.write("SET NAMES utf8mb4;\n")
            out.write("SET FOREIGN_KEY_CHECKS=0;\n")
            out.write("SET UNIQUE_CHECKS=0;\n\n")
            for table in tables:
                if should_abort():
                    raise BackupAborted()
                progress(phase="gerando", tables_total=len(tables),
                         tables_done=tables_done, rows=rows_total,
                         current_table=table)
                with conn.cursor() as cur:
                    cur.execute(f"SHOW CREATE TABLE {_ident(table)}")
                    create = cur.fetchone()[1]
                out.write(f"DROP TABLE IF EXISTS {_ident(table)};\n")
                out.write(create.rstrip().rstrip(";") + ";\n\n")
                with conn.cursor() as cur:
                    cur.execute(f"SELECT * FROM {_ident(table)}")
                    columns = [d[0] for d in (cur.description or [])]
                    col_sql = ", ".join(_ident(c) for c in columns)
                    batch, batch_bytes = [], 0
                    while True:
                        if should_abort():
                            raise BackupAborted()
                        rows = cur.fetchmany(1000)
                        if not rows:
                            break
                        for row in rows:
                            values = "(" + ", ".join(
                                sql_literal(v) for v in row) + ")"
                            batch.append(values)
                            batch_bytes += len(values) + 2
                            rows_total += 1
                            if batch_bytes >= 512 * 1024:
                                out.write(
                                    f"INSERT INTO {_ident(table)} "
                                    f"({col_sql}) VALUES\n"
                                    + ",\n".join(batch) + ";\n")
                                batch, batch_bytes = [], 0
                        progress(phase="gerando",
                                 tables_total=len(tables),
                                 tables_done=tables_done, rows=rows_total,
                                 current_table=table)
                    if batch:
                        out.write(f"INSERT INTO {_ident(table)} "
                                  f"({col_sql}) VALUES\n"
                                  + ",\n".join(batch) + ";\n")
                out.write("\n")
                tables_done += 1
                progress(phase="gerando", tables_total=len(tables),
                         tables_done=tables_done, rows=rows_total,
                         current_table=table)
            for view in views:
                if should_abort():
                    raise BackupAborted()
                try:
                    with conn.cursor() as cur:
                        cur.execute(f"SHOW CREATE VIEW {_ident(view)}")
                        create = cur.fetchone()[1]
                    out.write(f"DROP VIEW IF EXISTS {_ident(view)};\n")
                    out.write(create.rstrip().rstrip(";") + ";\n\n")
                except Exception:
                    continue
            out.write("SET UNIQUE_CHECKS=1;\n")
            out.write("SET FOREIGN_KEY_CHECKS=1;\n")
        try:
            with conn.cursor() as cur:
                cur.execute("ROLLBACK")
        except Exception:
            pass
    finally:
        try:
            conn.close()
        except Exception:
            pass
    return {"tables": tables_done, "rows": rows_total,
            "bytes": os.path.getsize(out_path)}


# ------------------------------------------------------------------ partes
def part_plan(size, part_size=PART_SIZE):
    """Quantas partes e o tamanho de cada uma (<= part_size)."""
    if size <= 0:
        return [0]
    parts = []
    remaining = size
    while remaining > 0:
        take = min(part_size, remaining)
        parts.append(take)
        remaining -= take
    return parts


def part_filename(filename, index, total):
    if total <= 1:
        return filename
    return f"{filename}.parte{index:03d}-de-{total:03d}"


def split_file(path, part_size=PART_SIZE, out_dir=None, should_abort=None,
               display_name=None):
    """Divide o arquivo em partes no disco. Devolve [(caminho, nome,
    tamanho)] na ordem. Arquivo único devolve ele mesmo."""
    should_abort = should_abort or (lambda: False)
    size = os.path.getsize(path)
    sizes = part_plan(size, part_size)
    filename = display_name or os.path.basename(path)
    if len(sizes) == 1:
        return [(path, filename, size)]
    out_dir = out_dir or os.path.dirname(path)
    os.makedirs(out_dir, exist_ok=True)
    parts = []
    with open(path, "rb") as src:
        for i, take in enumerate(sizes, start=1):
            if should_abort():
                raise BackupAborted()
            name = part_filename(filename, i, len(sizes))
            part_path = os.path.join(out_dir, name)
            remaining = take
            with open(part_path, "wb") as dst:
                while remaining > 0:
                    if should_abort():
                        raise BackupAborted()
                    chunk = src.read(min(1024 * 1024, remaining))
                    if not chunk:
                        break
                    dst.write(chunk)
                    remaining -= len(chunk)
            parts.append((part_path, name, os.path.getsize(part_path)))
    return parts


def _fmt_size(n):
    n = float(n or 0)
    for unit in ("B", "KB", "MB", "GB"):
        if n < 1024 or unit == "GB":
            return f"{n:.1f} {unit}".replace(".0 ", " ")
        n /= 1024


# --------------------------------------------------------------------- job
def _backup_dir(data_dir, panel_id):
    path = os.path.join(data_dir, "backups", f"panel-{panel_id}")
    os.makedirs(path, exist_ok=True)
    return path


def backup_file_path(data_dir, panel_id, job_id):
    return os.path.join(_backup_dir(data_dir, panel_id), f"{job_id}.zip")


def run_backup(db, data_dir, target, panel_id, panel_code, job_id,
               panel_config=None, automatic=False, sender=None,
               dump_func=None, part_size=PART_SIZE, now=None):
    """Gera o backup, compacta e envia pelo bot de backup.

    Roda na thread do job; progresso/log vão para o summary do job
    (a tela acompanha e sobrevive a atualizar a página). Temporários
    (dump e partes) são apagados sempre; o arquivo final fica guardado
    como último backup do painel para baixar pelo navegador — em erro
    de envio ele NÃO é apagado, e a tela avisa."""
    from .sync import ABORT_REQUESTS
    now = now or datetime.now(TZ)
    stamp = now.strftime("%Y%m%d-%H%M%S")
    filename = f"alpsync-backup-{panel_code or panel_id}-{stamp}.zip"
    final_path = backup_file_path(data_dir, panel_id, job_id)
    work_dir = os.path.join(_backup_dir(data_dir, panel_id),
                            f".tmp-{job_id}")
    os.makedirs(work_dir, exist_ok=True)
    log_lines = []
    summary = {
        "tool": "backup_telegram", "job_id": job_id,
        "kind": "backup-telegram", "bouquet": "automático" if automatic
        else "manual", "status": "running", "phase": "gerando",
        "phase_label": "Gerando o backup do banco XUI…",
        "automatic": bool(automatic), "filename": filename,
        "size_bytes": 0, "tables_total": 0, "tables_done": 0, "rows": 0,
        "current_table": "", "parts_total": 0, "parts_sent": 0,
        "current_part": 0, "sent": False, "download_available": False,
        "percent": 0, "log": log_lines, "details": [],
    }
    last_save = [0.0]

    def save(force=False):
        if not force and time.monotonic() - last_save[0] < 1.0:
            return
        last_save[0] = time.monotonic()
        summary["log"] = log_lines[-80:]
        db.save_job(job_id, "backup-telegram", summary["bouquet"],
                    summary["status"], dict(summary))

    def log(message, level="info"):
        log_lines.append(message)
        db.log(message, level=level, job_id=job_id)
        save(force=True)

    def should_abort():
        return job_id in ABORT_REQUESTS

    def progress(**kw):
        summary.update(kw)
        total = summary.get("tables_total") or 0
        done = summary.get("tables_done") or 0
        if summary["phase"] == "gerando" and total:
            # Gerar é ~70% do caminho; montar/enviar completam.
            summary["percent"] = min(70, int(done / total * 70))
        save()

    cfg = load_config(db, data_dir)
    try:
        log(("Backup automático iniciado." if automatic
             else "Backup iniciado.")
            + " Gerando o dump do banco XUI em fluxo…")
        dump_path = os.path.join(work_dir, "xui.sql.gz")
        dump = dump_func or dump_xui_sql_gz
        result = dump(target, dump_path, progress=progress,
                      should_abort=should_abort)
        summary.update({"tables_total": result.get("tables", 0),
                        "tables_done": result.get("tables", 0),
                        "rows": result.get("rows", 0)})
        if should_abort():
            raise BackupAborted()
        summary.update({"phase": "compactando", "percent": 75,
                        "phase_label": "Montando o arquivo compactado…"})
        save(force=True)
        readme = (
            "Backup AlpSync\n"
            f"Gerado em: {now.strftime('%d/%m/%Y %H:%M:%S')} "
            "(horário de Brasília)\n"
            f"Painel: {panel_code or panel_id}\n\n"
            "Conteúdo:\n"
            "- xui.sql.gz: dump SQL do banco XUI One conectado.\n"
            "- painel-config.json: configurações não sensíveis do "
            "painel.\n\n"
            "Não entram neste backup: senha do banco XUI, senha SSH, "
            "tokens do Telegram e links M3U com credencial.\n"
            "Se o arquivo veio dividido em partes pelo Telegram, junte "
            "as partes na ordem (parte001, parte002...) para voltar ao "
            ".zip original.\n"
            "Esta ferramenta só gera e envia o backup; a restauração "
            "não é automática.\n")
        config_json = json.dumps(panel_config or {},
                                 ensure_ascii=False, indent=2)
        tmp_final = os.path.join(work_dir, filename)
        with zipfile.ZipFile(tmp_final, "w",
                             compression=zipfile.ZIP_DEFLATED) as zf:
            # O dump já está gzipado: guardar sem recomprimir.
            zf.write(dump_path, arcname="xui.sql.gz",
                     compress_type=zipfile.ZIP_STORED)
            zf.writestr("painel-config.json", config_json)
            zf.writestr("LEIA-ME.txt", readme)
        if should_abort():
            raise BackupAborted()
        # Último backup do painel fica para baixar; apaga os antigos.
        for old in os.listdir(_backup_dir(data_dir, panel_id)):
            if old.endswith(".zip") and old != f"{job_id}.zip":
                try:
                    os.remove(os.path.join(
                        _backup_dir(data_dir, panel_id), old))
                except OSError:
                    pass
        shutil.move(tmp_final, final_path)
        size = os.path.getsize(final_path)
        sizes = part_plan(size, part_size)
        summary.update({"size_bytes": size, "parts_total": len(sizes),
                        "download_available": True, "percent": 80})
        log(f"Backup gerado: {filename} ({_fmt_size(size)}), "
            f"{summary['tables_done']} tabelas, "
            f"{summary['rows']} linhas.")
        if not cfg["token"] or not cfg["chat_id"]:
            summary.update({
                "status": "done", "phase": "concluido", "percent": 100,
                "phase_label": "Backup gerado (bot não configurado)."})
            summary["details"].append(
                "Bot de backup não configurado: o arquivo foi gerado e "
                "ficou disponível para baixar nesta tela, mas não foi "
                "enviado pelo Telegram.")
            log("Bot de backup não configurado — arquivo gerado e "
                "disponível para baixar, sem envio pelo Telegram.",
                level="warning")
            save(force=True)
            return summary
        summary.update({"phase": "enviando",
                        "phase_label": "Enviando pelo Telegram…"})
        save(force=True)
        parts = split_file(final_path, part_size=part_size,
                           out_dir=work_dir, should_abort=should_abort,
                           display_name=filename)
        summary["parts_total"] = len(parts)
        send = sender or send_document_file
        date_label = now.strftime("%d/%m/%Y %H:%M")
        for index, (part_path, part_name, _part_size) in enumerate(
                parts, start=1):
            if should_abort():
                raise BackupAborted()
            summary.update({
                "current_part": index,
                "phase_label": (f"Enviando parte {index} de "
                                f"{len(parts)} pelo Telegram…"),
                "percent": 80 + int((index - 1) / max(1, len(parts)) * 20)})
            save(force=True)
            if len(parts) > 1:
                caption = (f"💾 Backup AlpSync {date_label} — parte "
                           f"{index} de {len(parts)}\n{filename}\n"
                           "Junte as partes na ordem para voltar ao "
                           "arquivo original.")
            else:
                caption = (f"💾 Backup AlpSync {date_label}\n{filename} "
                           f"({_fmt_size(size)})")
            attempt = 0
            while True:
                try:
                    send(cfg["token"], cfg["chat_id"], part_path,
                         part_name, caption)
                    break
                except Exception as exc:
                    attempt += 1
                    retry_after = getattr(exc, "retry_after", None)
                    status_code = getattr(exc, "status_code", None)
                    if attempt > 2 or not (
                            retry_after or status_code == 429
                            or (status_code and status_code >= 500)):
                        raise
                    wait = min(60, int(retry_after or 5 * attempt))
                    log(f"Telegram pediu espera no envio da parte "
                        f"{index}; tentando de novo em {wait}s…",
                        level="warning")
                    for _ in range(wait):
                        if should_abort():
                            raise BackupAborted()
                        time.sleep(1)
            summary["parts_sent"] = index
            summary["percent"] = 80 + int(index / len(parts) * 20)
            log(f"Parte {index} de {len(parts)} enviada pelo Telegram.")
            save(force=True)
        summary.update({"status": "done", "phase": "concluido",
                        "percent": 100, "sent": True,
                        "phase_label": "Backup enviado pelo Telegram."})
        summary["details"].append(
            f"Backup enviado pelo Telegram em {len(parts)} "
            f"parte(s): {filename} ({_fmt_size(size)}).")
        log("Backup enviado pelo Telegram com sucesso.")
        save(force=True)
        return summary
    except BackupAborted:
        summary.update({"status": "aborted", "phase": "abortado",
                        "phase_label": "Backup abortado."})
        if os.path.exists(final_path):
            summary["download_available"] = True
            summary["size_bytes"] = os.path.getsize(final_path)
            summary["details"].append(
                "Backup abortado durante o envio. O arquivo gerado não "
                "foi apagado e pode ser baixado nesta tela.")
        else:
            summary["details"].append(
                "Backup abortado antes de gerar o arquivo final; os "
                "temporários foram apagados.")
        log("Backup abortado pelo usuário.", level="warning")
        save(force=True)
        return summary
    except Exception as exc:  # noqa: BLE001
        message = str(exc)
        # Nunca deixar token/credencial vazar para log/resumo.
        if cfg.get("token"):
            message = message.replace(cfg["token"], "***")
        summary.update({"status": "error", "phase": "erro",
                        "phase_label": "Erro no backup."})
        if os.path.exists(final_path):
            summary["download_available"] = True
            summary["size_bytes"] = os.path.getsize(final_path)
            summary["details"].append(
                f"Erro: {message}. O backup gerado NÃO foi apagado — "
                "baixe o arquivo nesta tela ou tente enviar de novo.")
        else:
            summary["details"].append(f"Erro: {message}")
        log(f"Backup ERRO: {message}", level="error")
        save(force=True)
        return summary
    finally:
        ABORT_REQUESTS.discard(job_id)
        shutil.rmtree(work_dir, ignore_errors=True)
