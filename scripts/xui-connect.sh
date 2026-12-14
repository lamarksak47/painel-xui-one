#!/bin/bash
# Conexão automática do AlpSync — v3.
# Rode ESTE script DENTRO da máquina onde o XUI One está instalado, como root,
# usando o comando mostrado no SEU painel (o endereço leva o código do seu
# subdomínio, ex.: https://abc123.alpsync.xyz). O código de uso único é que
# identifica o seu painel: a conexão nunca cai no painel de outro cliente.
#
# O que o script faz, sem você digitar usuário/senha de nada:
# 1. Cria um usuário MySQL aleatório e uma senha aleatória, exclusivos
#    para essa conexão, e os envia ao painel com o código.
# 2. Instala a chave PÚBLICA exclusiva do seu painel no authorized_keys
#    desta máquina (linha com comentário alpsync-capas-<seu painel>).
#    É esse acesso que permite ao painel gravar as capas com a sua logo
#    (função Logo nas capas) nesta máquina, sem pedir senha SSH em
#    tela nenhuma. A chave privada fica só no painel, criptografada;
#    este script nunca vê nem imprime segredo.
#
# Rodar de novo é seguro: não duplica a chave, não apaga sua conexão
# nem suas configurações do painel — só renova o usuário do banco e
# garante o acesso das capas. Para revogar o acesso das capas, apague
# a linha alpsync-capas-<seu painel> do authorized_keys desta máquina
# (ou use o botão Revogar na tela Conexão do painel).
set -euo pipefail
CODE="${1:-}"
PANEL_URL="${PANEL_URL:-https://alpsync.xyz}"
if [ -z "$CODE" ]; then echo "Uso: $0 <CODIGO>"; exit 1; fi
DBHOST="$(curl -fsSL --max-time 5 https://ifconfig.me 2>/dev/null || hostname -I 2>/dev/null | awk '{print $1}')"
DBHOST="${DBHOST:-localhost}"
DBPORT="3306"
DBNAME="xui"
RAND="$(openssl rand -hex 4 2>/dev/null || head -c 8 /dev/urandom | od -An -tx1 | tr -d ' \n')"
DBUSER="alpsync_${RAND}"
DBPASS="$(openssl rand -hex 16 2>/dev/null || head -c 32 /dev/urandom | od -An -tx1 | tr -d ' \n')"
if [ -z "$DBUSER" ] || [ -z "$DBPASS" ]; then echo "Não consegui gerar credenciais aleatórias."; exit 1; fi
# Acesso administrativo local ao MariaDB, sem pedir senha ao cliente.
# Tenta root via socket (comum no MariaDB do XUI One, rodando como root).
MYSQL_CMD=""
if mysql -u root -e "SELECT 1;" >/dev/null 2>&1; then
  MYSQL_CMD="mysql -u root"
elif [ -f /root/.my.cnf ] && mysql --defaults-file=/root/.my.cnf -e "SELECT 1;" >/dev/null 2>&1; then
  MYSQL_CMD="mysql --defaults-file=/root/.my.cnf"
else
  echo "Não consegui acessar o MariaDB local como root."
  echo "Rode este script como root na máquina do XUI One, com acesso local ao MariaDB."
  exit 1
fi
$MYSQL_CMD -e "CREATE USER IF NOT EXISTS '${DBUSER}'@'%' IDENTIFIED BY '${DBPASS}'; GRANT SELECT, INSERT, UPDATE, DELETE ON \`${DBNAME}\`.* TO '${DBUSER}'@'%'; FLUSH PRIVILEGES;"
echo "Usuário exclusivo criado: ${DBUSER}"

# --- Acesso das capas: chave pública exclusiva deste painel ---
SSH_USER="$(id -un 2>/dev/null || echo root)"
SSH_HOME="${ALPSYNC_AUTHORIZED_KEYS_HOME:-}"
if [ -z "$SSH_HOME" ]; then
  SSH_HOME="$(getent passwd "$SSH_USER" 2>/dev/null | cut -d: -f6 || true)"
fi
SSH_HOME="${SSH_HOME:-$HOME}"
SSH_PORT=""
if command -v sshd >/dev/null 2>&1; then
  SSH_PORT="$(sshd -T 2>/dev/null | awk '$1 == "port" {print $2; exit}' || true)"
fi
if [ -z "$SSH_PORT" ] && [ -r /etc/ssh/sshd_config ]; then
  SSH_PORT="$(awk '$1 == "Port" {print $2; exit}' /etc/ssh/sshd_config 2>/dev/null || true)"
fi
SSH_PORT="${SSH_PORT:-22}"
KEY_OK=0
install_cover_key() {
  local pubkey comment auth_file tmp
  pubkey="$(curl -fsSL --max-time 15 "${PANEL_URL}/api/connection/code/public-key?code=${CODE}" 2>/dev/null)" || return 1
  case "$pubkey" in
    ssh-ed25519\ *) ;;
    *) return 1 ;;
  esac
  comment="$(printf '%s' "$pubkey" | awk '{print $3}')"
  [ -n "$comment" ] || return 1
  mkdir -p "${SSH_HOME}/.ssh" || return 1
  chmod 700 "${SSH_HOME}/.ssh" 2>/dev/null || true
  auth_file="${SSH_HOME}/.ssh/authorized_keys"
  touch "$auth_file" || return 1
  chmod 600 "$auth_file" 2>/dev/null || true
  if grep -qxF "$pubkey" "$auth_file" 2>/dev/null; then
    echo "Acesso das capas já estava instalado (chave ${comment})."
    return 0
  fi
  # Chave antiga do mesmo painel (ex.: depois de revogar no painel e
  # gerar outra): troca a linha, sem acumular linhas do painel.
  tmp="$(mktemp)" || return 1
  grep -v " ${comment}\$" "$auth_file" > "$tmp" 2>/dev/null || true
  cat "$tmp" > "$auth_file" || { rm -f "$tmp"; return 1; }
  rm -f "$tmp"
  printf '%s\n' "$pubkey" >> "$auth_file" || return 1
  chmod 600 "$auth_file" 2>/dev/null || true
  echo "Acesso das capas instalado (chave ${comment} no authorized_keys de ${SSH_USER})."
  return 0
}
if install_cover_key; then
  KEY_OK=1
else
  echo ""
  echo "AVISO: não consegui instalar o acesso das capas (chave do painel)."
  echo "A conexão com o banco continua e será concluída normalmente."
  echo "Para a Logo nas capas funcionar, gere um código novo na tela"
  echo "Conexão do painel e rode o comando de novo nesta máquina."
  echo ""
fi

if ! curl -fsSL -X POST "$PANEL_URL/api/connection/code/redeem" \
  -H 'Content-Type: application/json' \
  -d "$(python3 -c "import json,sys; print(json.dumps({'code':sys.argv[1],'host':sys.argv[2],'port':int(sys.argv[3]),'database':sys.argv[4],'username':sys.argv[5],'password':sys.argv[6],'ssh_key_installed':sys.argv[7]=='1','ssh_host':sys.argv[2],'ssh_user':sys.argv[8],'ssh_port':int(sys.argv[9])}))" "$CODE" "$DBHOST" "$DBPORT" "$DBNAME" "$DBUSER" "$DBPASS" "$KEY_OK" "$SSH_USER" "$SSH_PORT")"; then
  echo "Falha ao enviar a conexão ao painel. Removendo o usuário criado."
  $MYSQL_CMD -e "DROP USER IF EXISTS '${DBUSER}'@'%'; FLUSH PRIVILEGES;" || true
  exit 1
fi
echo ""
echo "Conexão automática concluída. Verifique a aba Conexão no painel."
if [ "$KEY_OK" = "1" ]; then
  echo "O acesso das capas também está pronto: a Logo nas capas já pode"
  echo "gravar no seu servidor, sem senha SSH. Para revogar um dia,"
  echo "apague a linha alpsync-capas-* de ${SSH_HOME}/.ssh/authorized_keys."
fi
