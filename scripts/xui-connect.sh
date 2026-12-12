#!/bin/bash
# Conexão automática do Painel XUI One — v2.
# Rode ESTE script DENTRO da máquina onde o XUI One está instalado, como root,
# usando o comando mostrado no SEU painel (o endereço leva o código do seu
# subdomínio, ex.: https://abc123.alpsync.xyz). O código de uso único é que
# identifica o seu painel: a conexão nunca cai no painel de outro cliente.
# O script cria sozinho um usuário MySQL aleatório e uma senha aleatória,
# exclusivos para essa conexão, e os envia ao painel com o código.
# O cliente NÃO precisa digitar usuário/senha do banco.
# O painel passa a usar esse usuário enquanto o cliente usa o painel.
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
if ! curl -fsSL -X POST "$PANEL_URL/api/connection/code/redeem" \
  -H 'Content-Type: application/json' \
  -d "$(python3 -c "import json,sys; print(json.dumps({'code':sys.argv[1],'host':sys.argv[2],'port':int(sys.argv[3]),'database':sys.argv[4],'username':sys.argv[5],'password':sys.argv[6]}))" "$CODE" "$DBHOST" "$DBPORT" "$DBNAME" "$DBUSER" "$DBPASS")"; then
  echo "Falha ao enviar a conexão ao painel. Removendo o usuário criado."
  $MYSQL_CMD -e "DROP USER IF EXISTS '${DBUSER}'@'%'; FLUSH PRIVILEGES;" || true
  exit 1
fi
echo ""
echo "Conexão automática concluída. Verifique a aba Conexão no painel."
