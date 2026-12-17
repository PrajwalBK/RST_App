"""SmartYard YardOps API Client & Payload Builder.

Endpoints:
- POST https://api.smartyard.prosperinfotech.com/YardOps/api/yard-events
- PUT  https://api.smartyard.prosperinfotech.com/YardOps/api/yard-events/{eventId}
"""
from __future__ import annotations

import base64
import io
import logging
import math
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import httpx
from PIL import Image, ImageDraw, ImageFont
from sqlalchemy import select
from sqlalchemy.orm import Session

from backend.core.events import aware, utcnow
from backend.core.persistence import CaptureJob, Event, LatestObservation, Operation
from backend.services.ocr import _proof_quality_score

DEFAULT_YARDOPS_ENDPOINT = "https://api.smartyard.prosperinfotech.com/YardOps/api/yard-events"
DEFAULT_AUTH_URL = "https://api.smartyard.prosperinfotech.com/admin/api/auth/login"
logger = logging.getLogger("rst")


def format_iso_ms(dt: datetime | str | None = None) -> str:
    """Formats a UTC datetime as 'YYYY-MM-DDTHH:MM:SS.mmmZ'."""
    if dt is None:
        d = utcnow()
    elif isinstance(dt, str):
        if dt.endswith("Z"):
            return dt
        try:
            d = datetime.fromisoformat(dt.replace("Z", "+00:00"))
        except Exception:
            d = utcnow()
    else:
        d = aware(dt)
    return d.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"


def _load_annotation_font(size: int):
    for font_name in ("DejaVuSans-Bold.ttf", "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf", "arial.ttf"):
        try:
            return ImageFont.truetype(font_name, size)
        except Exception:
            continue
    return ImageFont.load_default()


def encode_image_data_uri(
    image_input: str | Path | bytes,
    quality: int = 85,
    *,
    bbox: list[float] | tuple[float, ...] | None = None,
    label: str | None = None,
    rotation_deg: int = 0,
) -> str:
    """Encodes an image into a JPEG data URI, optionally rotating 180° upright and annotating the verified box."""
    if isinstance(image_input, str) and image_input.startswith("data:image/"):
        return image_input
    if isinstance(image_input, (str, Path)):
        raw_bytes = Path(image_input).read_bytes()
    else:
        raw_bytes = bytes(image_input)

    # Convert PNG/RGB to JPEG for compact base64 payload matching 'data:image/jpeg;base64,...'
    with Image.open(io.BytesIO(raw_bytes)) as img:
        rgb = img.convert("RGB")
        w, h = rgb.size
        parsed_bbox = None
        if isinstance(bbox, (list, tuple)) and len(bbox) == 4:
            if all(isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v) for v in bbox):
                parsed_bbox = [float(v) for v in bbox]
        if isinstance(rotation_deg, (int, float)) and not isinstance(rotation_deg, bool) and int(rotation_deg) % 360 == 180:
            rgb = rgb.rotate(180)
            if parsed_bbox is not None:
                x1, y1, x2, y2 = parsed_bbox
                parsed_bbox = [w - x2, h - y2, w - x1, h - y1]
        if parsed_bbox is not None and w > 0 and h > 0:
            pad = max(6, int(min(w, h) * 0.008))
            bx1 = max(0, min(w - 1, int(round(min(parsed_bbox[0], parsed_bbox[2]))) - pad))
            by1 = max(0, min(h - 1, int(round(min(parsed_bbox[1], parsed_bbox[3]))) - pad))
            bx2 = max(0, min(w - 1, int(round(max(parsed_bbox[0], parsed_bbox[2]))) + pad))
            by2 = max(0, min(h - 1, int(round(max(parsed_bbox[1], parsed_bbox[3]))) + pad))
            if bx2 > bx1 and by2 > by1:
                draw = ImageDraw.Draw(rgb)
                stroke_w = max(3, int(min(w, h) * 0.004))
                draw.rectangle((bx1, by1, bx2, by2), outline=(16, 185, 129), width=stroke_w)
                if label:
                    font = _load_annotation_font(max(16, int(min(w, h) * 0.024)))
                    tx1, ty1, tx2, ty2 = draw.textbbox((0, 0), label, font=font)
                    tw = max(1, tx2 - tx1)
                    th = max(1, ty2 - ty1)
                    pad_x, pad_y = 8, 4
                    pill_w = tw + pad_x * 2
                    pill_h = th + pad_y * 2
                    px1 = max(0, min(w - pill_w, bx1))
                    py1 = by1 - pill_h - 4
                    if py1 < 0:
                        py1 = min(max(0, h - pill_h), by2 + 4)
                    draw.rectangle((px1, py1, px1 + pill_w, py1 + pill_h), fill=(6, 95, 70))
                    draw.text((px1 + pad_x - tx1, py1 + pad_y - ty1), label, fill=(255, 255, 255), font=font)
        buf = io.BytesIO()
        rgb.save(buf, format="JPEG", quality=quality)
        jpeg_bytes = buf.getvalue()

    b64 = base64.b64encode(jpeg_bytes).decode("ascii")
    return f"data:image/jpeg;base64,{b64}"


def build_yard_event_payload(
    *,
    visit_id: str,
    event_type: str = "STACKER_DROP",
    device_id: str = "EDGE-STACKER-01",
    captured_at: datetime | str | None = None,
    tier: str | int = "1",
    container_number: str | None = None,
    container_confidence: float | None = None,
    container_size: str = "20FT",
    event_status: str | None = None,
    event_timestamp: datetime | str | None = None,
    gps: dict[str, Any] | None = None,
    sensor: dict[str, Any] | None = None,
    sensors: list[dict[str, Any]] | None = None,
    images: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Builds the exact SmartYard YardOps POST/PUT JSON request body."""
    ts_str = format_iso_ms(captured_at)
    ev_ts_str = format_iso_ms(event_timestamp or captured_at)

    norm_type = (event_type or "STACKER_DROP").upper()
    if event_status is None:
        event_status = "PICK" if "PICK" in norm_type else "DROP"

    gps = gps or {}
    is_pick = event_status.upper() == "PICK"
    is_drop = event_status.upper() == "DROP"

    raw_sensors = list(sensors) if sensors is not None else ([sensor] if sensor is not None else [{}])
    formatted_sensors = []
    for s in raw_sensors:
        s = s or {}
        dist_mm = int(round(float(s.get("distanceMm", s.get("DistanceMm", s.get("distance_mm", 0))) or 0)))
        val = s.get("value", dist_mm)
        if isinstance(val, (int, float)):
            val = int(round(val)) if float(val).is_integer() else round(float(val), 4)
        formatted_sensors.append(
            {
                "sensorType": str(s.get("sensorType", s.get("SensorType", "ULTRASONIC"))),
                "sensorId": str(s.get("sensorId", s.get("SensorId", "US-01"))),
                "distanceMm": dist_mm,
                "pickupDetected": bool(s.get("pickupDetected", s.get("PickupDetected", is_pick))),
                "dropDetected": bool(s.get("dropDetected", s.get("DropDetected", is_drop))),
                "timestamp": format_iso_ms(s.get("timestamp") or s.get("Timestamp") or ts_str),
                "pitch": round(float(s.get("pitch", 0.0) or 0.0), 4),
                "roll": round(float(s.get("roll", 0.0) or 0.0), 4),
                "tiltAngle": round(float(s.get("tiltAngle", s.get("tilt_angle", 0.0)) or 0.0), 4),
                "value": val,
                "unit": str(s.get("unit", "MM")).upper(),
                "data": dict(s.get("data")) if isinstance(s.get("data"), dict) else {},
            }
        )

    formatted_images = []
    for idx, img in enumerate(images or [], start=1):
        img_data = img.get("image") or img.get("image_path")
        if img_data and not str(img_data).startswith("data:image/"):
            p = Path(str(img_data))
            if p.is_file():
                try:
                    img_data = encode_image_data_uri(p)
                except Exception:
                    img_data = ""
        formatted_images.append(
            {
                "imageType": img.get("imageType", "STACKER"),
                "cameraId": img.get("cameraId") or f"CAM-SP-0{idx}",
                "capturedAt": format_iso_ms(img.get("capturedAt") or ts_str),
                "image": img_data or "",
            }
        )

    normalized_container = (str(container_number).strip() if container_number else "") or "UNKNOWN"

    raw_tier = str(tier or "G").strip().upper()
    if raw_tier in ("G", "1", "2", "3"):
        normalized_tier = raw_tier
    elif raw_tier.isdigit() and int(raw_tier) >= 4:
        normalized_tier = "3"
    else:
        normalized_tier = "G"

    return {
        "visitId": str(visit_id),
        "eventType": norm_type,
        "deviceId": str(device_id),
        "capturedAt": ts_str,
        "tier": normalized_tier,
        "container": {
            "containerNumber": normalized_container,
            "containerNumberConfidence": round(float(container_confidence or 0.0), 4),
            "size": str(container_size or "20FT"),
        },
        "event": {
            "eventStatus": event_status.upper(),
            "eventTimestamp": ev_ts_str,
        },
        "gps": {
            "latitude": float(gps.get("latitude", gps.get("Latitude", 0.0)) or 0.0),
            "longitude": float(gps.get("longitude", gps.get("Longitude", 0.0)) or 0.0),
        },
        "sensors": formatted_sensors,
        "images": formatted_images,
    }


def build_payload_from_session(
    session: Session,
    event_row: Event,
    data_dir: Path,
    device_id: str = "EDGE-STACKER-01",
    sensor_id: str = "US-STACKER-01",
) -> tuple[dict[str, Any], str | None]:
    """Assembles a SmartYard YardOps payload from database state (`Event`, `Operation`, `Gps`, `Sensor`, `CaptureJob`).
    Returns `(payload_dict, existing_yard_event_id)`.
    """
    payload_data = event_row.payload or {}
    op_id = payload_data.get("operation_id")
    operation = session.get(Operation, op_id) if op_id else None
    op_details = dict(operation.details) if operation and operation.details else {}

    existing_yard_event_id = op_details.get("yard_event_id")

    # Determine EventType and EventStatus
    state_str = str(payload_data.get("state") or (operation.state if operation else "CONTAINER_DROPPED")).upper()
    if "PICK" in state_str:
        event_type = "STACKER_PICK"
        event_status = "PICK"
    else:
        event_type = "STACKER_DROP"
        event_status = "DROP"

    visit_id = op_details.get("visit_id") or (op_id[:12] if op_id else event_row.id[:12])
    raw_container = op_details.get("container_number") or payload_data.get("container_number")
    container_num = (str(raw_container).strip() if raw_container else "") or "UNKNOWN"
    container_conf = op_details.get("ocr_confidence") or payload_data.get("confidence") or 0.0
    container_size = op_details.get("container_size") or payload_data.get("size") or "20FT"

    # Prefer the exact GPS recorded at PICK / DROP on the Operation, falling back to latest observation
    gps_event = session.scalars(
        select(Event)
        .join(LatestObservation, LatestObservation.event_id == Event.id)
        .where(LatestObservation.rst_id == event_row.rst_id, LatestObservation.kind == "gps")
        .order_by(Event.source_time.desc())
        .limit(1)
    ).first()
    gps_dict = None
    for candidate_gps in (
        op_details.get("drop_location") if event_status == "DROP" else op_details.get("pick_location"),
        payload_data.get("location"),
        op_details.get("pick_location"),
        gps_event.payload if gps_event else None,
    ):
        if isinstance(candidate_gps, dict) and candidate_gps.get("latitude") is not None and candidate_gps.get("longitude") is not None:
            gps_dict = candidate_gps
            break
    if gps_dict is None:
        for historic_gps in session.scalars(
            select(Event)
            .where(Event.rst_id == event_row.rst_id, Event.kind == "gps")
            .order_by(Event.source_time.desc())
            .limit(10)
        ):
            hp = historic_gps.payload or {}
            if hp.get("latitude") is not None and hp.get("longitude") is not None:
                gps_dict = hp
                break
    gps_dict = gps_dict or {}

    # Prefer the exact UC30 distance recorded at PICK / DROP on the Operation/transition,
    # falling back to LatestObservation only when transition evidence is absent.
    uc30_event = session.scalars(
        select(Event)
        .join(LatestObservation, LatestObservation.event_id == Event.id)
        .where(
            LatestObservation.rst_id == event_row.rst_id,
            LatestObservation.kind == "sensor",
            LatestObservation.source.in_(["uc30", "sim-uc30"]),
        )
        .order_by(Event.source_time.desc())
        .limit(1)
    ).first()
    ev_evidence = payload_data.get("evidence") or {}
    op_ev = (op_details.get("drop_evidence") if event_status == "DROP" else op_details.get("pick_evidence")) or {}
    dist_val = ev_evidence.get("distance_mm")
    sensor_ts = event_row.source_time
    if dist_val is None:
        dist_val = op_ev.get("distance_mm")
    if dist_val is None and uc30_event and uc30_event.payload:
        dist_val = uc30_event.payload.get("value")
        if dist_val is not None:
            sensor_ts = uc30_event.source_time
    if dist_val is None:
        for historic_uc30 in session.scalars(
            select(Event)
            .where(Event.rst_id == event_row.rst_id, Event.kind == "sensor")
            .order_by(Event.source_time.desc())
            .limit(15)
        ):
            sp = historic_uc30.payload or {}
            if sp.get("source") in ("uc30", "sim-uc30") and sp.get("value") is not None:
                dist_val = sp["value"]
                sensor_ts = historic_uc30.source_time
                break
    dist_mm = int(round(float(dist_val))) if dist_val is not None else 0

    # Gather images for this operation or event
    images_list = []
    if payload_data.get("image_path"):
        img_path = (data_dir / payload_data["image_path"]).resolve()
        if img_path.is_file():
            try:
                ev_rot = int(payload_data.get("rotation_deg") or 0)
                encoded = encode_image_data_uri(img_path, rotation_deg=ev_rot)
                images_list.append(
                    {
                        "imageType": "STACKER",
                        "cameraId": payload_data.get("camera_id", "CAM-SP-01"),
                        "capturedAt": event_row.source_time,
                        "image": encoded,
                    }
                )
            except Exception as exc:
                logger.warning("[SYNC] Skipping unreadable image %s: %s", img_path.name, type(exc).__name__)
    elif op_id:
        job_ids = session.scalars(select(CaptureJob.id).where(CaptureJob.operation_id == op_id)).all()
        by_id: dict[str, Event] = {}
        if job_ids:
            for ev in session.scalars(
                select(Event).where(Event.id.in_(job_ids), Event.kind == "ocr")
            ).all():
                by_id[ev.id] = ev
        for ev in session.scalars(
            select(Event)
            .where(Event.rst_id == event_row.rst_id, Event.kind == "ocr")
            .order_by(Event.source_time.desc())
            .limit(60)
        ).all():
            if (ev.payload or {}).get("operation_id") == op_id:
                by_id.setdefault(ev.id, ev)

        phase_bucket = "drop" if event_status == "DROP" else "pick"
        phase_proofs = op_details.get("phase_proof_events") or {}
        phase_entry = phase_proofs.get(phase_bucket) if isinstance(phase_proofs, dict) else None
        winning_eid = (
            phase_entry.get("event_id")
            if isinstance(phase_entry, dict) and phase_entry.get("container_number") == container_num
            else None
        ) or op_details.get("ocr_event_id")

        candidates = []
        for ev in by_id.values():
            ep = ev.payload or {}
            if not ep.get("image_path"):
                continue
            ev_num = ep.get("container_number")
            if container_num != "UNKNOWN" and ev_num and ev_num != container_num:
                continue
            candidates.append(ev)

        candidates.sort(
            key=lambda ev: (
                0 if ev.id == winning_eid else 1,
                0 if (container_num != "UNKNOWN" and (ev.payload or {}).get("container_number") == container_num) else 1,
                0 if ((str((ev.payload or {}).get("phase") or "").lower() == "drop") == (phase_bucket == "drop")) else 1,
                -_proof_quality_score(
                    (ev.payload or {}).get("confidence"),
                    (ev.payload or {}).get("text_height_px"),
                    (ev.payload or {}).get("center_score"),
                    (ev.payload or {}).get("capture_distance_mm"),
                ),
                -aware(ev.source_time).timestamp(),
            )
        )

        seen_cams = set()
        primary_batch = None
        primary_ts = None
        for ev in candidates:
            ep = ev.payload or {}
            cam_id = ep.get("camera_id") or f"CAM-SP-0{len(images_list)+1}"
            if cam_id in seen_cams:
                continue
            ev_ts = aware(ev.source_time)
            if seen_cams:
                # All 4 proof images (top-left, top-right, boom-left, boom-right) must come from the exact same
                # trigger instant (<= 0.5s apart; cameras triggered together share timestamps within ~1ms).
                same_batch = bool(primary_batch and ep.get("batch_id") == primary_batch)
                exact_same_moment = primary_ts is not None and abs((ev_ts - primary_ts).total_seconds()) <= 0.5
                if not (same_batch and exact_same_moment):
                    continue
            img_path = (data_dir / ep["image_path"]).resolve()
            if img_path.is_file():
                try:
                    ev_rot = int(ep.get("rotation_deg") or 0)
                    encoded = encode_image_data_uri(img_path, rotation_deg=ev_rot)
                    seen_cams.add(cam_id)
                    if primary_ts is None:
                        primary_ts = ev_ts
                        primary_batch = ep.get("batch_id")
                    images_list.append(
                        {
                            "imageType": "STACKER",
                            "cameraId": cam_id,
                            "capturedAt": ev.source_time,
                            "image": encoded,
                        }
                    )
                    if len(images_list) >= 4:
                        break
                except Exception as exc:
                    logger.warning("[SYNC] Skipping unreadable image %s: %s", img_path.name, type(exc).__name__)

    raw_physical_tier = str(payload_data.get("tier") or op_details.get("tier") or "1").strip().upper()
    if raw_physical_tier == "G":
        tier = "G"
    elif raw_physical_tier.isdigit():
        # Map 1-indexed physical stack level (1=Ground, 2=2nd, 3=3rd, 4+=4th) to SmartYard ("G", "1", "2", "3").
        level = int(raw_physical_tier)
        tier = "G" if level <= 1 else str(min(3, level - 1))
    else:
        tier = "G"
    sensor_payload = uc30_event.payload if uc30_event and uc30_event.payload else {}
    inclin_event = session.scalars(
        select(Event)
        .join(LatestObservation, LatestObservation.event_id == Event.id)
        .where(
            LatestObservation.rst_id == event_row.rst_id,
            LatestObservation.kind == "sensor",
            LatestObservation.source == "inclinometer",
        )
        .order_by(Event.source_time.desc())
        .limit(1)
    ).first()
    inclin_payload = inclin_event.payload if inclin_event and inclin_event.payload and inclin_event.payload.get("connected") else {}
    pitch_val = payload_data.get("pitch", op_details.get("pitch", inclin_payload.get("pitch", sensor_payload.get("pitch", 0.0))))
    roll_val = payload_data.get("roll", op_details.get("roll", inclin_payload.get("roll", sensor_payload.get("roll", 0.0))))
    tilt_val = payload_data.get("tilt_angle", op_details.get("tilt_angle", inclin_payload.get("tilt_angle", sensor_payload.get("tilt_angle", 0.0))))
    yard_payload = build_yard_event_payload(
        visit_id=visit_id,
        event_type=event_type,
        device_id=device_id if device_id else event_row.rst_id,
        captured_at=event_row.source_time,
        tier=tier,
        container_number=container_num,
        container_confidence=container_conf,
        container_size=container_size,
        event_status=event_status,
        event_timestamp=event_row.source_time,
        gps=gps_dict,
        sensors=[
            {
                "sensorType": "ULTRASONIC",
                "sensorId": sensor_id,
                "distanceMm": dist_mm,
                "pickupDetected": event_status == "PICK",
                "dropDetected": event_status == "DROP",
                "timestamp": sensor_ts,
                "pitch": pitch_val,
                "roll": roll_val,
                "tiltAngle": tilt_val,
                "value": dist_mm,
                "unit": "MM",
                "data": {},
            }
        ],
        images=images_list,
    )
    return yard_payload, existing_yard_event_id


class SmartYardClient:
    """HTTP client for SmartYard YardOps POST and PUT endpoints with automatic JWT login/refresh."""

    def __init__(
        self,
        endpoint: str = DEFAULT_YARDOPS_ENDPOINT,
        token: str = "",
        timeout: float = 20.0,
        transport: Any = None,
        username: str = "",
        password: str = "",
        auth_url: str = "",
    ):
        self.endpoint = endpoint.rstrip("/")
        self.token = token or ""
        self.timeout = timeout
        self.transport = transport
        self.username = username or ""
        self.password = password or ""
        self.auth_url = (auth_url or DEFAULT_AUTH_URL).rstrip("/")
        self._expires_at: datetime | None = None

    def login(self) -> str:
        """Authenticates with SmartYard Admin API and caches the short-lived Bearer JWT."""
        with httpx.Client(timeout=self.timeout, transport=self.transport, follow_redirects=False) as client:
            response = client.post(
                self.auth_url,
                json={"UserName": self.username, "Password": self.password},
                headers={"Content-Type": "application/json", "Accept": "application/json"},
            )
            response.raise_for_status()
            data = response.json() if response.content else {}
        inner = data.get("data") or data.get("result") or data if isinstance(data, dict) else {}
        token = (
            inner.get("accessToken")
            or inner.get("token")
            or inner.get("jwt")
            or inner.get("access_token")
            or ""
        ) if isinstance(inner, dict) else ""
        if not token:
            raise ValueError("SmartYard login response missing accessToken")
        self.token = str(token)
        exp_raw = inner.get("expiresAt") if isinstance(inner, dict) else None
        parsed_exp = None
        if isinstance(exp_raw, str) and exp_raw:
            try:
                parsed_exp = aware(datetime.fromisoformat(exp_raw.replace("Z", "+00:00")))
            except Exception:
                parsed_exp = None
        self._expires_at = parsed_exp or (utcnow() + timedelta(minutes=50))
        logger.info("[SYNC] SmartYard auth token refreshed (expiresAt=%s)", self._expires_at.isoformat())
        return self.token

    def _ensure_token(self) -> None:
        if not (self.username and self.password):
            return
        if not self.token:
            self.login()
            return
        if self._expires_at and utcnow() >= self._expires_at - timedelta(seconds=90):
            self.login()

    def _headers(self, idempotency_key: str | None = None) -> dict[str, str]:
        headers = {"Content-Type": "application/json", "Accept": "application/json"}
        if self.token:
            headers["Authorization"] = f"Bearer {self.token}"
        if idempotency_key:
            headers["Idempotency-Key"] = idempotency_key
        return headers

    def _send(self, method: str, url: str, payload: dict[str, Any], idempotency_key: str | None = None) -> dict[str, Any]:
        self._ensure_token()
        with httpx.Client(timeout=self.timeout, transport=self.transport, follow_redirects=False) as client:
            response = client.request(method, url, json=payload, headers=self._headers(idempotency_key))
            if response.status_code == 401 and self.username and self.password:
                self.login()
                response = client.request(method, url, json=payload, headers=self._headers(idempotency_key))
            response.raise_for_status()
            body = response.json() if response.content else {}
            return body if isinstance(body, dict) else {"raw": body}

    def post_yard_event(self, payload: dict[str, Any], idempotency_key: str | None = None) -> dict[str, Any]:
        """POST /YardOps/api/yard-events"""
        return self._send("POST", self.endpoint, payload, idempotency_key=idempotency_key)

    def put_yard_event(self, event_id: str, payload: dict[str, Any], idempotency_key: str | None = None) -> dict[str, Any]:
        """PUT /YardOps/api/yard-events/{eventId}"""
        return self._send("PUT", f"{self.endpoint}/{event_id}", payload, idempotency_key=idempotency_key)
