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
from .security import EncryptedText, blind_index


def utcnow() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


class Base(DeclarativeBase):
    pass


# ---------------- comercial ----------------
class Account(Base):
    __tablename__ = "accounts"
    id = Column(Integer, primary_key=True)
    # Dados pessoais criptografados em repouso (Fernet, chave fora
    # do banco). Busca/unicidade de e-mail e CPF pelo índice cego
    # (HMAC), nunca pelo valor em texto puro.
    name = Column(EncryptedText, nullable=False)
    email = Column(EncryptedText, nullable=False)
    email_bidx = Column(String(64), unique=True, nullable=True,
                        index=True)
    cpf = Column(EncryptedText, nullable=False)
    cpf_bidx = Column(String(64), unique=True, nullable=True,
                      index=True)
    whatsapp = Column(EncryptedText, nullable=False)
    password_hash = Column(String(200), nullable=False)
    status = Column(String(20), default="active")  # active|blocked
    email_confirmed = Column(Boolean, default=False)
    # Indicação: código pessoal do link de indicação e, quando a
    # conta nasceu por um link de indicação, quem indicou.
    referral_code = Column(String(32), unique=True, nullable=True,
                           index=True)
    referred_by_account_id = Column(ForeignKey("accounts.id"),
                                    nullable=True, index=True)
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
    # Desconto de indicação aplicado neste pedido (só renovação):
    # amount_cents já é o valor final cobrado; o preço cheio é
    # amount_cents + discount_cents.
    discount_cents = Column(Integer, default=0)
    referral_discount_id = Column(ForeignKey("referral_discounts.id"),
                                  nullable=True, index=True)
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


class ReferralDiscount(Base):
    """Desconto de indicação: 10% na próxima renovação do indicador.

    Nasce quando o indicado faz a primeira compra paga (um desconto
    por indicado — referred_account_id único). Fica `available` até
    ser reservado numa cobrança de renovação (`reserved`), volta a
    `available` se a cobrança vencer/cancelar sem pagar e só vira
    `used` quando o pagamento da renovação confirma."""
    __tablename__ = "referral_discounts"
    id = Column(Integer, primary_key=True)
    referrer_account_id = Column(ForeignKey("accounts.id"), index=True)
    referred_account_id = Column(ForeignKey("accounts.id"), unique=True,
                                 index=True)
    source_payment_id = Column(ForeignKey("payments.id"), unique=True,
                               nullable=True)
    percent = Column(Integer, default=10)
    status = Column(String(20), default="available", index=True)
    # available|reserved|used
    reserved_payment_id = Column(ForeignKey("payments.id"),
                                 nullable=True, unique=True)
    used_payment_id = Column(ForeignKey("payments.id"), nullable=True)
    created_at = Column(DateTime, default=utcnow)
    used_at = Column(DateTime, nullable=True)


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
    # referral_discount|warn_5|warn_3|warn_1|warn_0|expired
    expires_on = Column(String(10), default="")  # dedupe dos avisos
    destination = Column(EncryptedText, default="")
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


# Índice cego acompanha e-mail/CPF sempre que o valor muda.
from sqlalchemy import event as _event


@_event.listens_for(Account.email, "set")
def _account_email_bidx(target, value, oldvalue, initiator):
    if value:
        target.email_bidx = blind_index(value, "email")


@_event.listens_for(Account.cpf, "set")
def _account_cpf_bidx(target, value, oldvalue, initiator):
    if value:
        target.cpf_bidx = blind_index(value, "cpf")


# ---------------- dados do painel do cliente (por panel_id) ----------------
class Suggestion(Base):
    """Sugestão de funcionalidade enviada pelo cliente de dentro do
    painel (botão flutuante "Sugestões"). Ligada ao painel e, quando
    o painel tem dono, à conta do cliente. O cliente só vê as dele;
    quem lê e muda o status é o administrador."""
    __tablename__ = "suggestions"
    id = Column(Integer, primary_key=True)
    panel_id = Column(ForeignKey("panels.id"), index=True)
    account_id = Column(ForeignKey("accounts.id"), nullable=True, index=True)
    text = Column(Text, nullable=False)
    status = Column(String(20), default="new", index=True)
    # new|read|reviewing|done|discarded
    created_at = Column(DateTime, default=utcnow)
    updated_at = Column(DateTime, default=utcnow, onupdate=utcnow)


class ReleaseNote(Base):
    """Novidade/atualização mostrada no painel do cliente.

    audience="all" aparece para todos os painéis; audience="panel"
    só para o painel de teste escolhido (panel_id), para validar a
    função nova antes de liberar para todos. Publicar para todos é
    trocar audience para "all" — o cliente não precisa aplicar
    nada, a atualização já está valendo para todos ao mesmo tempo.
    """
    __tablename__ = "release_notes"
    id = Column(Integer, primary_key=True)
    slug = Column(String(80), unique=True, nullable=True, index=True)
    title = Column(String(200), nullable=False)
    body = Column(Text, nullable=False)
    audience = Column(String(20), default="all", index=True)  # all|panel
    panel_id = Column(ForeignKey("panels.id"), nullable=True, index=True)
    published_at = Column(DateTime, default=utcnow, index=True)
    created_at = Column(DateTime, default=utcnow)


class ReleaseNoteRead(Base):
    """Leitura de novidade por painel: um cliente marcar como lido
    nunca apaga o selo para outro painel (isolamento absoluto)."""
    __tablename__ = "release_note_reads"
    __table_args__ = (UniqueConstraint("panel_id", "release_note_id",
                                       name="uq_release_note_read"),)
    id = Column(Integer, primary_key=True)
    panel_id = Column(ForeignKey("panels.id"), index=True)
    release_note_id = Column(ForeignKey("release_notes.id"), index=True)
    read_at = Column(DateTime, default=utcnow)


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


class TelegramLinkCode(Base):
    """Código de pareamento do bot central do Telegram.

    O cliente gera no painel dele e usa no Telegram (/start <código>
    no privado ou /vincular <código> no grupo/canal). Só o hash fica
    gravado; uso único (`used_at`) e validade curta. O código nasce
    ligado a UM painel — é ele que amarra o destino ao painel certo
    e impede o aviso de um cliente ir para o canal de outro."""
    __tablename__ = "telegram_link_codes"
    id = Column(Integer, primary_key=True)
    panel_id = Column(ForeignKey("panels.id"), index=True)
    code_hash = Column(String(64), unique=True, index=True)
    expires_at = Column(DateTime, nullable=False)
    used_at = Column(DateTime, nullable=True)
    created_at = Column(DateTime, default=utcnow)


class TelegramDestination(Base):
    """Destino do bot central: um chat do Telegram ligado a um painel.

    Nasce `pending` quando o código de pareamento é usado no
    Telegram e só vira `active` depois que o dono confirma no
    painel (nome + tipo aparecem na tela). O envio de avisos procura
    destinos SOMENTE pelo panel_id do job — isolamento absoluto
    entre clientes. Um painel pode ter vários destinos (privado +
    canal); o mesmo chat pode estar ligado a painéis diferentes
    (mesmo dono com dois painéis), cada vínculo é uma linha."""
    __tablename__ = "telegram_destinations"
    __table_args__ = (UniqueConstraint("panel_id", "chat_id",
                                       name="uq_telegram_panel_chat"),)
    id = Column(Integer, primary_key=True)
    panel_id = Column(ForeignKey("panels.id"), index=True)
    chat_id = Column(String(32), nullable=False, index=True)
    chat_type = Column(String(20), default="private")
    # private|group|supergroup|channel
    title = Column(String(200), default="")
    username = Column(String(80), nullable=True)
    status = Column(String(20), default="pending", index=True)
    # pending|active
    created_at = Column(DateTime, default=utcnow)
    confirmed_at = Column(DateTime, nullable=True)


class ChannelAudienceSample(Base):
    """Amostra de audiência de um canal ao vivo (Canais mais
    assistidos): quantos clientes estavam naquele canal no
    instante da coleta. Só número agregado por canal — nunca nome
    de cliente, linha ou IP. Nome/categoria são foto do momento da
    coleta, para o ranking continuar legível se o canal for
    renomeado ou apagado depois. Escopo sempre por panel_id."""
    __tablename__ = "channel_audience_samples"
    __table_args__ = (UniqueConstraint(
        "panel_id", "stream_id", "sampled_at",
        name="uq_audience_panel_stream_at"),)
    id = Column(Integer, primary_key=True)
    panel_id = Column(ForeignKey("panels.id"), index=True)
    stream_id = Column(Integer, nullable=False, index=True)
    channel_name = Column(String(300), default="")
    category = Column(String(200), default="")
    viewers = Column(Integer, nullable=False)
    sampled_at = Column(DateTime, nullable=False, index=True)


class SourceQualityHour(Base):
    """Qualidade das fontes: agregado por hora e por domínio do
    link principal testado pelo monitor de canais. Só domínio,
    nunca link com usuário/senha. checks/ok_checks são as
    verificações do monitor naquela hora (base honesta da
    disponibilidade); falls/affected_ids são as quedas novas
    confirmadas. Escopo sempre por panel_id, retenção de 90 dias
    aplicada na gravação."""
    __tablename__ = "source_quality_hours"
    __table_args__ = (UniqueConstraint(
        "panel_id", "domain", "hour_at",
        name="uq_source_quality_panel_domain_hour"),)
    id = Column(Integer, primary_key=True)
    panel_id = Column(ForeignKey("panels.id"), index=True)
    domain = Column(String(255), nullable=False, index=True)
    hour_at = Column(DateTime, nullable=False, index=True)  # UTC, hora cheia
    checks = Column(Integer, default=0)
    ok_checks = Column(Integer, default=0)
    channels_max = Column(Integer, default=0)
    falls = Column(Integer, default=0)
    all_offline = Column(Integer, default=0)
    swaps = Column(Integer, default=0)
    affected_ids = Column(Text, default="[]")  # JSON de ids de canais
    cycles = Column(Integer, default=0)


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
    _encrypt_personal_data()
    _seed_release_notes()


# Novidades recentes já no ar, semeadas uma vez (pelo slug) para o
# cliente encontrar a lista pronta. Texto curto, sem bastidor.
_SEED_RELEASE_NOTES = [
    ("bot-central-telegram-20261213",
     "Avisos no Telegram pelo bot do AlpSync",
     "Agora você conecta o Telegram pelo próprio painel, com código "
     "de pareamento, sem precisar criar bot. As atualizações da "
     "sincronia chegam no seu privado ou no seu canal, só as do "
     "seu painel. Use o botão Testar bot para conferir."),
    ("mover-canais-20261213",
     "Nova ferramenta: Mover canais",
     "Em Ferramentas > Mover canais você escolhe em qual servidor "
     "cada canal roda, por categoria inteira, canais escolhidos ou "
     "tudo de uma vez, com prévia antes de aplicar e sem travar."),
    ("sugestoes-20261213",
     "Botão Sugestões no painel",
     "Sentiu falta de alguma funcionalidade? Use o botão Sugestões "
     "no canto da tela e conte para a gente. Você acompanha o "
     "andamento da sua ideia no próprio painel."),
    ("limpeza-vencidas-20261213",
     "Limpeza de linhas vencidas corrigida",
     "O critério de linhas vencidas há mais de X dias agora "
     "enxerga as vencidas de verdade. Coloque 1 ou 2 dias para "
     "proteger quem venceu há pouco e pode voltar a usar."),
    ("dados-criptografados-20261213",
     "Dados dos clientes criptografados",
     "Nome, e-mail, CPF e telefone dos clientes agora ficam "
     "guardados criptografados no sistema, para proteger essas "
     "informações contra vazamento."),
    ("monitor-canais-20261214",
     "Nova ferramenta: Monitor de canais",
     "Em Monitoramento > Monitor de canais, ligue o monitor e ele "
     "testa o link principal dos seus canais ao vivo em ciclos. "
     "Se um canal cair, você recebe o aviso no seu WhatsApp, "
     "e também quando ele voltar."),
    ("monitor-troca-backup-20261214",
     "Monitor de canais: troca automática para o backup",
     "No Monitor de canais, ligue \u201cTrocar para o backup "
     "automaticamente\u201d: se o link principal cair, o primeiro "
     "backup vivo assume como principal e o link morto vai para o "
     "fim da lista, sem ser apagado. Você recebe o aviso no seu "
     "WhatsApp e vê na tela o gráfico de quedas por fornecedor e "
     "os canais que mais caíram."),
    ("monitor-1minuto-20261214",
     "Monitor de canais: varredura a partir de 1 minuto",
     "O Monitor de canais agora verifica a partir de 1 minuto: "
     "canal que cai é confirmado em checagem rápida e, com a troca "
     "automática ligada, o backup assume em cerca de 1 minuto. "
     "Se todas as fontes de um canal estiverem offline, você "
     "recebe um aviso próprio no seu WhatsApp."),
    ("monitor-escopo-20261214",
     "Monitor de canais: só assistidos e online",
     "O Monitor de canais agora vigia só os canais assistidos "
     "e os que estão online no servidor. Canal que ninguém "
     "assiste não gera mais alerta. Se um cliente clicar para "
     "assistir e o canal não startar, o aviso sai no seu "
     "WhatsApp. Quem preferir continua podendo monitorar todos "
     "os canais na tela do monitor."),
    ("canais-mais-assistidos-20261214",
     "Nova tela: Canais mais assistidos",
     "Em Monitoramento > Canais mais assistidos você vê quais "
     "canais têm mais gente assistindo agora e o ranking do dia, "
     "dos últimos 7 e dos últimos 30 dias, com pico, média e "
     "horário de pico. A coleta é automática, a cada poucos "
     "minutos, só com números por canal. O histórico cresce com "
     "o tempo: nas primeiras horas, o período Hoje é o que já "
     "mostra o movimento."),
    ("qualidade-fontes-20261214",
     "Nova tela: Qualidade das fontes",
     "Em Monitoramento > Qualidade das fontes você vê o ranking "
     "dos fornecedores dos seus canais, do mais estável ao que "
     "mais cai: canais atendidos, quedas, canais afetados e "
     "disponibilidade medida pelo monitor de canais. É a tela "
     "para saber qual fonte vale o que você paga por ela. "
     "Mantenha o monitor ligado para os números crescerem."),
    ("faxina-catalogo-20261214",
     "Nova ferramenta: Faxina do catálogo",
     "Em Ferramentas > Faxina do catálogo, a varredura aponta "
     "duplicados prováveis, itens sem capa ou com capa quebrada, "
     "sem sinopse, sem nota e sem ano. Nada é apagado sozinho: "
     "você seleciona, confere e confirma, ou marca manter/ignorar. "
     "Mesmo filme em Full HD, 4K e cinema não é duplicidade."),
    ("alertas-servidor-20261214",
     "Alertas de servidor e load balancer",
     "Em Monitoramento > Alertas de servidor, ligue os alertas e "
     "o painel vigia o servidor principal e os load balancers do "
     "seu XUI: máquina sem responder, CPU, memória ou disco acima "
     "do limite avisam no seu WhatsApp, confirmado em "
     "verificações seguidas para não alertar por pico passageiro. "
     "Quando normalizar, você também é avisado."),
]


def _seed_release_notes():
    from datetime import datetime as _dt
    published = _dt(2026, 12, 13, 12, 0, 0)
    with session() as s:
        existing = {r.slug for r in s.query(ReleaseNote.slug).all()}
        for slug, title, body in _SEED_RELEASE_NOTES:
            if slug not in existing:
                s.add(ReleaseNote(slug=slug, title=title, body=body,
                                  audience="all",
                                  published_at=published))
        s.commit()


# Colunas acrescentadas depois da fase 1: bancos já criados ganham as
# colunas novas sem perder dados (create_all não altera tabela pronta).
_NEW_COLUMNS = {
    "accounts": {"referral_code": "VARCHAR(32)",
                 "referred_by_account_id": "INTEGER",
                 "email_bidx": "VARCHAR(64)",
                 "cpf_bidx": "VARCHAR(64)"},
    "admin_users": {"email": "VARCHAR(200)"},
    "payments": {"provider_status": "VARCHAR(40)",
                 "pix_ticket_url": "TEXT",
                 "discount_cents": "INTEGER DEFAULT 0",
                 "referral_discount_id": "INTEGER"},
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
            conn.execute(text(
                "CREATE UNIQUE INDEX IF NOT EXISTS "
                "uq_accounts_referral_code "
                "ON accounts (referral_code)"))
    except Exception:
        # Se já houver e-mails duplicados gravados à mão, o sistema
        # sobe mesmo assim e a unicidade continua valendo na camada
        # de serviço (cadastro/troca de e-mail confere antes).
        pass


def _encrypt_personal_data():
    """Migração segura: cifra dados pessoais antigos em texto puro.

    Idempotente: valor já cifrado (prefixo Fernet) fica como está;
    o índice cego é preenchido a partir do valor decifrado. Roda na
    subida, dentro de transação, sem apagar nada."""
    from sqlalchemy import inspect, text
    from .security import (blind_index as _bidx, decrypt_personal,
                           encrypt_personal, is_encrypted)
    eng = engine()
    inspector = inspect(eng)
    tables = inspector.get_table_names()
    with eng.begin() as conn:
        if eng.dialect.name == "postgresql":
            # Colunas antigas eram curtas (CPF 14, WhatsApp 20) e com
            # UNIQUE no valor puro; texto cifrado precisa de TEXT e a
            # unicidade passa para o índice cego.
            for col in ("name", "email", "cpf", "whatsapp"):
                conn.execute(text(
                    f"ALTER TABLE accounts ALTER COLUMN {col} "
                    "TYPE TEXT"))
            conn.execute(text(
                "ALTER TABLE message_log ALTER COLUMN destination "
                "TYPE TEXT"))
            for cons in ("accounts_email_key", "accounts_cpf_key"):
                conn.execute(text(
                    f"ALTER TABLE accounts DROP CONSTRAINT "
                    f"IF EXISTS {cons}"))
        if "accounts" in tables:
            rows = conn.execute(text(
                "SELECT id, name, email, cpf, whatsapp, email_bidx, "
                "cpf_bidx FROM accounts")).fetchall()
            for row in rows:
                plain = {c: decrypt_personal(row._mapping[c])
                         for c in ("name", "email", "cpf", "whatsapp")}
                conn.execute(text(
                    "UPDATE accounts SET name=:name, email=:email, "
                    "cpf=:cpf, whatsapp=:whatsapp, "
                    "email_bidx=:email_bidx, cpf_bidx=:cpf_bidx "
                    "WHERE id=:id"),
                    {"id": row._mapping["id"],
                     "name": encrypt_personal(plain["name"]),
                     "email": encrypt_personal(plain["email"]),
                     "cpf": encrypt_personal(plain["cpf"]),
                     "whatsapp": encrypt_personal(plain["whatsapp"]),
                     "email_bidx": _bidx(plain["email"] or "",
                                         "email"),
                     "cpf_bidx": _bidx(plain["cpf"] or "", "cpf")})
        if "message_log" in tables:
            rows = conn.execute(text(
                "SELECT id, destination FROM message_log "
                "WHERE destination IS NOT NULL "
                "AND destination <> ''")).fetchall()
            for row in rows:
                dest = row._mapping["destination"]
                if not is_encrypted(dest):
                    conn.execute(text(
                        "UPDATE message_log SET destination=:d "
                        "WHERE id=:id"),
                        {"id": row._mapping["id"],
                         "d": encrypt_personal(dest)})
    try:
        with eng.begin() as conn:
            conn.execute(text(
                "CREATE UNIQUE INDEX IF NOT EXISTS uq_accounts_email_bidx "
                "ON accounts (email_bidx)"))
            conn.execute(text(
                "CREATE UNIQUE INDEX IF NOT EXISTS uq_accounts_cpf_bidx "
                "ON accounts (cpf_bidx)"))
    except Exception:
        pass
