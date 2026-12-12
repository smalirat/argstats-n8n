#!/bin/bash
# Respaldo diario de la base maestra (la de la VM). Lo corre argstats-respaldo.timer
# como usuario postgres; también se puede correr a mano:
#   sudo systemctl start argstats-respaldo     (o: sudo -u postgres bash respaldo.sh)
#
# Deja en /var/backups/argstats:
#   diario/   un dump por día, los últimos 7
#   semanal/  el del domingo, las últimas 5 semanas
#   estado.json  resultado del último respaldo (lo lee vigia.py)
# La copia fuera de la VM la baja la PC con traer_base.py.
set -euo pipefail

BASE=${ARGSTATS_BASE:-argstats}
DIR=${ARGSTATS_RESPALDOS:-/var/backups/argstats}
DIARIOS=7
SEMANALES=5

mkdir -p "$DIR/diario" "$DIR/semanal"
chmod 755 "$DIR"; chmod 750 "$DIR/diario" "$DIR/semanal"
estado() {  # estado <ok|error> <archivo> <bytes> <detalle>
    printf '{"fecha": "%s", "resultado": "%s", "archivo": "%s", "bytes": %s, "detalle": "%s"}\n' \
        "$(date -u +%Y-%m-%dT%H:%M:%SZ)" "$1" "$2" "$3" "$4" > "$DIR/estado.json.tmp"
    chmod 644 "$DIR/estado.json.tmp"
    mv "$DIR/estado.json.tmp" "$DIR/estado.json"
}
trap 'estado error "" 0 "falló en la línea $LINENO"' ERR

archivo="$DIR/diario/$BASE-$(date +%Y%m%d-%H%M).dump"
pg_dump -d "$BASE" -Fc -Z 6 -f "$archivo.tmp"
# Que el dump se pueda leer entero y tenga las tablas principales
indice=$(pg_restore -l "$archivo.tmp")
for t in partidos jugadores equipos; do
    grep -q "TABLE DATA public $t " <<<"$indice" || { echo "El dump no tiene la tabla $t"; false; }
done
mv "$archivo.tmp" "$archivo"
chmod 640 "$archivo"

if [ "$(date +%u)" = 7 ]; then
    cp "$archivo" "$DIR/semanal/"
fi
# Rotación: quedan los más nuevos
rotar() {  # rotar <carpeta> <cuántos quedan>
    find "$1" -maxdepth 1 -name '*.dump' -printf '%T@ %p\n' | sort -rn | tail -n +$(($2 + 1)) | cut -d' ' -f2- | xargs -r rm -f
}
rotar "$DIR/diario" $DIARIOS
rotar "$DIR/semanal" $SEMANALES
rm -f "$DIR"/diario/*.tmp

bytes=$(stat -c %s "$archivo")
estado ok "$archivo" "$bytes" ""
echo "Respaldo ok: $archivo ($((bytes / 1024 / 1024)) MB)"
