"""Cliente da API do Mercado Pago (Pix) + validação do webhook.

Fase 2 do SaaS. O access token vem das configurações do sistema
(criptografado com Fernet, colado pelo Alan no admin) — nunca do
código, do navegador ou dos testes. Nos testes, as funções deste
módulo são substituídas por um mock HTTP; nenhum token real é usado.

Regras de segurança (especificação, seção 7):
- a cobrança é criada pelo servidor, com o valor do plano no banco;
- o webhook só é aceito com a assinatura x-signature válida (HMAC
  com o segredo configurado) e o pagamento é sempre confirmado com
  um GET na API — o corpo da notificação sozinho não libera nada.
"""
import hashlib
import hmac
from datetime import datetime, timezone

import requests

API_BASE = "https://api.mercadopago.com"
TIMEOUT = 20


class MercadoPagoError(Exception):
    """Erro de comunicação/validação com o Mercado Pago, com mensagem
    clara para mostrar ao cliente (sem detalhe interno nem segredo)."""


def _request(method, path, token, payload=None, idempotency_key=None):
    headers = {"Authorization": f"Bearer {token}",
               "Content-Type": "application/json"}
    if idempotency_key:
        headers["X-Idempotency-Key"] = idempotency_key
    try:
        resp = requests.request(method, API_BASE + path, json=payload,
                                headers=headers, timeout=TIMEOUT)
    except requests.RequestException:
        raise MercadoPagoError(
            "Não foi possível falar com o Mercado Pago agora. "
            "Tente novamente em instantes.")
    try:
        data = resp.json()
    except ValueError:
        data = {}
    if resp.status_code >= 400:
        # A mensagem da API pode ajudar o suporte, mas nunca ecoamos
        # credencial nem corpo bruto para o cliente.
        detail = ""
        if isinstance(data, dict):
            detail = str(data.get("message") or "")[:160]
        raise MercadoPagoError(
            "O Mercado Pago recusou a operação"
            + (f": {detail}" if detail else ".")
            + " Verifique a configuração e tente de novo.")
    return data


def create_pix_payment(token, payload, idempotency_key):
    """POST /v1/payments (payment_method_id=pix no payload)."""
    return _request("POST", "/v1/payments", token, payload=payload,
                    idempotency_key=idempotency_key)


def get_payment(token, provider_payment_id):
    """GET /v1/payments/{id} — confirmação oficial do status."""
    return _request("GET", f"/v1/payments/{provider_payment_id}", token)


def test_connection(token):
    """Chamada leve para o botão 'testar conexão' do admin."""
    return _request("GET", "/users/me", token)


def parse_pix_charge(data: dict) -> dict:
    """Extrai QR/copia-e-cola/vencimento da resposta de criação."""
    tx = ((data.get("point_of_interaction") or {})
          .get("transaction_data") or {})
    qr_code = tx.get("qr_code") or ""
    qr_base64 = tx.get("qr_code_base64") or ""
    if not qr_code:
        raise MercadoPagoError(
            "O Mercado Pago não devolveu o código Pix. Tente novamente.")
    return {
        "provider_payment_id": str(data.get("id") or ""),
        "provider_status": str(data.get("status") or "pending"),
        "pix_qr_code": qr_code,
        "pix_qr_base64": qr_base64,
        "pix_ticket_url": tx.get("ticket_url") or "",
        "pix_expires_at": parse_mp_datetime(
            data.get("date_of_expiration")),
    }


def parse_mp_datetime(value):
    """ISO do Mercado Pago (com fuso) -> datetime UTC ingênuo, como o
    resto do banco do sistema. None se não der para ler."""
    if not value:
        return None
    try:
        dt = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None
    if dt.tzinfo is not None:
        dt = dt.astimezone(timezone.utc).replace(tzinfo=None)
    return dt


def format_mp_datetime(dt_utc_naive) -> str:
    """datetime UTC ingênuo -> formato aceito em date_of_expiration."""
    return dt_utc_naive.strftime("%Y-%m-%dT%H:%M:%S.000+00:00")


def validate_signature(secret, x_signature, x_request_id, data_id) -> bool:
    """Valida o x-signature do webhook (ts=...,v1=...).

    Manifesto oficial: id:{data.id};request-id:{x-request-id};ts:{ts};
    HMAC-SHA256 em hexadecimal com o segredo do webhook."""
    if not secret or not x_signature or data_id in (None, ""):
        return False
    parts = {}
    for piece in str(x_signature).split(","):
        if "=" in piece:
            key, value = piece.split("=", 1)
            parts[key.strip()] = value.strip()
    ts, v1 = parts.get("ts"), parts.get("v1")
    if not ts or not v1:
        return False
    data_id = str(data_id)
    if data_id.isalnum():
        data_id = data_id.lower()
    manifest = f"id:{data_id};request-id:{x_request_id or ''};ts:{ts};"
    expected = hmac.new(secret.encode(), manifest.encode(),
                        hashlib.sha256).hexdigest()
    return hmac.compare_digest(expected, v1)
