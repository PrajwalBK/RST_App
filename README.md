# RST Reach Stacker Control & Vision Platform

Industrial edge telematics and container recognition backend for Reach Stackers (RST), running natively on Windows and NVIDIA Jetson EdgeBox Linux (no Docker required).

## Architecture

- **Proximity & Pickup/Drop Detection (`SICK SIG200` + `SICK UC30-21416B`)**
  - Direct HTTP IO-Link polling over Ethernet (`http://192.168.0.1`) with automatic background UDP BOOTP IP assignment and auto-scan across Ports `S1–S4` for hot-plug / replacement sensors.
  - Pure UC30 ultrasonic distance hysteresis:
    - **Approach Captures:** `1500 mm → 1100 mm → 700 mm`
    - **PICKUP (`STACKER_PICK`):** `<= 800 mm` held continuously for `2s`
    - **Deadband:** `800–1800 mm` holds current carry state cleanly
    - **DROP (`STACKER_DROP`):** `>= 1800 mm` held continuously for `2s`
- **Container Vision & OCR (`TensorRT YOLOv8 + PP-OCRv4`)**
  - Sharpness-based best-frame selection (`evaluate_image_quality` / `select_best_spreader_image`) paired with GPU TensorRT detection/recognition and ISO 6346 check-digit validation/repair.
  - Marks unreadable containers safely as `UNKNOWN` while still preserving full RTK GPS, sensor distance, and camera snapshot evidence.
- **RTK GPS Positioning**
  - Consumes live RTK rover coordinates with precision gating and cross-sensor fallback if GPS blinks during a lift/drop.
- **Offline-Safe Yard Synchronization (`SmartYard YardOps API`)**
  - Transactional SQLite/PostgreSQL `Outbox` (`POST /YardOps/api/yard-events` on `STACKER_PICK` and `PUT /YardOps/api/yard-events/{eventId}` on `STACKER_DROP` with `POST` fallback). Failed events move to `RETRY_WAIT` without blocking subsequent containers.

## Quick Start

### Windows (1 Command)
```powershell
.\start.bat
```
*(Auto-creates `.env` on first run, runs migrations, and starts the API on `http://0.0.0.0:8000`.)*

### EdgeBox Linux
```bash
python3 scripts/dev.py
```
On the EdgeBox (`rst-edge`), [scripts/ensure_running.sh](scripts/ensure_running.sh) + `cron` (`@reboot` and `* * * * *`) automatically start the application on power-on and restart it if it stops. A reference `systemd` unit is available in [infrastructure/rst-platform.service](infrastructure/rst-platform.service).

## Configuration (`.env`)

Key settings in `.env`:
```ini
RST_SIMULATOR_ENABLED=false
RST_SIG200_ENDPOINT=http://192.168.0.1
RST_SIG200_PORT=1
RST_UC30_SCALE_MM=1.0
RST_UC30_EXPECTED_SCALE_BYTE=0
RST_PICK_DISTANCE_MM=800
RST_DROP_DISTANCE_MM=1800
RST_APPROACH_DISTANCES_MM=[1500,1100,700]
RST_APPROACH_REARM_MM=1800
RST_STATE_DEBOUNCE_SECONDS=2
```

## Key Scripts

- `scripts/dev.py` — Unified application launcher (auto-initializes `.env`, schema/migrations, and Uvicorn server)
- `scripts/ensure_running.sh` — EdgeBox boot & watchdog auto-restart script
- `scripts/cli.py` — Headless CLI for status, events, operations, captures, and SmartYard test sync
- `scripts/uc30_live.py` — Standalone real-time SICK UC30 distance viewer with `--bootp` support
- `scripts/spreader_test.py` — On-device Jetson TensorRT YOLO + PP-OCRv4 spreader capture & benchmark tool
- `scripts/camera_test.py` — RTSP camera snapshot & quality test utility
- `scripts/local_backup.py` — Local database and image archive backup/restore with SHA-256 verification
- `scripts/offline_acceptance.py` — Isolated simulated end-to-end cycle verification

## Verification

```powershell
.\.venv\Scripts\python.exe -m pytest backend/tests -q
```
