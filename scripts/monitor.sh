#!/usr/bin/env bash
APP_DIR="/home/arctec/RST_application"
PYTHON_BIN="/home/arctec/Downloads/sarweshar/backend/.venv/bin/python"

cd "${APP_DIR}"
echo "================================================================="
echo " RST Reach Stacker Telematics & Vision — EdgeBox Live Monitor"
echo "================================================================="
"${PYTHON_BIN}" "${APP_DIR}/scripts/cli.py" status || true
echo ""
echo "Streaming live logs from ${APP_DIR}/logs/autostart.log ..."
echo "-----------------------------------------------------------------"
exec tail -n 30 -f "${APP_DIR}/logs/autostart.log"
