"""Banco do sistema (SQLAlchemy): PostgreSQL em produção, SQLite local.

Uma instalação só atende todos os clientes. As tabelas comerciais
(contas, planos, painéis, pagamentos) ficam aqui junto com TODOS os
dados do painel do cliente, sempre escopados por panel_id — é esse
escopo que garante que um cliente nunca veja dado de outro.
"""
from datetime import datetime, timezone

from sqlalchemy import (Boolean, Column, DateTime, ForeignKey, Integer, String,
                        Text, UniqueConstraint, create_engine)
from sqlalchemy.orm import DeclarativeBase, sessionmaker

from . import config


def utcnow() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


class Base(DeclarativeBase):
    pass


# ---------------- comercial ----------------
class Account(Base):
    __tablename__ = "accounts"
    id = Column(Integer, primary_key=True)
    name = Column(String(160), nullable=False)
    email = Column(String(200), unique=True, nullable=False, index=True)
    cpf = Column(String(14), unique=True, nullable=False)
    whatsapp = Column(String(20), nullable=False)
    password_hash = Column(String(200), nullable=False)
    status = Column(String(20), default="active")  # active|blocked
    email_confirmed = Column(Boolean, default=False)
    created_at = Column(DateTime, default=utcnow)


class AccountSession(Base):
    __tablename__ = "account_sessions"
    token_hash = Column(String(64), primary_key=True)
    account_id = Column(ForeignKey("accounts.id"), index=True)
    created_at = Column(DateTime, default=utcnow)
    expires_at = Column(DateTime, nullable=False)


class AccountToken(Base):
    """Token de confirmação de e-mail / redefinição de senha.

    O token bruto nunca é gravado: a fila de e-mail guarda só o id
    desta linha e, no momento do envio, o sistema gera o token,
    grava apenas o hash + validade e monta o link. Se o envio
    falhar e for repetido, um novo token substitui o anterior
    (vale o link do e-mail mais recente). Uso único: `used_at`
    marca o consumo e `revoked_at` invalida pedidos substituídos.
    """
    __tablename__ = "account_tokens"
    id = Column(Integer, primary_key=True)
    account_id = Column(ForeignKey("accounts.id"), index=True)
    purpose = Column(String(30), nullable=False)  # confirm_email|reset_password
    token_hash = Column(String(64), nullable=True, unique=True, index=True)
    expires_at = Column(DateTime, nullable=True)
    used_at = Column(DateTime, nullable=True)
    revoked_at = Column(DateTime, nullable=True)
    created_at = Column(DateTime, default=utcnow)


class AdminUser(Base):
    __tablename__ = "admin_users"
    id = Column(Integer, primary_key=True)
    username = Column(String(80), unique=True, nullable=False)
    # E-mail do administrador: é o login principal e o destino da
    # recuperação de senha. Nullable porque administradores criados
    # antes desta mudança podem ainda não ter e-mail cadastrado
    # (nesse caso o login pelo usuário antigo continua valendo até
    # ele cadastrar o e-mail).
    email = Column(String(200), unique=True, nullable=True, index=True)
    password_hash = Column(String(200), nullable=False)
    created_at = Column(DateTime, default=utcnow)


class AdminSession(Base):
    __tablename__ = "admin_sessions"
    token_hash = Column(String(64), primary_key=True)
    admin_id = Column(ForeignKey("admin_users.id"), index=True)
    created_at = Column(DateTime, default=utcnow)
    expires_at = Column(DateTime, nullable=False)


class AdminToken(Base):
    """Token de redefinição de senha do administrador.

    Mesmo mecanismo do AccountToken: o token bruto nunca é gravado,
    a fila de e-mail guarda só o id desta linha e, no envio, o
    sistema gera o token, grava apenas o hash + validade e monta o
    link. Uso único (`used_at`) e pedido novo revoga o anterior
    (`revoked_at`)."""
    __tablename__ = "admin_tokens"
    id = Column(Integer, primary_key=True)
    admin_id = Column(ForeignKey("admin_users.id"), index=True)
    purpose = Column(String(30), nullable=False)  # reset_password
    token_hash = Column(String(64), nullable=True, unique=True, index=True)
    expires_at = Column(DateTime, nullable=True)
    used_at = Column(DateTime, nullable=True)
    revoked_at = Column(DateTime, nullable=True)
    created_at = Column(DateTime, default=utcnow)


class Plan(Base):
    __tablename__ = "plans"
    id = Column(Integer, primary_key=True)
    name = Column(String(120), nullable=False)
    price_cents = Column(Integer, nullable=False)
    period_days = Column(Integer, nullable=False)
    active = Column(Boolean, default=True)
    sort_order = Column(Integer, default=0)
    created_at = Column(DateTime, default=utcnow)


class Panel(Base):
    __tablename__ = "panels"
    id = Column(Integer, primary_key=True)
    code = Column(String(32), unique=True, nullable=False, index=True)
    account_id = Column(ForeignKey("accounts.id"), index=True)
    plan_id = Column(ForeignKey("plans.id"), nullable=True)
    status = Column(String(20), default="active")  # active|blocked
    expires_at = Column(DateTime, nullable=False)
    created_at = Column(DateTime, default=utcnow)


class Payment(Base):
    """Pedido/pagamento. Fase 1: registro + confirmação manual no admin.
    Fase 2: provider='mercadopago', cobrança Pix (QR/copia-e-cola),
    webhook validado e liberação automática (idempotente)."""
    __tablename__ = "payments"
    id = Column(Integer, primary_key=True)
    account_id = Column(ForeignKey("accounts.id"), index=True)
    panel_id = Column(ForeignKey("panels.id"), nullable=True, index=True)
    plan_id = Column(ForeignKey("plans.id"), nullable=False)
    kind = Column(String(20), nullable=False)  # purchase|renewal
    amount_cents = Column(Integer, nullable=False)
    status = Column(String(20), default="pending", index=True)
    # pending|paid|cancelled|expired|failed
    provider = Column(String(30), default="manual")
    provider_payment_id = Column(String(80), nullable=True, unique=True)
    provider_status = Column(String(40), nullable=True)
    pix_qr_code = Column(Text, nullable=True)
    pix_qr_base64 = Column(Text, nullable=True)
    pix_ticket_url = Column(Text, nullable=True)
    pix_expires_at = Column(DateTime, nullable=True)
    created_at = Column(DateTime, default=utcnow)
    paid_at = Column(DateTime, nullable=True)


class SystemSetting(Base):
    """Configurações do sistema; segredos vão em value_enc (Fernet)."""
    __tablename__ = "system_settings"
    key = Column(String(80), primary_key=True)
    value = Column(Text, nullable=True)
    value_enc = Column(Text, nullable=True)
    updated_at = Column(DateTime, default=utcnow, onupdate=utcnow)


class MessageLog(Base):
    """Registro de mensagens (WhatsApp/e-mail). Fase 1 enfileira (queued);
    fase 3 envia o WhatsApp (Evolution API) e fase 4 o e-mail,
    atualizando o status. Sem segredos no payload."""
    __tablename__ = "message_log"
    __table_args__ = (UniqueConstraint("panel_id", "channel", "marco", "expires_on",
                                       name="uq_message_marco"),)
    id = Column(Integer, primary_key=True)
    account_id = Column(ForeignKey("accounts.id"), nullable=True)
    panel_id = Column(ForeignKey("panels.id"), nullable=True, index=True)
    payment_id = Column(ForeignKey("payments.id"), nullable=True, index=True)
    channel = Column(String(20), nullable=False)  # whatsapp|email
    marco = Column(String(40), nullable=False)
    # account_confirmation|password_reset|admin_password_reset|
    # panel_password_recovery|welcome|renewed|pix_charge|
    # warn_5|warn_3|warn_1|warn_0|expired
    expires_on = Column(String(10), default="")  # dedupe dos avisos
    destination = Column(String(120), default="")
    # queued|sending|sent|failed|skipped (sending = reivindicada por um
    # worker; skipped = não faz mais sentido enviar, ex.: Pix já pago)
    status = Column(String(20), default="queued")
    detail = Column(Text, default="")
    # JSON para as fases 3/4 (ex.: QR + copia e cola do Pix a enviar).
    payload = Column(Text, default="")
    # Controle de envio (fase 3): tentativas, última tentativa (retry
    # com espera) e último erro, sem segredo.
    attempts = Column(Integer, default=0)
    last_attempt_at = Column(DateTime, nullable=True)
    last_error = Column(Text, default="")
    created_at = Column(DateTime, default=utcnow)
    sent_at = Column(DateTime, nullable=True)


class AuditLog(Base):
    __tablename__ = "audit_log"
    id = Column(Integer, primary_key=True)
    actor = Column(String(80), default="system")
    action = Column(String(80), nullable=False)
    detail = Column(Text, default="")
    created_at = Column(DateTime, default=utcnow)


# ---------------- dados do painel do cliente (por panel_id) ----------------
class PanelUser(Base):
    __tablename__ = "panel_users"
    __table_args__ = (UniqueConstraint("panel_id", "username"),)
    id = Column(Integer, primary_key=True)
    panel_id = Column(ForeignKey("panels.id"), index=True)
    username = Column(String(80), nullable=False)
    password_hash = Column(String(200), nullable=False)
    created_at = Column(DateTime, default=utcnow)


class PanelSession(Base):
    __tablename__ = "panel_sessions"
    token_hash = Column(String(64), primary_key=True)
    panel_id = Column(ForeignKey("panels.id"), index=True)
    user_id = Column(ForeignKey("panel_users.id"))
    created_at = Column(DateTime, default=utcnow)
    expires_at = Column(DateTime, nullable=False)


class PanelRecoveryCode(Base):
    """Código de recuperação da senha do painel (6 dígitos, e-mail).

    Mesmo padrão dos tokens de conta/admin: o código nasce no envio
    do e-mail e a fila guarda só o id desta linha. Como 6 dígitos
    têm poucas combinações, o que fica gravado é um hash PBKDF2
    (mesmo das senhas), nunca o código em texto nem um hash rápido.
    Uso único (`used_at`), pedido novo revoga o anterior
    (`revoked_at`) e `attempts` conta as digitações erradas."""
    __tablename__ = "panel_recovery_codes"
    id = Column(Integer, primary_key=True)
    panel_id = Column(ForeignKey("panels.id"), index=True)
    account_id = Column(ForeignKey("accounts.id"), index=True)
    code_hash = Column(String(200), nullable=True)
    attempts = Column(Integer, default=0)
    expires_at = Column(DateTime, nullable=True)
    used_at = Column(DateTime, nullable=True)
    revoked_at = Column(DateTime, nullable=True)
    created_at = Column(DateTime, default=utcnow)


class PanelConnection(Base):
    __tablename__ = "panel_connections"
    panel_id = Column(ForeignKey("panels.id"), primary_key=True)
    name = Column(String(120), default="XUI One")
    host = Column(String(200), nullable=True)
    port = Column(Integer, default=3306)
    database = Column(String(80), default="xui")
    username = Column(String(80), nullable=True)
    password_enc = Column(Text, nullable=True)
    target = Column(String(20), default="local")  # local|xui
    updated_at = Column(DateTime, default=utcnow, onupdate=utcnow)


class ConnectCode(Base):
    __tablename__ = "connect_codes"
    code = Column(String(32), primary_key=True)
    panel_id = Column(ForeignKey("panels.id"), index=True)
    created_at = Column(DateTime, default=utcnow)
    expires_at = Column(DateTime, nullable=False)
    used = Column(Boolean, default=False)


class PanelLog(Base):
    __tablename__ = "panel_logs"
    id = Column(Integer, primary_key=True)
    panel_id = Column(ForeignKey("panels.id"), index=True)
    ts = Column(DateTime, default=utcnow, index=True)
    level = Column(String(20), default="info")
    job_id = Column(String(64), nullable=True, index=True)
    message = Column(Text, nullable=False)


class PanelJob(Base):
    __tablename__ = "panel_jobs"
    id = Column(String(64), primary_key=True)
    panel_id = Column(ForeignKey("panels.id"), index=True)
    kind = Column(String(20))
    bouquet = Column(String(160))
    status = Column(String(20), index=True)
    started_at = Column(DateTime, default=utcnow)
    finished_at = Column(DateTime, nullable=True)
    summary = Column(Text, default="{}")


class M3USnapshot(Base):
    __tablename__ = "m3u_snapshots"
    id = Column(Integer, primary_key=True)
    panel_id = Column(ForeignKey("panels.id"), index=True)
    url = Column(Text)
    ts = Column(DateTime, default=utcnow)
    counts = Column(Text)
    items_json = Column(Text)


class PanelSetting(Base):
    __tablename__ = "panel_settings"
    panel_id = Column(ForeignKey("panels.id"), primary_key=True)
    key = Column(String(80), primary_key=True)
    value = Column(Text, nullable=True)


class StagingCategory(Base):
    """Alvo local de teste do painel (sem XUI conectado), por painel."""
    __tablename__ = "staging_categories"
    __table_args__ = (UniqueConstraint("panel_id", "name", "kind"),)
    id = Column(Integer, primary_key=True)
    panel_id = Column(ForeignKey("panels.id"), index=True)
    name = Column(String(200))
    kind = Column(String(20))


class StagingStream(Base):
    __tablename__ = "staging_streams"
    id = Column(Integer, primary_key=True)
    panel_id = Column(ForeignKey("panels.id"), index=True)
    type = Column(Integer)
    category = Column(String(200))
    name = Column(String(300))
    icon = Column(Text)
    source_json = Column(Text)
    epg_id = Column(String(120))
    series = Column(String(300))
    season = Column(Integer)
    episode = Column(Integer)


_engine = None
_Session = None


def engine():
    global _engine, _Session
    if _engine is None:
        import os
        if config.DATABASE_URL.startswith("sqlite"):
            os.makedirs(config.DATA_DIR, exist_ok=True)
        _engine = create_engine(
            config.DATABASE_URL, pool_pre_ping=True,
            connect_args={"check_same_thread": False, "timeout": 30}
            if config.DATABASE_URL.startswith("sqlite") else {})
        if config.DATABASE_URL.startswith("sqlite"):
            # WAL + espera em vez de "database is locked" quando vários
            # workers gravam log/job ao mesmo tempo (SQLite é só local;
            # produção usa PostgreSQL).
            from sqlalchemy import event

            @event.listens_for(_engine, "connect")
            def _sqlite_pragmas(dbapi_conn, _record):
                cur = dbapi_conn.cursor()
                cur.execute("PRAGMA journal_mode=WAL")
                cur.execute("PRAGMA busy_timeout=30000")
                cur.execute("PRAGMA synchronous=NORMAL")
                cur.close()
        _Session = sessionmaker(bind=_engine, expire_on_commit=False)
    return _engine


def session():
    engine()
    return _Session()


def init_db():
    Base.metadata.create_all(engine())
    _add_missing_columns()


# Colunas acrescentadas depois da fase 1: bancos já criados ganham as
# colunas novas sem perder dados (create_all não altera tabela pronta).
_NEW_COLUMNS = {
    "admin_users": {"email": "VARCHAR(200)"},
    "payments": {"provider_status": "VARCHAR(40)",
                 "pix_ticket_url": "TEXT"},
    "message_log": {"payment_id": "INTEGER", "payload": "TEXT",
                    "attempts": "INTEGER DEFAULT 0",
                    "last_attempt_at": "TIMESTAMP",
                    "last_error": "TEXT DEFAULT ''"},
}


def _add_missing_columns():
    from sqlalchemy import inspect, text
    eng = engine()
    inspector = inspect(eng)
    with eng.begin() as conn:
        for table, columns in _NEW_COLUMNS.items():
            if table not in inspector.get_table_names():
                continue
            existing = {c["name"] for c in inspector.get_columns(table)}
            for name, ddl in columns.items():
                if name not in existing:
                    conn.execute(text(
                        f"ALTER TABLE {table} ADD COLUMN {name} {ddl}"))
    # A coluna email do admin entra sem UNIQUE pela migração aditiva;
    # o índice único (NULLs não colidem, nem no SQLite nem no
    # PostgreSQL) garante um administrador por e-mail também em
    # bancos criados antes desta mudança.
    try:
        with eng.begin() as conn:
            conn.execute(text(
                "CREATE UNIQUE INDEX IF NOT EXISTS uq_admin_users_email "
                "ON admin_users (email)"))
    except Exception:
        # Se já houver e-mails duplicados gravados à mão, o sistema
        # sobe mesmo assim e a unicidade continua valendo na camada
        # de serviço (cadastro/troca de e-mail confere antes).
        pass
