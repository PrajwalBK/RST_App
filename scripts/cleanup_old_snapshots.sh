#!/bin/bash
set -euo pipefail
TARGET="/mnt/ssd/rst_data/ocr_images/snapshots/processed"
LOG="/mnt/ssd/rst_data/cleanup_snapshots.log"
LOCK="/tmp/cleanup_snapshots.lock"
RETENTION_DAYS="${RETENTION_DAYS:-7}"

exec 9>"$LOCK"
flock -n 9 || exit 0

if [ ! -d "$TARGET" ]; then
    echo "$(date -Is) ERROR missing dir $TARGET" >> "$LOG"
    exit 1
fi

BEFORE=$(df -h /mnt/ssd | awk 'NR==2{print $4" free ("$5" used)"}')
COUNT=$(find "$TARGET" -maxdepth 1 -mindepth 1 -type d -mtime +"$RETENTION_DAYS" | wc -l)
if [ "$COUNT" -gt 0 ]; then
    find "$TARGET" -maxdepth 1 -mindepth 1 -type d -mtime +"$RETENTION_DAYS" -exec rm -rf {} +
fi
AFTER=$(df -h /mnt/ssd | awk 'NR==2{print $4" free ("$5" used)"}')
echo "$(date -Is) retention=${RETENTION_DAYS}d deleted=${COUNT} before=[${BEFORE}] after=[${AFTER}]" >> "$LOG"
