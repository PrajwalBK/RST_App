#!/usr/bin/env bash
set -euo pipefail

APP_DIR="/home/arctec/RST_application"
PYTHON_BIN="/home/arctec/Downloads/sarweshar/backend/.venv/bin/python"
LOG_DIR="${APP_DIR}/logs"
mkdir -p "${LOG_DIR}"

if ! pgrep -f "${APP_DIR}/scripts/dev.py" >/dev/null 2>&1; then
    cd "${APP_DIR}"
    PYTHONUNBUFFERED=1 nohup "${PYTHON_BIN}" -u "${APP_DIR}/scripts/dev.py" >> "${LOG_DIR}/autostart.log" 2>&1 < /dev/null &
    sleep 2
fi

if [[ -S /tmp/.X11-unix/X0 ]] && command -v gnome-terminal >/dev/null 2>&1; then
    if ! pgrep -f "${APP_DIR}/logs/autostart.log" >/dev/null 2>&1; then
        XAUTHORITY="/run/user/$(id -u)/gdm/Xauthority" DISPLAY=:0 DBUS_SESSION_BUS_ADDRESS="unix:path=/run/user/$(id -u)/bus" \
            nohup gnome-terminal --title="RST EdgeBox Live Monitor" -- bash "${APP_DIR}/scripts/monitor.sh" >/dev/null 2>&1 < /dev/null &
    fi
fi
