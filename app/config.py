"""Configuração do AlpSync SaaS (variáveis de ambiente, sem segredos no código).

ALPSYNC_DOMAIN            domínio de produção (padrão alpsync.xyz)
ALPSYNC_DATABASE_URL      SQLAlchemy URL; produção PostgreSQL
                          (postgresql+psycopg://...), local SQLite por padrão
ALPSYNC_DATA_DIR          diretório de dados (chave Fernet, locks)
ALPSYNC_FERNET_KEY        chave Fernet (opcional; senão arquivo 600 no data dir)
ALPSYNC_ADMIN_EMAIL/USER/PASSWORD  cria o administrador na primeira subida,
                          se não existir (login principal pelo e-mail;
                          o usuário antigo continua aceito na transição)
ALPSYNC_ALLOW_HOST_OVERRIDE  "1" permite simular o Host com o header
                          X-Alpsync-Host (só desenvolvimento/testes)
ALPSYNC_MAX_CONCURRENT_SYNCS  limite de sincronias simultâneas (padrão 4)
ALPSYNC_SCHEDULER         "0" desliga o agendador (testes)
ALPSYNC_PUBLIC_BASE_URL   base pública HTTPS (webhook do Mercado Pago);
                          padrão https://<ALPSYNC_DOMAIN>
"""
import os

DOMAIN = os.environ.get("ALPSYNC_DOMAIN", "alpsync.xyz").strip().lower()
DATA_DIR = os.environ.get("ALPSYNC_DATA_DIR", os.path.join(os.getcwd(), "data"))
DATABASE_URL = os.environ.get(
    "ALPSYNC_DATABASE_URL",
    "sqlite:///" + os.path.join(DATA_DIR, "alpsync.db"))
ALLOW_HOST_OVERRIDE = os.environ.get("ALPSYNC_ALLOW_HOST_OVERRIDE", "") == "1"
MAX_CONCURRENT_SYNCS = int(os.environ.get("ALPSYNC_MAX_CONCURRENT_SYNCS", "4"))
SCHEDULER_ENABLED = os.environ.get("ALPSYNC_SCHEDULER", "1") != "0"
ADMIN_EMAIL = os.environ.get("ALPSYNC_ADMIN_EMAIL", "").strip().lower()
ADMIN_USER = os.environ.get("ALPSYNC_ADMIN_USER", "")
ADMIN_PASSWORD = os.environ.get("ALPSYNC_ADMIN_PASSWORD", "")
PUBLIC_BASE_URL = os.environ.get(
    "ALPSYNC_PUBLIC_BASE_URL", f"https://{DOMAIN}").rstrip("/")

# Subdomínios que nunca são entregues a clientes.
RESERVED_CODES = {"admin", "www", "api", "mail", "smtp", "ftp", "ns1", "ns2",
                  "painel", "app", "suporte", "blog", "static", "assets"}
