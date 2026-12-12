#!/bin/bash
# Instala o actualiza n8n y la actualización automática de ArgStats en la VM (Ubuntu ARM).
# Lo corre desplegar.sh desde la PC; se puede repetir sin romper nada.
#
#   sudo bash instalar.sh <carpeta con project/ y servidor/>
#
# Queda:
#   /opt/argstats-n8n/data       base de n8n (workflows, credencial de Postgres)
#   /opt/argstats-n8n/project    scripts de Python, .venv, .env y .runtime (Chrome, JSON, logs)
#   servicios: argstats-xvfb (pantalla virtual para Chrome), argstats-n8n (interfaz en
#   127.0.0.1:5678, se entra por túnel SSH) y argstats-programador.timer (cada hora).
#   /usr/local/lib/argstats  respaldo.sh y vigia.py, con sus timers: argstats-respaldo
#   (diario, a /var/backups/argstats) y argstats-vigia (cada 30 min, avisos en
#   /etc/argstats/avisos.env).
set -euo pipefail

[ "$(id -u)" = 0 ] || { echo "Correr con sudo"; exit 1; }
ORIGEN=${1:?Uso: sudo bash instalar.sh <carpeta>}
DESTINO=/opt/argstats-n8n
USUARIO=argstats-n8n
NODE_VERSION=24.14.1  # la misma que en la PC; n8n 2.x pide >= 24
N8N_VERSION=2.38.5

echo "== Paquetes"
export DEBIAN_FRONTEND=noninteractive
apt-get install -y -qq python3-venv xvfb libatomic1 rsync build-essential python3-setuptools >/dev/null

REINSTALAR_N8N=0
if ! command -v node >/dev/null || [ "$(node --version)" != "v$NODE_VERSION" ]; then
    REINSTALAR_N8N=1  # n8n tiene módulos nativos compilados para la versión de Node
    echo "== Node $NODE_VERSION (binario oficial de nodejs.org, con verificación de checksum)"
    tmp=$(mktemp -d)
    archivo=node-v$NODE_VERSION-linux-arm64.tar.xz
    curl -fsSL "https://nodejs.org/dist/v$NODE_VERSION/$archivo" -o "$tmp/$archivo"
    curl -fsSL "https://nodejs.org/dist/v$NODE_VERSION/SHASUMS256.txt" -o "$tmp/SHASUMS256.txt"
    (cd "$tmp" && grep " $archivo\$" SHASUMS256.txt | sha256sum -c --quiet)
    # Sin restos del npm de otra versión (mezclados, npm deja de andar)
    rm -rf /usr/local/lib/node_modules/npm /usr/local/lib/node_modules/corepack
    tar -xJf "$tmp/$archivo" -C /usr/local --strip-components=1
    rm -rf "$tmp"
fi

if [ "$REINSTALAR_N8N" = 1 ] || [ "$(n8n --version 2>/dev/null | tail -1 || true)" != "$N8N_VERSION" ]; then
    echo "== n8n $N8N_VERSION"
    npm install -g --silent "n8n@$N8N_VERSION" 2>&1 | tail -5
    n8n --version >/dev/null
fi

echo "== Usuario y carpetas"
id "$USUARIO" >/dev/null 2>&1 || useradd --system --home-dir "$DESTINO" --shell /usr/sbin/nologin "$USUARIO"
mkdir -p "$DESTINO/data" "$DESTINO/project/.runtime/logs"
# Los scripts se reemplazan; .venv, .env, .runtime y data quedan
rsync -a --delete "$ORIGEN/project/scripts/" "$DESTINO/project/scripts/"
cp "$ORIGEN/project/requirements.txt" "$DESTINO/project/"
chown -R "$USUARIO:$USUARIO" "$DESTINO"

COMO="sudo -u $USUARIO -H"
echo "== Python y Chromium (ARM, el que distribuye Playwright)"
[ -x "$DESTINO/project/.venv/bin/python" ] || $COMO python3 -m venv "$DESTINO/project/.venv"
$COMO "$DESTINO/project/.venv/bin/pip" install -q -r "$DESTINO/project/requirements.txt" playwright==1.65.3
"$DESTINO/project/.venv/bin/playwright" install-deps chromium >/dev/null
$COMO "$DESTINO/project/.venv/bin/playwright" install chromium >/dev/null
CHROME=$(find "$DESTINO/.cache/ms-playwright" -path '*chrome-linux-arm64/chrome' -type f | sort | tail -1)
[ -x "$CHROME" ] || { echo "No encontré Chromium"; exit 1; }

echo "== Base: la de la web pasa a ser la maestra (las cargas escriben en ella)"
ENV="$DESTINO/project/.env"
if ! grep -q '^ARGSTATS_DB_URL=' "$ENV" 2>/dev/null; then
    clave=$(openssl rand -hex 24)
    sudo -u postgres psql -v ON_ERROR_STOP=1 -q -c "ALTER ROLE argstats LOGIN PASSWORD '$clave'"
    umask 077
    cat > "$ENV" <<EOF
ARGSTATS_DB_URL=postgresql://argstats:$clave@127.0.0.1:5432/argstats
# La base propia no tiene el límite de espacio del plan gratis de Supabase
ARGSTATS_LIMITE_MB=20000
ARGSTATS_CHROME=$CHROME
EOF
    chown "$USUARIO:$USUARIO" "$ENV"
fi
sed -i "s|^ARGSTATS_CHROME=.*|ARGSTATS_CHROME=$CHROME|" "$ENV"

echo "== Workflows y credencial de n8n"
export N8N_USER_FOLDER="$DESTINO/data"
tmp=$(mktemp -d); chmod 755 "$tmp"
"$DESTINO/project/.venv/bin/python" "$ORIGEN/servidor/workflows_linux.py" "$ORIGEN/project/workflows" "$tmp/workflows"
# La credencial "Postgres account" con el mismo id que usan los workflows
"$DESTINO/project/.venv/bin/python" - "$ENV" "$tmp/credenciales.json" <<'PY'
import json, sys
from urllib.parse import urlparse
url = next(l.split("=", 1)[1].strip() for l in open(sys.argv[1]) if l.startswith("ARGSTATS_DB_URL="))
u = urlparse(url)
json.dump([{"id": "c5W2RGeAogX8NOoB", "name": "Postgres account", "type": "postgres",
            "data": {"host": u.hostname, "port": u.port, "database": u.path.lstrip("/"),
                     "user": u.username, "password": u.password, "ssl": "disable"}}],
          open(sys.argv[2], "w"))
PY
chown -R "$USUARIO:$USUARIO" "$tmp"
systemctl stop argstats-n8n 2>/dev/null || true
$COMO env N8N_USER_FOLDER="$DESTINO/data" n8n import:credentials --input="$tmp/credenciales.json" >/dev/null
$COMO env N8N_USER_FOLDER="$DESTINO/data" n8n import:workflow --separate --input="$tmp/workflows" >/dev/null
rm -rf "$tmp"

echo "== Respaldo y vigía"
install -d -o root -g root -m 755 /usr/local/lib/argstats
install -d -o postgres -g postgres -m 755 /var/backups/argstats
install -m 755 "$ORIGEN/servidor/respaldo.sh" "$ORIGEN/servidor/vigia.py" /usr/local/lib/argstats/
AVISOS=/etc/argstats/avisos.env
if [ ! -f "$AVISOS" ]; then
    install -d -m 755 /etc/argstats
    umask 077
    # El tema de ntfy hace de contraseña: quien lo sepa puede leer los avisos
    cat > "$AVISOS" <<EOF
# Canales de los avisos de servidor/vigia.py (se usan los que estén completos)
NTFY_TEMA=argstats-$(openssl rand -hex 12)
NTFY_SERVIDOR=https://ntfy.sh
# TELEGRAM_TOKEN=
# TELEGRAM_CHAT=
EOF
    umask 022
fi

echo "== Servicios"
install -m 644 "$ORIGEN"/servidor/systemd/* /etc/systemd/system/
systemctl daemon-reload
systemctl enable --now argstats-xvfb argstats-n8n >/dev/null 2>&1
systemctl enable argstats-programador.timer >/dev/null 2>&1
systemctl enable --now argstats-respaldo.timer argstats-vigia.timer >/dev/null 2>&1
# El primer respaldo enseguida, sin esperar a las 6
[ -f /var/backups/argstats/estado.json ] || systemctl start argstats-respaldo
systemctl --no-pager --plain list-units 'argstats-*' | head -10
