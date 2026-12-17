#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")/.."
umask 077
mkdir -p data/backups
target="data/backups/rst-$(date -u +%Y%m%dT%H%M%SZ)"
mkdir "$target"
# Stop writers so the database and original-image archive form a consistent pair.
running=$(docker compose ps --status running --services api)
if [ -n "$running" ]; then
  docker compose stop --timeout 30 api
  trap 'docker compose up -d api' EXIT
fi
docker compose exec -T postgres pg_dump -U rst -d rst -Fc > "$target/database.dump.partial"
docker compose run --rm --no-deps -T api tar -cf - -C /app/data . > "$target/images.tar.partial"
mv -- "$target/database.dump.partial" "$target/database.dump"
mv -- "$target/images.tar.partial" "$target/images.tar"
(cd "$target" && sha256sum database.dump images.tar > SHA256SUMS)
echo "$target"
