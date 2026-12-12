"""Compatibilidade: módulos reaproveitados do painel importam get_fernet daqui."""
from ..security import check_password, get_fernet  # noqa: F401
