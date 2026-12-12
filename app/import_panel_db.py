"""Importa o painel atual (SQLite de instalação única) para um painel
do SaaS — usado na migração do painel do Alan para o subdomínio dele,
sem perder usuários, conexão XUI, configurações, jobs, logs e snapshot.

Uso:
  python -m app.import_panel_db --panel-code <codigo> \
      --old-db /opt/painel-xui-one/data/panel.db \
      --old-fernet-key /opt/painel-xui-one/data/.fernet.key

O painel de destino precisa já existir (criado pela compra/ativação ou
manualmente no admin). A senha da conexão XUI é descriptografada com a
chave antiga e recriptografada com a chave do SaaS; sem a chave antiga,
a conexão é importada sem senha (reconecta pelo código automático).
Sessões e códigos de conexão antigos não são importados.
"""
import argparse
import json
import sqlite3

from . import config, models
from .models import (M3USnapshot, Panel, PanelConnection, PanelJob,
                     PanelLog, PanelSetting, PanelUser)
from .security import encrypt_secret
from .tenant_db import utcnow_dt


def import_panel(panel_code: str, old_db_path: str,
                 old_fernet_key_path: str | None = None) -> dict:
    models.init_db()
    old = sqlite3.connect(f"file:{old_db_path}?mode=ro", uri=True)
    old.row_factory = sqlite3.Row
    counts = {}
    with models.session() as s:
        panel = s.query(Panel).filter_by(code=panel_code).first()
        if not panel:
            raise SystemExit(f"Painel '{panel_code}' não existe no SaaS.")
        pid = panel.id

        # usuários (hash PBKDF2 é o mesmo formato)
        n = 0
        for row in old.execute("SELECT * FROM users"):
            exists = (s.query(PanelUser)
                      .filter_by(panel_id=pid, username=row["username"])
                      .first())
            if exists:
                exists.password_hash = row["password_hash"]
            else:
                s.add(PanelUser(panel_id=pid, username=row["username"],
                                password_hash=row["password_hash"]))
            n += 1
        counts["users"] = n

        # conexão XUI (recriptografa a senha)
        row = old.execute("SELECT * FROM connections WHERE id=1").fetchone()
        if row:
            password_enc = None
            if row["password_enc"] and old_fernet_key_path:
                from cryptography.fernet import Fernet
                with open(old_fernet_key_path, "rb") as f:
                    old_fernet = Fernet(f.read().strip())
                plain = old_fernet.decrypt(
                    row["password_enc"].encode()).decode()
                password_enc = encrypt_secret(config.DATA_DIR, plain)
            conn = s.get(PanelConnection, pid) or PanelConnection(
                panel_id=pid)
            conn.name = row["name"] or "XUI One"
            conn.host, conn.port = row["host"], row["port"] or 3306
            conn.database = row["database"] or "xui"
            conn.username = row["username"]
            conn.password_enc = password_enc
            conn.target = row["target"] or "local"
            s.add(conn)
            counts["connection"] = 1
            counts["connection_password"] = bool(password_enc)

        # configurações (sync_config_*, auto_sync_*, telegram, jogos, ssh*)
        # Segredos dentro das settings (telegram/ssh) usam Fernet: se a
        # chave antiga foi informada, recriptografa os campos conhecidos.
        n = 0
        for row in old.execute("SELECT * FROM settings"):
            value = row["value"]
            if old_fernet_key_path and value:
                value = _reencrypt_setting(row["key"], value,
                                           old_fernet_key_path)
            existing = s.get(PanelSetting, (pid, row["key"]))
            if existing:
                existing.value = value
            else:
                s.add(PanelSetting(panel_id=pid, key=row["key"],
                                   value=value))
            n += 1
        counts["settings"] = n

        n = 0
        for row in old.execute("SELECT * FROM jobs"):
            if s.get(PanelJob, row["id"]):
                continue
            s.add(PanelJob(id=row["id"], panel_id=pid, kind=row["kind"],
                           bouquet=row["bouquet"], status=row["status"],
                           summary=row["summary"] or "{}",
                           started_at=_dt(row["started_at"]),
                           finished_at=_dt(row["finished_at"])))
            n += 1
        counts["jobs"] = n

        n = 0
        for row in old.execute("SELECT * FROM logs ORDER BY id"):
            s.add(PanelLog(panel_id=pid, level=row["level"] or "info",
                           job_id=row["job_id"], message=row["message"],
                           ts=_dt(row["ts"]) or utcnow_dt()))
            n += 1
        counts["logs"] = n

        row = old.execute(
            "SELECT * FROM m3u_snapshots ORDER BY id DESC LIMIT 1").fetchone()
        if row:
            s.add(M3USnapshot(panel_id=pid, url=row["url"],
                              counts=row["counts"],
                              items_json=row["items_json"]))
            counts["snapshot"] = 1
        s.commit()
    old.close()
    return counts


def _dt(value):
    from datetime import datetime
    if not value:
        return None
    try:
        return datetime.fromisoformat(str(value).replace("Z", "+00:00")) \
            .replace(tzinfo=None)
    except Exception:
        return None


def _reencrypt_setting(key, value, old_key_path):
    """telegram_bot guarda token_enc; ssh_password_enc é Fernet puro."""
    from cryptography.fernet import Fernet
    with open(old_key_path, "rb") as f:
        old_fernet = Fernet(f.read().strip())
    try:
        if key == "ssh_password_enc" and value:
            plain = old_fernet.decrypt(value.encode()).decode()
            return encrypt_secret(config.DATA_DIR, plain)
        if key == "telegram_bot" and value:
            data = json.loads(value)
            if data.get("token_enc"):
                plain = old_fernet.decrypt(
                    data["token_enc"].encode()).decode()
                data["token_enc"] = encrypt_secret(config.DATA_DIR, plain)
                return json.dumps(data, ensure_ascii=False)
    except Exception:
        return value
    return value


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--panel-code", required=True)
    parser.add_argument("--old-db", required=True)
    parser.add_argument("--old-fernet-key")
    args = parser.parse_args()
    counts = import_panel(args.panel_code, args.old_db,
                          args.old_fernet_key)
    print("Importação concluída:", json.dumps(counts, ensure_ascii=False))


if __name__ == "__main__":
    main()
