"""SICK TMM88B-ACC090 (1073789) CANopen inclinometer reader and Tier calculator.

Tier priority:
1. Spreader RTK GPS altitude (1-5 cm vertical precision -> exact Tier 1..5 across all rows).
2. Inclinometer angle fallback when RTK altitude is unavailable or degraded.
3. Default Tier 1 when neither sensor is calibrated/available.
"""
from __future__ import annotations

import logging
import math
import socket
import struct
import threading
import time
from datetime import datetime, timezone
from typing import Sequence

from backend.schemas import Observation

_LOGGER = logging.getLogger('rst')

# Linux SocketCAN struct can_frame: can_id (uint32), can_dlc (uint8), 3 pad bytes, 8 data bytes.
_CAN_FRAME_FMT = '=IB3x8s'
_CAN_FRAME_SIZE = struct.calcsize(_CAN_FRAME_FMT)


def decode_tmm88b_tpdo1(data: bytes) -> tuple[float, float, float]:
    """Decodes SICK TMM88B-ACC090 CANopen TPDO1 (4 bytes: 2x signed int16 LE at 0.01 deg/LSB)."""
    if len(data) < 4:
        raise ValueError('TMM88B TPDO1 requires at least 4 bytes')
    raw_x, raw_y = struct.unpack('<hh', data[:4])
    pitch = round(raw_x * 0.01, 2)
    roll = round(raw_y * 0.01, 2)
    tilt = round(math.hypot(pitch, roll), 2)
    return pitch, roll, tilt


def compute_tier(
    *,
    altitude_m: float | None = None,
    vertical_accuracy_m: float | None = None,
    tier1_altitude_m: float | None = None,
    tier_height_m: float = 2.70,
    max_tier: int = 5,
    pitch_deg: float | None = None,
    tilt_angle_deg: float | None = None,
    angle_thresholds_deg: Sequence[float] = (12.0, 22.0, 32.0, 42.0),
    max_rtk_vertical_accuracy_m: float = 0.25,
) -> tuple[int, str]:
    """Computes container stack tier (1..max_tier) from spreader RTK altitude with inclinometer fallback."""
    if (
        isinstance(altitude_m, (int, float))
        and math.isfinite(altitude_m)
        and isinstance(tier1_altitude_m, (int, float))
        and math.isfinite(tier1_altitude_m)
        and tier_height_m > 0
        and (
            vertical_accuracy_m is None
            or (
                isinstance(vertical_accuracy_m, (int, float))
                and math.isfinite(vertical_accuracy_m)
                and 0 <= vertical_accuracy_m <= max_rtk_vertical_accuracy_m
            )
        )
    ):
        raw_tier = 1 + int(round((float(altitude_m) - float(tier1_altitude_m)) / float(tier_height_m)))
        return max(1, min(int(max_tier), raw_tier)), 'rtk_altitude'

    angle = pitch_deg if isinstance(pitch_deg, (int, float)) and math.isfinite(pitch_deg) else tilt_angle_deg
    if isinstance(angle, (int, float)) and math.isfinite(angle) and angle_thresholds_deg:
        mag = abs(float(angle))
        tier = 1 + sum(1 for threshold in angle_thresholds_deg if mag >= float(threshold))
        return max(1, min(int(max_tier), tier)), 'inclinometer'

    return 1, 'default'


class SICKInclinometerCAN:
    """Persistent Linux SocketCAN CANopen reader for SICK TMM88B-ACC090 (default can3, Node ID 10)."""

    def __init__(self, settings):
        self.settings = settings
        self.interface = getattr(settings, 'inclinometer_can_interface', '') or ''
        self.node_id = int(getattr(settings, 'inclinometer_node_id', 10) or 10)
        self._tpdo1_id = 0x180 + self.node_id
        self._sdo_rx_id = 0x600 + self.node_id
        self._sdo_tx_id = 0x580 + self.node_id
        self._state: dict = {}
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._was_connected: bool | None = None
        self._thread = threading.Thread(target=self._reader_loop, name='sick-inclinometer-can', daemon=True)
        if self.interface:
            self._thread.start()

    @staticmethod
    def _pack_frame(can_id: int, data: bytes) -> bytes:
        dlc = len(data)
        return struct.pack(_CAN_FRAME_FMT, can_id, dlc, data.ljust(8, b'\x00'))

    def _send_nmt_start(self, sock) -> None:
        try:
            sock.send(self._pack_frame(0x000, bytes([0x01, self.node_id])))
            sock.send(self._pack_frame(0x080, b''))
        except OSError:
            pass

    def _reader_loop(self) -> None:
        if not hasattr(socket, 'AF_CAN'):
            _LOGGER.warning('[INCLINOMETER] SocketCAN (AF_CAN) unavailable on this platform')
            return
        while not self._stop.is_set():
            sock = None
            try:
                sock = socket.socket(socket.AF_CAN, socket.SOCK_RAW, socket.CAN_RAW)
                sock.settimeout(0.5)
                sock.bind((self.interface,))
                self._send_nmt_start(sock)
                last_sync = time.monotonic()
                while not self._stop.is_set():
                    now_m = time.monotonic()
                    if now_m - last_sync >= 0.5:
                        try:
                            sock.send(self._pack_frame(0x080, b''))
                        except OSError:
                            pass
                        last_sync = now_m
                    try:
                        frame = sock.recv(_CAN_FRAME_SIZE)
                    except socket.timeout:
                        continue
                    if len(frame) < _CAN_FRAME_SIZE:
                        continue
                    can_id, dlc, raw_data = struct.unpack(_CAN_FRAME_FMT, frame)
                    arb_id = can_id & 0x7FF
                    payload = raw_data[:dlc]
                    if arb_id == self._tpdo1_id and dlc >= 4:
                        pitch, roll, tilt = decode_tmm88b_tpdo1(payload)
                        with self._lock:
                            self._state = {
                                'pitch': pitch,
                                'roll': roll,
                                'tilt_angle': tilt,
                                'updated_at': datetime.now(timezone.utc),
                            }
                    elif arb_id == (0x700 + self.node_id) and dlc >= 1 and payload[0] in (0x00, 0x7F):
                        # Sensor booted or is in PRE-OPERATIONAL -> send NMT Start.
                        self._send_nmt_start(sock)
                        last_sync = time.monotonic()
            except Exception as exc:
                if not self._stop.is_set():
                    _LOGGER.debug('[INCLINOMETER] CAN loop retry on %s: %s', self.interface, type(exc).__name__)
                    self._stop.wait(2.0)
            finally:
                if sock is not None:
                    try:
                        sock.close()
                    except Exception:
                        pass

    def read(self) -> Observation:
        now = datetime.now(timezone.utc)
        with self._lock:
            st = dict(self._state)
        updated_at = st.get('updated_at')
        fresh = (
            updated_at is not None
            and 0 <= (now - updated_at).total_seconds() <= max(5.0, float(self.settings.freshness_seconds))
        )
        if fresh:
            if self._was_connected is not True:
                _LOGGER.info(
                    '[INCLINOMETER] SICK TMM88B online on %s (pitch=%.2f roll=%.2f tilt=%.2f deg)',
                    self.interface,
                    st['pitch'],
                    st['roll'],
                    st['tilt_angle'],
                )
            self._was_connected = True
            return Observation(
                source='inclinometer',
                kind='sensor',
                simulated=False,
                payload={
                    'model': 'TMM88B-ACC090',
                    'interface': self.interface,
                    'node_id': self.node_id,
                    'pitch': st['pitch'],
                    'roll': st['roll'],
                    'tilt_angle': st['tilt_angle'],
                    'value': st['tilt_angle'],
                    'unit': 'deg',
                    'connected': True,
                    'quality': 'valid',
                },
            )
        if self._was_connected is not False:
            _LOGGER.warning('[INCLINOMETER] No fresh CANopen frames on %s (node %d)', self.interface, self.node_id)
        self._was_connected = False
        return Observation(
            source='inclinometer',
            kind='sensor',
            simulated=False,
            payload={
                'model': 'TMM88B-ACC090',
                'interface': self.interface,
                'node_id': self.node_id,
                'pitch': None,
                'roll': None,
                'tilt_angle': None,
                'value': None,
                'unit': 'deg',
                'connected': False,
                'quality': 'invalid',
                'error': 'NoCANFrames',
            },
        )

    def close(self) -> None:
        self._stop.set()
