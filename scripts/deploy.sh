#!/usr/bin/env bash
# Safe OTA Git deployment script with pre-flight validation, readiness gate, and auto-rollback.
# Usage:
#   Manual deploy:   bash scripts/deploy.sh [branch_or_tag]
#   Cron auto-pull:  bash scripts/deploy.sh --auto [branch]
set -euo pipefail

APP_DIR="/home/arctec/RST_application"
PYTHON_BIN="/home/arctec/Downloads/sarweshar/backend/.venv/bin/python"
LOG_DIR="${APP_DIR}/logs"
DEPLOY_LOG="${LOG_DIR}/deploy.log"
LOCK_FILE="/tmp/rst_deploy.lock"
HEALTH_URL="http://127.0.0.1:8000/health/ready"

mkdir -p "${LOG_DIR}"

AUTO_MODE=0
if [[ "${1:-}" == "--auto" ]]; then
    AUTO_MODE=1
    shift
fi
TARGET_REF="${1:-main}"

log() {
    local msg="[$(date -u '+%Y-%m-%dT%H:%M:%SZ')] $*"
    echo "${msg}" | tee -a "${DEPLOY_LOG}"
}

# Prevent overlapping deployments
exec 9>"${LOCK_FILE}"
if ! flock -n 9; then
    exit 0
fi

cd "${APP_DIR}"

if [[ ! -d ".git" ]]; then
    log "[ERROR] ${APP_DIR} is not a git repository. Initialize or clone the repo first."
    exit 1
fi

PREV_COMMIT="$(git rev-parse HEAD)"
git fetch origin "${TARGET_REF}" --tags --quiet

if git show-ref --verify --quiet "refs/remotes/origin/${TARGET_REF}"; then
    TARGET_COMMIT="$(git rev-parse "origin/${TARGET_REF}")"
else
    TARGET_COMMIT="$(git rev-parse "${TARGET_REF}")"
fi

if [[ "${AUTO_MODE}" -eq 1 && "${PREV_COMMIT}" == "${TARGET_COMMIT}" ]]; then
    exit 0
fi

log "[DEPLOY] Starting update: ${PREV_COMMIT:0:8} -> ${TARGET_COMMIT:0:8} (${TARGET_REF})"

DB_FILE="${APP_DIR}/data/development.db"
DB_BACKUP="${APP_DIR}/data/development.db.bak"
if [[ -f "${DB_FILE}" ]]; then
    cp -f "${DB_FILE}" "${DB_BACKUP}"
fi

rollback() {
    local reason="$1"
    log "[ROLLBACK] Update failed (${reason}). Reverting to ${PREV_COMMIT:0:8}..."
    git reset --hard "${PREV_COMMIT}" --quiet
    if [[ -f "${DB_BACKUP}" ]]; then
        cp -f "${DB_BACKUP}" "${DB_FILE}"
    fi
    pkill -f "[s]cripts/dev.py" || true
    sleep 1
    bash "${APP_DIR}/scripts/ensure_running.sh"
    log "[ROLLBACK] Reverted and restarted previous version ${PREV_COMMIT:0:8}."
    exit 1
}

# Apply target commit while keeping untracked .env, data/, logs/, models/ untouched
if ! git reset --hard "${TARGET_COMMIT}" --quiet; then
    rollback "git reset failed"
fi

# Pre-flight syntax check before stopping live service
if ! "${PYTHON_BIN}" -m py_compile backend/*.py backend/core/*.py backend/services/*.py scripts/dev.py scripts/cli.py >> "${DEPLOY_LOG}" 2>&1; then
    rollback "Python pre-flight syntax check failed"
fi

# Restart application via watchdog script
pkill -f "[s]cripts/dev.py" || true
sleep 1
bash "${APP_DIR}/scripts/ensure_running.sh"

# Poll /health/ready for up to 20 seconds
READY=0
for _ in $(seq 1 20); do
    sleep 1
    RESP="$(curl -fsS --max-time 2 "${HEALTH_URL}" 2>/dev/null || true)"
    if [[ "${RESP}" == *'"status":"ready"'* ]]; then
        READY=1
        break
    fi
done

if [[ "${READY}" -ne 1 ]]; then
    rollback "/health/ready did not report ready within 20s"
fi

log "[SUCCESS] Deployed ${TARGET_COMMIT:0:8} and verified /health/ready."
