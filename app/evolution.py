"""Cliente da Evolution API v2 (WhatsApp) — fase 3 do SaaS.

Endpoints usados (documentação pública da Evolution API v2):
- POST /instance/create               {"instanceName", "qrcode": true,
  "integration": "WHATSAPP-BAILEYS"} -> QR de pareamento
- GET  /instance/connect/{instance}   -> QR de pareamento (base64)
- POST /message/sendText/{instance}   {"number", "text"}
- POST /message/sendMedia/{instance}  {"number", "mediatype": "image",
  "mimetype": "image/png", "caption", "media": <base64 ou URL>,
  "fileName"}
- GET  /instance/connectionState/{instance}
  -> {"instance": {"instanceName": ..., "state": "open|connecting|close"}}

Autenticação pelo header `apikey` (chave global ou token da instância).
URL, instância e API key vêm das configurações do sistema (a chave
criptografada com Fernet, colada pelo Alan no admin) — nunca do código
nem dos testes. A API key nunca aparece em mensagem de erro nem em log.
"""
from urllib.parse import quote, urlparse

import requests

TIMEOUT = 20


class EvolutionError(Exception):
    """Erro de comunicação/validação com a Evolution API, com mensagem
    clara em pt-BR (sem detalhe interno nem a API key)."""

    def __init__(self, message, status_code=None):
        super().__init__(message)
        self.status_code = status_code


def _normalize_base_url(base_url: str) -> str:
    url = (base_url or "").strip().rstrip("/")
    parsed = urlparse(url)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        raise EvolutionError(
            "URL da Evolution API inválida. Confira em Admin → "
            "Integrações → WhatsApp (ex.: http://localhost:8080).")
    return url


def _clean_detail(data, api_key) -> str:
    """Extrai uma explicação curta da resposta de erro, sem ecoar a
    API key nem o corpo bruto."""
    detail = ""
    if isinstance(data, dict):
        raw = data.get("message") or data.get("error") or ""
        if isinstance(raw, dict):
            raw = raw.get("message") or ""
        if isinstance(raw, list):
            raw = "; ".join(str(x) for x in raw)
        detail = str(raw)[:160].strip()
    if api_key and api_key in detail:
        detail = detail.replace(api_key, "••••")
    return detail


def _request(method, base_url, api_key, path, payload=None):
    url = _normalize_base_url(base_url) + path
    headers = {"apikey": api_key, "Content-Type": "application/json"}
    try:
        resp = requests.request(method, url, json=payload,
                                headers=headers, timeout=TIMEOUT)
    except requests.RequestException:
        raise EvolutionError(
            "Não foi possível falar com a Evolution API agora. "
            "Confira se ela está no ar e se a URL está certa.")
    try:
        data = resp.json()
    except ValueError:
        data = {}
    if resp.status_code >= 400:
        detail = _clean_detail(data, api_key)
        if resp.status_code in (401, 403):
            raise EvolutionError(
                "A Evolution API recusou a API key. Confira a chave "
                "salva em Admin → Integrações → WhatsApp.",
                status_code=resp.status_code)
        if resp.status_code == 404:
            raise EvolutionError(
                "Instância não encontrada na Evolution API. Confira o "
                "nome da instância em Admin → Integrações → WhatsApp.",
                status_code=resp.status_code)
        raise EvolutionError(
            "A Evolution API recusou a operação"
            + (f": {detail}" if detail else ".")
            + " Verifique se o WhatsApp está conectado (estado 'open').",
            status_code=resp.status_code)
    return data if isinstance(data, dict) else {}


def _instance_path(action, instance):
    name = quote((instance or "").strip(), safe="")
    if not name:
        raise EvolutionError(
            "Instância da Evolution API não configurada. Preencha em "
            "Admin → Integrações → WhatsApp.")
    return f"{action}/{name}"


# Pausa que a própria Evolution aplica antes de enviar (ms): evita
# rajada de mensagens seguidas quando a fila acumula.
SEND_DELAY_MS = 1000


def send_text(base_url, instance, api_key, number, text):
    """POST /message/sendText/{instance} — número só com dígitos,
    com código do país (ex.: 5511999999999)."""
    return _request("POST", base_url, api_key,
                    _instance_path("/message/sendText", instance),
                    payload={"number": number, "text": text,
                             "delay": SEND_DELAY_MS})


def send_image(base_url, instance, api_key, number, image_base64,
               caption="", file_name="imagem.png"):
    """POST /message/sendMedia/{instance} com imagem em base64
    (aceita também data URL; o prefixo é removido)."""
    media = (image_base64 or "").strip()
    if media.startswith("data:") and "," in media:
        media = media.split(",", 1)[1]
    return _request("POST", base_url, api_key,
                    _instance_path("/message/sendMedia", instance),
                    payload={"number": number, "mediatype": "image",
                             "mimetype": "image/png", "caption": caption,
                             "media": media, "fileName": file_name,
                             "delay": SEND_DELAY_MS})


def connection_state(base_url, instance, api_key) -> dict:
    """GET /instance/connectionState/{instance}.

    Devolve {"instance": nome, "state": "open|connecting|close|..."}."""
    data = _request("GET", base_url, api_key,
                    _instance_path("/instance/connectionState", instance))
    inst = data.get("instance") if isinstance(data, dict) else None
    if isinstance(inst, dict):
        return {"instance": inst.get("instanceName") or instance,
                "state": str(inst.get("state") or "")}
    return {"instance": instance,
            "state": str(data.get("state") or "") if data else ""}


def _extract_qr(data, instance) -> dict:
    """Normaliza as respostas de create/connect da Evolution v2, que
    variam de formato: QR em data.qrcode.base64 (create) ou
    data.base64 (connect), sempre como data URL de imagem."""
    qr = {}
    state = ""
    if isinstance(data, dict):
        inst = data.get("instance")
        if isinstance(inst, dict):
            state = str(inst.get("state") or inst.get("status") or "")
        if isinstance(data.get("qrcode"), dict):
            qr = data["qrcode"]
        elif data.get("base64") or data.get("pairingCode"):
            qr = data
    base64 = str(qr.get("base64") or "")
    if base64 and not base64.startswith("data:"):
        base64 = "data:image/png;base64," + base64
    return {"instance": instance, "state": state,
            "qrcode_base64": base64,
            "pairing_code": str(qr.get("pairingCode") or "")}


def create_instance(base_url, instance, api_key) -> dict:
    """POST /instance/create com QR de pareamento (WhatsApp-Baileys).
    Se a instância já existir, a Evolution responde 403/409 — quem
    chama segue para connect_instance."""
    name = (instance or "").strip()
    if not name:
        raise EvolutionError(
            "Instância da Evolution API não configurada. Preencha em "
            "Admin → Integrações → WhatsApp.")
    data = _request("POST", base_url, api_key, "/instance/create",
                    payload={"instanceName": name, "qrcode": True,
                             "integration": "WHATSAPP-BAILEYS"})
    return _extract_qr(data, name)


def connect_instance(base_url, instance, api_key) -> dict:
    """GET /instance/connect/{instance}: QR Code de pareamento para
    escanear com o número dedicado (expira em segundos; gerar de novo
    se vencer). Já conectado devolve estado sem QR."""
    data = _request("GET", base_url, api_key,
                    _instance_path("/instance/connect", instance))
    return _extract_qr(data, (instance or "").strip())
