"""Notificações push do aplicativo (PWA) — Web Push com VAPID.

Alertas de monitoramento (monitor de canais e servidor/LB) vão
primeiro pelo aplicativo instalado; o WhatsApp (Evolution) é só
reserva, para gastar menos o número e reduzir risco de banimento.

- Chaves VAPID geradas no servidor na primeira utilização: a
  privada fica criptografada nas configurações do sistema (Fernet,
  padrão do AlpSync), nunca no código/GitHub; a pública é servida
  ao painel para o navegador assinar.
- Assinatura por painel + aparelho (models.PushSubscription):
  alerta de um painel só vai para os aparelhos daquele painel.
- Assinatura morta (404/410) é apagada automaticamente.
- Payload curto e sem dado sensível: título + fato, nunca link com
  credencial nem dado de cliente final.
- Criptografia do payload aes128gcm (RFC 8291) com a biblioteca
  `cryptography`, já dependência do sistema — sem pacote novo.
"""
import base64
import json
import os
import re
import struct
import time
from urllib.parse import urlparse

import requests
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.asymmetric.utils import (
    decode_dss_signature, encode_dss_signature)
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.hkdf import HKDFExpand

from . import config, models
from .security import decrypt_secret, encrypt_secret

PRIVATE_KEY_SETTING = "vapid_private_key"
PUBLIC_KEY_SETTING = "vapid_public_key"
SUBJECT = "https://alpsync.xyz"

TITLES = {
    "channel_alert": "⚠️ Canal caído — AlpSync",
    "channel_all_offline": "⚠️ Canal sem fonte — AlpSync",
    "channel_swap": "🔄 Backup assumiu — AlpSync",
    "channel_recovered": "✅ Canal voltou — AlpSync",
    "channel_source_back": "✅ Fonte voltou — AlpSync",
    "server_alert": "⚠️ Servidor com problema — AlpSync",
    "server_recovered": "✅ Servidor normalizado — AlpSync",
}
URLS = {
    "server_alert": "/#serveralerts",
    "server_recovered": "/#serveralerts",
}
DEFAULT_URL = "/#monitor"


def _b64u(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode()


def _unb64u(text: str) -> bytes:
    text = (text or "").strip()
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


def _public_bytes(private_key) -> bytes:
    return private_key.public_key().public_bytes(
        serialization.Encoding.X962,
        serialization.PublicFormat.UncompressedPoint)


def ensure_vapid_keys():
    """Devolve (chave_privada_ec, chave_publica_b64url), gerando e
    guardando o par na primeira vez. A privada nunca sai daqui."""
    with models.session() as s:
        priv_row = s.get(models.SystemSetting, PRIVATE_KEY_SETTING)
        pub_row = s.get(models.SystemSetting, PUBLIC_KEY_SETTING)
        if priv_row and priv_row.value_enc and pub_row and pub_row.value:
            scalar = int.from_bytes(
                _unb64u(decrypt_secret(config.DATA_DIR, priv_row.value_enc)),
                "big")
            return (ec.derive_private_key(scalar, ec.SECP256R1()),
                    pub_row.value)
        private_key = ec.generate_private_key(ec.SECP256R1())
        scalar_bytes = private_key.private_numbers().private_value.to_bytes(
            32, "big")
        public_b64 = _b64u(_public_bytes(private_key))
        priv_row = priv_row or models.SystemSetting(key=PRIVATE_KEY_SETTING)
        priv_row.value_enc = encrypt_secret(
            config.DATA_DIR, _b64u(scalar_bytes))
        priv_row.value = None
        pub_row = pub_row or models.SystemSetting(key=PUBLIC_KEY_SETTING)
        pub_row.value = public_b64
        pub_row.value_enc = None
        s.add(priv_row)
        s.add(pub_row)
        s.commit()
        return private_key, public_b64


def public_key() -> str:
    return ensure_vapid_keys()[1]


def _vapid_jwt(private_key, endpoint: str) -> str:
    parsed = urlparse(endpoint)
    audience = f"{parsed.scheme}://{parsed.netloc}"
    header = _b64u(json.dumps({"typ": "JWT", "alg": "ES256"},
                              separators=(",", ":")).encode())
    claims = _b64u(json.dumps(
        {"aud": audience, "exp": int(time.time()) + 12 * 3600,
         "sub": SUBJECT}, separators=(",", ":")).encode())
    signing_input = f"{header}.{claims}".encode()
    der = private_key.sign(signing_input, ec.ECDSA(hashes.SHA256()))
    r, s = decode_dss_signature(der)
    signature = r.to_bytes(32, "big") + s.to_bytes(32, "big")
    return f"{header}.{claims}.{_b64u(signature)}"


def _hkdf_expand(prk: bytes, info: bytes, length: int) -> bytes:
    return HKDFExpand(algorithm=hashes.SHA256(), length=length,
                      info=info).derive(prk)


def _hkdf_extract(salt: bytes, ikm: bytes) -> bytes:
    from cryptography.hazmat.primitives.hmac import HMAC
    h = HMAC(salt, hashes.SHA256())
    h.update(ikm)
    return h.finalize()


def encrypt_payload(payload: bytes, p256dh_b64: str, auth_b64: str) -> bytes:
    """aes128gcm (RFC 8291) para uma assinatura do navegador."""
    ua_public = _unb64u(p256dh_b64)
    auth_secret = _unb64u(auth_b64)
    ephemeral = ec.generate_private_key(ec.SECP256R1())
    as_public = _public_bytes(ephemeral)
    ua_key = ec.EllipticCurvePublicKey.from_encoded_point(
        ec.SECP256R1(), ua_public)
    shared = ephemeral.exchange(ec.ECDH(), ua_key)
    prk_key = _hkdf_extract(auth_secret, shared)
    ikm = _hkdf_expand(
        prk_key, b"WebPush: info\x00" + ua_public + as_public, 32)
    salt = os.urandom(16)
    prk = _hkdf_extract(salt, ikm)
    cek = _hkdf_expand(prk, b"Content-Encoding: aes128gcm\x00", 16)
    nonce = _hkdf_expand(prk, b"Content-Encoding: nonce\x00", 12)
    ciphertext = AESGCM(cek).encrypt(nonce, payload + b"\x02", None)
    header = salt + struct.pack("!I", 4096) + bytes([len(as_public)]) \
        + as_public
    return header + ciphertext


_URL_RE = re.compile(r"https?://\S+")


def short_body(text: str, limit: int = 220) -> str:
    """Texto curto e seguro para a notificação: sem link (pode ter
    credencial), sem markdown do WhatsApp, sem a linha do painel."""
    lines = []
    for line in (text or "").splitlines():
        line = line.strip().strip("*")
        if not line or line.startswith("Painel:"):
            continue
        if line.startswith(("⚠️", "🔄", "✅")) and "AlpSync" in line:
            continue  # o título da notificação já diz isso
        lines.append(line.replace("*", ""))
    body = _URL_RE.sub("", " ".join(lines)).strip()
    body = re.sub(r"\s+", " ", body)
    if len(body) > limit:
        body = body[:limit - 1].rstrip() + "…"
    return body


def send_to_panel(panel_id, marco, text, _post=None) -> int:
    """Envia o alerta para os aparelhos assinados DESTE painel.
    Devolve quantos aparelhos aceitaram (0 = ninguém assinado ou
    todos falharam/mortos). Nunca levanta exceção."""
    post = _post or requests.post
    try:
        private_key, public_b64 = ensure_vapid_keys()
    except Exception:  # noqa: BLE001 - push nunca quebra o ciclo
        return 0
    payload = json.dumps({
        "title": TITLES.get(marco, "AlpSync"),
        "body": short_body(text),
        "url": URLS.get(marco, DEFAULT_URL),
        "tag": marco,
    }, ensure_ascii=False).encode()
    with models.session() as s:
        subs = (s.query(models.PushSubscription)
                .filter_by(panel_id=panel_id).all())
        targets = [(sub.id, sub.endpoint, sub.p256dh, sub.auth)
                   for sub in subs]
    delivered = 0
    dead = []
    for sub_id, endpoint, p256dh, auth in targets:
        try:
            body = encrypt_payload(payload, p256dh, auth)
            resp = post(endpoint, data=body, timeout=10, headers={
                "Authorization": f"vapid t={_vapid_jwt(private_key, endpoint)}, k={public_b64}",
                "TTL": "3600",
                "Urgency": "high",
                "Content-Encoding": "aes128gcm",
                "Content-Type": "application/octet-stream",
            })
            status = getattr(resp, "status_code", 0)
        except Exception:  # noqa: BLE001
            continue
        if status in (200, 201, 202):
            delivered += 1
        elif status in (404, 410):
            dead.append(sub_id)
    if dead:
        with models.session() as s:
            (s.query(models.PushSubscription)
             .filter(models.PushSubscription.id.in_(dead))
             .delete(synchronize_session=False))
            s.commit()
    return delivered


def device_count(panel_id) -> int:
    with models.session() as s:
        return (s.query(models.PushSubscription)
                .filter_by(panel_id=panel_id).count())


def route_alert(panel_id, marco, text, whatsapp_fallback) -> bool:
    """Roteia o alerta conforme a preferência do painel.

    app (padrão): push primeiro; WhatsApp só se nenhum aparelho
    receber. whatsapp: só WhatsApp. both: os dois.
    Devolve True se algum canal aceitou o alerta."""
    with models.session() as s:
        panel = s.get(models.Panel, panel_id)
        channel = (panel.alert_channel if panel else "app") or "app"
    if channel == "whatsapp":
        return bool(whatsapp_fallback())
    delivered = send_to_panel(panel_id, marco, text)
    if channel == "both":
        queued = bool(whatsapp_fallback())
        return delivered > 0 or queued
    if delivered > 0:
        return True
    return bool(whatsapp_fallback())
