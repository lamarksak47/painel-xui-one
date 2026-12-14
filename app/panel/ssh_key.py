"""Chave SSH exclusiva do painel para gravar as capas geradas
na máquina do cliente (logo nas capas).

Desenho (decisão do Alan, 2026-12-14): a conexão SQL só lê e
grava no banco — não grava arquivo. Em vez de pedir senha SSH
numa tela nova, o comando de conexão automática que o cliente
já cola no SSH da máquina dele instala também uma chave
pública exclusiva daquele painel no ``authorized_keys`` dele.
A partir daí o painel grava as capas na máquina do cliente
sem pedir senha SSH em tela nenhuma.

Segurança:
- Um par de chaves Ed25519 POR PAINEL, gerado aqui e nunca
  compartilhado entre clientes.
- A chave PRIVADA nasce no painel, fica guardada criptografada
  (Fernet, nas settings daquele painel) e nunca é exibida,
  logada nem enviada para a máquina do cliente.
- O script de conexão só recebe e instala a chave PÚBLICA
  (com comentário ``alpsync-capas-<código do painel>`` para o
  cliente reconhecer a linha).
- Rodar o comando de novo não duplica a chave (o script
  confere antes de acrescentar) e reaproveita o mesmo par.
- O cliente revoga removendo a linha do ``authorized_keys``
  dele; o painel detecta a falha de autenticação e avisa, sem
  quebrar a sincronia. No painel, o botão de revogar apaga a
  chave privada guardada — a linha que restar na máquina do
  cliente vira inútil.
"""
import base64
import hashlib
import io

COMMENT_PREFIX = "alpsync-capas-"


def key_comment(panel_code):
    return f"{COMMENT_PREFIX}{panel_code or 'painel'}"


def generate_keypair(panel_code):
    """Devolve (privada_pem, linha_publica, fingerprint).
    A linha pública já leva o comentário que identifica o
    painel na máquina do cliente."""
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric.ed25519 import (
        Ed25519PrivateKey)
    key = Ed25519PrivateKey.generate()
    private_pem = key.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.OpenSSH,
        serialization.NoEncryption()).decode()
    public = key.public_key().public_bytes(
        serialization.Encoding.OpenSSH,
        serialization.PublicFormat.OpenSSH).decode()
    return (private_pem,
            f"{public} {key_comment(panel_code)}",
            fingerprint(public))


def fingerprint(public_line):
    """Fingerprint no formato do OpenSSH (SHA256:...), só para
    conferência visual — não é segredo."""
    parts = (public_line or "").split()
    if len(parts) < 2:
        return ""
    try:
        raw = base64.b64decode(parts[1])
    except Exception:
        return ""
    digest = base64.b64encode(
        hashlib.sha256(raw).digest()).decode().rstrip("=")
    return f"SHA256:{digest}"


def load_private_key(private_pem):
    """Objeto de chave do paramiko a partir da privada guardada
    (já descriptografada em memória, nunca logada)."""
    import paramiko
    return paramiko.Ed25519Key.from_private_key(
        io.StringIO(private_pem or ""))
