"""Migração do painel atual (SQLite único) para um painel do SaaS."""
import json
import os
import sqlite3
import tempfile

from cryptography.fernet import Fernet

from app import models
from app.import_panel_db import import_panel
from app.security import decrypt_secret, hash_password
from app.tenant_db import TenantDB
from app import config


def test_importa_painel_antigo():
    models.init_db()
    tmp = tempfile.mkdtemp()
    old_db = os.path.join(tmp, "panel.db")
    old_key = Fernet.generate_key()
    key_path = os.path.join(tmp, ".fernet.key")
    with open(key_path, "wb") as f:
        f.write(old_key)
    fernet = Fernet(old_key)
    conn = sqlite3.connect(old_db)
    conn.executescript("""
    CREATE TABLE users(id INTEGER PRIMARY KEY, username TEXT,
      password_hash TEXT, created_at TEXT);
    CREATE TABLE connections(id INTEGER PRIMARY KEY, name TEXT, host TEXT,
      port INTEGER, database TEXT, username TEXT, password_enc TEXT,
      target TEXT, updated_at TEXT);
    CREATE TABLE settings(key TEXT PRIMARY KEY, value TEXT);
    CREATE TABLE jobs(id TEXT PRIMARY KEY, kind TEXT, bouquet TEXT,
      status TEXT, started_at TEXT, finished_at TEXT, summary TEXT);
    CREATE TABLE logs(id INTEGER PRIMARY KEY, ts TEXT, level TEXT,
      job_id TEXT, message TEXT);
    CREATE TABLE m3u_snapshots(id INTEGER PRIMARY KEY, url TEXT, ts TEXT,
      counts TEXT, items_json TEXT);
    """)
    conn.execute("INSERT INTO users VALUES(1,'admin',?,'2026-12-11')",
                 (hash_password("senha-do-alan-1"),))
    conn.execute(
        "INSERT INTO connections VALUES(1,'XUI One','192.0.2.50',3306,"
        "'xui','alpsync_old',?,'xui','2026-12-11')",
        (fernet.encrypt(b"senha-xui-antiga").decode(),))
    conn.execute("INSERT INTO settings VALUES('sync_config_movie',?)",
                 (json.dumps({"bouquet": "FILMES"}),))
    conn.execute("INSERT INTO settings VALUES('telegram_bot',?)",
                 (json.dumps({"token_enc": fernet.encrypt(
                     b"token-telegram").decode(), "chat_id": "123"}),))
    conn.execute("INSERT INTO jobs VALUES('sync-movie-abc','movie',"
                 "'FILMES','done','2026-12-11T03:00:00',"
                 "'2026-12-11T03:05:00','{\"status\":\"done\"}')")
    conn.execute("INSERT INTO logs VALUES(1,'2026-12-11T03:00:00',"
                 "'info',NULL,'log antigo')")
    conn.execute("INSERT INTO m3u_snapshots VALUES(1,'http://lista/x',"
                 "'2026-12-11','{}','[]')")
    conn.commit()
    conn.close()

    # painel de destino (como o do Alan após a ativação)
    with models.session() as s:
        acc = models.Account(name="Alan Teste", email="alan@teste.com",
                             cpf="39053344705", whatsapp="5511999990000",
                             password_hash=hash_password("x" * 10))
        s.add(acc)
        s.flush()
        from datetime import datetime
        panel = models.Panel(code="alanmigra1", account_id=acc.id,
                             expires_at=datetime(2027, 12, 31))
        s.add(panel)
        s.commit()
        panel_id = panel.id

    counts = import_panel("alanmigra1", old_db, key_path)
    assert counts["users"] == 1 and counts["connection_password"] is True
    db = TenantDB(panel_id)
    user = db.user_by_name("admin")
    from app.security import check_password
    assert check_password("senha-do-alan-1", user["password_hash"])
    saved_conn = db.get_connection()
    assert saved_conn["host"] == "192.0.2.50"
    assert decrypt_secret(config.DATA_DIR,
                          saved_conn["password_enc"]) == "senha-xui-antiga"
    assert json.loads(db.get_setting("sync_config_movie"))["bouquet"] == "FILMES"
    tg = json.loads(db.get_setting("telegram_bot"))
    assert decrypt_secret(config.DATA_DIR,
                          tg["token_enc"]) == "token-telegram"
    assert db.get_job("sync-movie-abc")["status"] == "done"
    assert any("log antigo" in l["message"] for l in db.logs())
    assert db.latest_snapshot()["url"] == "http://lista/x"
