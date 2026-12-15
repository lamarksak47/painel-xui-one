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
    # Redefinir tudo (tela Conexão): quantas vezes o cliente já
    # redefiniu o painel e quantas são permitidas (padrão 5; o
    # admin pode liberar mais). Fica na linha do painel para
    # sobreviver à própria redefinição, que apaga as settings.
    reset_count = Column(Integer, default=0)
    reset_limit = Column(Integer, default=5)
    # Canal dos alertas de monitoramento: app (push do PWA, com
    # WhatsApp de reserva) | whatsapp | both.
    alert_channel = Column(String(10), default="app")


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
    # standalone_panel_created|referral_discount|
    # warn_5|warn_3|warn_1|warn_0|expired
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


class RequestSource(Base):
    """Fonte de VOD da função Pedidos (link M3U do dono do painel).

    O link costuma trazer usuário/senha do fornecedor: fica só
    criptografado (EncryptedText) e nunca volta para tela, log ou
    página pública — a tela mostra só o host e as contagens da
    última leitura. Máximo de 14 por painel (regra da função,
    aplicada na camada de serviço). Escopo sempre por panel_id."""
    __tablename__ = "request_sources"
    id = Column(Integer, primary_key=True)
    panel_id = Column(ForeignKey("panels.id"), index=True)
    url = Column(EncryptedText, nullable=False)
    host = Column(String(255), default="")
    movies_count = Column(Integer, default=0)
    series_count = Column(Integer, default=0)
    episodes_count = Column(Integer, default=0)
    last_attempt_at = Column(DateTime, nullable=True)
    last_ok_at = Column(DateTime, nullable=True)
    last_error = Column(String(300), default="")
    created_at = Column(DateTime, default=utcnow)


class RequestIndexItem(Base):
    """Índice do catálogo de uma fonte de Pedidos, por painel.

    Só o necessário para casar o pedido e inserir: título, chave
    normalizada (com e sem ano), tipo, ano, categoria da fonte,
    capa e o payload de inserção (link do filme ou episódios da
    série) criptografado. Conteúdo adulto não entra no índice.
    A atualização diária substitui o índice da fonte inteira;
    fonte fora do ar mantém o índice anterior."""
    __tablename__ = "request_index_items"
    __table_args__ = (UniqueConstraint(
        "panel_id", "source_id", "kind", "title_key",
        name="uq_request_index_panel_source_title"),)
    id = Column(Integer, primary_key=True)
    panel_id = Column(ForeignKey("panels.id"), index=True)
    source_id = Column(ForeignKey("request_sources.id"), index=True)
    kind = Column(String(10), nullable=False)  # movie|series
    title = Column(String(300), nullable=False)
    title_key = Column(String(300), nullable=False, index=True)
    base_key = Column(String(300), nullable=False, index=True)
    year = Column(Integer, default=0)
    group_name = Column(String(200), default="")
    cover = Column(Text, default="")
    episodes = Column(Integer, default=0)
    payload = Column(EncryptedText, nullable=False)
    updated_at = Column(DateTime, default=utcnow)


class ContentRequest(Base):
    """Pedido feito na página pública /pedidos de um painel.

    Um pedido por título (title_key + tipo pedido) por painel:
    pedido repetido só soma no contador, nunca duplica a fila nem
    insere duas vezes. Status: processing (buscando/inserindo
    agora), exists (já estava no catálogo, com a categoria),
    added (inserido automático a partir de uma fonte), waiting
    (não achou em fonte nenhuma; rechecando a cada atualização
    diária) e error (falha ao inserir; volta a ser tentado na
    atualização diária)."""
    __tablename__ = "content_requests"
    __table_args__ = (UniqueConstraint(
        "panel_id", "title_key", "kind_pref",
        name="uq_content_request_panel_title"),)
    id = Column(Integer, primary_key=True)
    panel_id = Column(ForeignKey("panels.id"), index=True)
    title = Column(String(200), nullable=False)
    title_key = Column(String(300), nullable=False, index=True)
    base_key = Column(String(300), nullable=False, index=True)
    year = Column(Integer, default=0)
    kind_pref = Column(String(10), default="any")  # any|movie|series
    kind = Column(String(10), default="")  # tipo encontrado/inserido
    status = Column(String(20), default="waiting", index=True)
    category = Column(String(200), default="")
    matched_title = Column(String(300), default="")
    inserted_id = Column(Integer, nullable=True)
    episodes = Column(Integer, default=0)
    count = Column(Integer, default=1)
    last_error = Column(String(300), default="")
    created_at = Column(DateTime, default=utcnow)
    updated_at = Column(DateTime, default=utcnow, onupdate=utcnow)
    resolved_at = Column(DateTime, nullable=True)


class PublicRequestHit(Base):
    """Tentativa na página pública /pedidos, para o limite por IP.

    Só o hash do IP (índice cego), nunca o IP em texto puro.
    Linhas velhas são limpas na gravação (retenção curta)."""
    __tablename__ = "public_request_hits"
    id = Column(Integer, primary_key=True)
    panel_id = Column(ForeignKey("panels.id"), index=True)
    ip_hash = Column(String(64), nullable=False, index=True)
    created_at = Column(DateTime, default=utcnow, index=True)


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


class PushSubscription(Base):
    """Aparelho assinado para notificações push do aplicativo (PWA).

    Uma linha por aparelho (endpoint único do navegador), sempre
    ligada a UM painel: alerta de um painel só vai para os aparelhos
    daquele painel. Assinatura morta (404/410 do serviço de push) é
    apagada no envio. Nenhum dado de cliente final aqui."""
    __tablename__ = "push_subscriptions"
    id = Column(Integer, primary_key=True)
    panel_id = Column(ForeignKey("panels.id"), index=True)
    endpoint = Column(Text, nullable=False, unique=True)
    p256dh = Column(Text, nullable=False)
    auth = Column(Text, nullable=False)
    user_agent = Column(String(200), default="")
    created_at = Column(DateTime, default=utcnow)
    last_seen_at = Column(DateTime, default=utcnow)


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


class CoverLogoOriginal(Base):
    """Logo nas capas: registro da capa ORIGINAL de cada filme/série
    cuja capa foi personalizada, para poder voltar atrás. A original
    nunca é sobrescrita pela gerada; mudar logo/posição/tamanho só
    atualiza generated_url/config_sig. Escopo sempre por panel_id."""
    __tablename__ = "cover_logo_originals"
    __table_args__ = (UniqueConstraint(
        "panel_id", "kind", "item_id",
        name="uq_cover_logo_original_panel_item"),)
    id = Column(Integer, primary_key=True)
    panel_id = Column(ForeignKey("panels.id"), index=True)
    kind = Column(String(10), nullable=False)  # movie|series
    item_id = Column(Integer, nullable=False, index=True)
    name = Column(String(300), default="")
    original_url = Column(Text, nullable=False)
    generated_url = Column(Text, nullable=False)
    config_sig = Column(String(64), default="")
    # Episódios que receberam a capa junto (alvo local sem linha de
    # série); no XUI a capa da série mora em streams_series.
    episode_ids = Column(Text, default="[]")
    created_at = Column(DateTime, default=utcnow)
    updated_at = Column(DateTime, default=utcnow, onupdate=utcnow)


class CoverLogoPending(Base):
    """Logo nas capas: fila persistida dos filmes/séries novos que
    entraram na sincronia e ainda vão receber a capa personalizada
    no trabalho em segundo plano. Sobrevive a reinício; um item por
    painel/tipo/id. Escopo sempre por panel_id."""
    __tablename__ = "cover_logo_pending"
    __table_args__ = (UniqueConstraint(
        "panel_id", "kind", "item_id",
        name="uq_cover_logo_pending_panel_item"),)
    id = Column(Integer, primary_key=True)
    panel_id = Column(ForeignKey("panels.id"), index=True)
    kind = Column(String(10), nullable=False)  # movie|series
    item_id = Column(Integer, nullable=False, index=True)
    name = Column(String(300), default="")
    original_url = Column(Text, nullable=False)
    episode_ids = Column(Text, default="[]")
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
    ("logo-capas-20261214",
     "Nova função: sua logo nas capas de filmes e séries",
     "Nas telas de sincronia de Filmes e de Séries, no bloco "
     "Logo nas capas, envie a sua logo em PNG transparente, "
     "escolha o canto, o tamanho e o fundo, e confira na prévia. "
     "A configuração é separada por tipo: a tela de Filmes só "
     "mexe na logo dos filmes e a de Séries só na das séries. "
     "As capas geradas ficam no seu servidor, onde está o seu "
     "XUI, numa pasta que ele já serve, sem mexer na "
     "configuração dele — informe o domínio do servidor no "
     "bloco. O acesso para gravar as capas vem do comando de "
     "conexão automática da tela Conexão, que instala a chave "
     "exclusiva do seu painel na sua máquina, sem pedir senha "
     "SSH; quem conectou manualmente pode usar o Acesso SSH "
     "da tela Conexão. "
     "Com a função ligada, filme e série novos já entram com a "
     "sua logo na capa, e o botão Refazer capas aplica nos que "
     "já estão cadastrados, em segundo plano. Se quiser voltar, "
     "o botão Voltar capas originais desfaz."),
    ("logo-capas-separado-20261214",
     "Logo nas capas: filmes e séries separados",
     "A logo nas capas agora é configurada separadamente em "
     "cada tela: na sincronia de Filmes você define a logo, o "
     "canto, o tamanho, o fundo e o liga/desliga só dos filmes; "
     "na de Séries, só das séries. Salvar numa tela não muda a "
     "outra, e Refazer capas e Voltar capas originais também "
     "valem só para o tipo da tela. O que você já tinha salvo "
     "foi mantido nos dois tipos como ponto de partida. As "
     "capas ficam no seu servidor: sem o acesso das capas ou "
     "sem o domínio do servidor informados, a sincronia segue "
     "normal e a logo só é aplicada depois de configurar."),
    ("logo-capas-chave-20261214",
     "Logo nas capas sem senha SSH: o comando de conexão "
     "instala o acesso",
     "A conexão com o banco não grava arquivo, então as capas "
     "com a sua logo precisam de um acesso à sua máquina. "
     "Agora esse acesso vem do comando de conexão automática "
     "que você já conhece: ao rodá-lo no SSH da sua máquina, "
     "ele instala também a chave exclusiva do seu painel, e "
     "as capas passam a ser gravadas no seu servidor sem "
     "pedir senha SSH em tela nenhuma. Já está conectado? "
     "Rode o comando de novo uma vez na tela Conexão para "
     "ganhar o acesso — sua conexão e suas configurações "
     "ficam como estão. No bloco Logo nas capas você vê o "
     "estado do acesso e pode clicar em Testar conexão e "
     "publicação para conferir antes de aplicar. Para "
     "revogar, apague a linha da chave do seu painel no "
     "authorized_keys da sua máquina ou use o botão Revogar "
     "na tela Conexão."),
    ("redefinir-tudo-20261214",
     "Conexão mais simples e opção Redefinir tudo",
     "O campo de SSH manual saiu da tela Conexão: o acesso à "
     "sua máquina é só pela chave exclusiva do seu painel, "
     "instalada pelo comando de conexão automática — sem "
     "senha SSH guardada. Quem já tinha SSH manual salvo "
     "continua funcionando até rodar o comando de conexão "
     "automática uma vez; aí a senha antiga é apagada. No "
     "lugar entrou o Redefinir tudo: desconecta o painel do "
     "seu servidor e apaga as configurações do painel "
     "(sincronias, categorias mapeadas, automáticas, "
     "monitor, alertas e logo nas capas), como se você "
     "entrasse pela primeira vez. Sua conta, seu plano, o "
     "vencimento e o login do painel não são apagados, e "
     "nada é apagado no seu servidor. São até 5 "
     "redefinições por painel; a tela mostra quantas "
     "restam antes de confirmar."),
    ("mesclagem-fontes-20261214",
     "Nova função: mais de uma fonte na sincronia de filmes e séries",
     "Nas telas de sincronia de Filmes e de Séries, agora você pode "
     "adicionar mais fontes, em ordem de prioridade. A Fonte 1 é a "
     "principal: ela entra inteira, e as fontes seguintes só "
     "adicionam o que ainda não existe nas anteriores. Ao ler os "
     "links, a tela mostra quantos títulos cada fonte tem, quantos "
     "entram na mesclagem e quantos repetidos foram ignorados. "
     "Quem usa uma fonte só continua igual, sem reconfigurar nada."),
    ("top10-automatico-20261214",
     "Nova função: categoria automática Top 10 de filmes e séries",
     "Nas telas de sincronia de Filmes e de Séries, no bloco "
     "Categoria automática Top 10, ligue a função e o painel "
     "mantém no seu XUI a categoria Top 10 Filmes (e, na outra "
     "tela, Top 10 Séries) com os 10 títulos mais populares do "
     "momento que já existem no seu catálogo, na ordem do "
     "ranking de popularidade do TMDB. A configuração é separada "
     "por tipo: ligar nos filmes não mexe nas séries. Nada é "
     "duplicado: são os mesmos filmes e séries, que continuam "
     "também nas categorias originais. Conteúdo adulto não "
     "entra. A categoria se atualiza sozinha ao fim de cada "
     "sincronia daquele tipo, manual e automática, e o botão "
     "Atualizar agora remonta na hora, em segundo plano. Ao "
     "desligar, a categoria é esvaziada e nenhum filme ou série "
     "é apagado."),
    ("categorizacao-automatica-20261214",
     "Nova função: categorização automática por plataforma ou gênero",
     "Nas telas de sincronia de Filmes e de Séries, no bloco "
     "Como categorizar, você escolhe como cada título é "
     "categorizado: Padrão (o mapeamento manual de sempre), "
     "Por plataforma (FILMES | NETFLIX, SÉRIES | NETFLIX) ou "
     "Por gênero (FILMES | AÇÃO), com os dados do TMDB. A "
     "escolha é separada por tipo: filmes podem ir por "
     "plataforma e séries por gênero, por exemplo. Título sem "
     "plataforma ou gênero no TMDB vai para a categoria de "
     "reserva (SEM PLATAFORMA ou SEM GÊNERO), sem chute, e "
     "conteúdo adulto continua no fluxo manual e no buquê "
     "adulto. Trocar de modo não apaga filme, série nem "
     "categoria antiga: os títulos mudam de categoria na "
     "próxima sincronia, manual ou automática, e o mapeamento "
     "manual salvo fica guardado para voltar ao Padrão. O "
     "botão Ver prévia das categorias mostra quantas "
     "categorias e itens já dá para saber. Exige o TMDB ativo "
     "no seu XUI: sem ele, a automação não é aplicada e a "
     "sincronia segue pelo mapeamento manual, com aviso."),
    ("banner-video-novidades-20261214",
     "Nova função: banner e vídeo das novidades de filmes e séries",
     "Nas telas de sincronia de Filmes e de Séries, no bloco "
     "Banner e vídeo das novidades, ligue o banner e/ou o vídeo "
     "de apresentação daquele tipo. Ao fim de cada sincronia "
     "(manual e automática) que trouxer novidade, o painel gera "
     "em segundo plano um banner pronto para divulgar e um "
     "vídeo curto com as capas novas, o título e a data — com a "
     "sua logo daquele tipo, se houver logo configurada. A "
     "configuração é separada por tipo: ligar nos filmes não "
     "mexe nas séries. Sem novidade, nada é gerado, e conteúdo "
     "adulto fica fora do material. Quando entram muitos de "
     "uma vez, o material mostra as 12 primeiras novidades que "
     "entraram e a contagem total. A última geração fica "
     "visível no bloco, com baixar banner e baixar vídeo, e "
     "ficam guardadas as últimas 5 gerações de cada tipo para "
     "você divulgar onde quiser."),
    ("pwa-aplicativo-20261214",
     "Instale o painel como aplicativo no celular",
     "Agora o painel vira aplicativo no seu celular, sem loja: "
     "abra o painel no navegador do aparelho e toque em "
     "“Instalar aplicativo” (no iPhone: Compartilhar → "
     "Adicionar à Tela de Início). Ele abre pela tela inicial, "
     "em tela cheia, com visual de aplicativo: barra superior, "
     "menu lateral que abre e fecha no botão ☰, atalhos embaixo "
     "e as funções ocupando a tela toda. É o mesmo painel, com "
     "o mesmo login e os mesmos dados. E toque em “Ativar "
     "notificações”: os alertas de canal e servidor caídos passam "
     "a chegar como notificação do aplicativo, e o WhatsApp fica "
     "só de reserva. No iPhone, a notificação funciona com o "
     "aplicativo instalado na Tela de Início."),
    ("aguardando-conexao-20261214",
     "Conexão automática agora mostra aguardando conexão",
     "Na tela Conexão, ao clicar em Gerar código, o painel fica "
     "em aguardando conexão com a contagem do tempo de validade. "
     "Você roda o comando no SSH da sua máquina e, ao voltar para "
     "a página, ela já mostra conectado sozinha — selo, "
     "contadores e dados novos — sem precisar atualizar a "
     "página. Se o código expirar sem conexão, a tela avisa e "
     "oferece gerar outro."),
    ("sincronia-avancada-20261214",
     "Nova função: Sincronia avançada para troca de fornecedor",
     "Nas telas de sincronia de Filmes e de Séries, no modo da "
     "sincronia, entrou a opção Avançada — troca de fornecedor, "
     "só troca o link. Ela é para quando você muda o fornecedor "
     "de VOD: a lista nova tem os mesmos títulos, organizada "
     "diferente e com links diferentes. Em vez de apagar tudo e "
     "subir do zero (o que muda os IDs e quebra o aplicativo do "
     "cliente), a avançada casa a lista nova com o que já está "
     "no seu banco e troca só o link — ID, nome, capa, categoria "
     "e buquê ficam os mesmos. Ao iniciar, ela mostra primeiro "
     "uma prévia em três grupos: casados, só na lista nova e só "
     "no banco. Nada é alterado até você conferir e confirmar; "
     "você decide se os novos entram e se os que só estão no "
     "banco ficam ou saem. Item novo entra na categoria de mesmo "
     "nome ou, sem ela, na categoria do gênero. Adulto novo sem "
     "casamento é descartado e o adulto que já está no banco "
     "fica como está. Depois da primeira vez, ela só processa o "
     "que o fornecedor adicionar ou trocar. A configuração é "
     "separada por tipo e a sincronia automática nunca usa este "
     "modo."),
    ("alertas-servidor-20261214",
     "Alertas de servidor e load balancer",
     "Em Monitoramento > Alertas de servidor, ligue os alertas e "
     "o painel vigia o servidor principal e os load balancers do "
     "seu XUI: máquina sem responder, CPU, memória ou disco acima "
     "do limite avisam no seu WhatsApp, confirmado em "
     "verificações seguidas para não alertar por pico passageiro. "
     "Quando normalizar, você também é avisado."),
    ("tema-claro-escuro-20261215",
     "Tema claro e escuro no painel",
     "Agora você escolhe como quer ver o painel: na barra "
     "lateral, ao lado do nome AlpSync, toque na lua para "
     "usar o tema claro ou no sol para voltar ao tema "
     "escuro. A escolha fica guardada neste navegador e "
     "vale também na tela de login e no aplicativo do "
     "celular. Quem nunca trocar continua no tema escuro "
     "de sempre."),
    ("organizar-canais-20261215",
     "Nova ferramenta: Organizar canais",
     "Em Ferramentas > Organizar canais, escolha o buquê e a "
     "categoria e organize só os canais dela, na ordem que o seu "
     "cliente vê no aplicativo: arraste, use os botões de subir e "
     "descer ou clique em Ordem natural para deixar, por exemplo, "
     "Premiere Clube, 1, 2, 3 até o fim, na sequência certa. "
     "Salvar grava só aquele trecho do buquê, sem mexer nas "
     "outras categorias, e o botão Desfazer volta a ordem "
     "anterior se você não gostar."),
    ("organizar-itens-tipos-20261215",
     "Organizar itens agora tem Canais, Filmes e Séries",
     "Em Ferramentas > Organizar itens, o Passo 1 agora é "
     "escolher o tipo: Canais, Filmes ou Séries. Depois de "
     "selecionar, aparecem o buquê e a categoria daquele tipo "
     "para organizar só os itens dela na ordem que o seu "
     "cliente vê no aplicativo, arrastando, com os botões ou "
     "em Ordem natural. Salvar grava só aquele trecho do "
     "buquê, sem mexer nas outras categorias, e o Desfazer "
     "volta a ordem anterior daquele tipo, buquê e categoria."),
    ("organizar-itens-mover-buque-20261215",
     "Organizar itens: mover categorias para o buquê",
     "Em Ferramentas > Organizar itens, escolha o tipo "
     "(Canais, Filmes ou Séries), escolha o buquê de destino "
     "e marque as categorias embaixo: os itens delas entram "
     "no buquê, sem duplicar quem já está. Confira a prévia "
     "antes de aplicar e, se não gostar, o Desfazer volta o "
     "buquê como estava. Na aba Organizar ordem você arruma "
     "a sequência dos itens de uma categoria dentro do buquê."),
    ("organizar-itens-exclusivo-20261215",
     "Organizar itens: categorias só no buquê escolhido",
     "Correção em Ferramentas > Organizar itens: ao marcar "
     "categorias e aplicar para um buquê, os canais, filmes ou "
     "séries delas ficam só naquele buquê. Eles entram no "
     "selecionado e saem de todos os outros buquês do mesmo "
     "tipo. A prévia mostra quantos entram, quantos já estavam "
     "só nele e quantos saem de cada outro buquê antes de "
     "aplicar, e o Desfazer restaura todos os buquês "
     "afetados."),
    ("organizar-buques-20261215",
     "Nova ferramenta: Organizar buquês",
     "Em Ferramentas > Organizar buquês você move canais de um "
     "buquê para outro em massa, do mesmo jeito do Mover canais: "
     "escolha o buquê de origem, marque canais escolhidos, a "
     "categoria inteira ou tudo, escolha o buquê de destino e "
     "confira a prévia antes de aplicar. No modo Mover, o canal "
     "sai da origem e entra no destino — ideal para tirar canal "
     "adulto que subiu no meio dos normais e colocar no buquê "
     "adulto. No modo Só adicionar, ele entra no destino e "
     "continua onde estava. Quem já está no destino não duplica, "
     "e link, nome e categoria do canal não mudam."),
    ("pedidos-20261215",
     "Nova função: Pedidos — seu cliente pede, o painel adiciona",
     "Em Ferramentas > Pedidos, cadastre até 14 fontes de VOD e "
     "ligue a página pública de pedidos do seu painel. Seu "
     "cliente entra no link /pedidos do seu painel, digita o "
     "filme ou a série que quer e o sistema responde na hora: "
     "se já estiver no seu catálogo, ele mostra em qual "
     "categoria está; se estiver numa das suas fontes, adiciona "
     "automaticamente na categoria de pedidos e no buquê que "
     "você escolher, sem você precisar fazer nada; se não "
     "estiver em fonte nenhuma, o pedido fica em espera e entra "
     "sozinho quando aparecer numa fonte, na atualização "
     "diária. Conteúdo adulto nunca entra por pedido público, "
     "e os links das suas fontes nunca aparecem para o cliente."),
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
    "panels": {"reset_count": "INTEGER DEFAULT 0",
               "reset_limit": "INTEGER DEFAULT 5",
               "alert_channel": "VARCHAR(10) DEFAULT 'app'"},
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
