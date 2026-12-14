#!/usr/bin/env bash
# Deploy seguro do AlpSync: confere a trava de atualização antes de
# reiniciar. Se houver sincronia/função pesada rodando em qualquer
# painel, o reinício é recusado/adiado — nunca derruba cliente no
# meio do trabalho. Uso no servidor, como root:
#   scripts/deploy-safe.sh [--wait SEGUNDOS]
set -euo pipefail
cd /opt/alpsync-saas
set -a; . ./.env; set +a
if ! su alpsync -s /bin/bash -c \
    "cd /opt/alpsync-saas && set -a && . ./.env && \
     PYTHONPATH=/opt/alpsync-saas .venv/bin/python -m app.deploy_guard $*"; then
  echo "Deploy adiado pela trava de atualização segura." >&2
  exit 2
fi
systemctl restart alpsync-saas
sleep 3
systemctl is-active alpsync-saas
