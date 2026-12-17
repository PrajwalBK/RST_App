#!/usr/bin/env python3
"""Spreader Multi-Camera Burst Capture & Best-Image Selection Utility.

Captures multiple frames from all spreader cameras, dumps them into a single
unified cycle directory, evaluates sharpness and exposure, and selects the
highest-quality image for OCR processing.
"""
import argparse
import json
import shutil
import sys
from datetime import datetime, timezone
from pathlib import Path
from uuid import uuid4

# Setup sys.path to find backend
ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from backend.services.camera import (
    capture_spreader_burst,
    evaluate_image_quality,
    select_best_spreader_image,
)
from backend.services.yolo_ocr import YoloContainerOCR


def print_table(report: dict):
    print("\n" + "=" * 80)
    print(f" SPREADER CAPTURE CYCLE: {report.get('cycle_id')}")
    print(f" Evaluated at: {report.get('evaluated_at')}")
    print(f" Winning Frame: {report.get('best_frame')} (Camera: {report.get('best_camera')})")
    print(f" Winning Quality Score: {report.get('best_quality_score')}")
    print("=" * 80)
    print(f"{'Camera ID':<14} | {'Filename':<24} | {'Sharpness':<10} | {'Bright':<8} | {'Contrast':<9} | {'Quality':<8} | {'Selected'}")
    print("-" * 80)
    for frame in report.get("frames", []):
        selected_mark = ">>> BEST <<<" if frame.get("selected") else ""
        print(
            f"{frame.get('camera_id', ''):<14} | "
            f"{frame.get('filename', ''):<24} | "
            f"{frame.get('sharpness', 0.0):<10.2f} | "
            f"{frame.get('brightness', 0.0):<8.2f} | "
            f"{frame.get('contrast', 0.0):<9.2f} | "
            f"{frame.get('quality_score', 0.0):<8.2f} | "
            f"{selected_mark}"
        )
    print("=" * 80 + "\n")


def cmd_eval(args):
    cycle_dir = Path(args.cycle_dir)
    print(f"Evaluating raw images in: {cycle_dir / 'raw'}...")
    result = select_best_spreader_image(cycle_dir)
    print_table(result["report"])
    print(f"[OK] Best image saved to: {result['best_frame_path']}")
    print(f"[OK] Quality report saved to: {result['report_path']}")
    if getattr(args, "ocr", False):
        adapter = YoloContainerOCR(models_dir=args.models_dir)
        details = adapter.recognize_with_details(result["best_frame_path"])
        print(f"[YOLO-OCR] Result: {json.dumps(details, indent=2)}")


def cmd_ocr(args):
    target = Path(args.target)
    if target.is_dir():
        best_img = target / "best_spreader_image.png"
        if not best_img.is_file():
            res = select_best_spreader_image(target)
            best_img = res["best_frame_path"]
        target = best_img
    adapter = YoloContainerOCR(models_dir=args.models_dir)
    details = adapter.recognize_with_details(target)
    print(json.dumps(details, indent=2))


def cmd_import_pending(args):
    """Imports existing pending snapshots into a unified spreader cycle folder."""
    pending_dir = ROOT / "data" / "ocr_images" / "snapshots" / "pending"
    if not pending_dir.exists():
        print(f"Error: {pending_dir} does not exist.", file=sys.stderr)
        sys.exit(1)

    cycle_id = args.cycle_id or f"cycle_{datetime.now(timezone.utc).strftime('%Y%m%d_%H%M%S')}"
    target_cycle = ROOT / "data" / "spreader_captures" / cycle_id
    raw_dir = target_cycle / "raw"
    raw_dir.mkdir(parents=True, exist_ok=True)

    imported_count = 0
    for task_folder in sorted(pending_dir.iterdir()):
        snap = task_folder / "snapshot.png"
        meta_file = task_folder / "task.json"
        if snap.is_file():
            cam_name = "cam"
            if meta_file.is_file():
                try:
                    data = json.loads(meta_file.read_text(encoding="utf-8"))
                    cam_name = data.get("camera_id", "cam")
                except Exception:
                    pass
            dest_name = f"{cam_name}_{task_folder.name[:8]}.png"
            shutil.copy2(snap, raw_dir / dest_name)
            imported_count += 1

    if imported_count == 0:
        print("No pending snapshots found to import.")
        return

    print(f"Imported {imported_count} images into {raw_dir}")
    result = select_best_spreader_image(target_cycle)
    print_table(result["report"])
    print(f"[OK] Best spreader image: {result['best_frame_path']}")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    subparsers = parser.add_subparsers(dest="action", required=True)

    # eval
    p_eval = subparsers.add_parser("eval", help="Evaluate existing cycle directory")
    p_eval.add_argument("cycle_dir", help="Path to cycle directory containing raw/ subdirectory")
    p_eval.add_argument("--ocr", action="store_true", help="Run YOLOv8 + PP-OCRv4 on the winning best image")
    p_eval.add_argument("--models-dir", default="models", help="Path to models directory")
    p_eval.set_defaults(func=cmd_eval)

    # ocr
    p_ocr = subparsers.add_parser("ocr", help="Run YOLOv8 + PP-OCRv4 container OCR on an image or cycle directory")
    p_ocr.add_argument("target", help="Path to image file or spreader cycle directory")
    p_ocr.add_argument("--models-dir", default="models", help="Path to models directory")
    p_ocr.set_defaults(func=cmd_ocr)

    # import-pending
    p_imp = subparsers.add_parser("import-pending", help="Import current data/ocr_images/snapshots/pending images into a unified cycle")
    p_imp.add_argument("--cycle-id", default=None, help="Optional cycle identifier")
    p_imp.set_defaults(func=cmd_import_pending)

    args = parser.parse_args()
    args.func(args)


if __name__ == "__main__":
    main()

