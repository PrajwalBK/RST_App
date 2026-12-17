from __future__ import annotations
import hashlib
import io
import logging
import os
import shutil
import json
import math
import threading
from concurrent.futures import ThreadPoolExecutor
import time
from pathlib import Path
from typing import Protocol
from uuid import UUID
from PIL import Image, ImageDraw
from sqlalchemy import select, update
from sqlalchemy.orm import Session
from backend.core.events import record, utcnow, aware
from backend.core.persistence import CaptureJob, Event, LatestObservation, Operation
from backend.schemas import Observation
from backend.services.watchdog import WorkerBoundary
from backend.services.camera import (
    capture_rtsp,
    select_best_spreader_image,
    task_directory,
    write_metadata,
)
from backend.services.yolo_ocr import STANDARD_BIC_PREFIXES, YoloContainerOCR


class CameraAdapter(Protocol):
    def capture(self) -> bytes: ...


class InferenceAdapter(Protocol):
    def recognize(self, image: bytes) -> tuple[str | None, float]: ...


def valid_container(value):
    if len(value) != 11 or not value[:3].isalpha() or value[3] not in 'UJZ' or not value[4:].isdigit() or not value.isupper():
        return False
    numbers = [n for n in range(10, 39) if n % 11]
    mapping = dict(zip('ABCDEFGHIJKLMNOPQRSTUVWXYZ', numbers))
    total = sum((int(char) if char.isdigit() else mapping[char]) * 2 ** i for i, char in enumerate(value[:10]))
    return (total % 11) % 10 == int(value[-1])


def simulate_capture(path):
    target = Path(path)
    if target.exists():
        return  # Stable request ID reuses original capture after crash.
    image = Image.new('RGB', (960, 540), '#244d58')
    draw = ImageDraw.Draw(image)
    for x in range(40, 940, 50):
        draw.line((x, 80, x, 450), fill='#3b6873', width=5)
    draw.rectangle((45, 200, 620, 300), fill='#f4f1e6')
    draw.text((65, 230), 'CSQU 305438 3', fill='#162e36', font_size=52)
    draw.text((45, 485), 'SIMULATED CAPTURE - NO PHYSICAL CAMERA', fill='white', font_size=25)
    target.parent.mkdir(parents=True, exist_ok=True)
    temp = target.with_suffix('.partial')
    with temp.open('wb') as stream:
        image.save(stream, format='PNG')
        stream.flush()
        os.fsync(stream.fileno())
    os.replace(temp, target)
    if os.name != 'nt':
        directory = os.open(target.parent, os.O_DIRECTORY)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)


def simulate_inference(path, fail):
    with Image.open(path) as image:
        image.verify()
    if fail:
        return None, 0.0
    return 'CSQU3054383', 0.98


class OCRService:
    def __init__(self, engine, settings, inference_adapter=None):
        self.engine, self.settings = engine, settings
        self.inference_adapter = inference_adapter
        self._yolo_adapter = None
        self._locks_guard = threading.Lock()
        self._job_locks: dict[str, threading.Lock] = {}
        self.worker = WorkerBoundary(timeout=10)
        for state in ('pending', 'processed'):
            (settings.data_dir / 'ocr_images' / 'snapshots' / state).mkdir(parents=True, exist_ok=True)

    def _job_lock(self, job_id: str) -> threading.Lock:
        with self._locks_guard:
            lock = self._job_locks.get(job_id)
            if lock is None:
                if len(self._job_locks) > 512:
                    self._job_locks = {k: v for k, v in self._job_locks.items() if v.locked()}
                lock = threading.Lock()
                self._job_locks[job_id] = lock
            return lock

    def _get_live_adapter(self):
        if self.inference_adapter is not None:
            return self.inference_adapter
        if self._yolo_adapter is None:
            models_dir = getattr(self.settings, 'ocr_models_dir', Path('models'))
            self._yolo_adapter = YoloContainerOCR(models_dir=models_dir)
        return self._yolo_adapter

    def warmup(self):
        if getattr(self.settings, 'ocr_engine_enabled', False):
            adapter = self._get_live_adapter()
            if hasattr(adapter, 'warmup'):
                adapter.warmup()

    def _latest_uc30_distance_mm(self) -> float | None:
        try:
            with Session(self.engine) as session:
                row = session.scalars(
                    select(Event)
                    .join(LatestObservation, LatestObservation.event_id == Event.id)
                    .where(
                        LatestObservation.rst_id == self.settings.rst_id,
                        LatestObservation.kind == 'sensor',
                        LatestObservation.source.in_(['uc30', 'sim-uc30']),
                    )
                    .order_by(Event.source_time.desc())
                    .limit(1)
                ).first()
                val = row.payload.get('value') if row and row.payload else None
                return float(val) if isinstance(val, (int, float)) else None
        except Exception:
            return None

    def recover(self):
        with Session(self.engine) as session, session.begin():
            for job in session.scalars(select(CaptureJob).where(CaptureJob.status.in_(['IN_PROGRESS', 'WAITING_FOR_OCR']))):
                job.status = 'PENDING'
                job.error = None

    def pre_capture_pending(self):
        """Immediately grabs RTSP frames from the hot in-memory stream buffer for newly queued PENDING jobs.

        Decouples the ~40ms frame grab from the ~3s GPU OCR pass so shots 2, 3, and 4 of an approach burst
        are frozen on disk at their true UC30 heights (2350 / 2000 / 1650 / 1350 mm) instead of waiting
        behind Shot 1's OCR inference until the spreader is already at 350 mm.
        """
        if self.settings.camera_mode != 'rtsp' or shutil.which(self.settings.ffmpeg_executable):
            return
        try:
            if shutil.disk_usage(self.settings.data_dir).free < self.settings.minimum_free_bytes:
                return
        except Exception:
            return
        with Session(self.engine) as session:
            pending_jobs = [
                (j.id, j.camera_id, j.operation_id, aware(j.created_at), j.phase, j.batch_id)
                for j in session.scalars(
                    select(CaptureJob)
                    .where(CaptureJob.status == 'PENDING')
                    .order_by(CaptureJob.created_at)
                    .limit(16)
                )
            ]
        if not pending_jobs:
            return
        dist_mm = self._latest_uc30_distance_mm()

        def _grab_one(item):
            job_id, camera, operation_id, created, phase, batch_id = item
            if camera not in self.settings.camera_urls:
                return
            pending_dir = task_directory(self.settings.data_dir, job_id)
            processed_dir = task_directory(self.settings.data_dir, job_id, 'processed')
            job_lock = self._job_lock(job_id)
            if not job_lock.acquire(blocking=False):
                return
            try:
                snap_path = (processed_dir if processed_dir.exists() else pending_dir) / 'snapshot.png'
                if snap_path.exists():
                    return
                url = self.settings.camera_urls[camera].get_secret_value()
                capture_rtsp(snap_path, url, self.settings.ffmpeg_executable, timeout=1.0, wait_seconds=0.12)
                write_metadata(
                    snap_path.parent,
                    {
                        'task_id': job_id,
                        'camera_id': camera,
                        'operation_id': operation_id,
                        'requested_at': created.isoformat(),
                        'status': 'PRE_CAPTURED',
                        'simulated': False,
                        'capture_saved_at': utcnow().isoformat(),
                        'capture_distance_mm': dist_mm,
                        'phase': phase,
                        'batch_id': batch_id,
                    },
                )
            except Exception:
                # Non-blocking pre-grab: if a stream is offline or between keyframes, OCRService.step() will handle it.
                return
            finally:
                job_lock.release()

        # Grab all cameras of the same trigger instant in parallel so all 4 proof images share the exact same second.
        if len(pending_jobs) == 1:
            _grab_one(pending_jobs[0])
        else:
            with ThreadPoolExecutor(max_workers=min(4, len(pending_jobs))) as pool:
                list(pool.map(_grab_one, pending_jobs[:4]))
            if len(pending_jobs) > 4:
                with ThreadPoolExecutor(max_workers=min(4, len(pending_jobs) - 4)) as pool:
                    list(pool.map(_grab_one, pending_jobs[4:]))

    def batch(self):
        # Different cameras capture concurrently; never race two jobs on one stream.
        # Process spreader cameras (top-left, top-right) before boom fallback cameras (boom-right, boom-left).
        with Session(self.engine) as session:
            selected = {}
            for job in session.scalars(select(CaptureJob).where(CaptureJob.status == 'PENDING')
                    .order_by(CaptureJob.created_at).limit(100)):
                selected.setdefault(job.camera_id, job.id)
        ordered = [
            job_id for _, job_id in sorted(
                selected.items(),
                key=lambda item: (
                    0 if str(item[0]).lower() == 'top-left'
                    else (1 if str(item[0]).lower() == 'top-right'
                          else (2 if str(item[0]).lower() == 'boom-right'
                                else (3 if str(item[0]).lower().startswith('boom-') else 1))),
                    str(item[0]).lower(),
                ),
            )
        ]
        with ThreadPoolExecutor(max_workers=4) as pool:
            futures = [pool.submit(self.step, job_id) for job_id in ordered[:4]]
            for future in futures:
                future.result()

    def step(self, requested_id=None):
        with Session(self.engine) as session, session.begin():
            query = select(CaptureJob).where(CaptureJob.status == 'PENDING')
            if requested_id:
                query = query.where(CaptureJob.id == requested_id)
            job = session.scalars(query.order_by(CaptureJob.created_at).limit(1)).first()
            if job is None:
                return
            claimed = session.execute(update(CaptureJob).where(CaptureJob.id == job.id, CaptureJob.status == 'PENDING')
                .values(status='IN_PROGRESS'))
            if claimed.rowcount != 1:
                return
            job.attempts += 1
            job_id, fail, camera, operation_id, created = job.id, job.fail_recognition, job.camera_id, job.operation_id, aware(job.created_at)
            mode, phase, batch_id = job.capture_mode or self.settings.camera_mode, job.phase, job.batch_id
        pending = task_directory(self.settings.data_dir, job_id)
        processed = task_directory(self.settings.data_dir, job_id, 'processed')
        path = (processed if processed.exists() else pending) / 'snapshot.png'
        started = time.monotonic()
        logger = logging.getLogger('rst')
        logger.info(f"[OCR] Processing capture job {job_id[:8]}... on camera {camera}")
        try:
            if mode != self.settings.camera_mode:
                raise RuntimeError('Capture mode changed; do not mix real and simulated jobs')
            if phase in {'approach', 'pick', 'drop'} and not path.exists() and (utcnow() - created).total_seconds() > 8:
                with Session(self.engine) as session, session.begin():
                    job = session.get(CaptureJob, job_id)
                    job.status, job.error = 'FAILED_REQUIRES_ATTENTION', 'CaptureWindowExpired'
                return
            if not path.exists() and shutil.disk_usage(self.settings.data_dir).free < self.settings.minimum_free_bytes:
                raise OSError('Low disk space; existing snapshots retained')
            if mode == 'rtsp':
                with self._job_lock(job_id):
                    path = (processed if processed.exists() else pending) / 'snapshot.png'
                    existing_meta = {}
                    meta_file = path.parent / 'task.json'
                    if path.exists() and meta_file.is_file():
                        try:
                            existing_meta = json.loads(meta_file.read_text(encoding='utf-8'))
                        except Exception:
                            existing_meta = {}
                    if not path.exists():
                        write_metadata(path.parent, {'task_id': job_id, 'camera_id': camera,
                            'operation_id': operation_id, 'requested_at': created.isoformat(),
                            'phase': phase, 'batch_id': batch_id,
                            'status': 'CAPTURING', 'simulated': False})
                    url = self.settings.camera_urls[camera].get_secret_value()
                    capture_rtsp(path, url, self.settings.ffmpeg_executable, self.settings.camera_timeout_seconds)
                    capture_distance_mm = existing_meta.get('capture_distance_mm')
                    if capture_distance_mm is None:
                        capture_distance_mm = self._latest_uc30_distance_mm()
                    capture_saved_at = existing_meta.get('capture_saved_at') or utcnow().isoformat()
                    checksum = hashlib.sha256(path.read_bytes()).hexdigest()
                    write_metadata(path.parent, {'task_id': job_id, 'camera_id': camera,
                        'operation_id': operation_id, 'requested_at': created.isoformat(),
                        'status': 'WAITING_FOR_OCR', 'simulated': False,
                        'capture_saved_at': capture_saved_at, 'capture_distance_mm': capture_distance_mm,
                        'phase': phase, 'batch_id': batch_id,
                        'checksum': checksum,
                        'reason': 'Real OCR inference adapter is not configured'})
                with Session(self.engine) as session, session.begin():
                    job = session.get(CaptureJob, job_id)
                    job.status, job.error = 'WAITING_FOR_OCR', None
                if self.inference_adapter is not None or getattr(self.settings, 'ocr_engine_enabled', False):
                    # Primary/fallback rule: top-left & top-right (spreader) always run OCR first.
                    # boom-right & boom-left only run OCR when the spreader cameras finish as UNKNOWN;
                    # if a spreader camera already recognized the container, boom frames are saved as proof only.
                    if str(camera or '').lower().startswith('boom-'):
                        skip_boom_ocr = False
                        wait_for_spreader = False
                        with Session(self.engine) as session:
                            latest_op = session.get(Operation, operation_id) if operation_id else None
                            if latest_op and (latest_op.details or {}).get('container_number'):
                                skip_boom_ocr = True
                            elif batch_id:
                                batch_rows = list(session.scalars(
                                    select(CaptureJob).where(CaptureJob.batch_id == batch_id)
                                ))
                                spreader_jobs = [
                                    r for r in batch_rows
                                    if not str(r.camera_id or '').lower().startswith('boom-')
                                ]
                                spreader_active = any(
                                    r.status in ('PENDING', 'IN_PROGRESS', 'WAITING_FOR_OCR')
                                    for r in spreader_jobs
                                )
                                if spreader_active and (utcnow() - created).total_seconds() < 15.0:
                                    wait_for_spreader = True
                                elif not skip_boom_ocr:
                                    # Also check if any event in this batch already recognized a container number
                                    # (handles pre-PICK approach batches before operation_id is linked).
                                    for r in spreader_jobs:
                                        if r.status == 'COMPLETE':
                                            ev = session.get(Event, r.id)
                                            if ev and (ev.payload or {}).get('status') == 'RECOGNIZED' and (ev.payload or {}).get('container_number'):
                                                skip_boom_ocr = True
                                                break
                        if wait_for_spreader:
                            with Session(self.engine) as session, session.begin():
                                jrow = session.get(CaptureJob, job_id)
                                if jrow is not None:
                                    jrow.status, jrow.error = 'PENDING', None
                                    jrow.attempts = max(0, (jrow.attempts or 1) - 1)
                            return
                        if skip_boom_ocr:
                            logger.info(f"[OCR] Proof-only boom frame {job_id[:8]}... ({camera}) — spreader already recognized container")
                            self.accept_result(job_id, {
                                'checksum': checksum,
                                'container_number': None,
                                'confidence': 0.0,
                                'text_height_px': None,
                                'bbox': None,
                                'rotation_deg': 0,
                                'center_score': None,
                            })
                            return
                        logger.info(f"[OCR] Spreader returned UNKNOWN — running boom fallback OCR on {job_id[:8]}... ({camera})")

                    adapter = self._get_live_adapter()
                    text_height = None
                    bbox = None
                    rotation_deg = 0
                    center_score = None
                    if hasattr(adapter, 'recognize_with_details'):
                        details = adapter.recognize_with_details(path)
                        number, confidence = details.get('container_number'), details.get('confidence') or 0.0
                        text_height = details.get('text_height_px')
                        bbox = details.get('bbox')
                        rotation_deg = details.get('rotation_deg', 0)
                        center_score = details.get('center_score')
                    else:
                        number, confidence = adapter.recognize(path)
                    self.accept_result(job_id, {
                        'checksum': checksum,
                        'container_number': number,
                        'confidence': float(confidence or 0.0),
                        'text_height_px': text_height,
                        'bbox': bbox,
                        'rotation_deg': rotation_deg,
                        'center_score': center_score,
                    })
                return
            self.worker.call(simulate_capture, str(path))
            number, confidence = self.worker.call(simulate_inference, str(path), fail)
            checksum = hashlib.sha256(path.read_bytes()).hexdigest()
            status = 'RECOGNIZED' if number and valid_container(number) else 'REVIEW_REQUIRED'
            write_metadata(path.parent, {'task_id': job_id, 'camera_id': camera,
                'operation_id': operation_id, 'requested_at': created.isoformat(),
                'phase': phase, 'batch_id': batch_id,
                'status': status, 'simulated': True, 'container_number': number,
                'confidence': confidence, 'checksum': checksum})
            if path.parent == pending:
                processed.parent.mkdir(parents=True, exist_ok=True)
                os.replace(pending, processed)
                path = processed / 'snapshot.png'
            relative = path.relative_to(self.settings.data_dir).as_posix()
            with Session(self.engine) as session, session.begin():
                job = session.get(CaptureJob, job_id)
                operation_id = job.operation_id  # May have been associated during capture/inference.
                status = 'RECOGNIZED' if number and valid_container(number) else 'REVIEW_REQUIRED'
                record(session, Observation(id=UUID(job_id), source=camera, timestamp=created, kind='ocr', payload={
                    'container_number': number, 'confidence': confidence, 'status': status,
                    'camera_id': camera, 'operation_id': operation_id, 'image_path': relative,
                    'checksum': checksum, 'inference_ms': round((time.monotonic() - started) * 1000)}), self.settings.rst_id)
                job.status, job.error = 'COMPLETE', None
                if operation_id:
                    operation = session.get(Operation, operation_id, with_for_update=True)
                    if operation:
                        merge_identity(operation, job_id, number, confidence, phase, status)
            logger.info(f"[OCR] Recognized Container: {number or 'NONE'} | Confidence: {confidence*100:.1f}% | Status: {status}")
        except Exception as error:
            logger.error(f"[OCR] Capture job {job_id[:8]} failed: {type(error).__name__}")
            with Session(self.engine) as session, session.begin():
                job = session.get(CaptureJob, job_id)
                job.status = 'PENDING' if job.attempts < 3 else 'FAILED_REQUIRES_ATTENTION'
                job.error = type(error).__name__
                # Original image remains on disk even if inference or persistence fails.
            raise

    def process_spreader_cycle(self, cycle_id: str) -> dict:
        """Processes a unified spreader capture cycle by selecting the best image
        from raw spreader frames and executing OCR inference on the winning image."""
        cycle_dir = self.settings.data_dir / 'spreader_captures' / cycle_id
        if not cycle_dir.is_dir():
            raise FileNotFoundError(f"Spreader cycle directory not found: {cycle_dir}")

        best_image = cycle_dir / 'best_spreader_image.png'
        selection_report = cycle_dir / 'selection_report.json'
        if not best_image.exists() or not selection_report.exists():
            select_best_spreader_image(cycle_dir)

        # Inference on best_spreader_image.png
        if self.inference_adapter is not None or getattr(self.settings, 'ocr_engine_enabled', False) or self.settings.camera_mode != 'simulation':
            try:
                adapter = self._get_live_adapter()
                number, confidence = adapter.recognize(best_image)
            except Exception as exc:
                logging.getLogger('rst').warning(f"[OCR] Live spreader inference fallback: {exc}")
                number, confidence = None, 0.0
        else:
            number, confidence = self.worker.call(simulate_inference, str(best_image), False)

        status = 'RECOGNIZED' if number and valid_container(number) else 'REVIEW_REQUIRED'
        result = {
            'cycle_id': cycle_id,
            'processed_at': utcnow().isoformat(),
            'best_image': 'best_spreader_image.png',
            'container_number': number,
            'confidence': confidence,
            'status': status,
        }
        write_metadata(cycle_dir, result)
        return result

    def accept_result(self, job_id, result):
        """Complete a real capture using a result from an authenticated OCR integration."""
        with Session(self.engine) as session:
            job = session.get(CaptureJob, job_id)
            if job is None or job.status != 'WAITING_FOR_OCR':
                raise ValueError('Job is not awaiting OCR')
            camera, created = job.camera_id, aware(job.created_at)
        pending = task_directory(self.settings.data_dir, job_id)
        processed = task_directory(self.settings.data_dir, job_id, 'processed')
        directory = processed if processed.exists() else pending
        path = directory / 'snapshot.png'
        checksum = hashlib.sha256(path.read_bytes()).hexdigest()
        if result['checksum'] != checksum:
            raise ValueError('OCR result does not match original image')
        number, confidence = result.get('container_number'), result['confidence']
        if type(confidence) not in (int, float) or not math.isfinite(confidence) or not 0 <= confidence <= 1:
            raise ValueError('Invalid confidence')
        text_height = result.get('text_height_px')
        if type(text_height) not in (int, float) or not math.isfinite(text_height) or text_height <= 0:
            text_height = None
        raw_bbox = result.get('bbox')
        bbox = None
        if isinstance(raw_bbox, (list, tuple)) and len(raw_bbox) == 4:
            if all(isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v) for v in raw_bbox):
                bbox = [round(float(v), 1) for v in raw_bbox]
        raw_rot = result.get('rotation_deg', 0)
        rot_mod = int(raw_rot) % 360 if isinstance(raw_rot, (int, float)) and not isinstance(raw_rot, bool) else 0
        rotation_deg = rot_mod if rot_mod in (0, 90, 180, 270) else 0
        raw_cs = result.get('center_score')
        center_score = (
            round(float(raw_cs), 4)
            if isinstance(raw_cs, (int, float)) and not isinstance(raw_cs, bool) and math.isfinite(raw_cs) and 0.0 <= float(raw_cs) <= 1.0
            else None
        )
        status = 'RECOGNIZED' if number and valid_container(number) and confidence >= 0.65 else 'REVIEW_REQUIRED'
        metadata = json.loads((directory / 'task.json').read_text(encoding='utf-8'))
        capture_distance_mm = metadata.get('capture_distance_mm')
        # Guard 1: Reject extreme-edge reads even when text_height_px is unavailable (e.g. secondary crop fallback).
        if status == 'RECOGNIZED' and center_score is not None and center_score < 0.25:
            logging.getLogger('rst').info(
                "[OCR] Ignoring extreme-edge read %s from %s (center_score=%.4f, text_height_px=%s)",
                number,
                camera,
                center_score,
                text_height,
            )
            number, confidence, status = None, 0.0, 'REVIEW_REQUIRED'
            bbox, rotation_deg, center_score = None, 0, None

        # Dynamic 1-letter ISO-6346 check-digit-preserving BIC prefix repair (e.g. FNCU0543899 -> FDCU0543899)
        if status == 'RECOGNIZED' and number and len(number) == 11 and number[:4] not in STANDARD_BIC_PREFIXES:
            from backend.services.yolo_ocr import check_digit
            matches = [
                cp + number[4:]
                for cp in STANDARD_BIC_PREFIXES
                if sum(1 for a, b in zip(number[:4], cp) if a != b) == 1
                and str(check_digit(cp + number[4:10])) == number[-1]
            ]
            if len(matches) == 1:
                logging.getLogger('rst').info("[OCR] Repaired 1-char BIC prefix: %s -> %s", number, matches[0])
                number = matches[0]

        # Guard 2: Wide boom cameras keep capturing sensor-triggered proof images, voting when centered/close-range.
        # Unlisted BIC prefixes (bic=False) are still allowed at close range (<=1200mm) when well-centered & high-conf.
        is_boom = str(camera or '').lower().startswith('boom-')
        bic_ok = bool(number and number[:4] in STANDARD_BIC_PREFIXES)
        unlisted_close_ok = (
            not bic_ok
            and bool(number and len(number) == 11 and number[3] == 'U')
            and isinstance(capture_distance_mm, (int, float))
            and capture_distance_mm <= 1200.0
            and center_score is not None
            and center_score >= 0.45
            and float(confidence or 0.0) >= 0.80
        )
        if (
            status == 'RECOGNIZED'
            and is_boom
            and (
                (not bic_ok and not unlisted_close_ok)
                or center_score is None
                or (
                    isinstance(capture_distance_mm, (int, float))
                    and capture_distance_mm >= 2000.0
                    and not (float(confidence or 0.0) >= 0.85 and center_score >= 0.50)
                )
                or (
                    center_score < 0.45
                    and not (
                        isinstance(capture_distance_mm, (int, float))
                        and capture_distance_mm <= 1000.0
                        and float(confidence or 0.0) >= 0.90
                        and center_score >= 0.25
                    )
                )
            )
        ):
            logging.getLogger('rst').info(
                "[OCR] Keeping boom proof frame from %s without voting %s (dist=%s, center_score=%s, bic=%s)",
                camera,
                number,
                capture_distance_mm,
                center_score,
                number[:4] in STANDARD_BIC_PREFIXES,
            )
            number, confidence, status = None, 0.0, 'REVIEW_REQUIRED'
            bbox, rotation_deg, center_score = None, 0, None

        # Guard 3: At far lift-off distances (>= 2000 mm, e.g. 3400 mm), reject unmeasured (text_height=None)
        # fallback reads so a lifted spreader cannot label the operation with a neighbouring yard container.
        if (
            status == 'RECOGNIZED'
            and isinstance(capture_distance_mm, (int, float))
            and capture_distance_mm >= 2000.0
            and text_height is None
        ):
            logging.getLogger('rst').info(
                "[OCR] Ignoring unmeasured far-distance read %s from %s at %.0fmm (text_height_px=None, center_score=%s)",
                number,
                camera,
                capture_distance_mm,
                center_score,
            )
            number, confidence, status = None, 0.0, 'REVIEW_REQUIRED'
            bbox, rotation_deg, center_score = None, 0, None

        if (
            status == 'RECOGNIZED'
            and isinstance(capture_distance_mm, (int, float))
            and text_height is not None
            and (
                (
                    capture_distance_mm >= 2000.0
                    and (
                        text_height < 50.0
                        or (text_height < 90.0 and (center_score is None or center_score < 0.45))
                    )
                )
                or (
                    1300.0 < capture_distance_mm < 2000.0
                    and (
                        text_height < 75.0
                        or (text_height < 90.0 and (center_score is None or center_score < 0.45))
                    )
                )
                or (
                    capture_distance_mm <= 1300.0
                    and (
                        text_height < (40.0 if (is_boom and center_score is not None and center_score >= 0.50) else 75.0)
                        or (not is_boom and text_height < 85.0 and (center_score is None or center_score < 0.50))
                    )
                )
            )
        ):
            logging.getLogger('rst').info(
                "[OCR] Ignoring neighbouring/side-container read %s at %.0fmm (text_height_px=%.1f, center_score=%s)",
                number,
                capture_distance_mm,
                text_height,
                center_score,
            )
            number, confidence, status = None, 0.0, 'REVIEW_REQUIRED'
            bbox, rotation_deg, center_score = None, 0, None
        write_metadata(directory, dict(
            metadata,
            status=status,
            container_number=number,
            confidence=confidence,
            bbox=bbox,
            rotation_deg=rotation_deg,
            center_score=center_score,
        ))
        if directory == pending:
            processed.parent.mkdir(parents=True, exist_ok=True)
            os.replace(pending, processed)
        # On a database failure, the processed folder is reused on retry.
        with Session(self.engine) as session, session.begin():
            job = session.get(CaptureJob, job_id, with_for_update=True)
            if job.status != 'WAITING_FOR_OCR':
                raise ValueError('Job already completed')
            extra_fields = {}
            if text_height:
                extra_fields['text_height_px'] = round(float(text_height), 1)
            if isinstance(capture_distance_mm, (int, float)):
                extra_fields['capture_distance_mm'] = round(float(capture_distance_mm), 1)
            if bbox is not None:
                extra_fields['bbox'] = bbox
                extra_fields['rotation_deg'] = rotation_deg
            elif rotation_deg:
                extra_fields['rotation_deg'] = rotation_deg
            if center_score is not None:
                extra_fields['center_score'] = center_score
            batch_id = metadata.get('batch_id') or job.batch_id
            if batch_id:
                extra_fields['batch_id'] = batch_id
            record(session, Observation(id=UUID(job_id), source=camera, kind='ocr', timestamp=created,
                simulated=False, payload=dict({'container_number': number, 'confidence': confidence, 'status': status,
                    'camera_id': camera, 'operation_id': job.operation_id, 'phase': job.phase,
                    'image_path': (processed / 'snapshot.png').relative_to(self.settings.data_dir).as_posix(),
                    'checksum': checksum}, **extra_fields)), self.settings.rst_id)
            job.status, job.error = 'COMPLETE', None
            if job.operation_id:
                operation = session.get(Operation, job.operation_id, with_for_update=True)
                if operation:
                    merge_identity(
                        operation,
                        job_id,
                        number,
                        confidence,
                        job.phase,
                        status,
                        text_height=text_height,
                        center_score=center_score,
                        capture_distance_mm=capture_distance_mm,
                    )
        return status


def _proof_quality_score(confidence, text_height=None, center_score=None, capture_distance_mm=None) -> float:
    """Scores how well a frame serves as visual proof (confidence + text prominence + framing + distance sweet spot)."""
    score = float(confidence or 0.0)
    if isinstance(text_height, (int, float)) and not isinstance(text_height, bool) and math.isfinite(text_height) and text_height > 0:
        score += min(float(text_height), 180.0) / 180.0 * 0.65
    if isinstance(center_score, (int, float)) and not isinstance(center_score, bool) and math.isfinite(center_score):
        score += max(0.0, min(1.0, float(center_score))) * 0.55
    if isinstance(capture_distance_mm, (int, float)) and not isinstance(capture_distance_mm, bool) and math.isfinite(capture_distance_mm) and capture_distance_mm > 0:
        d = float(capture_distance_mm)
        if 600.0 <= d <= 1300.0:
            score += 0.35
        elif d <= 1550.0:
            score += 0.10
        else:
            score -= 0.30
    return round(score, 4)


def merge_identity(
    operation,
    event_id,
    number,
    confidence,
    phase,
    status,
    text_height=None,
    center_score=None,
    capture_distance_mm=None,
):
    """Merges OCR evidence from both PICK (approach/pick) and DROP (lift-off) into an operation.

    Winner selection rules across the full PICK -> DROP cycle:
    1. If only one phase recognized a container (e.g. PICK missed it, DROP got it), that number wins.
    2. If two different valid numbers are read:
       a) Clearly larger text (>= 1.25x height) wins (held container under spreader vs background stack).
       b) Higher multi-frame vote count across the burst wins (as long as its text is not >= 1.25x smaller).
       c) When both have measured text_height (comparable size, equal votes) and one has significantly higher
          confidence (> +0.03), the higher-confidence read wins.
       d) Otherwise (e.g. 1-vote vs 1-vote with no size advantage), raises CONFLICT_REQUIRES_REVIEW.
    """
    details = dict(operation.details)
    evidence = list(details.get('ocr_evidence', []))
    is_new_event = event_id not in evidence
    if is_new_event:
        evidence.append(event_id)
    details['ocr_evidence'] = evidence
    current = details.get('container_number')
    current_height = details.get('ocr_text_height_px')
    current_conf = float(details.get('ocr_confidence') or 0.0)
    proof_score = _proof_quality_score(confidence, text_height, center_score, capture_distance_mm)
    phase_bucket = 'drop' if str(phase or '').lower() == 'drop' else 'pick'
    phase_proofs = dict(details.get('phase_proof_events') or {})

    def _record_phase_proof(container_num: str):
        prev = phase_proofs.get(phase_bucket)
        if not isinstance(prev, dict) or prev.get('container_number') != container_num or proof_score > float(prev.get('proof_score') or -1.0):
            phase_proofs[phase_bucket] = {
                'event_id': event_id,
                'container_number': container_num,
                'proof_score': proof_score,
            }
        details['phase_proof_events'] = phase_proofs

    if status == 'RECOGNIZED' and number:
        votes = dict(details.get('identity_votes') or {})
        max_heights = dict(details.get('identity_max_heights') or {})
        if current and current not in votes:
            votes[current] = 1
        if current and current_height and current not in max_heights:
            max_heights[current] = float(current_height)
        if is_new_event or number not in votes:
            votes[number] = int(votes.get(number, 0)) + 1
        if text_height:
            prev_h = float(max_heights.get(number) or 0.0)
            if float(text_height) > prev_h:
                max_heights[number] = round(float(text_height), 1)
        details['identity_votes'] = votes
        if max_heights:
            details['identity_max_heights'] = max_heights

        cand_height = max_heights.get(number, text_height)
        cur_best_height = max_heights.get(current, current_height) if current else current_height

        if not current:
            details.update(container_number=number, ocr_confidence=confidence, ocr_event_id=event_id, ocr_proof_score=proof_score)
            if cand_height:
                details['ocr_text_height_px'] = cand_height
            if details.get('identity_status') != 'CONFLICT_REQUIRES_REVIEW':
                details['identity_status'] = 'RECOGNIZED'
            _record_phase_proof(number)
        elif current == number:
            if confidence > current_conf:
                details['ocr_confidence'] = confidence
            prev_proof_score = details.get('ocr_proof_score')
            if (prev_proof_score is None and confidence > current_conf) or proof_score > float(prev_proof_score if prev_proof_score is not None else -1.0):
                details.update(ocr_event_id=event_id, ocr_proof_score=proof_score)
            if cand_height and (not current_height or cand_height > current_height):
                details['ocr_text_height_px'] = cand_height
            other_max = max((v for k, v in votes.items() if k != number), default=0)
            if details.get('identity_status') == 'CONFLICT_REQUIRES_REVIEW' and votes[number] > other_max:
                details['identity_status'] = 'RECOGNIZED'
            _record_phase_proof(number)
        else:
            # Height ratio (>= 1.25x) only distinguishes foreground vs distant background stacks (< 120 px).
            # When BOTH reads are large foreground text (>= 120 px), they are the same held container at
            # different lift heights — so majority votes, known BIC prefix, and confidence must decide.
            both_foreground = bool(cand_height and cur_best_height and cand_height >= 120.0 and cur_best_height >= 120.0)
            smaller_than_current = (
                not both_foreground
                and bool(cand_height and cur_best_height and cur_best_height >= 1.25 * cand_height)
            )
            larger_than_current = (
                not both_foreground
                and bool(cand_height and cur_best_height and cand_height >= 1.25 * cur_best_height)
            )
            cand_votes = votes.get(number, 1)
            cur_votes = votes.get(current, 1)
            more_votes = cand_votes > cur_votes and not smaller_than_current
            cand_is_bic = number[:4] in STANDARD_BIC_PREFIXES
            cur_is_bic = current[:4] in STANDARD_BIC_PREFIXES
            equal_votes_bic_win = cand_votes == cur_votes and not smaller_than_current and cand_is_bic and not cur_is_bic
            equal_votes_higher_conf = (
                cand_votes == cur_votes
                and not smaller_than_current
                and not (cur_is_bic and not cand_is_bic)
                and cand_height is not None
                and cur_best_height is not None
                and (confidence - current_conf) >= 0.04
            )
            if larger_than_current or more_votes or equal_votes_bic_win or equal_votes_higher_conf:
                alternates = [x for x in details.get('identity_alternates', []) if x != number]
                if current not in alternates:
                    alternates.append(current)
                phase_proofs = {k: v for k, v in phase_proofs.items() if isinstance(v, dict) and v.get('container_number') == number}
                details.update(
                    container_number=number,
                    ocr_confidence=confidence,
                    ocr_event_id=event_id,
                    ocr_proof_score=proof_score,
                    identity_alternates=alternates,
                    identity_status='RECOGNIZED',
                )
                if cand_height:
                    details['ocr_text_height_px'] = cand_height
                _record_phase_proof(number)
            elif smaller_than_current or votes.get(current, 1) > votes.get(number, 1):
                alternates = list(details.get('identity_alternates', []))
                if number not in alternates:
                    details['identity_alternates'] = alternates + [number]
            else:
                details['identity_status'] = 'CONFLICT_REQUIRES_REVIEW'
    elif not current and not details.get('identity_status'):
        details['identity_status'] = 'UNKNOWN'
    operation.details = details
