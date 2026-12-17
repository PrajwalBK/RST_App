# PoE camera snapshot testing

PoE supplies power/network; the application captures a frame from the camera's
RTSP stream over TCP. Connect the camera and test computer to a reachable network.
Use the camera vendor's RTSP path and enable RTSP in its settings if necessary.
This checkout currently has simulated OCR only; real captures never use it.

## Quick capture test (no running API required)

Install FFmpeg on the capture computer and ensure `ffmpeg -version` works.
On Ubuntu: `sudo apt-get update` followed by `sudo apt-get install -y ffmpeg`.
Run from the RST project directory using its Python environment:

```powershell
.\.venv\Scripts\python.exe scripts/camera_test.py --camera front --count 3
```

On the Jetson, after copying this updated checkout and preparing its Python environment:

```bash
.venv/bin/python scripts/camera_test.py --camera front --count 3
```

Enter the full RTSP URL at the hidden prompt, for example
`rtsp://USER:PASSWORD@CAMERA_IP:554/VENDOR_STREAM_PATH` (replace placeholders;
percent-encode special characters in credentials). URLs are not written into task
files or application logs; FFmpeg receives the URL as a local process argument.
Repeat with `--camera rear` and that camera's URL for another camera.
Each capture gets a unique task ID. Standalone tests do not create database jobs.

## Folder contract

```text
data/ocr_images/snapshots/
  pending/<task-id>/
    snapshot.png
    task.json
  processed/<task-id>/
    snapshot.png
    task.json
```

Task metadata includes camera, request timestamp, task/operation ID where available,
status and image checksum. A failed capture keeps its task metadata. Original images
are retained on OCR failure. The application moves simulated tasks to `processed`
after inference, including results requiring review. A retry reuses its saved image.
Real images stay `pending` with `WAITING_FOR_OCR` until an OCR engine supplies its
result to `POST /api/captures/<task-id>/result`. See `INTEGRATION_READINESS.md` for
the checksum-bound result contract. The inference engine itself still needs to be
selected and connected. Do not manually move API job
folders: the database and published image paths must remain consistent.

## Capture through the API

Set these in `.env.local` when using `scripts/dev.py` (or `.env` for other launches):

```dotenv
RST_SIMULATOR_ENABLED=false
RST_CAMERA_MODE=rtsp
RST_CAMERA_URLS='{"front":"rtsp://USER:PASSWORD@CAMERA_IP:554/VENDOR_STREAM_PATH"}'
RST_FFMPEG_EXECUTABLE=ffmpeg
```

Keep credentials private. Leave `RST_HARDWARE_ENABLED=false`; this explicit camera
test mode does not commission the machine's sensor/control adapters.
Restart the API, then request a snapshot:

```powershell
.\.venv\Scripts\python.exe scripts/cli.py capture --camera front
```

Authenticated `GET /api/captures` lists job statuses.
`GET /api/captures/<task-id>/image` serves a pending or processed snapshot.
RTSP captures do not emit recognized-container events or publish invented OCR data.
Existing backup routines include these folders under `ocr_images`.
