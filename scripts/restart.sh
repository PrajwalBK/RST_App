#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")/.."
bash scripts/stop.sh
bash scripts/start.sh "${1:---detach}"
