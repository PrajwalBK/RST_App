# Backup, recovery and retention

## Local simulator

```powershell
.\.venv\Scripts\python.exe scripts/local_backup.py backup
.\.venv\Scripts\python.exe scripts/local_backup.py verify --backup data/backups/local-TIMESTAMP-ID
.\.venv\Scripts\python.exe scripts/local_backup.py restore --backup data/backups/local-TIMESTAMP-ID --destination data-restored
```

The SQLite online-backup API captures a consistent database. Original images are
copied afterwards; pending image files are never deleted by the application.
SHA256 manifests, database integrity and required image checksums are verified.
Restore refuses an existing destination. Stop the application before switching
`RST_DATABASE_URL` and `RST_DATA_DIR` in `.env.local` to the restored directory.
Do not overwrite the live database. Tests exercise restore and corruption detection.

## PostgreSQL deployment (requires target-host validation)

`bash scripts/backup.sh` stops API writers briefly, makes a PostgreSQL custom dump
and image-volume TAR, writes checksums, then resumes an API that was running.
Backups go under `data/backups/rst-TIMESTAMP`; `.env` is not included. Restrict access
and encrypt backups with your organization's key management before off-host transfer.

Restore only into freshly provisioned EMPTY database and image volumes:

```bash
bash scripts/restore.sh data/backups/rst-TIMESTAMP --confirm-empty-database
```

The script checks checksums, refuses a non-empty destination, restores the database
transactionally and extracts images with safe TAR filtering. A failure leaves the
API stopped for investigation. PostgreSQL restore has not been run on this host.

## Recovery hierarchy

1. Capture/inference worker deadline: terminate/reap only that child. Subsequent calls
   use a new process. Failure backoff and circuit cooldown prevent rapid loops.
2. Service iteration exception: mark degraded and back off, retaining database/job
   state. Unrelated acquisition and synchronization loops continue.
3. Dependency failure: bounded database/HTTP deadlines; readiness fails as appropriate.
   Retry without rebooting the machine or treating old readings as fresh.
4. Service process crash: Docker restart policy. Startup requeues interrupted capture
   jobs and flags interrupted operations for manual review. Expired delivery leases
   recover with original IDs; remote receiver deduplication is mandatory.
5. Stack restart: only after diagnosis and preserving volumes. Machine-level repair
   requires an operator; this software never controls emergency stops/PLC interlocks.

## Limits

One station process is currently supported. Worker restart counters are process-local;
fault logs and business history persist. The simulator progress monitor reports a
stalled task but cannot safely kill arbitrary Python threads. Real hardware calls
must use the killable process interface. Alerts currently appear in logs/dashboard;
external escalation routing remains to be configured.

Log rotation retains five 10 MB files per configured API log directory; Docker logs
also rotate. No automatic business-data retention cleanup is enabled. Pending
events/images are never deleted to free disk. New captures are rejected below the
disk threshold; existing data remains. Size disk for measured yard event/image rates.

RPO for storage loss is time since the latest verified off-host backup. Committed
transaction survival after power failure depends on PostgreSQL/fsync, filesystem,
storage write-cache behavior and UPS validation. RTO is not yet measured; it depends
on restore volume and hardware. A named volume is not a backup. Perform restore and
power-loss drills on the actual ArcStation before making operational guarantees.
