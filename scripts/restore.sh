#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")/.."
test "$#" -eq 2 && test "$2" = '--confirm-empty-database' || { echo 'Usage: restore.sh backup-directory --confirm-empty-database (EMPTY database and image volume only)' >&2; exit 2; }
test -d "$1"
(cd "$1" && sha256sum --check SHA256SUMS)
docker compose stop api
count=$(docker compose exec -T postgres psql -U rst -d rst -Atc "SELECT count(*) FROM information_schema.tables WHERE table_schema='public'")
test "$count" = 0 || { echo 'Refusing restore: database is not empty.' >&2; exit 3; }
docker compose run --rm --no-deps -T api python -c 'from pathlib import Path; import sys; sys.exit(0 if not any(Path("/app/data").iterdir()) else 3)'
# No --clean: never overwrite existing application state. Failed restore leaves API stopped.
docker compose exec -T postgres pg_restore --exit-on-error --single-transaction -U rst -d rst < "$1/database.dump"
docker compose run --rm --no-deps -T api python -c 'import tarfile; tarfile.open(fileobj=__import__("sys").stdin.buffer, mode="r|*").extractall("/app/data", filter="data")' < "$1/images.tar"
docker compose up -d api
