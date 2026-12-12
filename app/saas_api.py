"""APIs do site de vendas, área do cliente e administrador.

O roteamento por Host (app/main.py) garante que /api/site e
/api/account só respondem na raiz e /api/admin só em admin.<domínio>.
"""
import json
import re
import secrets
import threading
import time
from datetime import date, datetime, timedelta, timezone
from datetime import time as dt_time

from fastapi import APIRouter, Cookie, Depends, HTTPException, Request
from fastapi.responses import JSONResponse
from sqlalchemy.exc import IntegrityError

from . import (config, email_delivery, fut_api, machine_metrics,
               models, pix_checkout, services, whatsapp)
from .models import (Account, AccountSession, AdminSession, AdminUser,
                     AuditLog, MessageLog, Panel, Payment, Plan)
from .security import (check_password, hash_password, new_session_token,
                       token_hash)
from .tenant_db import TenantDB, utcnow_dt

site_router = APIRouter()
admin_router = APIRouter()

ACCOUNT_COOKIE = "alpsync_account"
ADMIN_COOKIE = "alpsync_admin"


def _err(exc: services.ServiceError):
    raise HTTPException(400, str(exc))


def _checkout_err(exc: pix_checkout.CheckoutError):
    raise HTTPException(exc.status_code, str(exc))


# ---------------- sessões ----------------
def require_account(session: str | None = Cookie(
        default=None, alias=ACCOUNT_COOKIE)):
    if not session:
        raise HTTPException(401, "Login necessário.")
    with models.session() as s:
        row = (s.query(AccountSession)
               .filter_by(token_hash=token_hash(session)).first())
        if not row or row.expires_at <= utcnow_dt():
            raise HTTPException(401, "Sessão expirada. Faça login novamente.")
        acc = s.get(Account, row.account_id)
        if not acc or acc.status == "blocked":
            raise HTTPException(403, "Conta bloqueada. Fale com o suporte.")
        s.expunge(acc)
        return acc


def require_admin(session: str | None = Cookie(
        default=None, alias=ADMIN_COOKIE)):
    if not session:
        raise HTTPException(401, "Login necessário.")
    with models.session() as s:
        row = (s.query(AdminSession)
               .filter_by(token_hash=token_hash(session)).first())
        if not row or row.expires_at <= utcnow_dt():
            raise HTTPException(401, "Sessão expirada. Faça login novamente.")
        adm = s.get(AdminUser, row.admin_id)
        if not adm:
            raise HTTPException(401, "Sessão inválida.")
        s.expunge(adm)
        return adm


def _account_dict(acc: Account) -> dict:
    return {"id": acc.id, "name": acc.name, "email": acc.email,
            "cpf": acc.cpf, "whatsapp": acc.whatsapp,
            "email_confirmed": bool(acc.email_confirmed),
            "created_at": acc.created_at.isoformat(timespec="seconds")}


# ---------------- site público ----------------
@site_router.get("/api/site/plans")
def site_plans():
    return {"plans": services.active_plans()}


@site_router.post("/api/account/register")
async def register(req: Request):
    body = await req.json()
    try:
        acc = services.create_account(
            body.get("name"), body.get("email"), body.get("cpf"),
            body.get("whatsapp"), body.get("password"))
    except services.ServiceError as exc:
        _err(exc)
    # A confirmação por e-mail já foi enfileirada; ela não bloqueia
    # login nem compra, só marca a conta ao clicar no link.
    return {"ok": True, "account": _account_dict(acc),
            "message": "Conta criada. Enviamos um e-mail para você "
                       "confirmar seu endereço."}


@site_router.post("/api/account/confirm-email")
async def confirm_email(req: Request):
    body = await req.json()
    try:
        return services.confirm_account_email(body.get("token") or "")
    except services.ServiceError as exc:
        _err(exc)


@site_router.post("/api/account/forgot-password")
async def forgot_password(req: Request):
    """Resposta sempre genérica (não revela se o e-mail tem conta)."""
    body = await req.json()
    return services.request_password_reset(body.get("email") or "")


@site_router.post("/api/account/reset-password")
async def reset_account_password(req: Request):
    body = await req.json()
    try:
        return services.reset_account_password(
            body.get("token") or "", body.get("password") or "")
    except services.ServiceError as exc:
        _err(exc)



@site_router.post("/api/account/login")
async def account_login(req: Request):
    body = await req.json()
    email = (body.get("email") or "").strip().lower()
    with models.session() as s:
        acc = s.query(Account).filter_by(email=email).first()
        if not acc or not check_password(body.get("password", ""),
                                         acc.password_hash):
            raise HTTPException(401, "E-mail ou senha inválidos.")
        if acc.status == "blocked":
            raise HTTPException(403, "Conta bloqueada. Fale com o suporte.")
        token = new_session_token()
        s.add(AccountSession(token_hash=token_hash(token), account_id=acc.id,
                             expires_at=utcnow_dt() + timedelta(days=7)))
        s.commit()
        out = _account_dict(acc)
    resp = JSONResponse({"ok": True, "account": out})
    resp.set_cookie(ACCOUNT_COOKIE, token, httponly=True, samesite="lax",
                    max_age=7 * 24 * 3600, path="/")
    return resp


@site_router.post("/api/account/logout")
def account_logout(session: str | None = Cookie(
        default=None, alias=ACCOUNT_COOKIE)):
    if session:
        with models.session() as s:
            (s.query(AccountSession)
             .filter_by(token_hash=token_hash(session)).delete())
            s.commit()
    resp = JSONResponse({"ok": True})
    resp.delete_cookie(ACCOUNT_COOKIE, path="/")
    return resp


# ---------------- área do cliente ----------------
@site_router.get("/api/account/me")
def account_me(acc=Depends(require_account)):
    with models.session() as s:
        panels = (s.query(Panel).filter_by(account_id=acc.id)
                  .order_by(Panel.created_at).all())
        payments = (s.query(Payment).filter_by(account_id=acc.id)
                    .order_by(Payment.id.desc()).limit(50).all())
        return {"account": _account_dict(acc),
                "panels": [services.panel_dict(s, p) for p in panels],
                "payments": [services.payment_dict(s, p) for p in payments]}


@site_router.put("/api/account/me")
async def account_update(req: Request, acc=Depends(require_account)):
    body = await req.json()
    with models.session() as s:
        row = s.get(Account, acc.id)
        if body.get("name"):
            if len(body["name"].strip()) < 3:
                raise HTTPException(400, "Nome inválido.")
            row.name = body["name"].strip()
        if body.get("whatsapp"):
            if not services.valid_whatsapp(body["whatsapp"]):
                raise HTTPException(400, "WhatsApp inválido.")
            row.whatsapp = services.normalize_whatsapp(body["whatsapp"])
        s.commit()
        return {"ok": True, "account": _account_dict(row)}


@site_router.post("/api/account/resend-confirmation")
def resend_confirmation(acc=Depends(require_account)):
    try:
        return services.resend_account_confirmation(acc.id)
    except services.ServiceError as exc:
        _err(exc)


@site_router.post("/api/account/purchases")
async def purchase(req: Request, acc=Depends(require_account)):
    """Compra de um painel novo: checkout Pix do Mercado Pago (QR +
    copia e cola). O valor vem sempre do plano no servidor — qualquer
    preço vindo do navegador é ignorado. Sem token configurado, cai
    no pedido manual da fase 1."""
    body = await req.json()
    try:
        return pix_checkout.start_checkout(
            acc.id, int(body.get("plan_id") or 0), "purchase")
    except services.ServiceError as exc:
        _err(exc)
    except pix_checkout.CheckoutError as exc:
        _checkout_err(exc)


@site_router.post("/api/account/panels/{panel_id}/renew")
async def renew(panel_id: int, req: Request, acc=Depends(require_account)):
    """Renovação pelo mesmo checkout Pix, ligada ao painel existente;
    na aprovação o período soma ao vencimento atual."""
    body = await req.json()
    try:
        return pix_checkout.start_checkout(
            acc.id, int(body.get("plan_id") or 0), "renewal",
            panel_id=panel_id)
    except services.ServiceError as exc:
        _err(exc)
    except pix_checkout.CheckoutError as exc:
        _checkout_err(exc)


@site_router.get("/api/account/payments/{payment_id}")
def own_payment(payment_id: int, acc=Depends(require_account)):
    try:
        return {"ok": True,
                "payment": pix_checkout.get_own_payment(acc.id, payment_id)}
    except pix_checkout.CheckoutError as exc:
        _checkout_err(exc)


@site_router.post("/api/account/payments/{payment_id}/check")
def own_payment_check(payment_id: int, acc=Depends(require_account)):
    """'Já paguei / verificar': consulta o Mercado Pago e libera do
    mesmo jeito que o webhook (conferência de reserva)."""
    try:
        return pix_checkout.check_payment(acc.id, payment_id)
    except pix_checkout.CheckoutError as exc:
        _checkout_err(exc)


@site_router.post("/api/account/payments/{payment_id}/regenerate-pix")
def own_payment_regenerate(payment_id: int, acc=Depends(require_account)):
    """Cobrança Pix vencida: novo QR para o mesmo pedido."""
    try:
        return pix_checkout.regenerate_pix(acc.id, payment_id)
    except pix_checkout.CheckoutError as exc:
        _checkout_err(exc)


@site_router.post("/webhooks/mercadopago")
async def mercadopago_webhook(req: Request):
    """Rota pública na raiz. Assinatura x-signature validada quando
    há segredo configurado; em qualquer caso, o status é confirmado
    com GET na API antes de liberar qualquer coisa."""
    try:
        body = await req.json()
    except Exception:
        body = {}
    try:
        result = pix_checkout.process_webhook(
            req.headers, dict(req.query_params), body)
    except pix_checkout.CheckoutError as exc:
        _checkout_err(exc)
    # Resposta enxuta: o Mercado Pago só precisa do 200.
    payment = result.get("payment") or {}
    return {"ok": True, "payment_id": payment.get("id"),
            "status": payment.get("status")}


@site_router.post("/api/account/panels/{panel_id}/reset-password")
async def reset_panel_password(panel_id: int, req: Request,
                               acc=Depends(require_account)):
    """O dono redefine a senha do login do próprio painel (fluxo seguro
    de suporte: o admin nunca vê a senha do cliente)."""
    body = await req.json()
    password = body.get("password") or ""
    if len(password) < 8:
        raise HTTPException(400, "A senha precisa ter pelo menos 8 caracteres.")
    with models.session() as s:
        panel = s.get(Panel, panel_id)
        if not panel or panel.account_id != acc.id:
            raise HTTPException(404, "Painel não encontrado.")
    TenantDB(panel_id).set_user_password("admin", password)
    return {"ok": True, "username": "admin"}


# ---------------- administrador ----------------
# Bloqueio de login do admin após tentativas erradas (mesmo padrão
# do login do painel do cliente): 5 erros bloqueiam o identificador
# por 30 segundos. Em memória, por processo.
_ADMIN_LOGIN_FAILS: dict = {}
_ADMIN_LOGIN_LOCK = threading.Lock()
_ADMIN_LOGIN_MAX_FAILS = 5
_ADMIN_LOGIN_BLOCK_SECONDS = 30
# Hash descartável para o login com e-mail inexistente custar o
# mesmo tempo que um login real (não revela se o e-mail existe).
_DUMMY_PASSWORD_HASH = hash_password(secrets.token_urlsafe(16))


@admin_router.post("/api/admin/login")
async def admin_login(req: Request):
    """Login do administrador pelo e-mail (caminho principal); o
    usuário antigo continua aceito durante a transição."""
    body = await req.json()
    identifier = (body.get("email") or body.get("username")
                  or body.get("identifier") or "").strip()
    fail_key = identifier.lower()
    with _ADMIN_LOGIN_LOCK:
        _fails, blocked_until = _ADMIN_LOGIN_FAILS.get(fail_key, (0, 0))
    if blocked_until > time.time():
        raise HTTPException(
            429, "Muitas tentativas. Aguarde 30 segundos.")
    with models.session() as s:
        adm = services.find_admin_for_login(s, identifier)
        password_ok = check_password(
            body.get("password", ""),
            adm.password_hash if adm else _DUMMY_PASSWORD_HASH)
        if not adm or not password_ok:
            with _ADMIN_LOGIN_LOCK:
                fails = _ADMIN_LOGIN_FAILS.get(fail_key, (0, 0))[0] + 1
                blocked = fails >= _ADMIN_LOGIN_MAX_FAILS
                _ADMIN_LOGIN_FAILS[fail_key] = (
                    fails,
                    time.time() + _ADMIN_LOGIN_BLOCK_SECONDS
                    if blocked else 0)
            if blocked:
                with models.session() as s2:
                    s2.add(AuditLog(
                        actor="admin", action="admin.login_locked",
                        detail="bloqueio temporário após tentativas "
                               "erradas"))
                    s2.commit()
            raise HTTPException(401, "E-mail ou senha inválidos.")
        token = new_session_token()
        s.add(AdminSession(token_hash=token_hash(token), admin_id=adm.id,
                           expires_at=utcnow_dt() + timedelta(hours=12)))
        s.commit()
        out = services.admin_dict(adm)
    with _ADMIN_LOGIN_LOCK:
        _ADMIN_LOGIN_FAILS.pop(fail_key, None)
    resp = JSONResponse({"ok": True, **out})
    resp.set_cookie(ADMIN_COOKIE, token, httponly=True, samesite="lax",
                    max_age=12 * 3600, path="/")
    return resp


@admin_router.post("/api/admin/forgot-password")
async def admin_forgot_password(req: Request):
    """Resposta sempre genérica (não revela o e-mail do admin)."""
    body = await req.json()
    return services.request_admin_password_reset(body.get("email") or "")


@admin_router.post("/api/admin/reset-password")
async def admin_reset_password(req: Request):
    body = await req.json()
    try:
        return services.reset_admin_password(
            body.get("token") or "", body.get("password") or "")
    except services.ServiceError as exc:
        _err(exc)


@admin_router.post("/api/admin/logout")
def admin_logout(session: str | None = Cookie(
        default=None, alias=ADMIN_COOKIE)):
    if session:
        with models.session() as s:
            (s.query(AdminSession)
             .filter_by(token_hash=token_hash(session)).delete())
            s.commit()
    resp = JSONResponse({"ok": True})
    resp.delete_cookie(ADMIN_COOKIE, path="/")
    return resp


@admin_router.get("/api/admin/me")
def admin_me(adm=Depends(require_admin)):
    return services.admin_dict(adm)


@admin_router.post("/api/admin/me/email")
async def admin_set_email(req: Request, adm=Depends(require_admin)):
    """Cadastra/troca o e-mail do administrador (confirmando a
    senha atual): é assim que o admin antigo, sem e-mail, passa a
    entrar pelo e-mail e a poder recuperar a senha."""
    body = await req.json()
    try:
        return services.set_admin_email(
            adm.id, body.get("email") or "",
            body.get("password") or "")
    except services.ServiceError as exc:
        _err(exc)


@admin_router.get("/api/admin/dashboard")
def admin_dashboard(adm=Depends(require_admin)):
    now = utcnow_dt()
    with models.session() as s:
        panels = s.query(Panel).all()
        paid = s.query(Payment).filter_by(status="paid").all()
        return {
            "accounts": s.query(Account).count(),
            "panels": len(panels),
            "panels_active": sum(1 for p in panels
                                 if services.panel_is_usable(p)),
            "panels_expiring": sum(
                1 for p in panels
                if services.panel_effective_status(p) == "expiring"),
            "panels_expired": sum(
                1 for p in panels
                if services.panel_effective_status(p) == "expired"),
            "payments_pending": s.query(Payment)
            .filter_by(status="pending").count(),
            "revenue_cents": sum(p.amount_cents for p in paid),
            "sales": len(paid),
            "upcoming": [services.panel_dict(s, p) for p in sorted(
                (p for p in panels if p.expires_at > now),
                key=lambda p: p.expires_at)[:10]],
        }


@admin_router.get("/api/admin/machine-metrics")
def admin_machine_metrics(adm=Depends(require_admin)):
    """CPU, memória, disco e rede da máquina do sistema (só admin)."""
    return machine_metrics.machine_metrics()


@admin_router.get("/api/admin/accounts")
def admin_accounts(q: str = "", adm=Depends(require_admin)):
    with models.session() as s:
        rows = s.query(Account).order_by(Account.created_at.desc()).all()
        out = []
        for acc in rows:
            if q and q.lower() not in (acc.name + acc.email).lower():
                continue
            d = _account_dict(acc)
            d["panels"] = s.query(Panel).filter_by(account_id=acc.id).count()
            d["status"] = acc.status
            out.append(d)
        return {"accounts": out}


@admin_router.get("/api/admin/panels")
def admin_panels(status: str = "", adm=Depends(require_admin)):
    with models.session() as s:
        rows = s.query(Panel).order_by(Panel.expires_at).all()
        out = [services.panel_dict(s, p) for p in rows]
        if status:
            out = [p for p in out if p["status"] == status]
        return {"panels": out}


def _admin_panel_action(panel_id, action, actor, days=0):
    with models.session() as s:
        panel = s.get(Panel, panel_id)
        if not panel:
            raise HTTPException(404, "Painel não encontrado.")
        if action == "block":
            panel.status = "blocked"
        elif action == "unblock":
            panel.status = "active"
        elif action == "extend":
            base = max(panel.expires_at, utcnow_dt())
            panel.expires_at = base + timedelta(days=int(days))
            if panel.status == "blocked":
                panel.status = "active"
        s.add(AuditLog(actor=actor, action=f"panel.{action}",
                       detail=f"painel {panel.code}"))
        s.commit()
        return {"ok": True, "panel": services.panel_dict(s, panel)}


@admin_router.post("/api/admin/panels/{panel_id}/block")
def admin_panel_block(panel_id: int, adm=Depends(require_admin)):
    return _admin_panel_action(panel_id, "block", adm.username)


@admin_router.post("/api/admin/panels/{panel_id}/unblock")
def admin_panel_unblock(panel_id: int, adm=Depends(require_admin)):
    return _admin_panel_action(panel_id, "unblock", adm.username)


@admin_router.post("/api/admin/panels/{panel_id}/extend")
async def admin_panel_extend(panel_id: int, req: Request,
                             adm=Depends(require_admin)):
    body = await req.json()
    days = int(body.get("days") or 0)
    if days <= 0:
        raise HTTPException(400, "Informe quantos dias estender.")
    return _admin_panel_action(panel_id, "extend", adm.username, days)


_PANEL_CODE_RE = re.compile(r"^[a-z0-9](?:[a-z0-9-]{1,30}[a-z0-9])$")


def _optional_id(body, field, label):
    """ID opcional do corpo: ausente = não mexer; nulo/vazio = limpar."""
    if field not in body:
        return False, None
    value = body.get(field)
    if value is None or value == "":
        return True, None
    if isinstance(value, bool):
        raise HTTPException(400, f"{label} inválido.")
    try:
        return True, int(value)
    except (TypeError, ValueError):
        raise HTTPException(400, f"{label} inválido.")


def _standalone_expires_at(body):
    raw = body.get("expires_at")
    if raw is None or (isinstance(raw, str) and not raw.strip()):
        raise HTTPException(400, "Informe o vencimento do painel.")
    if not isinstance(raw, str):
        raise HTTPException(400, "Vencimento inválido.")
    raw = raw.strip()
    try:
        if len(raw) == 10:
            # A data escolhida vale até o fim daquele dia.
            return datetime.combine(date.fromisoformat(raw),
                                    dt_time(23, 59, 59))
        expires_at = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError:
        raise HTTPException(400, "Vencimento inválido.")
    if expires_at.tzinfo is not None:
        expires_at = expires_at.astimezone(timezone.utc).replace(
            tzinfo=None)
    return expires_at


@admin_router.post("/api/admin/panels")
async def admin_panel_create_standalone(req: Request,
                                        adm=Depends(require_admin)):
    """Cria painel avulso/promocional: sem plano e sem pagamento,
    vinculado (ou não) a um cliente e com vencimento definido."""
    body = await req.json()
    if not isinstance(body, dict):
        raise HTTPException(400, "Dados inválidos.")
    if body.get("plan_id") not in (None, ""):
        raise HTTPException(
            400, "Painel avulso não usa plano. Deixe o plano vazio.")
    _, account_id = _optional_id(body, "account_id", "Cliente")
    code = body.get("code")
    if code is not None and not isinstance(code, str):
        raise HTTPException(400, "Endereço inválido.")
    expires_at = _standalone_expires_at(body)
    try:
        return services.create_standalone_panel(
            adm.username, account_id, code, expires_at)
    except services.ServiceError as exc:
        _err(exc)


@admin_router.put("/api/admin/panels/{panel_id}")
async def admin_panel_update(panel_id: int, req: Request,
                             adm=Depends(require_admin)):
    """Edita endereço (código), cliente dono e plano do painel.

    Serve, por exemplo, para transferir o painel de um cliente para
    outro. Vencimento, status, senha e configurações não são tocados.
    Campo ausente mantém o valor atual; account_id/plan_id nulos
    desvinculam (painel sem cliente, como o do dono, ou sem plano).
    """
    body = await req.json()
    if not isinstance(body, dict):
        raise HTTPException(400, "Dados inválidos.")
    account_present, account_id = _optional_id(body, "account_id", "Cliente")
    plan_present, plan_id = _optional_id(body, "plan_id", "Plano")
    with models.session() as s:
        panel = s.get(Panel, panel_id)
        if not panel:
            raise HTTPException(404, "Painel não encontrado.")

        old_code, old_account_id, old_plan_id = (
            panel.code, panel.account_id, panel.plan_id)
        old_account = s.get(Account, old_account_id) if old_account_id else None
        old_plan = s.get(Plan, old_plan_id) if old_plan_id else None

        if "code" in body:
            code = str(body.get("code") or "").strip().lower()
            if not _PANEL_CODE_RE.fullmatch(code):
                raise HTTPException(
                    400, "Endereço inválido. Use de 3 a 32 caracteres, "
                         "só letras minúsculas, números e hífen, sem "
                         "começar ou terminar com hífen.")
            if code in config.RESERVED_CODES:
                raise HTTPException(
                    400, "Este endereço é reservado do sistema e não "
                         "pode ser usado por um painel.")
            duplicate = (s.query(Panel).filter(Panel.code == code,
                                               Panel.id != panel.id)
                         .first())
            if duplicate:
                raise HTTPException(
                    400, "Este endereço já está em uso por outro painel.")
            panel.code = code

        new_account = old_account
        if account_present:
            new_account = s.get(Account, account_id) if account_id else None
            if account_id and not new_account:
                raise HTTPException(400, "Cliente não encontrado.")
            panel.account_id = account_id

        new_plan = old_plan
        if plan_present:
            new_plan = s.get(Plan, plan_id) if plan_id else None
            if plan_id and not new_plan:
                raise HTTPException(400, "Plano não encontrado.")
            panel.plan_id = plan_id

        def _label(row, empty):
            return f"{row.name} (#{row.id})" if row else empty

        changes = []
        if panel.code != old_code:
            changes.append(f"endereço {old_code}→{panel.code}")
        if panel.account_id != old_account_id:
            changes.append(
                f"cliente {_label(old_account, 'sem cliente')}→"
                f"{_label(new_account, 'sem cliente')}")
        if panel.plan_id != old_plan_id:
            changes.append(
                f"plano {_label(old_plan, 'sem plano')}→"
                f"{_label(new_plan, 'sem plano')}")
        s.add(AuditLog(
            actor=adm.username, action="panel.update",
            detail=f"painel #{panel.id}: "
                   + ("; ".join(changes) if changes else "sem alterações")))
        try:
            s.commit()
        except IntegrityError:
            s.rollback()
            raise HTTPException(
                400, "Este endereço já está em uso por outro painel.")
        return {"ok": True, "panel": services.panel_dict(s, panel)}


@admin_router.get("/api/admin/plans")
def admin_plans(adm=Depends(require_admin)):
    with models.session() as s:
        rows = (s.query(Plan)
                .order_by(Plan.sort_order, Plan.price_cents).all())
        return {"plans": [services.plan_dict(p) for p in rows]}


def _plan_fields(body, plan=None):
    name = (body.get("name") or (plan.name if plan else "")).strip()
    price_cents = body.get("price_cents")
    if price_cents is None and body.get("price") is not None:
        price_cents = round(float(body["price"]) * 100)
    if price_cents is None:
        price_cents = plan.price_cents if plan else 0
    period = int(body.get("period_days")
                 or (plan.period_days if plan else 0))
    if len(name) < 2:
        raise HTTPException(400, "Informe o nome do plano.")
    if int(price_cents) <= 0:
        raise HTTPException(400, "Informe o preço do plano.")
    if period <= 0:
        raise HTTPException(400, "Informe o período em dias.")
    return {"name": name, "price_cents": int(price_cents),
            "period_days": period,
            "active": bool(body.get("active", plan.active if plan else True)),
            "sort_order": int(body.get("sort_order")
                              or (plan.sort_order if plan else 0))}


@admin_router.post("/api/admin/plans")
async def admin_plan_create(req: Request, adm=Depends(require_admin)):
    body = await req.json()
    fields = _plan_fields(body)
    with models.session() as s:
        plan = Plan(**fields)
        s.add(plan)
        s.add(AuditLog(actor=adm.username, action="plan.create",
                       detail=fields["name"]))
        s.commit()
        s.refresh(plan)
        return {"ok": True, "plan": services.plan_dict(plan)}


@admin_router.put("/api/admin/plans/{plan_id}")
async def admin_plan_update(plan_id: int, req: Request,
                            adm=Depends(require_admin)):
    body = await req.json()
    with models.session() as s:
        plan = s.get(Plan, plan_id)
        if not plan:
            raise HTTPException(404, "Plano não encontrado.")
        for key, value in _plan_fields(body, plan).items():
            setattr(plan, key, value)
        s.add(AuditLog(actor=adm.username, action="plan.update",
                       detail=plan.name))
        s.commit()
        return {"ok": True, "plan": services.plan_dict(plan)}


@admin_router.get("/api/admin/payments")
def admin_payments(status: str = "", adm=Depends(require_admin)):
    with models.session() as s:
        q = s.query(Payment).order_by(Payment.id.desc())
        if status:
            q = q.filter_by(status=status)
        return {"payments": [services.payment_dict(s, p)
                             for p in q.limit(200).all()]}


@admin_router.post("/api/admin/payments/{payment_id}/confirm")
def admin_payment_confirm(payment_id: int, adm=Depends(require_admin)):
    """Confirmação manual (fase 1). Na fase 2, o webhook do Mercado
    Pago chama services.confirm_payment do mesmo jeito."""
    try:
        return {"ok": True, **services.confirm_payment(payment_id,
                                                       actor=adm.username)}
    except services.ServiceError as exc:
        _err(exc)


@admin_router.post("/api/admin/payments/{payment_id}/cancel")
def admin_payment_cancel(payment_id: int, adm=Depends(require_admin)):
    with models.session() as s:
        pay = s.get(Payment, payment_id)
        if not pay:
            raise HTTPException(404, "Pagamento não encontrado.")
        if pay.status == "paid":
            raise HTTPException(400, "Pagamento já confirmado não cancela.")
        pay.status = "cancelled"
        s.add(AuditLog(actor=adm.username, action="payment.cancel",
                       detail=f"pagamento {pay.id}"))
        s.commit()
        return {"ok": True, "payment": services.payment_dict(s, pay)}


@admin_router.get("/api/admin/settings")
def admin_settings(adm=Depends(require_admin)):
    settings = services.get_system_settings()
    try:
        settings["warning_schedule"] = json.loads(
            settings.get("warning_schedule") or "{}")
    except Exception:
        settings["warning_schedule"] = {}
    # Modelos de WhatsApp já mesclados com os padrões, para o admin
    # editar o texto que realmente será enviado.
    settings["whatsapp_templates"] = whatsapp.get_templates()
    settings["whatsapp_template_labels"] = whatsapp.TEMPLATE_LABELS
    settings["whatsapp_placeholders"] = whatsapp.TEMPLATE_PLACEHOLDERS
    # Idem para os modelos de e-mail (assunto + corpo).
    settings["email_templates"] = email_delivery.get_templates()
    settings["email_template_labels"] = email_delivery.TEMPLATE_LABELS
    settings["email_placeholders"] = \
        email_delivery.TEMPLATE_PLACEHOLDERS
    return {"settings": settings}


@admin_router.put("/api/admin/settings")
async def admin_settings_save(req: Request, adm=Depends(require_admin)):
    body = await req.json()
    section = body.get("section")
    raw_values = body.get("settings")
    if not isinstance(raw_values, dict) or not raw_values:
        raise HTTPException(400, "Nenhuma configuração para salvar.")
    values = dict(raw_values)
    if section is not None:
        if not isinstance(section, str) or \
                section not in services.SETTINGS_SECTIONS:
            raise HTTPException(
                400, "Seção de integrações desconhecida.")
        outside = sorted(set(values) -
                         services.SETTINGS_SECTIONS[section])
        if outside:
            raise HTTPException(
                400, "Este card não pode salvar configurações de "
                     "outra seção: " + ", ".join(outside) + ".")
    else:
        # Compatibilidade com chamadas parciais antigas: ainda assim
        # só chaves conhecidas são aceitas, e somente as enviadas
        # são alteradas.
        known = services.SECRET_SETTINGS | services.PLAIN_SETTINGS
        unknown = sorted(set(values) - known)
        if unknown:
            raise HTTPException(
                400, "Configuração desconhecida: " +
                ", ".join(unknown) + ".")
    if isinstance(values.get("warning_schedule"), dict):
        # Mescla com o já salvo para um payload parcial não apagar
        # marcos que não vieram nesta requisição.
        try:
            current_schedule = json.loads(
                services.get_plain_setting("warning_schedule") or "{}")
        except Exception:
            current_schedule = {}
        if not isinstance(current_schedule, dict):
            current_schedule = {}
        current_schedule.update(values["warning_schedule"])
        values["warning_schedule"] = json.dumps(current_schedule)
    if "whatsapp_templates" in values:
        templates = values["whatsapp_templates"]
        if not isinstance(templates, dict):
            raise HTTPException(400, "Modelos de WhatsApp inválidos.")
        clean = {}
        for marco, text in templates.items():
            if marco not in whatsapp.DEFAULT_TEMPLATES:
                raise HTTPException(
                    400, f"Modelo de WhatsApp desconhecido: {marco}.")
            if not isinstance(text, str) or len(text) > 2000:
                raise HTTPException(
                    400, "Modelo de WhatsApp muito longo (máx. 2000 "
                         "caracteres).")
            clean[marco] = text.strip()
        try:
            current_templates = json.loads(
                services.get_plain_setting("whatsapp_templates") or "{}")
        except Exception:
            current_templates = {}
        if not isinstance(current_templates, dict):
            current_templates = {}
        current_templates.update(clean)
        values["whatsapp_templates"] = json.dumps(
            current_templates, ensure_ascii=False)
    if "email_templates" in values:
        templates = values["email_templates"]
        if not isinstance(templates, dict):
            raise HTTPException(400, "Modelos de e-mail inválidos.")
        clean = {}
        for marco, template in templates.items():
            if marco not in email_delivery.DEFAULT_TEMPLATES:
                raise HTTPException(
                    400, f"Modelo de e-mail desconhecido: {marco}.")
            if not isinstance(template, dict):
                raise HTTPException(400, "Modelo de e-mail inválido.")
            subject = template.get("subject") or ""
            body_text = template.get("body") or ""
            if not isinstance(subject, str) or len(subject) > 200:
                raise HTTPException(
                    400, "Assunto de e-mail muito longo "
                         "(máx. 200 caracteres).")
            if not isinstance(body_text, str) or len(body_text) > 5000:
                raise HTTPException(
                    400, "Modelo de e-mail muito longo "
                         "(máx. 5000 caracteres).")
            clean[marco] = {"subject": subject.strip(),
                            "body": body_text.strip()}
        try:
            current_templates = json.loads(
                services.get_plain_setting("email_templates") or "{}")
        except Exception:
            current_templates = {}
        if not isinstance(current_templates, dict):
            current_templates = {}
        current_templates.update(clean)
        values["email_templates"] = json.dumps(
            current_templates, ensure_ascii=False)
    # Validação da configuração SMTP (em branco é permitido: o
    # envio simplesmente fica na fila até configurar).
    if "smtp_security" in values and \
            str(values["smtp_security"]).strip().lower() not in (
                "", "none", "starttls", "ssl"):
        raise HTTPException(
            400, "Segurança SMTP inválida. Use nenhuma, STARTTLS "
                 "ou SSL/TLS.")
    if str(values.get("smtp_port") or "").strip():
        try:
            port = int(str(values["smtp_port"]).strip())
        except ValueError:
            raise HTTPException(400, "Porta SMTP inválida.")
        if not 1 <= port <= 65535:
            raise HTTPException(400, "Porta SMTP inválida.")
    smtp_from = str(values.get("smtp_from") or "").strip()
    if smtp_from:
        _, from_email = email_delivery._parse_from(smtp_from)
        if not services.valid_email(from_email):
            raise HTTPException(
                400, "E-mail do remetente inválido.")
    fut_base = str(values.get("fut_api_base_url") or "").strip()
    if fut_base and (not fut_base.startswith(("http://", "https://"))
                     or any(c.isspace() for c in fut_base)):
        raise HTTPException(
            400, "URL base da API de jogos inválida. Use http:// ou "
                 "https://, sem espaços.")
    smtp_host = str(values.get("smtp_host") or "").strip()
    if smtp_host and any(c.isspace() for c in smtp_host):
        raise HTTPException(400, "Servidor SMTP inválido.")
    services.save_system_settings(values)
    with models.session() as s:
        s.add(AuditLog(
            actor=adm.username, action="settings.update",
            detail=(f"{section or 'parcial'}: " +
                    ", ".join(sorted(values.keys())))))
        s.commit()
    return {"ok": True, "section": section}


@admin_router.post("/api/admin/integrations/mercadopago/test")
def admin_mercadopago_test(adm=Depends(require_admin)):
    """Botão 'testar conexão': chamada leve à API, só com token salvo."""
    try:
        return pix_checkout.test_mercadopago_connection()
    except pix_checkout.CheckoutError as exc:
        _checkout_err(exc)


@admin_router.post("/api/admin/integrations/fut-api/test")
def admin_fut_api_test(adm=Depends(require_admin)):
    """Botão 'testar conexão' da API de jogos: chamada leve com o
    token já salvo (o token nunca volta na resposta)."""
    try:
        return fut_api.test_connection()
    except fut_api.FutApiError as exc:
        raise HTTPException(400, str(exc))


@admin_router.post("/api/admin/integrations/evolution/test")
def admin_evolution_test(adm=Depends(require_admin)):
    """Botão 'testar conexão': estado da instância na Evolution API,
    só com a configuração salva (a API key nunca volta na resposta)."""
    try:
        return whatsapp.test_evolution_connection()
    except whatsapp.WhatsAppError as exc:
        raise HTTPException(exc.status_code, str(exc))


@admin_router.post("/api/admin/integrations/evolution/test-message")
async def admin_evolution_test_message(req: Request,
                                       adm=Depends(require_admin)):
    """Envia uma mensagem de teste para o número informado pelo admin."""
    body = await req.json()
    try:
        return whatsapp.send_test_message(body.get("number") or "")
    except whatsapp.WhatsAppError as exc:
        raise HTTPException(exc.status_code, str(exc))


@admin_router.get("/api/admin/integrations/evolution/status")
def admin_evolution_status(adm=Depends(require_admin)):
    """Estado da conexão, fila e teto diário (sem a API key)."""
    return whatsapp.evolution_status()


@admin_router.post("/api/admin/integrations/evolution/qrcode")
def admin_evolution_qrcode(adm=Depends(require_admin)):
    """QR Code de pareamento: cria a instância se preciso e devolve
    o QR para escanear com o número dedicado."""
    try:
        return whatsapp.pairing_qrcode()
    except whatsapp.WhatsAppError as exc:
        raise HTTPException(exc.status_code, str(exc))


@admin_router.post("/api/admin/integrations/evolution/process-queue")
def admin_evolution_process_queue(adm=Depends(require_admin)):
    """Envia agora as mensagens WhatsApp pendentes da fila."""
    result = whatsapp.process_queue()
    return {"ok": True, **result,
            "message": (f"Fila processada: {result['sent']} enviada(s), "
                        f"{result['failed']} falha(s), "
                        f"{result['skipped']} ignorada(s).")}


@admin_router.post("/api/admin/integrations/email/test")
async def admin_email_test(req: Request, adm=Depends(require_admin)):
    """Envia um e-mail de teste para o endereço informado, com a
    configuração SMTP já salva (a senha nunca volta na resposta)."""
    body = await req.json()
    try:
        return email_delivery.send_test_email(body.get("email") or "")
    except email_delivery.EmailError as exc:
        raise HTTPException(exc.status_code, str(exc))


@admin_router.get("/api/admin/integrations/email/status")
def admin_email_status(adm=Depends(require_admin)):
    """Estado da configuração SMTP e da fila (sem a senha)."""
    return email_delivery.email_status()


@admin_router.post("/api/admin/integrations/email/process-queue")
def admin_email_process_queue(adm=Depends(require_admin)):
    """Envia agora os e-mails pendentes da fila."""
    result = email_delivery.process_queue()
    return {"ok": True, **result,
            "message": (f"Fila processada: {result['sent']} enviado(s), "
                        f"{result['failed']} falha(s), "
                        f"{result['skipped']} ignorado(s).")}


@admin_router.get("/api/admin/messages")
def admin_messages(adm=Depends(require_admin)):
    with models.session() as s:
        rows = (s.query(MessageLog).order_by(MessageLog.id.desc())
                .limit(100).all())
        def _payload(m):
            try:
                return json.loads(m.payload) if m.payload else None
            except Exception:
                return None
        return {"messages": [
            {"id": m.id, "channel": m.channel, "marco": m.marco,
             "panel_id": m.panel_id, "payment_id": m.payment_id,
             "destination": m.destination,
             "status": m.status, "detail": m.detail,
             "attempts": m.attempts or 0,
             "last_error": m.last_error or "",
             "sent_at": m.sent_at.isoformat(timespec="seconds")
             if m.sent_at else None,
             "attempts": m.attempts or 0,
             "last_error": m.last_error or "",
             "sent_at": m.sent_at.isoformat(timespec="seconds")
             if m.sent_at else None,
             "payload": _payload(m),
             "created_at": m.created_at.isoformat(timespec="seconds")}
            for m in rows]}


@admin_router.get("/api/admin/audit")
def admin_audit(adm=Depends(require_admin)):
    with models.session() as s:
        rows = s.query(AuditLog).order_by(AuditLog.id.desc()).limit(100).all()
        return {"audit": [
            {"id": a.id, "actor": a.actor, "action": a.action,
             "detail": a.detail,
             "created_at": a.created_at.isoformat(timespec="seconds")}
            for a in rows]}
