# Deployment and release procedure

## Current verification boundary

Windows simulator and browser workflows are tested. Docker Desktop fails with an
inference-manager socket-path error on this host. No factory reset was attempted.
Docker image builds, PostgreSQL execution, systemd and Ubuntu hardware access remain
unverified. Do not mistake a valid Compose file for a completed deployment test.

## Ubuntu development deployment

1. Confirm ArcStation Ubuntu version, CPU architecture, disk/UPS and supported
   Docker Engine/Compose versions. Start CPU-only; no GPU devices are requested.
2. Place the source at `/opt/rst-platform`. Copy `.env.example` to `.env`, restrict
   it to owner read/write (`chmod 600 .env`). Generate independent strong reader,
   admin and database credentials. URL-encode the password in RST_DATABASE_URL.
3. Keep `RST_ENVIRONMENT=simulation`, `RST_SIMULATOR_ENABLED=true` and
   `RST_HARDWARE_ENABLED=false`. Hardware/staging/production modes are blocked.
4. `bash scripts/start.sh --detach` validates settings, builds the Angular/Python
   image, starts PostgreSQL, migrates and waits for readiness. Then use
   `bash scripts/status.sh`, `bash scripts/healthcheck.sh`, `bash scripts/logs.sh`.
5. The API binds only `127.0.0.1:8000`. PostgreSQL is not published. Named volumes
   hold database, images and rotating application logs. Docker JSON logs also rotate.
6. After the stack passes acceptance, install `infrastructure/rst-platform.service`
   into `/etc/systemd/system/`, run `sudo systemctl daemon-reload`, then
   `sudo systemctl enable --now rst-platform`.

Build dependencies are pinned in `requirements.lock` and `frontend/package-lock.json`.
They were resolved/tested on Python 3.11.9 / Node 24.12.0 Windows; Linux installation
and architecture compatibility still need validation. Base images are tag-pinned;
production release must resolve/pin tested image digests and audit the OS layers.

## Versioned updates and rollback

Back up and verify database plus images before updating. Keep release checkouts
separate and preserve `.env`/named volumes. Build/test the new release, stop writers,
run migrations and start the new version. Never use `down -v` or remove images/data
to clear a migration failure. Alembic downgrade is deliberately disabled.

Rollback to an older application only if its schema compatibility is established.
Otherwise restore a verified snapshot into fresh volumes and switch the service
after checking operation/image counts. There is no automatic destructive rollback.
The systemd unit starts the stack; Docker restarts crashed containers. Docker does
not automatically restart a merely unhealthy container. Diagnose dependency faults
before a controlled service restart; internet loss alone must never trigger one.

## Production acceptance gates

- Confirm real protocols, sensor mappings, device limits and approved physical state rules.
- Integrate/evaluate the approved OCR model and camera using representative yard images.
- Validate PostgreSQL concurrency, lease recovery, database restart and storage durability.
- Drill full backup/restore, ArcStation reboot and interrupted operation reconciliation.
- Provision organization identity, TLS/VPN, SSH restrictions, alert routing and certificates.
- Measure throughput, disk growth, RPO/RTO and recovery bounds under worst-case load.
- Validate GPU driver/CUDA/container/runtime before optionally enabling acceleration.
- Review software/OS vulnerabilities and obtain commissioning approval.

## Troubleshooting

| Symptom | Check / action |
| --- | --- |
| Windows Docker inference-manager crash | Use local launcher. Repair Docker through its supported maintenance process separately; do not reset data as a shortcut. |
| API not ready | Check DB availability, migration version and free disk; liveness may remain healthy. |
| Login rejected | Local launcher uses .env.local; Compose uses .env. Use the correct role token. |
| HTTP 429 | Admin actions were submitted too quickly; wait and retry deliberately. |
| Sensor/GPS stale | Inspect timestamps and paused simulator state; never trust the retained value as live. |
| OCR failed | Inspect capture job status/error; original images are retained. |
| Pending sync grows | Remote endpoint may be unconfigured/offline or rejecting acknowledgements. Check its contract; do not discard events. |
| RECOVERY_REQUIRED | Review physical/simulation context and record manual reconciliation. |
| Low disk | Expand capacity/offload verified synchronized backups; do not delete pending data. |
