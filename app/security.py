"""Senhas (PBKDF2), tokens de sessão (guardados como hash) e Fernet.

Mesmo padrão do painel atual: senha de usuário nunca em texto claro;
segredos de integração/conexão criptografados com Fernet, chave fora do
repositório (variável de ambiente ou arquivo 600 no diretório de dados).
"""
import hashlib
import hmac
import os
import secrets


def hash_password(password: str) -> str:
    salt = secrets.token_bytes(16)
    digest = hashlib.pbkdf2_hmac("sha256", password.encode(), salt, 200_000)
    return f"pbkdf2$200000${salt.hex()}${digest.hex()}"


def check_password(password: str, stored: str) -> bool:
    try:
        _, _, salt_hex, digest_hex = (stored or "").split("$")
        digest = hashlib.pbkdf2_hmac(
            "sha256", (password or "").encode(),
            bytes.fromhex(salt_hex), 200_000)
        return secrets.compare_digest(digest.hex(), digest_hex)
    except Exception:
        return False


def new_session_token() -> str:
    return secrets.token_urlsafe(32)


def token_hash(token: str) -> str:
    return hashlib.sha256((token or "").encode()).hexdigest()


def get_fernet(data_dir: str):
    """Chave Fernet: ALPSYNC_FERNET_KEY ou arquivo 600 no data dir."""
    from cryptography.fernet import Fernet
    env_key = os.environ.get("ALPSYNC_FERNET_KEY", "").strip()
    if env_key:
        return Fernet(env_key.encode())
    os.makedirs(data_dir, exist_ok=True)
    key_path = os.path.join(data_dir, ".fernet.key")
    if os.path.exists(key_path):
        with open(key_path, "rb") as f:
            key = f.read().strip()
    else:
        key = Fernet.generate_key()
        with open(key_path, "wb") as f:
            f.write(key)
        os.chmod(key_path, 0o600)
    return Fernet(key)


def encrypt_secret(data_dir: str, value: str) -> str:
    return get_fernet(data_dir).encrypt(value.encode()).decode()


def decrypt_secret(data_dir: str, value: str) -> str:
    return get_fernet(data_dir).decrypt(value.encode()).decode()


# ---------------- dados pessoais criptografados em repouso ----------------
# CPF, e-mail, nome e WhatsApp do cliente e o destino das mensagens
# ficam no banco só como texto cifrado Fernet (chave fora do banco:
# ALPSYNC_FERNET_KEY ou arquivo 600 no diretório de dados). Um
# vazamento só do banco não entrega esses dados. Busca e unicidade
# de e-mail/CPF usam índice cego: HMAC com chave derivada da chave
# Fernet, que permite procurar sem guardar o valor em texto puro.

def _fernet_key_bytes(data_dir: str) -> bytes:
    env_key = os.environ.get("ALPSYNC_FERNET_KEY", "").strip()
    if env_key:
        return env_key.encode()
    get_fernet(data_dir)  # garante o arquivo da chave
    with open(os.path.join(data_dir, ".fernet.key"), "rb") as f:
        return f.read().strip()


def blind_index(value: str, purpose: str) -> str:
    """Índice cego para busca/unicidade sem texto puro no banco."""
    from . import config
    key = hashlib.sha256(
        b"alpsync-blind-index:" + _fernet_key_bytes(config.DATA_DIR)
    ).digest()
    normalized = (value or "").strip().lower()
    return hmac.new(key, f"{purpose}:{normalized}".encode(),
                    hashlib.sha256).hexdigest()


def is_encrypted(value) -> bool:
    return isinstance(value, str) and value.startswith("gAAAA")


def encrypt_personal(value):
    if value is None or value == "" or is_encrypted(value):
        return value
    from . import config
    return encrypt_secret(config.DATA_DIR, str(value))


def decrypt_personal(value):
    if not is_encrypted(value):
        return value  # dado antigo ainda não migrado
    from . import config
    return decrypt_secret(config.DATA_DIR, value)


from sqlalchemy import Text as _Text
from sqlalchemy.types import TypeDecorator as _TypeDecorator


class EncryptedText(_TypeDecorator):
    """Coluna de texto que grava cifrado e lê decifrado.

    Transparente para o resto do sistema: telas, login, avisos e
    pagamentos continuam vendo o valor normal; no banco fica só o
    texto cifrado Fernet."""
    impl = _Text
    cache_ok = True

    def process_bind_param(self, value, dialect):
        return encrypt_personal(value)

    def process_result_value(self, value, dialect):
        return decrypt_personal(value)
