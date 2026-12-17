import io
import subprocess
from types import SimpleNamespace
from uuid import uuid4

import pytest
from PIL import Image
from pydantic import SecretStr
from sqlalchemy.orm import Session

from backend.core.events import utcnow
from backend.core.persistence import CaptureJob, Event
from backend.services.camera import (
    capture_rtsp,
    evaluate_image_quality,
    select_best_spreader_image,
    task_directory,
)
from backend.services.ocr import OCRService


def png():
    buffer = io.BytesIO()
    Image.new('RGB', (32, 24), 'red').save(buffer, format='PNG')
    return buffer.getvalue()


def test_rtsp_capture_validates_and_reuses_original(tmp_path, monkeypatch):
    monkeypatch.setattr('backend.services.camera.shutil.which', lambda _: 'ffmpeg')
    calls = []
    def run(*args, **kwargs):
        calls.append(args)
        return SimpleNamespace(returncode=0, stdout=png())
    monkeypatch.setattr('backend.services.camera.subprocess.run', run)
    path = tmp_path / 'snapshot.png'
    capture_rtsp(path, 'rtsp://camera/stream')
    original = path.read_bytes()
    capture_rtsp(path, 'rtsp://camera/stream')
    assert path.read_bytes() == original
    assert len(calls) == 1


def test_rtsp_timeout_does_not_expose_credentials(tmp_path, monkeypatch):
    monkeypatch.setattr('backend.services.camera.shutil.which', lambda _: 'ffmpeg')
    def timeout(*args, **kwargs):
        raise subprocess.TimeoutExpired('rtsp://secret:password@camera', 15)
    monkeypatch.setattr('backend.services.camera.subprocess.run', timeout)
    with pytest.raises(TimeoutError) as error:
        capture_rtsp(tmp_path / 'snapshot.png', 'rtsp://secret:password@camera')
    assert 'password' not in str(error.value)
    assert not (tmp_path / 'snapshot.png').exists()


def test_real_capture_waits_for_ocr_without_simulated_result(system, monkeypatch):
    engine, settings = system
    settings.camera_mode = 'rtsp'
    settings.camera_urls = {'front': SecretStr('rtsp://secret:password@camera')}
    def capture(path, *args):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(png())
    monkeypatch.setattr('backend.services.ocr.capture_rtsp', capture)
    job_id = str(uuid4())
    with Session(engine) as session, session.begin():
        session.add(CaptureJob(id=job_id, camera_id='front', fail_recognition=False,
            status='PENDING', created_at=utcnow(), attempts=0))
    service = OCRService(engine, settings)
    service.step()
    service.step()
    with Session(engine) as session:
        assert session.get(CaptureJob, job_id).status == 'WAITING_FOR_OCR'
        assert session.get(CaptureJob, job_id).attempts == 1
        assert session.get(Event, job_id) is None
    pending = task_directory(settings.data_dir, job_id)
    assert (pending / 'snapshot.png').is_file()
    assert 'password' not in (pending / 'task.json').read_text()
    assert not task_directory(settings.data_dir, job_id, 'processed').exists()


def test_simulated_task_moves_to_processed_with_result(system):
    engine, settings = system
    job_id = str(uuid4())
    with Session(engine) as session, session.begin():
        session.add(CaptureJob(id=job_id, camera_id='SIM', fail_recognition=False,
            status='PENDING', created_at=utcnow(), attempts=0))
    OCRService(engine, settings).step()
    processed = task_directory(settings.data_dir, job_id, 'processed')
    assert (processed / 'snapshot.png').is_file()
    assert 'CSQU3054383' in (processed / 'task.json').read_text()
    assert not task_directory(settings.data_dir, job_id).exists()


def test_invalid_frame_is_not_saved(tmp_path, monkeypatch):
    monkeypatch.setattr('backend.services.camera.shutil.which', lambda _: 'ffmpeg')
    monkeypatch.setattr('backend.services.camera.subprocess.run',
        lambda *a, **k: SimpleNamespace(returncode=0, stdout=b'not an image'))
    with pytest.raises(Exception):
        capture_rtsp(tmp_path / 'snapshot.png', 'rtsp://camera')
    assert not (tmp_path / 'snapshot.png').exists()


def test_evaluate_image_quality_sharp_vs_blurry(tmp_path):
    from PIL import ImageDraw, ImageFilter

    sharp_path = tmp_path / "sharp.png"
    sharp_img = Image.new("RGB", (200, 200), "white")
    draw = ImageDraw.Draw(sharp_img)
    # High-contrast sharp grid lines
    for i in range(10, 190, 10):
        draw.line((i, 0, i, 200), fill="black", width=2)
        draw.line((0, i, 200, i), fill="black", width=2)
    sharp_img.save(sharp_path)

    # Blurry version using Gaussian blur
    blurry_path = tmp_path / "blurry.png"
    blurry_img = sharp_img.filter(ImageFilter.GaussianBlur(radius=8))
    blurry_img.save(blurry_path)

    q_sharp = evaluate_image_quality(sharp_path)
    q_blurry = evaluate_image_quality(blurry_path)

    assert q_sharp["sharpness"] > q_blurry["sharpness"]
    assert q_sharp["quality_score"] > q_blurry["quality_score"]
    assert q_sharp["is_usable"] is True


def test_select_best_spreader_image_picks_sharpest(tmp_path):
    from PIL import ImageDraw, ImageFilter
    import json

    cycle_dir = tmp_path / "cycle_001"
    raw_dir = cycle_dir / "raw"
    raw_dir.mkdir(parents=True)

    # Cam 1: Sharp image
    cam1_img = Image.new("RGB", (200, 200), "gray")
    draw = ImageDraw.Draw(cam1_img)
    draw.rectangle((20, 20, 180, 180), fill="black", outline="white", width=4)
    cam1_img.save(raw_dir / "cam_left_frame01.png")

    # Cam 2: Blurry/degraded image
    cam2_img = cam1_img.filter(ImageFilter.GaussianBlur(radius=10))
    cam2_img.save(raw_dir / "cam_right_frame01.png")

    result = select_best_spreader_image(cycle_dir)

    best_file = cycle_dir / "best_spreader_image.png"
    assert best_file.is_file()
    assert result["report"]["best_frame"] == "cam_left_frame01.png"
    assert result["report"]["best_camera"] == "cam"
    assert result["report"]["total_frames_evaluated"] == 2

    report_content = json.loads((cycle_dir / "selection_report.json").read_text())
    assert report_content["best_frame"] == "cam_left_frame01.png"
    assert len(report_content["frames"]) == 2


def test_yolo_ocr_validation_and_checksum_repair():
    from backend.services.yolo_ocr import validate_or_repair_container

    # Direct valid ISO 6346 container
    assert validate_or_repair_container("CSQU 305438 3") == "CSQU3054383"
    # With camera OSD watermark and ISO size code
    assert validate_or_repair_container("CP IP Cam 16-09-2026 15:28:10 CSQU3054383 45G1") == "CSQU3054383"
    # OCR digit/letter confusion repaired via ISO 6346 check digit (0 -> O in owner, O -> 0 in serial)
    assert validate_or_repair_container("CSQU 3O5438 3") == "CSQU3054383"
    # Invalid check digit rejected
    assert validate_or_repair_container("CSQU 305438 9") is None


def test_real_capture_with_yolo_ocr_adapter_completes_automatically(system, monkeypatch):
    engine, settings = system
    settings.camera_mode = "rtsp"
    settings.camera_urls = {"front": SecretStr("rtsp://secret:password@camera")}
    settings.ocr_engine_enabled = True

    def capture(path, *args):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(png())

    monkeypatch.setattr("backend.services.ocr.capture_rtsp", capture)

    class DummyYoloAdapter:
        def recognize(self, image_path):
            return "CSQU3054383", 0.96

    job_id = str(uuid4())
    with Session(engine) as session, session.begin():
        session.add(
            CaptureJob(
                id=job_id,
                camera_id="front",
                fail_recognition=False,
                status="PENDING",
                created_at=utcnow(),
                attempts=0,
            )
        )
    service = OCRService(engine, settings, inference_adapter=DummyYoloAdapter())
    service.step()
    with Session(engine) as session:
        job = session.get(CaptureJob, job_id)
        assert job.status == "COMPLETE"
        event = session.get(Event, job_id)
        assert event is not None
        assert event.payload["container_number"] == "CSQU3054383"
        assert event.payload["status"] == "RECOGNIZED"


def test_hsv_low_light_detection_and_enhancement():
    from PIL import Image, ImageStat
    from backend.services.yolo_ocr import (
        detect_low_light_hsv,
        enhance_low_light_hsv,
        prepare_inverted_ocr_crop,
        prepare_ocr_crop,
    )

    dark_img = Image.new("RGB", (160, 80), (18, 18, 18))
    bright_img = Image.new("RGB", (160, 80), (180, 180, 180))

    is_dark, dark_metrics = detect_low_light_hsv(dark_img)
    assert is_dark is True
    assert dark_metrics["dark_ratio"] > 0.9

    is_bright, bright_metrics = detect_low_light_hsv(bright_img)
    assert is_bright is False
    assert bright_metrics["mean_v"] > 150

    boosted = enhance_low_light_hsv(dark_img, gamma=0.45)
    assert float(ImageStat.Stat(boosted.convert("L")).mean[0]) > float(ImageStat.Stat(dark_img.convert("L")).mean[0])

    crop_ll = prepare_ocr_crop(dark_img, low_light=True)
    assert crop_ll.size[0] > dark_img.size[0]
    inv = prepare_inverted_ocr_crop(dark_img)
    assert inv.size == crop_ll.size
