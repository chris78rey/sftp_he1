#!/usr/bin/env bash
set -euo pipefail

SRC="/data_nuevo/repo_grande/data/datos/"
DST="/data_nuevo/sftp"
BUILD="/data_nuevo/sftp_build"
PREV="/data_nuevo/sftp_prev"
MOUNTPOINT="/sftp-jail/lmoreno/repositorio"
SERVICE="sftp-lmoreno-ro.service"
STAMP="$(date +%Y%m%d_%H%M%S)"
LOG="/tmp/refresh_sftp_mirror_${STAMP}.log"

cleanup() {
  local rc=$?
  echo "=== CLEANUP (exit=$rc) ==="
  if ! findmnt "$MOUNTPOINT" >/dev/null 2>&1; then
    echo "[cleanup] Remontando $MOUNTPOINT"
    sudo mount "$MOUNTPOINT" || true
    sudo systemctl start "$SERVICE" || true
  fi
  echo "=== FIN SCRIPT (exit=$rc) $(date) ==="
  exit $rc
}
trap cleanup EXIT

exec > >(tee -a "$LOG") 2>&1

echo "=== INICIO $(date) ==="

if [ ! -d "$SRC" ]; then
  echo "FATAL: origen no existe: $SRC"
  exit 1
fi

echo "[0] Deteniendo servicio SFTP readonly"
sudo systemctl stop "$SERVICE" || true

echo "[1] Preparando staging limpio"
sudo mkdir -p "$BUILD"
sudo rsync -aH --delete "$SRC" "$BUILD"/

echo "[2] Validacion rapida"
du -sh "$SRC" || true
du -sh "$BUILD" || true
find "$SRC" -type f | wc -l || true
find "$BUILD" -type f | wc -l || true

echo "[3] Desmontando publicacion SFTP"
sudo umount "$MOUNTPOINT" || true

echo "[4] Rotando destinos"
sudo rm -rf "$PREV"
if [ -d "$DST" ]; then
  sudo mv "$DST" "$PREV"
fi
sudo mv "$BUILD" "$DST"
sudo mkdir -p "$BUILD"

echo "[5] Restaurando mount y readonly"
sudo mount "$MOUNTPOINT" || { echo "ERROR: fallo mount $MOUNTPOINT"; exit 1; }
sudo systemctl restart "$SERVICE" || { echo "ERROR: fallo restart $SERVICE"; exit 1; }
findmnt "$MOUNTPOINT" >/dev/null || { echo "ERROR: no quedo montado $MOUNTPOINT"; exit 1; }

echo "[6] Verificacion final"
findmnt -no TARGET,SOURCE,OPTIONS "$MOUNTPOINT"

if sudo touch "$MOUNTPOINT"/__test_write__ 2>/dev/null; then
  sudo rm -f "$MOUNTPOINT"/__test_write__
  echo "ERROR: sigue escribible"
  exit 1
fi

trap - EXIT
echo "=== FIN OK $(date) ==="
echo "LOG: $LOG"
