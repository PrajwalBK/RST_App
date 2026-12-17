#!/usr/bin/env python3
"""CLI utility for interacting with RST Platform in headless command-line mode."""
from __future__ import annotations
import argparse
import json
import os
import sys
from pathlib import Path
from uuid import uuid4
import urllib.request
import urllib.error

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))


def get_credentials():
    env_local = ROOT / ".env.local"
    env_file = ROOT / ".env"
    tokens = {}
    for p in (env_file, env_local):
        if p.exists():
            for line in p.read_text(encoding="utf-8").splitlines():
                line = line.strip()
                if line and not line.startswith("#") and "=" in line:
                    k, v = line.split("=", 1)
                    tokens[k.strip()] = v.strip()
    admin_token = tokens.get("RST_ADMIN_TOKEN") or tokens.get("RST_API_TOKEN")
    if not admin_token:
        print("Error: No RST_ADMIN_TOKEN or RST_API_TOKEN found in .env", file=sys.stderr)
        sys.exit(1)
    return admin_token


def api_request(path: str, method: str = "GET", body: dict | None = None, port: int = 8000):
    token = get_credentials()
    url = f"http://127.0.0.1:{port}/api/{path.lstrip('/')}"
    data = json.dumps(body).encode("utf-8") if body is not None else None
    headers = {
        "Authorization": f"Bearer {token}",
        "Content-Type": "application/json",
        "User-Agent": "RST-CLI/1.0",
    }
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            content = resp.read().decode("utf-8")
            return json.loads(content) if content else {}
    except urllib.error.HTTPError as err:
        err_body = err.read().decode("utf-8", errors="replace")
        try:
            detail = json.loads(err_body).get("detail", err_body)
        except Exception:
            detail = err_body
        print(f"[HTTP {err.code}] {detail}", file=sys.stderr)
        sys.exit(1)
    except urllib.error.URLError as err:
        print(f"Connection Error: {err.reason} (Is the server running? Start with .\\start.bat)", file=sys.stderr)
        sys.exit(1)


def cmd_status(args):
    data = api_request("dashboard", port=args.port)
    machine = data.get("machine", {})
    print("=" * 60)
    print(f" MACHINE STATE   : {machine.get('state')} | Operation ID: {machine.get('operation_id') or 'None'}")
    print("=" * 60)
    print(" SENSORS:")
    for s in data.get("sensors", []):
        p = s.get("payload", {})
        fresh = "FRESH" if s.get("fresh") else "STALE"
        print(f"   - {s.get('payload', {}).get('source', s.get('source'))}: {p.get('value')} {p.get('unit')} [{fresh}] (age: {s.get('age_seconds')}s)")
    gps = data.get("gps")
    if gps:
        gp = gps.get("payload", {})
        print(f" GPS: lat={gp.get('latitude')}, lon={gp.get('longitude')}, speed={gp.get('speed')} km/h, sats={gp.get('satellites')}")
    outbox = data.get("outbox", {})
    print(f" OUTBOX: {outbox}")
    ocr_worker = data.get("ocr_worker", {})
    print(f" OCR WORKER: Restarts={ocr_worker.get('restart_count')} | Last Error={ocr_worker.get('last_error')}")
    print("=" * 60)


def cmd_fleet(args):
    data = api_request("fleet", port=args.port)
    items = data.get("items", [])
    if not items and args.include_self:
        hb = api_request("heartbeat", port=args.port)
        hb["online"] = True
        hb["age_seconds"] = 0.0
        items = [hb]
    print("=" * 100)
    print(f" FLEET HEALTH MONITOR ({len(items)} EdgeBox(es) reporting)")
    print("=" * 100)
    if not items:
        print(" No EdgeBox heartbeats received yet. Set RST_HEARTBEAT_ENDPOINT on each EdgeBox or pass --include-self.")
        print("=" * 100)
        return
    print(f" {'RST ID':<14} {'STATUS':<16} {'STATE':<18} {'UC30':<16} {'GPS':<10} {'OUTBOX':<10} {'DISK GB':<8} {'VER':<10}")
    print("-" * 100)
    for box in items:
        rst_id = box.get("rst_id", "?")
        online = "ONLINE" if box.get("online") else "OFFLINE"
        age = box.get("age_seconds")
        status_str = f"{online} ({age}s)" if age is not None else online
        state = (box.get("machine") or {}).get("state", "UNAVAILABLE")
        uc30_str = "N/A"
        for s in box.get("sensors", []):
            if "uc30" in str(s.get("source", "")):
                uc30_str = f"{s.get('value')}mm" if s.get("connected") else "DISCONN"
                break
        gps = box.get("gps") or {}
        gps_str = "OK" if gps.get("connected") else "DISCONN"
        pending = (box.get("outbox") or {}).get("PENDING", 0)
        disk_gb = round((box.get("disk_free_bytes") or 0) / (1024 ** 3), 1)
        ver = str(box.get("git_commit") or "unknown")[:8]
        print(f" {rst_id:<14} {status_str:<16} {state:<18} {uc30_str:<16} {gps_str:<10} {str(pending):<10} {disk_gb:<8} {ver:<10}")
        for err in (box.get("recent_errors") or [])[:2]:
            print(f"    -> [{err.get('level')}] {err.get('timestamp')}: {err.get('message')}")
    print("=" * 100)


def cmd_pick(args):
    res = api_request("simulation/pick", method="POST", port=args.port)
    print("[SUCCESS] Simulated PICK command issued. Lock=True, Load=20,000kg. Debouncing for 2s...")


def cmd_drop(args):
    res = api_request("simulation/drop", method="POST", port=args.port)
    print("[SUCCESS] Simulated DROP command issued. Lock=False, Load=0kg. Debouncing for 2s...")


def cmd_capture(args):
    req_id = str(uuid4())
    res = api_request("captures", method="POST", body={
        "request_id": req_id,
        "camera_id": args.camera,
        "fail_recognition": args.fail
    }, port=args.port)
    print(f"[SUCCESS] Capture requested! Job ID: {res.get('id')} | Status: {res.get('status')}")


def cmd_pause_gps(args):
    api_request("simulation/pause-gps", method="POST", port=args.port)
    print("[SUCCESS] GPS simulation paused.")


def cmd_resume_gps(args):
    api_request("simulation/resume-gps", method="POST", port=args.port)
    print("[SUCCESS] GPS simulation resumed.")


def cmd_pause_sensors(args):
    api_request("simulation/pause-sick", method="POST", port=args.port)
    print("[SUCCESS] SICK sensor simulation paused.")


def cmd_resume_sensors(args):
    api_request("simulation/resume-sick", method="POST", port=args.port)
    print("[SUCCESS] SICK sensor simulation resumed.")


def cmd_reconcile(args):
    res = api_request("operations/reconcile", method="POST", port=args.port)
    print(f"[SUCCESS] Reconciled: {res}")


def cmd_events(args):
    data = api_request(f"events?limit={args.limit}&kind={args.kind or ''}", port=args.port)
    print(f"Total events: {data.get('total')}")
    for item in data.get("items", []):
        ts = item.get("timestamp")
        kind = item.get("kind")
        src = item.get("payload", {}).get("source", "")
        details = item.get("payload")
        print(f"[{ts}] [{kind:10}] {src}: {json.dumps(details)}")


def cmd_operations(args):
    data = api_request(f"operations?limit={args.limit}", port=args.port)
    print("=" * 60)
    print(" OPERATIONS HISTORY:")
    for op in data:
        print(f" ID: {op.get('id')} | State: {op.get('state')} | Picked: {op.get('picked_at')} | Dropped: {op.get('dropped_at')}")
        details = op.get("details", {})
        if details.get("container_number"):
            print(f"   Container: {details.get('container_number')} (Confidence: {details.get('ocr_confidence')})")
    print("=" * 60)


def cmd_spreader_eval(args):
    from backend.services.camera import select_best_spreader_image
    cycle_dir = Path(args.cycle_dir)
    print(f"Evaluating raw images in: {cycle_dir / 'raw'}...")
    result = select_best_spreader_image(cycle_dir)
    report = result["report"]
    print(f"\nWinning Frame: {report.get('best_frame')} ({report.get('best_camera')}) | Quality Score: {report.get('best_quality_score')}")
    print(f"[OK] Best spreader image saved: {result['best_frame_path']}")
    print(f"[OK] Selection report: {result['report_path']}")


def cmd_yard_event(args):
    from backend.services.smartyard import (
        DEFAULT_YARDOPS_ENDPOINT,
        SmartYardClient,
        build_yard_event_payload,
    )

    images = []
    for idx, img_path in enumerate(args.image or [], start=1):
        images.append(
            {
                "imageType": "STACKER",
                "cameraId": f"CAM-SP-0{idx}",
                "image_path": img_path,
            }
        )

    payload = build_yard_event_payload(
        visit_id=args.visit_id,
        event_type=args.event_type,
        device_id=args.device_id,
        tier=args.tier,
        container_number=args.container,
        container_confidence=args.confidence,
        container_size=args.size,
        gps={
            "latitude": args.lat,
            "longitude": args.lon,
        },
        sensors=[
            {
                "sensorType": "ULTRASONIC",
                "sensorId": args.sensor_id,
                "distanceMm": args.distance_mm,
                "pitch": args.pitch,
                "roll": args.roll,
                "tiltAngle": args.tilt_angle,
                "value": args.distance_mm,
                "unit": "MM",
                "data": {},
            }
        ],
        images=images,
    )
    if args.dry_run:
        print(json.dumps(payload, indent=2))
        return

    settings = load_settings()
    endpoint = args.endpoint or settings.sync_endpoint or DEFAULT_YARDOPS_ENDPOINT
    token = args.token or settings.sync_token.get_secret_value()
    client = SmartYardClient(endpoint=endpoint, token=token)
    if args.event_id:
        print(f"PUT {endpoint.rstrip('/')}/{args.event_id} ...")
        res = client.put_yard_event(args.event_id, payload)
    else:
        print(f"POST {endpoint} ...")
        res = client.post_yard_event(payload)
    print(json.dumps(res, indent=2))


def main():
    parser = argparse.ArgumentParser(description="RST Platform Command-Line Interface")
    parser.add_argument("--port", type=int, default=8000, help="Port of the running API server (default: 8000)")
    subparsers = parser.add_subparsers(dest="command", required=True)

    # status
    p_status = subparsers.add_parser("status", help="Show current dashboard and machine status")
    p_status.set_defaults(func=cmd_status)

    # fleet
    p_fleet = subparsers.add_parser("fleet", help="Show health status of all EdgeBoxes reporting heartbeats")
    p_fleet.add_argument("--include-self", action="store_true", help="Include local instance if no remote fleet heartbeats exist")
    p_fleet.set_defaults(func=cmd_fleet)

    # pick
    p_pick = subparsers.add_parser("pick", help="Simulate container pick action")
    p_pick.set_defaults(func=cmd_pick)

    # drop
    p_drop = subparsers.add_parser("drop", help="Simulate container drop action")
    p_drop.set_defaults(func=cmd_drop)

    # capture
    p_cap = subparsers.add_parser("capture", help="Trigger an OCR image capture")
    p_cap.add_argument("--camera", default="SIM-CAMERA", help="Camera ID")
    p_cap.add_argument("--fail", action="store_true", help="Simulate OCR recognition failure")
    p_cap.set_defaults(func=cmd_capture)

    # pause/resume
    subparsers.add_parser("pause-gps", help="Pause GPS simulation").set_defaults(func=cmd_pause_gps)
    subparsers.add_parser("resume-gps", help="Resume GPS simulation").set_defaults(func=cmd_resume_gps)
    subparsers.add_parser("pause-sensors", help="Pause SICK sensor telemetry").set_defaults(func=cmd_pause_sensors)
    subparsers.add_parser("resume-sensors", help="Resume SICK sensor telemetry").set_defaults(func=cmd_resume_sensors)

    # reconcile
    subparsers.add_parser("reconcile", help="Reconcile an operation stuck in RECOVERY_REQUIRED").set_defaults(func=cmd_reconcile)

    # events
    p_events = subparsers.add_parser("events", help="List recent events")
    p_events.add_argument("--limit", type=int, default=10)
    p_events.add_argument("--kind", default="")
    p_events.set_defaults(func=cmd_events)

    # operations
    p_ops = subparsers.add_parser("operations", help="List operations history")
    p_ops.add_argument("--limit", type=int, default=10)
    p_ops.set_defaults(func=cmd_operations)

    # spreader-eval
    p_se = subparsers.add_parser("spreader-eval", help="Evaluate spreader cycle frames and select best image")
    p_se.add_argument("cycle_dir", help="Path to cycle directory containing raw/ folder")
    p_se.set_defaults(func=cmd_spreader_eval)

    # yard-event
    p_ye = subparsers.add_parser("yard-event", help="POST or PUT a Reach Stacker event to SmartYard YardOps API")
    p_ye.add_argument("--visit-id", default="VISIT-0003", help="visitId")
    p_ye.add_argument("--event-type", default="STACKER_DROP", choices=["STACKER_PICK", "STACKER_DROP"], help="eventType")
    p_ye.add_argument("--device-id", default="EDGE-STACKER-01", help="deviceId")
    p_ye.add_argument("--tier", default="2", help="Container stack tier (e.g. 1, 2, 3)")
    p_ye.add_argument("--container", default="PUNE1234567", help="containerNumber")
    p_ye.add_argument("--confidence", type=float, default=0.95, help="containerNumberConfidence")
    p_ye.add_argument("--size", default="40FT", help="Container size (e.g. 20FT, 40FT)")
    p_ye.add_argument("--lat", type=float, default=18.90292904, help="GPS latitude")
    p_ye.add_argument("--lon", type=float, default=73.04711128, help="GPS longitude")
    p_ye.add_argument("--distance-mm", type=int, default=2450, help="UC30 ultrasonic distanceMm")
    p_ye.add_argument("--sensor-id", default="US-01", help="sensorId")
    p_ye.add_argument("--pitch", type=float, default=0.0, help="Sensor pitch angle")
    p_ye.add_argument("--roll", type=float, default=0.0, help="Sensor roll angle")
    p_ye.add_argument("--tilt-angle", type=float, default=0.0, help="Sensor tiltAngle")
    p_ye.add_argument("--image", action="append", help="Path to image file (can be passed multiple times)")
    p_ye.add_argument("--event-id", default="", help="Existing eventId for PUT /YardOps/api/yard-events/{eventId}")
    p_ye.add_argument("--endpoint", default="", help="Override YardOps API URL")
    p_ye.add_argument("--token", default="", help="Optional Bearer token")
    p_ye.add_argument("--dry-run", action="store_true", help="Print formatted JSON payload without sending")
    p_ye.set_defaults(func=cmd_yard_event)

    args = parser.parse_args()
    args.func(args)


if __name__ == "__main__":
    main()
