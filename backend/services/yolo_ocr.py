"""YOLOv8 + PP-OCRv4 (TensorRT / ONNX) Container Detection & OCR Pipeline.

Integrates the compiled Jetson AGX Orin TensorRT engines:
- YOLOv8 container & marking detector: `best.engine` (or `best.onnx` / `best.pt`)
- PP-OCRv4 text detector: `det_ppocrv4.engine`
- PP-OCRv4 text recognizer: `rec_ppocrv4.engine`
- ISO 6346 check-digit validation and checksum-verified character repair.
"""
from __future__ import annotations

import logging
import math
import os
import re
import sys
import threading
import time
from pathlib import Path
from typing import Any

logger = logging.getLogger("rst")

LETTER_VALUES = dict(zip("ABCDEFGHIJKLMNOPQRSTUVWXYZ", (n for n in range(10, 39) if n % 11)))
STRUCTURE = re.compile(r"^[A-Z]{3}[UJZ][0-9]{7}$")

STANDARD_BIC_PREFIXES = frozenset({
    "OOCU", "OOLU", "MSCU", "MEDU", "MAEU", "MRKU", "MRSU", "MSKU", "CMAU", "CGMU",
    "HLCU", "HLXU", "HAMU", "SUDU", "ONEU", "NYKU", "MOLU", "KKLU", "COSU", "CBHU",
    "CSNU", "CSLU", "WHLU", "YMLU", "EGHU", "EITU", "EMCU", "ZIMU", "ZCSU", "SEGU",
    "TCNU", "TCLU", "TGBU", "TEMU", "TRHU", "TRLU", "TLLU", "FCIU", "CAIU", "BMOU",
    "DRYU", "GESU", "UACU", "HDMU", "HASU", "PONU", "APZU", "APLU", "BSIU", "CXDU",
    "DFSU", "FSCU", "GAOU", "GLDU", "INKU", "LTIU", "MAGU", "MSMU", "MSNU", "MWCU",
    "NLLU", "PCIU", "PIDU", "RFCU", "SITU", "SKLU", "SLSU", "SMLU", "TCKU", "TGHU",
    "TIIU", "TINU", "TKRU", "TOLU", "TPHU", "TRIU", "TSSU", "TTNU", "TXGU", "UESU",
    "UETU", "UNIU", "WCIU", "XINU", "FFAU", "FANU", "CCLU", "ATLU", "BLJU", "SMCU",
    "CRXU", "BEAU", "BHCU", "CAXU", "CLHU", "CPVU", "CRSU", "EISU", "EXFU", "FBLU",
    "GATU", "GCSU", "HJMU", "HLBU", "IKSU", "JOTU", "KKTU", "KNLU", "LMCU", "MAXU",
    "MCPU", "MGBU", "NPRU", "NSLU", "PACU", "PGLU", "PILU", "RCLU", "REGU", "RLTU",
    "SAMU", "SCZU", "STXU", "SZLU", "TAHU", "TEXU", "TFCU", "ESDU", "ICNU", "SSNU",
    "KOCU", "IAAU", "GNEU", "ARKU", "ATDU", "JXLU", "HPCU", "LAAU", "EGSU", "YUIU",
    "FDCU", "JFSU", "WHSU", "SPSU", "DPWU", "BALU", "MATU", "TRKU", "SJKU", "DYOU",
    "BOXU", "SBOU", "MODU", "CAAU", "TALU", "TIHU", "MHCU", "FBXU", "CPIU", "SPNU",
    "MLLU", "ANXU", "YMAU", "YMMU", "HDXU", "ZIMZ", "SIKU", "KMTU", "SNKU", "IASU",
    "SMDU", "NSRU", "CHSU", "GRIU", "MACU", "GSLU", "SEKU", "CSQU",
    "TGCU", "CIPU", "MSBU", "BAXU", "CAJU", "ECMU", "ECNU", "HLHU", "SKHU", "MSDU",
    "LYGU", "JEOU", "JALU", "HRHU", "CSGU", "TITU", "MYRU",
})

OSD_WATERMARK_PATTERN = re.compile(
    r"\b(?:CP\s*IP\s*CAM|CPIPCAM|CPIP|IP\s*CAM|CAM|PROOF(?::\s*[A-Z0-9\s()_-]+)?|GATE[-_ ]?(?:IN|OUT)[-_ ]?\d*|ENTRY|EXIT)\b",
    re.IGNORECASE,
)
OSD_TIMESTAMP_PATTERN = re.compile(
    r"\b\d{2}[-./]\d{2}[-./]\d{4}(?:\s+\d{2}[:.]\d{2}[:.]\d{2})?\b|\b\d{2}[:.]\d{2}[:.]\d{2}\b"
)
SIZE_CODE_PATTERN = re.compile(
    r"(?<![A-Z0-9])([1-4LMN])\s*([0-9])\s*([GVRHBUTP])\s*([0-9A-Z])(?![A-Z0-9])",
    re.IGNORECASE,
)


def check_digit(prefix: str) -> int:
    if not re.fullmatch(r"[A-Z]{3}[UJZ][0-9]{6}", prefix):
        raise ValueError("Expected three owner letters, U/J/Z and six serial digits")
    total = sum(
        (int(char) if char.isdigit() else LETTER_VALUES[char]) * (2**index)
        for index, char in enumerate(prefix)
    )
    return (total % 11) % 10


def normalize(text: str) -> str:
    return re.sub(r"[^A-Z0-9]", "", (text or "").upper())


def sanitize_ocr_text(text: str) -> str:
    if not text:
        return ""
    cleaned = OSD_WATERMARK_PATTERN.sub(" ", text)
    cleaned = OSD_TIMESTAMP_PATTERN.sub(" ", cleaned)
    cleaned = re.sub(r"\b(?:1[0-9]|2[0-9]|3[01])(?:0[1-9]|1[0-2])202\d{7,10}\b", " ", cleaned)
    return cleaned.strip()


DATE_LIKE_SERIAL = re.compile(r"^(0[1-9]|[12][0-9]|3[01])(0[1-9]|1[0-2])20$")
OSD_ITEM_PATTERN = re.compile(
    r"\d{1,2}\s*[-./:]\s*\d{1,2}\s*[-./:]\s*\d{2,4}|\bCP\s*IP\s*CAM\b|\bCPIP\s*CAM\b",
    re.IGNORECASE,
)


def serial_looks_like_osd_date(candidate: str) -> bool:
    """Camera OSD prints DD-MM-20YY; a 6-digit serial of the form DDMM20 is almost surely the clock, not a container.

    Only 372 of 1,000,000 possible serials have this shape, so rejecting them costs ~0.04% of real containers
    while eliminating owner-code + timestamp false positives (e.g. BEAU1305207, WHSU1305206).
    """
    return len(candidate) >= 10 and bool(DATE_LIKE_SERIAL.match(candidate[4:10]))


def is_osd_text(text: str) -> bool:
    """True for camera on-screen-display strings (clock/date, camera label, long digit-only runs)."""
    t = (text or "").strip()
    if not t:
        return True
    if OSD_ITEM_PATTERN.search(t):
        return True
    digits = re.sub(r"\D", "", t)
    letters = re.sub(r"[^A-Za-z]", "", t)
    return len(digits) >= 10 and not letters


def validate_or_repair_container(raw_text: str) -> str | None:
    result = _validate_or_repair_container_raw(raw_text)
    if result and serial_looks_like_osd_date(result):
        return None
    return result


def _validate_or_repair_container_raw(raw_text: str) -> str | None:
    """Validates or repairs an OCR string into a valid 11-character ISO 6346 container number."""
    sanitized = sanitize_ocr_text(raw_text)
    if not sanitized:
        return None

    # Direct pattern match first
    pattern = re.compile(
        r"(?<![A-Z0-9])([A-Z][\s-]*[A-Z][\s-]*[A-Z][\s-]*[UJZ])"
        r"((?:[\s-]*[0-9]){6})[\s-]*[\[(|]?\s*([0-9])[\])|]?"
        r"(?![A-Z0-9])"
    )
    for m in pattern.finditer(sanitized.upper()):
        cand = normalize("".join(m.groups()))
        if len(cand) == 11 and STRUCTURE.fullmatch(cand) and check_digit(cand[:10]) == int(cand[10]):
            return cand

    compact = normalize(sanitized)
    if len(compact) >= 14 and SIZE_CODE_PATTERN.fullmatch(compact[-4:]):
        compact = compact[:-4]

    if len(compact) == 11 and STRUCTURE.fullmatch(compact) and check_digit(compact[:10]) == int(compact[10]):
        return compact

    # Checksum-verified single/double character repair for owner letters vs serial digits
    OWNER_REPAIR = {"0": "O", "1": "I", "8": "B", "5": "S", "2": "Z", "6": "G", "4": "A", "7": "T"}
    CATEGORY_REPAIR = {"0": "U", "O": "U", "V": "U", "W": "U", "1": "J", "2": "Z"}
    SERIAL_REPAIR = {"O": "0", "D": "0", "Q": "0", "I": "1", "L": "1", "Z": "2", "S": "5", "G": "6", "B": "8", "A": "4", "T": "7"}
    # Check digit is often printed inside a box ([1], [7], [0], etc.) which OCR reads as T/I/L/J/F/]/|
    CHECK_DIGIT_ALT = {"T": ("1", "7"), "I": ("1",), "L": ("1",), "J": ("1",), "F": ("1", "7"), "O": ("0",), "D": ("0",), "S": ("5",), "B": ("8",), "G": ("6",), "Z": ("2",)}

    windows = []
    if len(compact) == 11:
        windows.append(compact)
    elif len(compact) > 11:
        for i in range(len(compact) - 10):
            windows.append(compact[i : i + 11])
        if len(compact) == 12:
            for drop_idx in (0, 3, 4, 10, 11):
                if drop_idx == 4 and compact[4].isdigit() and compact[5:11].isdigit():
                    continue
                windows.append(compact[:drop_idx] + compact[drop_idx + 1 :])

    valid_candidates = set()
    for w in windows:
        if len(w) != 11:
            continue
        chars = list(w)
        # Apply deterministic position-based normalization (positions 0..2 = letters, 3 = U/J/Z, 4..10 = digits)
        for idx in range(3):
            if chars[idx] in OWNER_REPAIR:
                chars[idx] = OWNER_REPAIR[chars[idx]]
        if chars[3] not in "UJZ" and chars[3] in CATEGORY_REPAIR:
            chars[3] = CATEGORY_REPAIR[chars[3]]
        for idx in range(4, 10):
            if chars[idx] in SERIAL_REPAIR:
                chars[idx] = SERIAL_REPAIR[chars[idx]]
        check_options = CHECK_DIGIT_ALT.get(chars[10], (SERIAL_REPAIR.get(chars[10], chars[10]),))
        for chk in check_options:
            cand = "".join(chars[:10]) + chk
            if STRUCTURE.fullmatch(cand) and check_digit(cand[:10]) == int(cand[10]):
                valid_candidates.add(cand)

    OWNER_LETTER_CONFUSIONS = {
        "I": "MLTHNJ", "M": "NHWI", "N": "MHW", "H": "MNKI", "W": "MN",
        "L": "IT", "T": "ILF", "C": "GO", "G": "CO", "O": "CQD", "Q": "O", "D": "O",
        "B": "REP", "E": "FB", "F": "EPT", "P": "RFB", "R": "BPT",
        "S": "Z", "Z": "S", "U": "VMW", "V": "UY", "Y": "V", "K": "HX", "X": "K",
    }

    if len(valid_candidates) == 1:
        sole = next(iter(valid_candidates))
        if sole[:4] not in STANDARD_BIC_PREFIXES:
            alt_bics = set()
            for idx in range(3):
                for alt in OWNER_LETTER_CONFUSIONS.get(sole[idx], ""):
                    cand_chars = list(sole)
                    cand_chars[idx] = alt
                    cand = "".join(cand_chars)
                    if cand[:4] in STANDARD_BIC_PREFIXES and check_digit(cand[:10]) == int(cand[10]):
                        alt_bics.add(cand)
            if len(alt_bics) == 1:
                return next(iter(alt_bics))
        return sole
    if len(valid_candidates) > 1:
        bic = [c for c in valid_candidates if c[:4] in STANDARD_BIC_PREFIXES]
        if len(bic) == 1:
            return bic[0]

    # Single visually-confused owner letter repair backed by BOTH a known BIC prefix AND exact ISO check digit.
    # Fixes rotated/perspective reads such as "ISNU 859916 9" -> "MSNU8599169".
    bic_repairs = set()
    for w in windows:
        if len(w) != 11:
            continue
        chars = list(w)
        for idx in range(3):
            if chars[idx] in OWNER_REPAIR:
                chars[idx] = OWNER_REPAIR[chars[idx]]
        if chars[3] not in "UJZ" and chars[3] in CATEGORY_REPAIR:
            chars[3] = CATEGORY_REPAIR[chars[3]]
        for idx in range(4, 10):
            if chars[idx] in SERIAL_REPAIR:
                chars[idx] = SERIAL_REPAIR[chars[idx]]
        prefix4 = "".join(chars[:4])
        if not re.fullmatch(r"[A-Z]{3}[UJZ]", prefix4) or prefix4 in STANDARD_BIC_PREFIXES:
            continue
        if not "".join(chars[4:10]).isdigit():
            continue
        check_options = CHECK_DIGIT_ALT.get(chars[10], (SERIAL_REPAIR.get(chars[10], chars[10]),))
        for chk in check_options:
            if not str(chk).isdigit():
                continue
            for idx in range(3):
                for alt in OWNER_LETTER_CONFUSIONS.get(chars[idx], ""):
                    cand_chars = list(chars[:10])
                    cand_chars[idx] = alt
                    cand = "".join(cand_chars) + chk
                    if cand[:4] in STANDARD_BIC_PREFIXES and check_digit(cand[:10]) == int(cand[10]):
                        bic_repairs.add(cand)
    if len(bic_repairs) == 1:
        return next(iter(bic_repairs))
    return None


def infer_missing_check_digit(raw_text: str) -> str | None:
    """When OCR reads all 10 ISO owner+serial chars cleanly but drops the boxed 11th check digit,
    computes the deterministic ISO 6346 check digit for known BIC owner prefixes only.
    """
    sanitized = sanitize_ocr_text(raw_text)
    if not sanitized:
        return None
    pattern = re.compile(r"(?<![A-Z0-9])([A-Z]{3}[UJZ])[\s-]*([0-9]{6})(?![\s-]*[0-9])")
    matches = []
    for m in pattern.finditer(sanitized.upper()):
        if m.group(1) not in STANDARD_BIC_PREFIXES:
            continue
        prefix10 = m.group(1) + m.group(2)
        candidate = prefix10 + str(check_digit(prefix10))
        if not serial_looks_like_osd_date(candidate):
            matches.append(candidate)
    unique = list(dict.fromkeys(matches))
    return unique[0] if len(unique) == 1 else None


def ocr_item_height(item) -> float:
    """Text height in pixels of one RapidOCR item `[polygon, text, score]` (shorter polygon edge)."""
    try:
        (x0, y0), (x1, y1), (x2, y2) = item[0][0], item[0][1], item[0][2]
        return float(min(math.hypot(x1 - x0, y1 - y0), math.hypot(x2 - x1, y2 - y1)))
    except Exception:
        return 0.0


def ocr_item_center(item) -> tuple[float, float] | None:
    """Center `(cx, cy)` of one RapidOCR item polygon, or `None` if unavailable."""
    try:
        pts = item[0]
        xs = [float(p[0]) for p in pts]
        ys = [float(p[1]) for p in pts]
        return (sum(xs) / len(xs), sum(ys) / len(ys))
    except Exception:
        return None


def ocr_item_bbox(item) -> tuple[float, float, float, float] | None:
    """Axis-aligned `(x1, y1, x2, y2)` bounding box of one RapidOCR item polygon."""
    try:
        pts = item[0]
        xs = [float(p[0]) for p in pts]
        ys = [float(p[1]) for p in pts]
        if not xs or not ys:
            return None
        return (min(xs), min(ys), max(xs), max(ys))
    except Exception:
        return None


def compute_bbox_center_score(bbox, width: int, height: int) -> float:
    """Returns 0..1 score favoring well-centered boxes and penalizing edge-clipped markings."""
    if bbox is None or width <= 0 or height <= 0:
        return 0.5
    try:
        x1, y1, x2, y2 = [float(v) for v in bbox[:4]]
    except Exception:
        return 0.5
    cx = (x1 + x2) / 2.0
    cy = (y1 + y2) / 2.0
    dist = math.hypot((cx / width - 0.5) * 2.0, (cy / height - 0.5) * 2.0)
    score = max(0.0, 1.0 - dist / 1.41421356)
    if x1 <= 0.04 * width or x2 >= 0.96 * width or y1 <= 0.04 * height or y2 >= 0.96 * height:
        score *= 0.55
    return round(max(0.0, min(1.0, score)), 4)


def _tokens_spatially_close(a_center, a_size: float, b_center, b_size: float) -> bool:
    """True when two OCR tokens belong to the same container marking block (prevents cross-container pairing)."""
    if a_center is None or b_center is None:
        return True
    ref = max(a_size, b_size, 12.0)
    dx = abs(a_center[0] - b_center[0])
    dy = abs(a_center[1] - b_center[1])
    return dy <= ref * 4.5 and dx <= ref * 18.0


def collect_container_candidates(items) -> list[dict]:
    """Builds ISO-valid container candidates from RapidOCR items, ignoring camera OSD text.

    Each candidate carries the pixel height and bounding box of the text it came from. Text on the container
    held by the spreader is physically nearest to the camera, so it is the largest; neighbouring stacks read smaller.
    """
    clean = []
    for it in items or []:
        if len(it) < 3 or not it[1]:
            continue
        text = str(it[1])
        if is_osd_text(text):
            continue
        clean.append((text, float(it[2]), ocr_item_height(it), ocr_item_center(it), ocr_item_bbox(it)))
    if not clean:
        return []

    def size_for(number: str) -> float:
        owner, serial = number[:4], number[4:10]
        sizes = [s for t, _, s, _, _ in clean if owner in normalize(t) or serial in normalize(t)]
        return max(sizes) if sizes else 0.0

    def bbox_for(number: str, explicit_boxes=None) -> tuple[float, float, float, float] | None:
        boxes = [b for b in (explicit_boxes or []) if b is not None]
        if not boxes:
            owner, serial = number[:4], number[4:10]
            boxes = [b for t, _, _, _, b in clean if b is not None and (owner in normalize(t) or serial in normalize(t))]
        if not boxes:
            boxes = [b for _, _, _, _, b in clean if b is not None]
        if not boxes:
            return None
        return (
            min(b[0] for b in boxes),
            min(b[1] for b in boxes),
            max(b[2] for b in boxes),
            max(b[3] for b in boxes),
        )

    found: dict[tuple, dict] = {}

    def add(number, conf, inferred, explicit_boxes=None):
        if not number or serial_looks_like_osd_date(number):
            return
        entry = {
            "number": number,
            "conf": float(conf),
            "size": size_for(number),
            "inferred": inferred,
            "bbox": bbox_for(number, explicit_boxes),
        }
        key = (number, inferred)
        prev = found.get(key)
        if prev is None or (entry["size"], entry["conf"]) > (prev["size"], prev["conf"]):
            found[key] = entry

    for text, conf, _, _, box in clean:
        valid = validate_or_repair_container(text)
        if valid:
            add(valid, conf, False, [box])
        elif conf >= 0.80:
            add(infer_missing_check_digit(text), conf, True, [box])

    owners = [(t, c, s, pos, box) for t, c, s, pos, box in clean if re.fullmatch(r"[A-Z]{3}[UJZ]", normalize(t))]
    digit_tokens = [(t, c, s, pos, box) for t, c, s, pos, box in clean if len(re.sub(r"\D", "", t)) == 6 and not re.search(r"[A-Za-z]", t)]
    check_tokens = [(t, c, s, pos, box) for t, c, s, pos, box in clean if len(re.sub(r"\D", "", t)) == 1 and len(normalize(t)) <= 2]
    long_digit_tokens = [(t, c, s, pos, box) for t, c, s, pos, box in clean if len(re.sub(r"\D", "", t)) >= 6 and not re.search(r"[A-Za-z]", t)]
    for ot, oc, osz, opos, obox in owners:
        for nt, nc, nsz, npos, nbox in long_digit_tokens:
            if _tokens_spatially_close(opos, osz, npos, nsz):
                add(validate_or_repair_container(f"{ot} {nt}"), (oc + nc) / 2.0, False, [obox, nbox])
        for dt, dc, dsz, dpos, dbox in digit_tokens:
            if not _tokens_spatially_close(opos, osz, dpos, dsz):
                continue
            for ct, cc, csz, cpos, cbox in check_tokens:
                if _tokens_spatially_close(dpos, dsz, cpos, csz):
                    add(validate_or_repair_container(f"{ot} {dt} {ct}"), (oc + dc + cc) / 3.0, False, [obox, dbox, cbox])

    if not found:
        joined = " ".join(t for t, _, _, _, _ in clean)
        avg = sum(c for _, c, _, _, _ in clean) / len(clean)
        add(validate_or_repair_container(joined), avg, False)
        if not found and avg >= 0.80:
            add(infer_missing_check_digit(joined), avg, True)
    return list(found.values())


def choose_best_candidate(candidates: list[dict], frame_size: tuple[int, int] | None = None) -> dict | None:
    """Prefers checksum-verified reads, then the largest text (nearest container), then framing/confidence."""
    if not candidates:
        return None
    pool = [c for c in candidates if not c["inferred"]] or list(candidates)
    top = max(c["size"] for c in pool)
    near = [c for c in pool if c["size"] >= 0.85 * top]
    if frame_size is None:
        return max(near, key=lambda c: c["conf"])
    fw, fh = frame_size
    return max(
        near,
        key=lambda c: (round(c["conf"], 2) + 0.08 * compute_bbox_center_score(c.get("bbox"), fw, fh), c["conf"]),
    )


def _ensure_nms_available():
    try:
        import numpy as np
        if not hasattr(np, "bool"):
            np.bool = np.bool_
        if not hasattr(np, "int"):
            np.int = int
        if not hasattr(np, "float"):
            np.float = float
    except Exception:
        pass
    try:
        import torch
        import torchvision
        dummy_b = torch.tensor([[0.0, 0.0, 10.0, 10.0]], device="cpu")
        dummy_s = torch.tensor([0.9], device="cpu")
        torchvision.ops.nms(dummy_b, dummy_s, 0.5)
    except Exception:
        try:
            import torch
            import torchvision

            def _tensor_nms(boxes, scores, iou_threshold):
                if boxes.numel() == 0:
                    return torch.empty((0,), dtype=torch.int64, device=boxes.device)
                x1, y1, x2, y2 = boxes[:, 0], boxes[:, 1], boxes[:, 2], boxes[:, 3]
                areas = (x2 - x1) * (y2 - y1)
                order = scores.argsort(descending=True)
                keep = []
                while order.numel() > 0:
                    if order.numel() == 1:
                        keep.append(order.item())
                        break
                    i = order[0].item()
                    keep.append(i)
                    xx1 = torch.maximum(x1[i], x1[order[1:]])
                    yy1 = torch.maximum(y1[i], y1[order[1:]])
                    xx2 = torch.minimum(x2[i], x2[order[1:]])
                    yy2 = torch.minimum(y2[i], y2[order[1:]])
                    w = torch.clamp(xx2 - xx1, min=0)
                    h = torch.clamp(yy2 - yy1, min=0)
                    inter = w * h
                    ovr = inter / (areas[i] + areas[order[1:]] - inter)
                    inds = torch.where(ovr <= iou_threshold)[0]
                    order = order[inds + 1]
                return torch.tensor(keep, dtype=torch.int64, device=boxes.device)

            torchvision.ops.nms = _tensor_nms
            if hasattr(torchvision.ops, "boxes"):
                torchvision.ops.boxes.nms = _tensor_nms
        except Exception:
            pass


def detect_low_light_hsv(image) -> tuple[bool, dict]:
    """HSV Value-channel low-light & blackout heuristic (<1ms).
    Inspects brightness (V) and dark-pixel ratio (V < 50) to trigger low-light boost & lower thresholds.
    Supports both OpenCV BGR arrays and PIL Images.
    """
    if image is None:
        return False, {"mean_v": 0.0, "dark_ratio": 1.0, "glare_ratio": 0.0}
    try:
        import cv2
        import numpy as np

        if getattr(image, "size", 0) == 0:
            return False, {"mean_v": 0.0, "dark_ratio": 1.0, "glare_ratio": 0.0}
        hsv = cv2.cvtColor(image, cv2.COLOR_BGR2HSV)
        v = hsv[:, :, 2]
        total = float(v.size) or 1.0
        mean_v = float(v.mean())
        dark_ratio = float(np.count_nonzero(v < 50)) / total
        glare_ratio = float(np.count_nonzero(v > 240)) / total
    except ImportError:
        from PIL import Image

        pil_img = image if isinstance(image, Image.Image) else Image.open(image)
        v_band = pil_img.convert("HSV").split()[2]
        hist = v_band.histogram()
        total = float(sum(hist)) or 1.0
        mean_v = sum(i * count for i, count in enumerate(hist)) / total
        dark_ratio = sum(hist[:50]) / total
        glare_ratio = sum(hist[241:]) / total

    is_low_light = mean_v < 85.0 or dark_ratio > 0.50
    return is_low_light, {
        "mean_v": round(mean_v, 2),
        "dark_ratio": round(dark_ratio, 4),
        "glare_ratio": round(glare_ratio, 4),
    }


def enhance_low_light_hsv(image, gamma: float = 0.45):
    """Adaptive HSV V-channel gamma LUT boost + floodlight glare clamp + CLAHE + unsharp mask."""
    if image is None:
        return image
    try:
        import cv2
        import numpy as np

        if getattr(image, "size", 0) == 0:
            return image
        hsv = cv2.cvtColor(image, cv2.COLOR_BGR2HSV)
        h, s, v = cv2.split(hsv)
        v = np.where(v > 245, 230, v).astype(np.uint8)
        lut = np.array([min(255, int(((i / 255.0) ** gamma) * 255.0)) for i in range(256)], dtype=np.uint8)
        v_gamma = cv2.LUT(v, lut)
        v_clahe = cv2.createCLAHE(clipLimit=3.5, tileGridSize=(8, 8)).apply(v_gamma)
        boosted = cv2.cvtColor(cv2.merge((h, s, v_clahe)), cv2.COLOR_HSV2BGR)
        blurred = cv2.GaussianBlur(boosted, (0, 0), 1.2)
        return cv2.addWeighted(boosted, 1.35, blurred, -0.35, 0)
    except ImportError:
        from PIL import Image, ImageFilter, ImageOps

        pil_img = image if isinstance(image, Image.Image) else Image.open(image)
        h, s, v = pil_img.convert("HSV").split()
        lut = [min(255, int(((min(i, 230) / 255.0) ** gamma) * 255.0)) for i in range(256)]
        v_boosted = ImageOps.autocontrast(v.point(lut))
        merged = Image.merge("HSV", (h, s, v_boosted)).convert("RGB")
        return merged.filter(ImageFilter.UnsharpMask(radius=1.2, percent=135, threshold=2))


def enhance_low_contrast_daylight(image):
    """LAB L-channel CLAHE + unsharp mask for faded grey-on-silver/white daylight reefer roofs
    and pink/magenta IR-cut tinted frames."""
    if image is None:
        return image
    try:
        import cv2
        import numpy as np

        if isinstance(image, np.ndarray):
            if image.size == 0:
                return image
            work = image
            # Neutralize pink/magenta IR-cut filter cast (R significantly higher than G)
            if work.ndim == 3 and work.shape[2] >= 3:
                mean_g = float(work[:, :, 1].mean())
                mean_r = float(work[:, :, 2].mean())
                if mean_r - mean_g > 30.0:
                    gray = cv2.cvtColor(work, cv2.COLOR_BGR2GRAY)
                    work = cv2.cvtColor(gray, cv2.COLOR_GRAY2BGR)
            lab = cv2.cvtColor(work, cv2.COLOR_BGR2LAB)
            l, a, b = cv2.split(lab)
            l_clahe = cv2.createCLAHE(clipLimit=4.0, tileGridSize=(8, 8)).apply(l)
            boosted = cv2.cvtColor(cv2.merge((l_clahe, a, b)), cv2.COLOR_LAB2BGR)
            blurred = cv2.GaussianBlur(boosted, (0, 0), 1.2)
            return cv2.addWeighted(boosted, 1.45, blurred, -0.45, 0)
    except ImportError:
        pass
    from PIL import Image, ImageFilter, ImageOps

    pil_img = image if isinstance(image, Image.Image) else Image.open(image)
    contrasted = ImageOps.autocontrast(pil_img.convert("RGB"), cutoff=1)
    return contrasted.filter(ImageFilter.UnsharpMask(radius=1.2, percent=145, threshold=2))


def prepare_ocr_crop(image, low_light: bool = False):
    """Upscale and apply CLAHE (plus HSV V-channel boost in low light) for container markings."""
    if image is None:
        return image
    try:
        import cv2

        if getattr(image, "size", 0) == 0:
            return image
        h, w = image.shape[:2]
        if max(h, w) < 600:
            scale = 3.0 if min(h, w) < 160 else 2.0
            enlarged = cv2.resize(image, None, fx=scale, fy=scale, interpolation=cv2.INTER_CUBIC)
        else:
            enlarged = image
        if low_light:
            enlarged = enhance_low_light_hsv(enlarged, gamma=0.45)
        lab = cv2.cvtColor(enlarged, cv2.COLOR_BGR2LAB)
        l, a, b = cv2.split(lab)
        l = cv2.createCLAHE(clipLimit=3.0 if low_light else 2.0, tileGridSize=(8, 8)).apply(l)
        return cv2.cvtColor(cv2.merge((l, a, b)), cv2.COLOR_LAB2BGR)
    except ImportError:
        from PIL import Image

        pil_img = image if isinstance(image, Image.Image) else Image.open(image)
        w, h = pil_img.size
        scale = 3 if min(h, w) < 160 else 2
        enlarged = pil_img.resize((w * scale, h * scale), Image.Resampling.BICUBIC)
        return enhance_low_light_hsv(enlarged, gamma=0.45) if low_light else enlarged


def prepare_inverted_ocr_crop(image):
    """Inverted high-contrast polarity crop for white stencils on dark/blackout container walls."""
    if image is None:
        return image
    try:
        import cv2

        if getattr(image, "size", 0) == 0:
            return image
        boosted = prepare_ocr_crop(image, low_light=True)
        gray = cv2.cvtColor(boosted, cv2.COLOR_BGR2GRAY)
        inv = cv2.bitwise_not(gray)
        return cv2.cvtColor(inv, cv2.COLOR_GRAY2BGR)
    except ImportError:
        from PIL import ImageOps

        boosted = prepare_ocr_crop(image, low_light=True)
        return ImageOps.invert(boosted.convert("L")).convert("RGB")


def _unrotate_bbox(
    bx1: float,
    by1: float,
    bx2: float,
    by2: float,
    rot_deg: int,
    crop_w: int,
    crop_h: int,
) -> tuple[float, float, float, float]:
    """Maps a bbox detected on a clockwise-rotated (0/90/180/270) image back to 0° crop coordinates."""
    rot = int(rot_deg or 0) % 360
    if rot == 90:
        nx1, ny1, nx2, ny2 = by1, crop_h - bx2, by2, crop_h - bx1
    elif rot == 180:
        nx1, ny1, nx2, ny2 = crop_w - bx2, crop_h - by2, crop_w - bx1, crop_h - by1
    elif rot == 270:
        nx1, ny1, nx2, ny2 = crop_w - by2, bx1, crop_w - by1, bx2
    else:
        nx1, ny1, nx2, ny2 = bx1, by1, bx2, by2
    x1 = max(0.0, min(float(crop_w), float(min(nx1, nx2))))
    y1 = max(0.0, min(float(crop_h), float(min(ny1, ny2))))
    x2 = max(x1, min(float(crop_w), float(max(nx1, nx2))))
    y2 = max(y1, min(float(crop_h), float(max(ny1, ny2))))
    return (x1, y1, x2, y2)


class TensorRTInferSession:
    """TensorRT GPU Execution Session for RapidOCR PP-OCRv4 engines (`det_ppocrv4.engine`, `rec_ppocrv4.engine`)."""

    def __init__(self, engine_path: str | Path, fallback_session: Any = None):
        import tensorrt as trt
        import torch

        self.engine_path = Path(engine_path)
        if not self.engine_path.is_file():
            raise FileNotFoundError(f"TensorRT engine not found: {self.engine_path}")
        self.fallback_session = fallback_session
        self.trt_logger = trt.Logger(trt.Logger.WARNING)
        with open(self.engine_path, "rb") as f:
            runtime = trt.Runtime(self.trt_logger)
            self.engine = runtime.deserialize_cuda_engine(f.read())
        self.context = self.engine.create_execution_context()
        self._lock = threading.Lock()
        try:
            profile = self.engine.get_profile_shape(0, 0)
            self.min_shape, self.opt_shape, self.max_shape = profile[0], profile[1], profile[2]
        except Exception:
            self.min_shape = (1, 3, 48, 64)
            self.max_shape = (4, 3, 48, 960)

    def _run_single_chunk(self, chunk):
        import numpy as np
        import torch

        shape = chunk.shape
        self.context.set_binding_shape(0, shape)
        input_tensor = torch.from_numpy(chunk).cuda()
        out_shape = tuple(self.context.get_binding_shape(1))
        output_tensor = torch.empty(out_shape, dtype=torch.float32, device="cuda")
        self.context.execute_v2([int(input_tensor.data_ptr()), int(output_tensor.data_ptr())])
        torch.cuda.synchronize()
        return output_tensor.cpu().numpy()

    def __call__(self, input_data):
        import numpy as np

        if not input_data.flags.c_contiguous or input_data.dtype != np.float32:
            input_data = np.ascontiguousarray(input_data, dtype=np.float32)
        shape = input_data.shape
        if len(shape) == 4:
            b, _, h, w = shape
            min_b, _, min_h, min_w = self.min_shape
            max_b, _, max_h, max_w = self.max_shape
            if h < min_h or h > max_h or w < min_w or w > max_w:
                if self.fallback_session is not None:
                    return self.fallback_session(input_data)
            with self._lock:
                try:
                    if b > max_b:
                        results = [self._run_single_chunk(input_data[i : i + max_b]) for i in range(0, b, max_b)]
                        return [np.concatenate(results, axis=0)]
                    return [self._run_single_chunk(input_data)]
                except Exception:
                    if self.fallback_session is not None:
                        return self.fallback_session(input_data)
                    raise
        with self._lock:
            return [self._run_single_chunk(input_data)]


class YoloContainerOCR:
    """End-to-end YOLOv8 + PP-OCRv4 (TensorRT / ONNX) container recognition adapter."""

    DEFAULT_SEARCH_DIRS = (
        Path("models"),
        Path("/home/arctec/RST_application/models"),
        Path("/home/arctec/Downloads/sarweshar/models"),
        Path("/home/arctec/Downloads/sarweshar/backend/models"),
    )

    def __init__(self, models_dir: str | Path | None = None, confidence_threshold: float = 0.25):
        self.confidence_threshold = confidence_threshold
        self.search_dirs = ([Path(models_dir)] if models_dir else []) + list(self.DEFAULT_SEARCH_DIRS)
        self._lock = threading.Lock()
        self._yolo = None
        self._yolo_device = "cpu"
        self._ocr = None
        self._sarweshar_ocr = None
        self._initialized = False
        self._tls = threading.local()

    def _find_model_file(self, filenames: tuple[str, ...]) -> Path | None:
        for d in self.search_dirs:
            for name in filenames:
                candidate = d / name
                if candidate.is_file():
                    return candidate
        return None

    def _ensure_initialized(self):
        if self._initialized:
            return
        with self._lock:
            if self._initialized:
                return
            _ensure_nms_available()
            has_cuda = False
            try:
                import torch
                has_cuda = torch.cuda.is_available()
            except Exception:
                has_cuda = False

            self._yolo_device = 0 if has_cuda else "cpu"

            # 1. Load YOLOv8 (prefer TensorRT best.engine on CUDA, else best.onnx / best.pt)
            yolo_candidates = ("best.engine", "best.pt", "best.onnx") if has_cuda else ("best.pt", "best.onnx")
            yolo_path = self._find_model_file(yolo_candidates)
            if yolo_path is not None:
                try:
                    from ultralytics import YOLO
                    self._yolo = YOLO(str(yolo_path), task="detect")
                    logger.info(f"[YOLO-OCR] Loaded YOLOv8 detector: {yolo_path} (device={self._yolo_device})")
                except Exception as exc:
                    logger.warning(f"[YOLO-OCR] Primary YOLO load failed ({yolo_path}): {exc}")
                    fallback_pt = self._find_model_file(("best.pt", "best.onnx"))
                    if fallback_pt and fallback_pt != yolo_path:
                        from ultralytics import YOLO
                        self._yolo = YOLO(str(fallback_pt), task="detect")

            # 2. Load PP-OCRv4 (RapidOCR + TensorRT engines if available)
            try:
                from rapidocr_onnxruntime import RapidOCR
                self._ocr = RapidOCR(det_limit_type="max", det_limit_side_len=960, intra_op_num_threads=4, inter_op_num_threads=1)
                if has_cuda:
                    rec_engine = self._find_model_file(("rec_ppocrv4.engine",))
                    det_engine = self._find_model_file(("det_ppocrv4.engine",))
                    if rec_engine is not None:
                        try:
                            self._ocr.text_rec.session = TensorRTInferSession(rec_engine, fallback_session=self._ocr.text_rec.session)
                            logger.info(f"[YOLO-OCR] Activated TensorRT text recognizer: {rec_engine}")
                        except Exception as exc:
                            logger.warning(f"[YOLO-OCR] TensorRT rec init fallback: {exc}")
                    if det_engine is not None:
                        try:
                            self._ocr.text_det.infer = TensorRTInferSession(det_engine, fallback_session=self._ocr.text_det.infer)
                            logger.info(f"[YOLO-OCR] Activated TensorRT text detector: {det_engine}")
                        except Exception as exc:
                            logger.warning(f"[YOLO-OCR] TensorRT det init fallback: {exc}")
            except Exception as exc:
                logger.warning(f"[YOLO-OCR] RapidOCR init notice: {exc}")

            # 3. Also bind advanced stacked/vertical OCR reader from sarweshar if present on EdgeBox
            sarweshar_backend = Path("/home/arctec/Downloads/sarweshar/backend")
            if sarweshar_backend.is_dir():
                try:
                    if str(sarweshar_backend) not in sys.path:
                        sys.path.insert(0, str(sarweshar_backend))
                    from app.ocr.ocr_engine import PaddleOCREngine
                    self._sarweshar_ocr = PaddleOCREngine()
                except Exception:
                    self._sarweshar_ocr = None

            self._initialized = True

    def warmup(self) -> float:
        """Pre-warms YOLOv8 and PP-OCRv4 TensorRT/ONNX engines in GPU RAM so runtime inference takes ~25-40ms."""
        import numpy as np

        t0 = time.monotonic()
        self._ensure_initialized()
        dummy = np.zeros((320, 320, 3), dtype=np.uint8)
        try:
            if self._yolo is not None:
                self._yolo.predict(source=dummy, conf=0.5, imgsz=320, device=self._yolo_device, verbose=False)
            if self._ocr is not None:
                self._ocr(dummy)
        except Exception as exc:
            logger.debug(f"[YOLO-OCR] Warmup pass note: {exc}")
        elapsed_ms = round((time.monotonic() - t0) * 1000, 1)
        logger.info(f"[YOLO-OCR] GPU/CPU models pre-warmed in {elapsed_ms} ms")
        return elapsed_ms

    def _read_crop_text(self, crop_bgr, low_light: bool = False) -> tuple[str | None, float]:
        """Runs PP-OCRv4 on a BGR image/crop across 0°, 180°, 90°, and 270° orientations plus low-light variants.

        Candidates from raw orientations are pooled and ranked (verified first, then largest text,
        then framing/confidence) so vertical spreader markings read cleanly and a neighbouring stack read
        cannot pre-empt the container held by the spreader. Winning height (px), crop-relative bbox, and
        clockwise rotation (0/90/180/270) are stored on `_tls`.
        """
        import cv2

        crop_is_dark, _ = detect_low_light_hsv(crop_bgr)
        use_low_light = low_light or crop_is_dark
        crop_180 = cv2.rotate(crop_bgr, cv2.ROTATE_180)
        crop_90 = cv2.rotate(crop_bgr, cv2.ROTATE_90_CLOCKWISE)
        crop_270 = cv2.rotate(crop_bgr, cv2.ROTATE_90_COUNTERCLOCKWISE)
        crop_h = max(1, int(crop_bgr.shape[0]))
        crop_w = max(1, int(crop_bgr.shape[1]))
        is_full_frame = max(crop_h, crop_w) >= 1200
        is_vertical = crop_h > crop_w * 1.15

        def _deskew_partial_candidates(img_v, items, rot_deg: int):
            """If PP-OCRv4 found a large tilted partial container line (e.g. 'ESDU 70052' at -33 deg),
            deskew that line horizontally with generous padding and re-read to recover clipped digits."""
            import numpy as np

            if not items:
                return []
            base_h, base_w = (crop_w, crop_h) if rot_deg in (90, 270) else (crop_h, crop_w)
            out = []
            checked = 0
            for poly, txt, score in items:
                if checked >= 2:
                    break
                if not poly or len(poly) < 4:
                    continue
                h_px = ocr_item_height((poly, txt, score))
                if h_px < 62.0:
                    continue
                clean = normalize(sanitize_ocr_text(txt))
                if not re.search(r"[A-Z]{3}[UJZ]\d{4,6}", clean):
                    continue
                pts = np.array(poly, dtype=np.float32)
                dx, dy = float(pts[1][0] - pts[0][0]), float(pts[1][1] - pts[0][1])
                angle = math.degrees(math.atan2(dy, dx))
                if abs(angle) < 12.0 or abs(angle) > 78.0:
                    continue
                checked += 1
                cx, cy = float(pts[:, 0].mean()), float(pts[:, 1].mean())
                w_px = float(math.hypot(dx, dy))
                M = cv2.getRotationMatrix2D((cx, cy), angle, 1.0)
                rot = cv2.warpAffine(img_v, M, (img_v.shape[1], img_v.shape[0]), flags=cv2.INTER_CUBIC)
                x1 = max(0, int(cx - w_px * 1.15))
                x2 = min(img_v.shape[1], int(cx + w_px * 1.15))
                y1 = max(0, int(cy - h_px * 1.15))
                y2 = min(img_v.shape[0], int(cy + h_px * 1.15))
                if x2 - x1 < 40 or y2 - y1 < 20:
                    continue
                sub_crop = prepare_ocr_crop(rot[y1:y2, x1:x2], low_light=use_low_light)
                try:
                    sub_items, _ = self._ocr(sub_crop)
                except Exception:
                    continue
                sub_cands = collect_container_candidates(sub_items)
                xs = [float(p[0]) for p in poly]
                ys = [float(p[1]) for p in poly]
                orig_bbox = _unrotate_bbox(min(xs), min(ys), max(xs), max(ys), rot_deg, crop_w, crop_h)
                for cand in sub_cands:
                    cand["size"] = h_px
                    cand["bbox"] = orig_bbox
                    cand["rotation_deg"] = int(rot_deg) % 360
                    out.append(cand)
            return out

        def _candidates_for(variant, rot_deg: int = 0):
            try:
                items, _ = self._ocr(variant)
            except Exception:
                return []
            base_h, base_w = (crop_w, crop_h) if rot_deg in (90, 270) else (crop_h, crop_w)
            scale_y = max(0.01, float(variant.shape[0]) / max(1, base_h))
            scale_x = max(0.01, float(variant.shape[1]) / max(1, base_w))
            found = collect_container_candidates(items)
            for cand in found:
                cand["size"] = cand["size"] / scale_y
                if cand.get("bbox"):
                    bx1, by1, bx2, by2 = cand["bbox"]
                    cand["bbox"] = _unrotate_bbox(
                        bx1 / scale_x,
                        by1 / scale_y,
                        bx2 / scale_x,
                        by2 / scale_y,
                        rot_deg,
                        crop_w,
                        crop_h,
                    )
                cand["rotation_deg"] = int(rot_deg) % 360
            if is_full_frame:
                found = [c for c in found if c["size"] >= 62.0]
                if not found and scale_x == 1.0 and scale_y == 1.0:
                    found = _deskew_partial_candidates(variant, items, rot_deg)
            return found

        def _accept(best):
            self._tls.last_found_height = round(float(best["size"]), 1)
            self._tls.last_found_bbox = best.get("bbox")
            self._tls.last_found_rotation = int(best.get("rotation_deg", 0))
            return best["number"], round(float(best["conf"]), 4)

        orient_pairs = (
            [(crop_90, 90), (crop_270, 270), (crop_bgr, 0), (crop_180, 180)]
            if is_vertical
            else [(crop_bgr, 0), (crop_180, 180), (crop_90, 90), (crop_270, 270)]
        )

        if self._ocr is not None:
            if is_vertical:
                pooled = (
                    _candidates_for(crop_90, 90)
                    + _candidates_for(crop_270, 270)
                    + _candidates_for(crop_bgr, 0)
                    + _candidates_for(crop_180, 180)
                )
                best = choose_best_candidate(pooled, frame_size=(crop_w, crop_h))
            else:
                pooled = _candidates_for(crop_bgr, 0) + _candidates_for(crop_180, 180)
                best = choose_best_candidate(pooled, frame_size=(crop_w, crop_h))
                if best is None or best.get("inferred"):
                    pooled = pooled + _candidates_for(crop_90, 90) + _candidates_for(crop_270, 270)
                    best = choose_best_candidate(pooled, frame_size=(crop_w, crop_h))
            if best:
                return _accept(best)

            if is_full_frame:
                if use_low_light:
                    rest = [
                        (lambda img=img_v: enhance_low_light_hsv(img), rdeg)
                        for img_v, rdeg in orient_pairs[:2]
                    ]
                else:
                    rest = []
            else:
                rest = [
                    (lambda img=img_v: prepare_ocr_crop(img, low_light=False), rdeg)
                    for img_v, rdeg in orient_pairs
                ]
                rest.extend([
                    (lambda img=img_v: enhance_low_contrast_daylight(img), rdeg)
                    for img_v, rdeg in orient_pairs[:2]
                ])
                rest.extend([
                    (lambda img=img_v: prepare_ocr_crop(img, low_light=True), rdeg)
                    for img_v, rdeg in orient_pairs
                ])
                if use_low_light:
                    rest.extend([
                        (lambda img=img_v: prepare_inverted_ocr_crop(img), rdeg)
                        for img_v, rdeg in orient_pairs
                    ])
                def _upscale_sharpen_crop(src):
                    sh, sw = src.shape[:2]
                    if max(sh, sw) >= 1200:
                        return src
                    up = cv2.resize(src, (sw * 2, sh * 2), interpolation=cv2.INTER_CUBIC)
                    blur = cv2.GaussianBlur(up, (0, 0), sigmaX=1.5)
                    sharp = cv2.addWeighted(up, 1.5, blur, -0.5, 0)
                    return enhance_low_contrast_daylight(sharp)
                rest.extend([
                    (lambda img=img_v: _upscale_sharpen_crop(img), rdeg)
                    for img_v, rdeg in orient_pairs
                ])
            for make_variant, rdeg in rest:
                try:
                    best = choose_best_candidate(_candidates_for(make_variant(), rdeg), frame_size=(crop_w, crop_h))
                except Exception:
                    continue
                if best:
                    return _accept(best)

        # Secondary fallback: Jetson TensorRT PaddleOCREngine on tight crops only
        # (never on uncropped full frames, where it bypasses the text-height filter and reads distant stacks).
        if self._sarweshar_ocr is not None and not is_full_frame:
            sarweshar_candidates = list(orient_pairs)
            if use_low_light:
                sarweshar_candidates.extend([(enhance_low_light_hsv(img_v), rdeg) for img_v, rdeg in orient_pairs])
            else:
                sarweshar_candidates.extend([(enhance_low_contrast_daylight(img_v), rdeg) for img_v, rdeg in orient_pairs])
            for candidate_img, rdeg in sarweshar_candidates:
                try:
                    res = self._sarweshar_ocr.read(candidate_img)
                    if res and getattr(res, "raw_text", ""):
                        validated = validate_or_repair_container(res.raw_text)
                        if validated:
                            self._tls.last_found_height = None
                            self._tls.last_found_bbox = (0.0, 0.0, float(crop_w), float(crop_h))
                            self._tls.last_found_rotation = int(rdeg)
                            return validated, float(res.confidence)
                except Exception:
                    pass

        return None, 0.0

    def _detect_yolo_boxes(self, frame, conf_thresh: float, width: int, height: int):
        number_boxes = []
        container_boxes = []
        detections = []
        if self._yolo is None:
            return number_boxes, container_boxes, detections
        results = self._yolo.predict(
            source=frame,
            conf=conf_thresh,
            imgsz=640,
            device=self._yolo_device,
            verbose=False,
            rect=False,
        )
        for result in results:
            if result.boxes is None:
                continue
            for box in result.boxes:
                raw_name = str(result.names[int(box.cls.item())]).lower()
                if raw_name in ("class0", "0", "container_object", "container"):
                    label = "container"
                elif raw_name in ("class1", "1", "cointainer", "container_number"):
                    label = "container_number"
                elif raw_name in ("class2", "2", "feet", "iso_code"):
                    label = "iso_code"
                else:
                    label = raw_name
                conf = float(box.conf.item())
                x1, y1, x2, y2 = [float(v) for v in box.xyxy[0].tolist()]
                x1, y1 = max(0.0, x1), max(0.0, y1)
                x2, y2 = min(float(width), x2), min(float(height), y2)
                bw, bh = x2 - x1, y2 - y1
                if bw <= 0 or bh <= 0:
                    continue
                if label == "container_number":
                    if bw < 32.0 or bh < 10.0:
                        continue
                    if width >= 1280 and height >= 720:
                        if x1 >= 0.72 * width and y2 <= 0.12 * height:
                            continue
                        if x2 <= 0.22 * width and y1 >= 0.88 * height:
                            continue
                    number_boxes.append((conf, (int(x1), int(y1), int(x2), int(y2))))
                elif label == "container":
                    container_boxes.append((conf, (int(x1), int(y1), int(x2), int(y2))))
                detections.append({"label": label, "confidence": round(conf, 4), "bbox": [round(x1, 1), round(y1, 1), round(x2, 1), round(y2, 1)]})
        return number_boxes, container_boxes, detections

    def recognize_with_details(self, image_input: str | Path | bytes) -> dict:
        """Runs YOLOv8 detection + PP-OCRv4 recognition with HSV low-light boost & silhouette fallback."""
        import cv2
        import numpy as np

        t0 = time.monotonic()
        self._ensure_initialized()

        if isinstance(image_input, (str, Path)):
            img = cv2.imread(str(image_input))
        elif isinstance(image_input, (bytes, bytearray)):
            arr = np.frombuffer(image_input, dtype=np.uint8)
            img = cv2.imdecode(arr, cv2.IMREAD_COLOR)
        else:
            img = image_input

        if img is None or getattr(img, "size", 0) == 0:
            raise ValueError("Invalid or unreadable image input for YOLO-OCR")

        height, width = img.shape[:2]
        is_low_light, light_metrics = detect_low_light_hsv(img)
        active_conf = min(self.confidence_threshold, 0.12) if is_low_light else self.confidence_threshold

        # 1. Run YOLOv8 detection (with lower threshold when HSV detects low-light/blackout)
        number_boxes, container_boxes, all_detections = self._detect_yolo_boxes(img, active_conf, width, height)

        # If in low-light/blackout and no container_number box was found, boost frame in HSV and re-detect
        enhanced_img = None
        if is_low_light and not number_boxes:
            enhanced_img = enhance_low_light_hsv(img, gamma=0.45)
            nb2, cb2, det2 = self._detect_yolo_boxes(enhanced_img, 0.12, width, height)
            number_boxes.extend(nb2)
            container_boxes.extend(cb2)
            all_detections.extend(det2)

        def _box_prominence(box) -> float:
            bw = max(0, box[2] - box[0])
            bh = max(0, box[3] - box[1])
            return bw * bh * (0.55 + 0.45 * compute_bbox_center_score(box, width, height))

        # Largest & well-centered box first: text/silhouette on the container held by the spreader
        # dominates the foreground, while neighbouring stacks are smaller or pushed to frame edges.
        number_boxes.sort(key=lambda item: _box_prominence(item[1]), reverse=True)
        container_boxes.sort(key=lambda item: _box_prominence(item[1]), reverse=True)
        largest_num_area = max(((b[2] - b[0]) * (b[3] - b[1]) for _, b in number_boxes), default=0)
        largest_num_minor = max((min(b[2] - b[0], b[3] - b[1]) for _, b in number_boxes), default=0)
        primary_container_box = container_boxes[0][1] if container_boxes else None

        self._tls.last_found_height = None
        self._tls.last_found_bbox = None
        self._tls.last_found_rotation = 0

        best_number = None
        best_conf = 0.0
        best_bbox = None
        best_rotation = 0
        source_frame = enhanced_img if enhanced_img is not None else img

        def _resolve_full_bbox(ox: int, oy: int, cw: int, ch: int, rotated_frame: bool | int = False):
            inner_box = getattr(self._tls, "last_found_bbox", None)
            inner_rot = int(getattr(self._tls, "last_found_rotation", 0) or 0)
            if inner_box is not None and len(inner_box) == 4:
                ix1, iy1, ix2, iy2 = [float(v) for v in inner_box]
            else:
                ix1, iy1, ix2, iy2 = 0.0, 0.0, float(cw), float(ch)
            fx1, fy1, fx2, fy2 = ox + ix1, oy + iy1, ox + ix2, oy + iy2
            frame_rot = 180 if rotated_frame is True else (0 if rotated_frame is False else int(rotated_frame) % 360)
            if frame_rot:
                fx1, fy1, fx2, fy2 = _unrotate_bbox(fx1, fy1, fx2, fy2, frame_rot, width, height)
                rot = (inner_rot + frame_rot) % 360
            else:
                rot = inner_rot
            fx1 = max(0.0, min(float(width), fx1))
            fy1 = max(0.0, min(float(height), fy1))
            fx2 = max(fx1, min(float(width), fx2))
            fy2 = max(fy1, min(float(height), fy2))
            return (fx1, fy1, fx2, fy2), rot

        # 2. Run PP-OCRv4 on top 3 foreground container_number crops (tight crop + expanded margin crop)
        for det_conf, (x1, y1, x2, y2) in number_boxes[:3]:
            bw, bh = x2 - x1, y2 - y1
            area, minor = bw * bh, min(bw, bh)
            if largest_num_area > 0 and area < 0.45 * largest_num_area and minor < 0.65 * largest_num_minor:
                continue
            crop = img[y1:y2, x1:x2]
            num, ocr_conf = self._read_crop_text(crop, low_light=is_low_light)
            if num:
                best_number, best_conf = num, max(ocr_conf, det_conf)
                best_bbox, best_rotation = _resolve_full_bbox(x1, y1, bw, bh, False)
                break
            dx, dy = max(10, int(bw * 0.15)), max(5, int(bh * 0.30))
            ex1, ey1 = max(0, x1 - dx), max(0, y1 - dy)
            ex2, ey2 = min(width, x2 + dx), min(height, y2 + dy)
            ex_crop = img[ey1:ey2, ex1:ex2]
            num, ocr_conf = self._read_crop_text(ex_crop, low_light=is_low_light)
            if num:
                best_number, best_conf = num, max(ocr_conf, det_conf)
                best_bbox, best_rotation = _resolve_full_bbox(ex1, ey1, ex2 - ex1, ey2 - ey1, False)
                break

        # 3. Container Silhouette Fallback: scan ONLY the primary foreground container's upper ID zones
        if not best_number:
            for _, (cx1, cy1, cx2, cy2) in container_boxes[:1]:
                ch, cw = cy2 - cy1, cx2 - cx1
                upper_y2 = cy1 + max(40, int(ch * 0.40))
                rx1 = cx1 + int(cw * 0.35)
                zones = (
                    (rx1, cy1, cx2 - rx1, upper_y2 - cy1, source_frame[cy1:upper_y2, rx1:cx2]),
                    (cx1, cy1, cw, upper_y2 - cy1, source_frame[cy1:upper_y2, cx1:cx2]),
                    (cx1, cy1, cw, ch, source_frame[cy1:cy2, cx1:cx2]),
                )
                for zx, zy, zw, zh, zone in zones:
                    if zw <= 0 or zh <= 0:
                        continue
                    num, ocr_conf = self._read_crop_text(zone, low_light=is_low_light)
                    if num:
                        best_number, best_conf = num, ocr_conf
                        best_bbox, best_rotation = _resolve_full_bbox(zx, zy, zw, zh, False)
                        break
                if best_number:
                    break

        # 4. 180-degree rotated YOLO + OCR pass (spreader roof markings are frequently upside down)
        if not best_number and self._yolo is not None:
            img_180 = cv2.rotate(source_frame, cv2.ROTATE_180)
            nb_180, cb_180, _ = self._detect_yolo_boxes(img_180, active_conf, width, height)
            nb_180.sort(key=lambda item: _box_prominence(item[1]), reverse=True)
            cb_180.sort(key=lambda item: _box_prominence(item[1]), reverse=True)
            ref_area = max(largest_num_area, max(((b[2] - b[0]) * (b[3] - b[1]) for _, b in nb_180), default=0))
            ref_minor = max(largest_num_minor, max((min(b[2] - b[0], b[3] - b[1]) for _, b in nb_180), default=0))
            for det_conf, (x1, y1, x2, y2) in nb_180[:2]:
                bw, bh = x2 - x1, y2 - y1
                area, minor = bw * bh, min(bw, bh)
                if ref_area > 0 and area < 0.45 * ref_area and minor < 0.65 * ref_minor:
                    continue
                crop = img_180[y1:y2, x1:x2]
                num, ocr_conf = self._read_crop_text(crop, low_light=is_low_light)
                if num:
                    best_number, best_conf = num, max(ocr_conf, det_conf)
                    best_bbox, best_rotation = _resolve_full_bbox(x1, y1, bw, bh, True)
                    break
                dx, dy = max(10, int(bw * 0.15)), max(5, int(bh * 0.30))
                ex1, ey1 = max(0, x1 - dx), max(0, y1 - dy)
                ex2, ey2 = min(width, x2 + dx), min(height, y2 + dy)
                ex_crop = img_180[ey1:ey2, ex1:ex2]
                num, ocr_conf = self._read_crop_text(ex_crop, low_light=is_low_light)
                if num:
                    best_number, best_conf = num, max(ocr_conf, det_conf)
                    best_bbox, best_rotation = _resolve_full_bbox(ex1, ey1, ex2 - ex1, ey2 - ey1, True)
                    break
            if not best_number:
                for _, (cx1, cy1, cx2, cy2) in cb_180[:1]:
                    num, ocr_conf = self._read_crop_text(img_180[cy1:cy2, cx1:cx2], low_light=is_low_light)
                    if num:
                        best_number, best_conf = num, ocr_conf
                        best_bbox, best_rotation = _resolve_full_bbox(cx1, cy1, cx2 - cx1, cy2 - cy1, True)
                        break

        # 5. Full-frame fallback when no large foreground container_number box was already detected
        # (fast 0/180/90/270 RapidOCR pass recovers visible spreader numbers even when YOLO misses the box).
        if not best_number and largest_num_minor < 85:
            num, ocr_conf = self._read_crop_text(source_frame, low_light=is_low_light)
            if num:
                best_number, best_conf = num, ocr_conf
                best_bbox, best_rotation = _resolve_full_bbox(0, 0, width, height, False)

        text_height_px = getattr(self._tls, "last_found_height", None) if best_number else None
        center_score = compute_bbox_center_score(best_bbox, width, height) if (best_number and best_bbox) else None

        if best_number and width >= 1280 and height >= 720:
            reject_reason = None
            in_primary_container = False
            if primary_container_box is not None and best_bbox is not None:
                bcx = (best_bbox[0] + best_bbox[2]) / 2.0
                bcy = (best_bbox[1] + best_bbox[3]) / 2.0
                px1, py1, px2, py2 = primary_container_box
                in_primary_container = (px1 - 20 <= bcx <= px2 + 20 and py1 - 20 <= bcy <= py2 + 20)
            min_height = 32.0 if (in_primary_container and center_score is not None and center_score >= 0.45) else 62.0
            if text_height_px is not None and 0 < text_height_px < min_height:
                reject_reason = f"text_height_px={text_height_px:.1f} < {min_height:.1f}"
            elif text_height_px is not None and text_height_px < 95.0 and center_score is not None and center_score < 0.45:
                reject_reason = f"edge-clipped text_height_px={text_height_px:.1f} center_score={center_score:.2f}"
            elif (
                primary_container_box is not None
                and len(container_boxes) >= 2
                and best_bbox is not None
                and text_height_px is not None
                and text_height_px < 105.0
                and not in_primary_container
            ):
                bcx = (best_bbox[0] + best_bbox[2]) / 2.0
                bcy = (best_bbox[1] + best_bbox[3]) / 2.0
                reject_reason = f"outside primary container ({bcx:.0f},{bcy:.0f})"
            if reject_reason:
                logger.info("[YOLO-OCR] Rejecting neighbouring/background read %s (%s)", best_number, reject_reason)
                best_number, best_conf, text_height_px = None, 0.0, None
                best_bbox, best_rotation, center_score = None, 0, None

        elapsed_ms = round((time.monotonic() - t0) * 1000, 1)
        return {
            "container_number": best_number,
            "confidence": round(float(best_conf), 4) if best_number else 0.0,
            "text_height_px": text_height_px,
            "bbox": [round(v, 1) for v in best_bbox] if (best_number and best_bbox) else None,
            "rotation_deg": int(best_rotation) if best_number else 0,
            "center_score": center_score if best_number else None,
            "low_light": is_low_light,
            "light_metrics": light_metrics,
            "detections": all_detections,
            "inference_ms": elapsed_ms,
        }

    def recognize_burst(self, images: list[str | Path | bytes]) -> dict:
        """Runs recognition across a burst of frames and fuses results via confidence-weighted voting."""
        votes: dict[str, list[float]] = {}
        frame_results = []
        for img in images:
            try:
                res = self.recognize_with_details(img)
                frame_results.append(res)
                num = res.get("container_number")
                if num:
                    votes.setdefault(num, []).append(float(res.get("confidence", 0.0)))
            except Exception as exc:
                frame_results.append({"container_number": None, "confidence": 0.0, "error": str(exc)})
        if not votes:
            return {"container_number": None, "confidence": 0.0, "votes": {}, "frames": frame_results}
        # Rank by vote count first, then max confidence
        winner = max(votes.items(), key=lambda kv: (len(kv[1]), max(kv[1]), sum(kv[1]) / len(kv[1])))[0]
        confs = votes[winner]
        boosted_conf = min(0.9999, round(max(confs) + 0.02 * (len(confs) - 1), 4))
        return {
            "container_number": winner,
            "confidence": boosted_conf,
            "votes": {k: len(v) for k, v in votes.items()},
            "frames": frame_results,
        }

    def recognize(self, image: str | Path | bytes) -> tuple[str | None, float]:
        res = self.recognize_with_details(image)
        return res["container_number"], res["confidence"]

