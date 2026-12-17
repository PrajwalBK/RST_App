#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")/.."
umask 077
test -f .env || { echo 'Copy .env.example to .env and configure credentials.' >&2; exit 2; }
if grep -q CHANGE_ME .env; then echo 'Replace placeholder credentials in .env.' >&2; exit 2; fi
docker info >/dev/null
docker compose config --quiet
mkdir -p data/backups logs
available=$(df -Pk . | awk 'NR==2 {print $4}')
test "$available" -ge 1048576 || { echo 'At least 1 GiB free space is required.' >&2; exit 3; }
docker compose build
docker compose run --rm --no-deps migrate python -c 'from backend.core.config import Settings; Settings(); print("Configuration valid")'
docker compose up -d --wait --wait-timeout 120
docker compose ps
if [ "${1:-}" != '--detach' ]; then docker compose logs --follow --tail 100; fi
