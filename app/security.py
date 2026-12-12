"""Senhas (PBKDF2), tokens de sessão (guardados como hash) e Fernet.

Mesmo padrão do painel atual: senha de usuário nunca em texto claro;
segredos de integração/conexão criptografados com Fernet, chave fora do
repositório (variável de ambiente ou arquivo 600 no diretório de dados).
"""
import hashlib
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
