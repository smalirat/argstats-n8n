#!/bin/bash
# Lleva los scripts, los workflows y la configuración a la VM y corre instalar.sh.
# Desde la raíz del repo, en Git Bash:  bash servidor/desplegar.sh
#   VM_HOST   (default ubuntu@152.67.58.41)
#   VM_LLAVE  llave SSH (default ~/.ssh/oracle_argstats)
set -euo pipefail

cd "$(dirname "$0")/.."
HOST=${VM_HOST:-ubuntu@152.67.58.41}
LLAVE=${VM_LLAVE:-$HOME/.ssh/oracle_argstats}
SSH=(ssh -i "$LLAVE" -o BatchMode=yes "$HOST")

paquete=$(mktemp -u).tar.gz
tar --exclude='__pycache__' -czf "$paquete" project/scripts project/requirements.txt project/workflows servidor
scp -q -i "$LLAVE" -o BatchMode=yes "$paquete" "$HOST:/tmp/argstats-n8n.tar.gz"
rm -f "$paquete"

"${SSH[@]}" 'set -e; rm -rf /tmp/argstats-n8n && mkdir /tmp/argstats-n8n && tar -xzf /tmp/argstats-n8n.tar.gz -C /tmp/argstats-n8n
sudo bash /tmp/argstats-n8n/servidor/instalar.sh /tmp/argstats-n8n
rm -rf /tmp/argstats-n8n /tmp/argstats-n8n.tar.gz'
