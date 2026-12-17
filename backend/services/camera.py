"""Single-frame RTSP capture and task-scoped snapshot storage."""
from __future__ import annotations
import io
import json
import logging
import os
import shutil
import subprocess
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from uuid import UUID

from PIL import Image, ImageFilter, ImageStat

_LOGGER = logging.getLogger('rst')


class _RTSPStreamReader:
    """Persistent background OpenCV RTSP reader keeping the latest frame hot in memory (~50ms grab)."""
    def __init__(self, url: str):
        self.url = url
        self._lock = threading.Lock()
        self._frame = None
        self._frame_ts = 0.0
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._run, name='rtsp-reader', daemon=True)
        self._thread.start()

    def _run(self):
        import cv2
        os.environ.setdefault('OPENCV_FFMPEG_CAPTURE_OPTIONS', 'rtsp_transport;tcp|stimeout;5000000')
        while not self._stop.is_set():
            cap = cv2.VideoCapture(self.url, cv2.CAP_FFMPEG)
            try:
                if not cap.isOpened():
                    time.sleep(1.5)
                    continue
                try:
                    cap.set(cv2.CAP_PROP_BUFFERSIZE, 1)
                except Exception:
                    pass
                failures = 0
                while not self._stop.is_set():
                    ok, frame = cap.read()
                    if ok and frame is not None and getattr(frame, 'size', 0) > 0:
                        with self._lock:
                            self._frame = frame
                            self._frame_ts = time.monotonic()
                        failures = 0
                    else:
                        failures += 1
                        if failures >= 10:
                            break
                        time.sleep(0.05)
            except Exception:
                time.sleep(1.0)
            finally:
                try:
                    cap.release()
                except Exception:
                    pass
            if not self._stop.is_set():
                time.sleep(1.0)

    def grab(self, max_age_seconds: float = 1.5, wait_seconds: float = 5.0):
        deadline = time.monotonic() + wait_seconds
        while True:
            with self._lock:
                frame = self._frame
                age = time.monotonic() - self._frame_ts if self._frame_ts else 9999.0
            if frame is not None and age <= max_age_seconds:
                return frame.copy()
            if time.monotonic() >= deadline:
                return None
            time.sleep(0.05)

    def stop(self):
        self._stop.set()


_RTSP_POOL_LOCK = threading.Lock()
_RTSP_POOL: dict[str, _RTSPStreamReader] = {}


def warm_rtsp_streams(urls: list[str] | tuple[str, ...]) -> None:
    """Pre-connects persistent RTSP frame readers when cv2 is used (no ffmpeg on PATH)."""
    try:
        import cv2  # noqa: F401
    except ImportError:
        return
    with _RTSP_POOL_LOCK:
        for url in urls:
            if url and url.startswith(('rtsp://', 'rtsps://')) and url not in _RTSP_POOL:
                _RTSP_POOL[url] = _RTSPStreamReader(url)
                _LOGGER.info('[CAMERA] Started persistent RTSP reader for stream')


def _get_rtsp_reader(url: str) -> _RTSPStreamReader:
    with _RTSP_POOL_LOCK:
        reader = _RTSP_POOL.get(url)
        if reader is None:
            reader = _RTSPStreamReader(url)
            _RTSP_POOL[url] = reader
        return reader


def task_directory(data_dir, task_id, state='pending'):
    if state not in {'pending', 'processed'}:
        raise ValueError('Invalid snapshot state')
    return Path(data_dir) / 'ocr_images' / 'snapshots' / state / str(UUID(str(task_id)))


def atomic_write(path, content, overwrite: bool = True):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    if not overwrite and path.exists():
        return False
    temporary = path.with_suffix(f'{path.suffix}.{os.getpid()}.{threading.get_ident()}.partial')
    with temporary.open('wb') as stream:
        stream.write(content)
        stream.flush()
        os.fsync(stream.fileno())
    if not overwrite and path.exists():
        try:
            temporary.unlink()
        except OSError:
            pass
        return False
    os.replace(temporary, path)
    return True


def write_metadata(directory, payload):
    atomic_write(Path(directory) / 'task.json', json.dumps(payload, indent=2).encode('utf-8'))


def capture_rtsp(path, url, executable='ffmpeg', timeout=15, wait_seconds: float | None = None):
    target = Path(path)
    if target.exists():
        with Image.open(target) as image:
            image.verify()
        return
    if not url.startswith(('rtsp://', 'rtsps://')):
        raise ValueError('Camera must use an RTSP URL')
    if not shutil.which(executable):
        try:
            import cv2
        except ImportError:
            raise RuntimeError('FFmpeg is not installed or not on PATH') from None
        reader = _get_rtsp_reader(url)
        wait_s = wait_seconds if wait_seconds is not None else min(float(timeout), 2.5)
        frame = reader.grab(max_age_seconds=2.5, wait_seconds=wait_s)
        if frame is None or getattr(frame, 'size', 0) == 0:
            raise RuntimeError('Camera capture failed; no fresh RTSP frame available')
        enc_ok, buf = cv2.imencode('.png', frame)
        if not enc_ok:
            raise RuntimeError('Failed to encode captured camera frame')
        raw_bytes = buf.tobytes()
        with Image.open(io.BytesIO(raw_bytes)) as image:
            image.verify()
        atomic_write(target, raw_bytes, overwrite=False)
        return
    # Never log stderr or subprocess exceptions: these can contain camera credentials.
    try:
        result = subprocess.run(
            [executable, '-nostdin', '-hide_banner', '-loglevel', 'error',
             '-rtsp_transport', 'tcp', '-i', url, '-map', '0:v:0',
             '-frames:v', '1', '-an', '-f', 'image2pipe', '-vcodec', 'png', 'pipe:1'],
            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=timeout,
            creationflags=subprocess.CREATE_NO_WINDOW if os.name == 'nt' else 0)
    except subprocess.TimeoutExpired:
        raise TimeoutError('Camera capture timed out') from None
    except OSError:
        raise RuntimeError('Could not start FFmpeg') from None
    if result.returncode or not result.stdout:
        raise RuntimeError('Camera capture failed; check network, credentials and RTSP path')
    with Image.open(io.BytesIO(result.stdout)) as image:
        image.verify()
    atomic_write(target, result.stdout, overwrite=False)


def evaluate_image_quality(image_path: Path | str) -> dict:
    """Evaluates image sharpness (Laplacian variance), brightness, and contrast.
    Returns metrics and a composite quality score. Higher quality score = sharper, clearer image.
    """
    path = Path(image_path)
    if not path.is_file():
        raise FileNotFoundError(f"Image not found: {path}")

    with Image.open(path) as image:
        gray = image.convert("L")
        # Laplacian 3x3 kernel to compute second spatial derivative (edge intensity)
        laplacian = gray.filter(ImageFilter.Kernel((3, 3), [0, 1, 0, 1, -4, 1, 0, 1, 0], 1, 0))
        sharpness_var = float(ImageStat.Stat(laplacian).var[0])

        stat = ImageStat.Stat(gray)
        brightness = float(stat.mean[0])
        contrast = float(stat.stddev[0])

    # Penalize extreme exposure (pitch black < 30 or washed out overexposure > 225)
    exposure_penalty = 0.0
    if brightness < 30:
        exposure_penalty = (30.0 - brightness) / 30.0
    elif brightness > 225:
        exposure_penalty = (brightness - 225.0) / 30.0
    exposure_penalty = min(1.0, max(0.0, exposure_penalty))

    # Composite score: sharpness weighted down if exposure is poor
    quality_score = sharpness_var * (1.0 - 0.7 * exposure_penalty)

    return {
        "sharpness": round(sharpness_var, 2),
        "brightness": round(brightness, 2),
        "contrast": round(contrast, 2),
        "exposure_penalty": round(exposure_penalty, 3),
        "quality_score": round(quality_score, 2),
        "is_usable": quality_score > 40.0 and 20.0 <= brightness <= 235.0,
    }


def select_best_spreader_image(cycle_dir: Path | str) -> dict:
    """Evaluates all raw frames in `cycle_dir/raw`, selects the sharpest/clearest frame,
    copies it to `cycle_dir/best_spreader_image.png`, and writes `selection_report.json`.
    """
    cycle_path = Path(cycle_dir)
    raw_dir = cycle_path / "raw"
    if not raw_dir.is_dir():
        raise FileNotFoundError(f"Raw capture directory not found: {raw_dir}")

    image_files = sorted(list(raw_dir.glob("*.png")) + list(raw_dir.glob("*.jpg")) + list(raw_dir.glob("*.jpeg")))
    if not image_files:
        raise FileNotFoundError(f"No images found in raw directory: {raw_dir}")

    evaluations = []
    for img_path in image_files:
        try:
            metrics = evaluate_image_quality(img_path)
            # Try parsing camera_id from filename (e.g. cam_left_01.png or camera-201_frame01.png)
            stem = img_path.stem
            camera_id = stem.split("_")[0] if "_" in stem else "spreader-cam"
            evaluations.append({
                "filename": img_path.name,
                "camera_id": camera_id,
                "path": str(img_path.resolve()),
                **metrics,
                "selected": False,
            })
        except Exception as err:
            evaluations.append({
                "filename": img_path.name,
                "camera_id": "unknown",
                "error": str(err),
                "quality_score": -1.0,
                "selected": False,
            })

    # Rank by quality_score descending
    evaluations.sort(key=lambda x: x.get("quality_score", -1.0), reverse=True)
    winner = evaluations[0]
    winner["selected"] = True

    # Copy or link winning frame to best_spreader_image.png
    best_target = cycle_path / "best_spreader_image.png"
    winning_source = Path(winner["path"])
    shutil.copy2(winning_source, best_target)

    report = {
        "cycle_id": cycle_path.name,
        "evaluated_at": datetime.now(timezone.utc).isoformat(),
        "total_frames_evaluated": len(image_files),
        "best_frame": winner["filename"],
        "best_camera": winner["camera_id"],
        "best_quality_score": winner.get("quality_score", 0.0),
        "frames": evaluations,
    }

    report_path = cycle_path / "selection_report.json"
    atomic_write(report_path, json.dumps(report, indent=2).encode("utf-8"))

    return {
        "best_frame_path": str(best_target.resolve()),
        "report_path": str(report_path.resolve()),
        "report": report,
    }


def capture_spreader_burst(
    data_dir: Path | str,
    cycle_id: str,
    camera_urls: dict[str, str],
    frames_per_camera: int = 2,
    ffmpeg_executable: str = "ffmpeg",
    timeout: float = 15,
) -> dict:
    """Captures burst frames from all spreader cameras into a single cycle folder,
    evaluates quality across both cameras, and selects the best frame for OCR.
    """
    cycle_dir = Path(data_dir) / "spreader_captures" / cycle_id
    raw_dir = cycle_dir / "raw"
    raw_dir.mkdir(parents=True, exist_ok=True)

    captured_files = []
    errors = {}

    for cam_id, url in camera_urls.items():
        for frame_idx in range(1, frames_per_camera + 1):
            out_name = f"{cam_id}_frame{frame_idx:02d}.png"
            target = raw_dir / out_name
            try:
                capture_rtsp(target, url, executable=ffmpeg_executable, timeout=timeout)
                captured_files.append(target)
            except Exception as err:
                errors[out_name] = str(err)

    if not captured_files:
        raise RuntimeError(f"All spreader camera captures failed for cycle {cycle_id}: {errors}")

    result = select_best_spreader_image(cycle_dir)
    result["capture_errors"] = errors
    return result
