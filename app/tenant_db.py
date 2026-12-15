"""Banco do painel do cliente, escopado por panel_id.

Expõe a MESMA interface do PanelDB do painel atual (log, save_job,
get_setting, snapshot, conexão, códigos...), para os módulos
reaproveitados (sync, target, jogos, telegram) funcionarem sem
reescrita — mas cada chamada filtra/grava com o panel_id do painel
aberto. É aqui que o isolamento entre clientes é garantido.

O alvo local de teste (LocalTarget) usa SQL direto nas tabelas
staging_*; o adaptador `_StagingConn` traduz esse SQL (placeholders ?)
para SQLAlchemy e injeta o panel_id em toda leitura/escrita.
"""
import contextvars
import json
import re
from datetime import datetime, timedelta, timezone

from sqlalchemy import text

from . import models
from .models import (ConnectCode, M3USnapshot, PanelConnection, PanelJob,
                     PanelLog, PanelSession, PanelSetting, PanelUser)
from .security import hash_password, new_session_token, token_hash

# Painel da requisição/thread atual (definido pelo roteamento por Host
# e pelos workers/agendador antes de rodar qualquer função do painel).
CURRENT_PANEL_ID: contextvars.ContextVar = contextvars.ContextVar(
    "alpsync_panel_id", default=None)
CURRENT_PANEL_CODE: contextvars.ContextVar = contextvars.ContextVar(
    "alpsync_panel_code", default=None)


def utcnow_dt() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


def _iso(dt):
    return dt.isoformat(timespec="seconds") if isinstance(dt, datetime) else dt


class _Cursor:
    def __init__(self, rows, rowcount=0, lastrowid=None):
        self._rows = rows
        self.rowcount = rowcount
        self.lastrowid = lastrowid

    def fetchall(self):
        return self._rows

    def fetchone(self):
        return self._rows[0] if self._rows else None


class _StagingConn:
    """Adaptador sqlite->SQLAlchemy só para as tabelas staging_* do
    alvo local, sempre injetando panel_id (isolamento também no teste)."""

    def __init__(self, panel_id):
        self.panel_id = panel_id

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def execute(self, sql, args=()):
        args = list(args or ())
        params = {}
        # placeholders ? -> :p0, :p1...
        idx = [0]

        def _ph(_m):
            name = f"p{idx[0]}"
            params[name] = args[idx[0]]
            idx[0] += 1
            return f":{name}"

        q = re.sub(r"\?", _ph, sql.strip())
        params["panel_id"] = self.panel_id
        upper = q.upper()
        if upper.startswith("INSERT"):
            q = q.replace("INSERT OR IGNORE INTO", "INSERT INTO")
            q = re.sub(r"(INSERT INTO staging_\w+\()",
                       r"\1panel_id,", q, count=1)
            q = re.sub(r"VALUES\s*\(", "VALUES(:panel_id,", q, count=1)
            if "OR IGNORE" in upper:
                q += " ON CONFLICT DO NOTHING"
            q += " RETURNING id"
        elif re.search(r"\bstaging_(streams|categories)\b", q):
            if " WHERE " in upper:
                q = re.sub(r"\bWHERE\b", "WHERE panel_id=:panel_id AND",
                           q, count=1, flags=re.I)
            else:
                m = re.search(r"\b(GROUP BY|ORDER BY|LIMIT)\b", q, re.I)
                if m:
                    q = q[:m.start()] + "WHERE panel_id=:panel_id " + q[m.start():]
                else:
                    q += " WHERE panel_id=:panel_id"
        with models.engine().begin() as conn:
            result = conn.execute(text(q), params)
            rows = []
            lastrowid = None
            if result.returns_rows:
                rows = [dict(r._mapping) for r in result]
                if upper.startswith("INSERT") and rows:
                    lastrowid = rows[0].get("id")
            return _Cursor(rows, result.rowcount or 0, lastrowid)


class TenantDB:
    """Interface compatível com o PanelDB atual, escopada por painel."""

    def __init__(self, panel_id: int):
        self.panel_id = int(panel_id)
        self.conn = _StagingConn(self.panel_id)

    # ---- usuários / sessões do painel ----
    def create_user(self, username, password):
        with models.session() as s:
            u = PanelUser(panel_id=self.panel_id, username=username,
                          password_hash=hash_password(password))
            s.add(u)
            s.commit()
            return u.id

    def user_by_name(self, username):
        with models.session() as s:
            u = (s.query(PanelUser)
                 .filter_by(panel_id=self.panel_id, username=username).first())
            return self._user_dict(u) if u else None

    @staticmethod
    def _user_dict(u):
        return {"id": u.id, "panel_id": u.panel_id, "username": u.username,
                "password_hash": u.password_hash,
                "created_at": _iso(u.created_at)}

    def count_users(self):
        with models.session() as s:
            return s.query(PanelUser).filter_by(panel_id=self.panel_id).count()

    def set_user_password(self, username, password):
        with models.session() as s:
            u = (s.query(PanelUser)
                 .filter_by(panel_id=self.panel_id, username=username).first())
            if not u:
                u = PanelUser(panel_id=self.panel_id, username=username,
                              password_hash=hash_password(password))
                s.add(u)
            else:
                u.password_hash = hash_password(password)
            s.commit()

    def create_session(self, user_id, hours=12):
        token = new_session_token()
        with models.session() as s:
            s.add(PanelSession(
                token_hash=token_hash(token), panel_id=self.panel_id,
                user_id=user_id,
                expires_at=utcnow_dt() + timedelta(hours=hours)))
            s.commit()
        return token

    def session_user(self, token):
        with models.session() as s:
            row = (s.query(PanelSession)
                   .filter_by(token_hash=token_hash(token),
                              panel_id=self.panel_id).first())
            if not row or row.expires_at <= utcnow_dt():
                return None
            u = s.get(PanelUser, row.user_id)
            if not u or u.panel_id != self.panel_id:
                return None
            return self._user_dict(u)

    def delete_session(self, token):
        with models.session() as s:
            (s.query(PanelSession)
             .filter_by(token_hash=token_hash(token), panel_id=self.panel_id)
             .delete())
            s.commit()

    # ---- logs / jobs ----
    def log(self, message, level="info", job_id=None):
        with models.session() as s:
            s.add(PanelLog(panel_id=self.panel_id, level=level,
                           job_id=job_id, message=str(message)))
            s.commit()

    def logs(self, limit=200, job_id=None):
        with models.session() as s:
            q = s.query(PanelLog).filter_by(panel_id=self.panel_id)
            if job_id:
                q = q.filter_by(job_id=job_id)
            rows = q.order_by(PanelLog.id.desc()).limit(limit).all()
            return [{"id": r.id, "ts": _iso(r.ts), "level": r.level,
                     "job_id": r.job_id, "message": r.message}
                    for r in reversed(rows)]

    def save_job(self, job_id, kind, bouquet, status, summary):
        with models.session() as s:
            job = (s.query(PanelJob)
                   .filter_by(id=job_id, panel_id=self.panel_id).first())
            if job is None:
                job = PanelJob(id=job_id, panel_id=self.panel_id,
                               started_at=utcnow_dt())
                s.add(job)
            job.kind, job.bouquet, job.status = kind, bouquet, status
            job.finished_at = utcnow_dt()
            job.summary = json.dumps(summary, ensure_ascii=False)
            s.commit()

    @staticmethod
    def _job_dict(j):
        return {"id": j.id, "panel_id": j.panel_id, "kind": j.kind,
                "bouquet": j.bouquet, "status": j.status,
                "started_at": _iso(j.started_at),
                "finished_at": _iso(j.finished_at), "summary": j.summary}

    def get_job(self, job_id):
        with models.session() as s:
            j = (s.query(PanelJob)
                 .filter_by(id=job_id, panel_id=self.panel_id).first())
            return self._job_dict(j) if j else None

    def latest_jobs(self, limit=20):
        with models.session() as s:
            rows = (s.query(PanelJob).filter_by(panel_id=self.panel_id)
                    .order_by(PanelJob.started_at.desc())
                    .limit(limit).all())
            return [self._job_dict(j) for j in rows]

    def running_job(self, kind):
        """Job em andamento desse tipo, consultado direto no banco
        (não depende de ele estar entre os últimos N jobs)."""
        with models.session() as s:
            j = (s.query(PanelJob)
                 .filter_by(panel_id=self.panel_id, kind=kind,
                            status="running")
                 .order_by(PanelJob.started_at.desc()).first())
            return self._job_dict(j) if j else None

    def running_jobs(self):
        """Todos os jobs em andamento DESTE painel (proteção entre
        funções pesadas: sincronia, TMDB, links, backup etc. não devem
        rodar juntas sem o cliente confirmar)."""
        with models.session() as s:
            rows = (s.query(PanelJob)
                    .filter_by(panel_id=self.panel_id, status="running")
                    .order_by(PanelJob.started_at.asc()).all())
            return [self._job_dict(j) for j in rows]

    # Pedido de aborto persistido: com mais de um worker do uvicorn, o
    # pedido pode cair num processo e o job estar rodando em outro; o
    # conjunto em memória (ABORT_REQUESTS) sozinho não alcança o worker.
    def request_abort(self, job_id):
        self.set_setting(f"abort:{job_id}", "1")

    def abort_requested(self, job_id):
        return self.get_setting(f"abort:{job_id}") == "1"

    def clear_abort(self, job_id):
        with models.session() as s:
            row = s.get(PanelSetting, (self.panel_id, f"abort:{job_id}"))
            if row is not None:
                s.delete(row)
                s.commit()

    # ---- settings / conexão ----
    def set_setting(self, key, value):
        with models.session() as s:
            row = s.get(PanelSetting, (self.panel_id, key))
            if row is None:
                s.add(PanelSetting(panel_id=self.panel_id, key=key,
                                   value=value))
            else:
                row.value = value
            s.commit()

    def get_setting(self, key, default=None):
        with models.session() as s:
            row = s.get(PanelSetting, (self.panel_id, key))
            return row.value if row else default

    def save_connection(self, data: dict):
        with models.session() as s:
            row = s.get(PanelConnection, self.panel_id)
            if row is None:
                row = PanelConnection(panel_id=self.panel_id)
                s.add(row)
            row.name = data.get("name", "XUI One")
            row.host = data.get("host")
            row.port = int(data.get("port") or 3306)
            row.database = data.get("database", "xui")
            row.username = data.get("username")
            row.password_enc = data.get("password_enc")
            row.target = data.get("target", "local")
            s.commit()

    def get_connection(self):
        with models.session() as s:
            row = s.get(PanelConnection, self.panel_id)
            if not row:
                return None
            return {"name": row.name, "host": row.host, "port": row.port,
                    "database": row.database, "username": row.username,
                    "password_enc": row.password_enc, "target": row.target,
                    "updated_at": _iso(row.updated_at)}

    # ---- códigos de conexão automática ----
    def create_code(self, code, expires_at):
        exp = (datetime.fromisoformat(expires_at.replace("Z", "+00:00"))
               .replace(tzinfo=None)
               if isinstance(expires_at, str) else expires_at)
        with models.session() as s:
            s.add(ConnectCode(code=code, panel_id=self.panel_id,
                              expires_at=exp))
            s.commit()

    def peek_code(self, code):
        """Panel_id dono do código SEM consumi-lo (ou None se
        inválido/expirado/usado). O script de conexão usa para
        buscar a chave pública do painel antes de concluir; quem
        consome continua sendo o redeem."""
        with models.session() as s:
            row = s.get(ConnectCode, code)
            if not row or row.used or row.expires_at <= utcnow_dt():
                return None
            return row.panel_id

    def code_status(self, code):
        """Estado de um código DESTE painel para a tela Conexão
        ficar "aguardando conexão" e atualizar sozinha quando o
        cliente rodar o comando no SSH, sem refresh manual.
        waiting (gerado, ainda não usado) | connected (redeem
        feito) | expired (passou da validade sem usar) | unknown
        (não existe ou é de outro painel — isolamento: código de
        outro cliente aqui é indistinguível de inexistente)."""
        with models.session() as s:
            row = s.get(ConnectCode, code)
            if not row or row.panel_id != self.panel_id:
                return {"state": "unknown", "expires_at": None,
                        "seconds_remaining": 0}
            remaining = int((row.expires_at - utcnow_dt())
                            .total_seconds())
            if row.used:
                state = "connected"
            elif remaining <= 0:
                state = "expired"
            else:
                state = "waiting"
            return {"state": state,
                    "expires_at": _iso(row.expires_at),
                    "seconds_remaining": max(0, remaining)}

    def redeem_code(self, code):
        """Consome o código e devolve o panel_id dono dele (ou None).
        O código é único e de uso único: é ele que identifica o painel
        no script de conexão automática, mesmo vindo da raiz."""
        with models.session() as s:
            row = s.get(ConnectCode, code)
            if not row or row.used or row.expires_at <= utcnow_dt():
                return None
            row.used = True
            s.commit()
            return row.panel_id

    # ---- snapshot M3U ----
    def save_snapshot(self, url, counts, items):
        with models.session() as s:
            s.add(M3USnapshot(panel_id=self.panel_id, url=url,
                              counts=json.dumps(counts),
                              items_json=json.dumps(items,
                                                    ensure_ascii=False)))
            s.commit()

    def latest_snapshot(self):
        with models.session() as s:
            row = (s.query(M3USnapshot).filter_by(panel_id=self.panel_id)
                   .order_by(M3USnapshot.id.desc()).first())
            if not row:
                return None
            return {"id": row.id, "url": row.url, "ts": _iso(row.ts),
                    "counts": row.counts, "items_json": row.items_json}


class _TenantDBProxy:
    """Proxy usado pelo código reaproveitado do painel: resolve o
    TenantDB do painel atual (contextvar) a cada acesso."""

    def _db(self) -> TenantDB:
        panel_id = CURRENT_PANEL_ID.get()
        if panel_id is None:
            raise RuntimeError("Nenhum painel no contexto atual.")
        return TenantDB(panel_id)

    def __getattr__(self, name):
        return getattr(self._db(), name)
