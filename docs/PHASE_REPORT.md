# Phase report — 19 October 2026

The simulator implementation now spans all ten planned areas. Physical integration
and production acceptance are explicitly incomplete; see README phase table.

| Phase | Reproducible local command | Result / limit |
| --- | --- | --- |
| 1 Audit | Read docs/AUDIT.md and configs/hardware.example.json | Empty initial workspace; device specifications unavailable |
| 2 Foundation | `.venv\Scripts\python.exe -m pytest backend/tests/test_foundation.py -q` | Startup/settings/auth/migration/readiness tests pass |
| 3 Reliability | `.venv\Scripts\python.exe -m pytest backend/tests/test_reliability.py -q` | Atomicity, duplicate/conflict, leases, retries and process recovery pass |
| 4 SICK | `start.bat`; Sensors → Disconnect simulator / Reconnect | Browser-tested freshness and recovery; no real device protocol |
| 5 GPS | `start.bat`; GPS → Stop telemetry / Resume GPS | Durable last-known/stale and ordering logic tested |
| 6 OCR | `start.bat`; OCR captures → Capture / Test failure | Image retention, validation/checksum and UI tested |
| 7 State | Overview → Simulate pick → Capture → Simulate drop | Browser workflow; stale/dedup/restart unit tests |
| 8 Angular | `cd frontend`; `npm.cmd run build` | Optimized build passes; desktop/mobile screenshots inspected |
| 9 Fault tests | `.venv\Scripts\python.exe -m pytest backend/tests -q`; `cd frontend`; `npm.cmd run test:e2e` | 26 backend tests; browser scenarios; hardware/container drills pending |
| 10 Deployment | `bash scripts/start.sh`; `bash scripts/backup.sh` on Ubuntu | Scripts/Compose checked; real deployment blocked by host Docker failure |

`start.bat` is the tested Windows entry point. On Ubuntu the native launchers are
shell scripts. Local backup: `.venv\Scripts\python.exe scripts/local_backup.py backup`.
The generated backup passed hash, SQLite integrity and required-image verification.
Restore/corruption behavior is covered by the automated local backup test.

Hardware acceptance needs IO Master/wiring/process data, GPS protocol, camera
interface, approved OCR model, state evidence rules and remote receiver contract.
Deployment acceptance needs a working Linux Docker host, real PostgreSQL fault
drills, TLS/VPN identity provisioning and measured restore/power-loss performance.
