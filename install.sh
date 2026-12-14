#!/usr/bin/env bash
#
# install.sh, install the Columbia parking monitor as a system-wide
# systemd service + timer that runs every 5 minutes.
#
#   sudo ./install.sh
#
# What it does:
#   * copies parking_monitor.py + .env into /opt/columbia-parking
#   * moves the data dir out to /var/lib/columbia-parking (system state)
#   * runs the service as your normal login user (so `uv` resolves)
#   * installs + enables a 5-minute timer in /etc/systemd/system
#
# Override any path by exporting it before running, e.g.:
#   sudo INSTALL_DIR=/opt/foo DATA_DIR=/srv/foo ./install.sh

set -euo pipefail

# --- Paths (override via environment) ---------------------------------------
INSTALL_DIR="${INSTALL_DIR:-/opt/columbia-parking}"
DATA_DIR="${DATA_DIR:-/var/lib/columbia-parking}"
UNIT_DIR="${UNIT_DIR:-/etc/systemd/system}"
SERVICE_NAME="columbia-parking"

# --- Must be root -----------------------------------------------------------
if [[ "${EUID}" -ne 0 ]]; then
  echo "Error: please run with sudo:  sudo ./install.sh" >&2
  exit 1
fi

# --- Figure out the real (non-root) user to run the service as --------------
RUN_USER="${SUDO_USER:-}"
if [[ -z "${RUN_USER}" || "${RUN_USER}" == "root" ]]; then
  echo "Error: could not determine your login user from SUDO_USER." >&2
  echo "       Run this with sudo from your normal account, or set RUN_USER." >&2
  exit 1
fi
RUN_USER="${RUN_USER_OVERRIDE:-${RUN_USER}}"
RUN_GROUP="$(id -gn "${RUN_USER}")"
RUN_HOME="$(getent passwd "${RUN_USER}" | cut -d: -f6)"

# --- Source files (this repo) -----------------------------------------------
SRC_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
if [[ ! -f "${SRC_DIR}/parking_monitor.py" ]]; then
  echo "Error: parking_monitor.py not found next to install.sh (${SRC_DIR})." >&2
  exit 1
fi
if [[ ! -f "${SRC_DIR}/.env" ]]; then
  echo "Error: no .env found in ${SRC_DIR}." >&2
  echo "       Copy config.example.env to .env and fill it in first." >&2
  exit 1
fi

# --- Locate uv for the run user ---------------------------------------------
UV_BIN=""
for c in "${RUN_HOME}/.local/bin/uv" /usr/local/bin/uv /usr/bin/uv; do
  if [[ -x "${c}" ]]; then UV_BIN="${c}"; break; fi
done
if [[ -z "${UV_BIN}" ]]; then
  UV_BIN="$(sudo -u "${RUN_USER}" -H bash -lc 'command -v uv' 2>/dev/null || true)"
fi
if [[ -z "${UV_BIN}" ]]; then
  echo "Error: could not find 'uv' for user ${RUN_USER}." >&2
  echo "       Install it (https://docs.astral.sh/uv/) or set UV_BIN." >&2
  exit 1
fi
echo "Using uv:        ${UV_BIN}"
echo "Run as user:     ${RUN_USER}:${RUN_GROUP}"
echo "Install dir:     ${INSTALL_DIR}"
echo "Data dir:        ${DATA_DIR}"

# --- Install the script -----------------------------------------------------
install -d -m 0755 -o "${RUN_USER}" -g "${RUN_GROUP}" "${INSTALL_DIR}"
install -m 0644 -o "${RUN_USER}" -g "${RUN_GROUP}" \
  "${SRC_DIR}/parking_monitor.py" "${INSTALL_DIR}/parking_monitor.py"

# --- Install the .env, pointing DATA_DIR at the system data dir -------------
# Copy the .env, then rewrite (or append) DATA_DIR to the system location.
install -m 0600 -o "${RUN_USER}" -g "${RUN_GROUP}" \
  "${SRC_DIR}/.env" "${INSTALL_DIR}/.env"
if grep -qE '^[[:space:]]*DATA_DIR=' "${INSTALL_DIR}/.env"; then
  sed -i -E "s#^[[:space:]]*DATA_DIR=.*#DATA_DIR=${DATA_DIR}#" "${INSTALL_DIR}/.env"
else
  printf '\nDATA_DIR=%s\n' "${DATA_DIR}" >> "${INSTALL_DIR}/.env"
fi
# Pin the start date (CUTOFF_DATE) to yesterday so the first run only looks at
# citations from today-1 onward. Overrides CUTOFF_DAYS in the script.
CUTOFF_DATE="$(date -d 'yesterday' +%F)"
if grep -qE '^[[:space:]]*#?[[:space:]]*CUTOFF_DATE=' "${INSTALL_DIR}/.env"; then
  sed -i -E "s|^[[:space:]]*#?[[:space:]]*CUTOFF_DATE=.*|CUTOFF_DATE=${CUTOFF_DATE}|" "${INSTALL_DIR}/.env"
else
  printf 'CUTOFF_DATE=%s\n' "${CUTOFF_DATE}" >> "${INSTALL_DIR}/.env"
fi
echo "Start date:      ${CUTOFF_DATE} (CUTOFF_DATE)"

chmod 0600 "${INSTALL_DIR}/.env"
chown "${RUN_USER}:${RUN_GROUP}" "${INSTALL_DIR}/.env"

# --- Create the system data dir ---------------------------------------------
install -d -m 0750 -o "${RUN_USER}" -g "${RUN_GROUP}" "${DATA_DIR}"

# --- Write the systemd service ----------------------------------------------
cat > "${UNIT_DIR}/${SERVICE_NAME}.service" <<EOF
[Unit]
Description=Columbia SC parking citation monitor (T2 portal scraper)
Documentation=file:${INSTALL_DIR}/README.md
After=network-online.target
Wants=network-online.target

[Service]
Type=oneshot
User=${RUN_USER}
Group=${RUN_GROUP}
WorkingDirectory=${INSTALL_DIR}
Environment=HOME=${RUN_HOME}
Environment=DATA_DIR=${DATA_DIR}
# uv needs a writable cache; HOME is read-only under ProtectHome, so point it
# at /var/cache/${SERVICE_NAME} (created by CacheDirectory= below).
Environment=UV_CACHE_DIR=/var/cache/${SERVICE_NAME}/uv
# uv resolves the inline deps (requests, beautifulsoup4) automatically.
ExecStart=${UV_BIN} run ${INSTALL_DIR}/parking_monitor.py
TimeoutStartSec=300
Nice=10

# --- Hardening ---
NoNewPrivileges=true
PrivateTmp=true
ProtectSystem=strict
ProtectHome=read-only
ReadWritePaths=${DATA_DIR}
# Writable uv cache at /var/cache/${SERVICE_NAME}, owned by the run user.
CacheDirectory=${SERVICE_NAME}

[Install]
WantedBy=multi-user.target
EOF
chmod 0644 "${UNIT_DIR}/${SERVICE_NAME}.service"

# --- Write the systemd timer ------------------------------------------------
cat > "${UNIT_DIR}/${SERVICE_NAME}.timer" <<EOF
[Unit]
Description=Run the Columbia parking citation monitor every 5 minutes

[Timer]
# First run 30 seconds after boot, then every 5 minutes thereafter.
OnBootSec=30s
OnUnitActiveSec=5min
# Spread out runs slightly so you're not hammering the portal on the mark.
RandomizedDelaySec=60
Persistent=true
Unit=${SERVICE_NAME}.service

[Install]
WantedBy=timers.target
EOF
chmod 0644 "${UNIT_DIR}/${SERVICE_NAME}.timer"

# --- Optionally copy README.md (referenced by the unit) ------------------------
if [[ -f "${SRC_DIR}/README.md" ]]; then
  install -m 0644 -o "${RUN_USER}" -g "${RUN_GROUP}" \
    "${SRC_DIR}/README.md" "${INSTALL_DIR}/README.md"
fi

# --- Enable + start ---------------------------------------------------------
systemctl daemon-reload
systemctl enable --now "${SERVICE_NAME}.timer"

echo
echo "Installed and started. The monitor runs every 5 minutes."
echo
echo "  Status:   systemctl status ${SERVICE_NAME}.timer"
echo "  Next run: systemctl list-timers ${SERVICE_NAME}.timer"
echo "  Logs:     journalctl -u ${SERVICE_NAME}.service -f"
echo "  Run now:  sudo systemctl start ${SERVICE_NAME}.service"
echo "  Edit env: sudo \$EDITOR ${INSTALL_DIR}/.env   (then no reload needed)"
echo "  Uninstall: sudo systemctl disable --now ${SERVICE_NAME}.timer && \\"
echo "             sudo rm ${UNIT_DIR}/${SERVICE_NAME}.{service,timer} && \\"
echo "             sudo systemctl daemon-reload"
