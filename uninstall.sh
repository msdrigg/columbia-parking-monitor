#!/usr/bin/env bash
#
# uninstall.sh, remove the Columbia parking monitor systemd service + timer.
#
#   sudo ./uninstall.sh            # remove units + install dir, KEEP data dir
#   sudo ./uninstall.sh --purge    # also delete the data dir (state + citations)
#
# Honors the same path overrides as install.sh:
#   sudo INSTALL_DIR=/opt/foo DATA_DIR=/srv/foo ./uninstall.sh

set -euo pipefail

# --- Paths (must match install.sh) ------------------------------------------
INSTALL_DIR="${INSTALL_DIR:-/opt/columbia-parking}"
DATA_DIR="${DATA_DIR:-/var/lib/columbia-parking}"
UNIT_DIR="${UNIT_DIR:-/etc/systemd/system}"
SERVICE_NAME="columbia-parking"

PURGE=0
for arg in "$@"; do
  case "${arg}" in
    --purge) PURGE=1 ;;
    *) echo "Unknown argument: ${arg}" >&2; exit 1 ;;
  esac
done

# --- Must be root -----------------------------------------------------------
if [[ "${EUID}" -ne 0 ]]; then
  echo "Error: please run with sudo:  sudo ./uninstall.sh" >&2
  exit 1
fi

# --- Stop + disable the timer and service -----------------------------------
# `|| true` so an already-removed/never-installed unit doesn't abort us.
systemctl disable --now "${SERVICE_NAME}.timer" 2>/dev/null || true
systemctl stop "${SERVICE_NAME}.service" 2>/dev/null || true

# --- Remove the unit files --------------------------------------------------
for unit in "${SERVICE_NAME}.timer" "${SERVICE_NAME}.service"; do
  if [[ -f "${UNIT_DIR}/${unit}" ]]; then
    rm -f "${UNIT_DIR}/${unit}"
    echo "Removed ${UNIT_DIR}/${unit}"
  fi
done

systemctl daemon-reload
systemctl reset-failed "${SERVICE_NAME}.service" 2>/dev/null || true

# --- Remove the install dir (script + .env) ---------------------------------
if [[ -d "${INSTALL_DIR}" ]]; then
  rm -rf "${INSTALL_DIR}"
  echo "Removed ${INSTALL_DIR}"
fi

# --- Remove the uv cache dir (created via CacheDirectory=) -------------------
if [[ -d "/var/cache/${SERVICE_NAME}" ]]; then
  rm -rf "/var/cache/${SERVICE_NAME}"
  echo "Removed /var/cache/${SERVICE_NAME}"
fi

# --- Data dir: keep by default, delete only with --purge --------------------
if [[ -d "${DATA_DIR}" ]]; then
  if [[ "${PURGE}" -eq 1 ]]; then
    rm -rf "${DATA_DIR}"
    echo "Removed data dir ${DATA_DIR}"
  else
    echo "Kept data dir ${DATA_DIR} (state + citations). Use --purge to delete it."
  fi
fi

echo
echo "Uninstalled."
