from __future__ import annotations
import logging
from typing import Protocol
from backend.schemas import Observation, Position
from datetime import datetime, timezone
import math
import httpx

_LOGGER = logging.getLogger('rst')


class GPSAdapter(Protocol):
    def read(self) -> Observation: ...
    def close(self) -> None: ...


class SimulatedGPS:
    """Clearly labeled synthetic coordinates; never used as a disconnected-device fallback."""
    def read(self):
        return Observation(source='sim-gps', kind='gps', payload=Position(
            latitude=0, longitude=0, speed=0, heading=0, accuracy=2, satellites=8).model_dump())

    def close(self):
        pass


class RTKRover:
    """Consumes the existing RTK_base rover service; does not open its serial port."""
    def __init__(self, settings, transport=None):
        self.settings, self.transport = settings, transport
        self._was_connected: bool | None = None

    def read(self):
        try:
            with httpx.Client(timeout=2, transport=self.transport, follow_redirects=False) as client:
                response = client.get(self.settings.rtk_endpoint.rstrip('/') + '/api/v1/position')
                response.raise_for_status()
                data = response.json()
            timestamp = datetime.fromisoformat(data['last_position_utc'].replace('Z', '+00:00'))
            if timestamp.tzinfo is None:
                raise ValueError('RTK timestamp needs timezone')
            age = (datetime.now(timezone.utc) - timestamp).total_seconds()
            accuracy, correction_age = data['horizontal_accuracy_m'], data['correction_age_s']
            valid_numbers = all(type(x) in (int, float) and math.isfinite(x) and x >= 0 for x in (accuracy, correction_age))
            connected = data.get('serial_connected') is True
            ready = (valid_numbers and 0 <= age <= self.settings.rtk_max_age_seconds
                and connected and data.get('ntrip_connected') is True
                and data.get('carrier_solution') == 2 and data.get('precision_ready') is True
                and correction_age <= 5 and accuracy <= self.settings.rtk_max_accuracy_m)
            position = Position(latitude=data['latitude'], longitude=data['longitude'],
                speed=data.get('speed_kmh') or 0, heading=data.get('heading') or 0,
                accuracy=accuracy if valid_numbers else 9999, satellites=data.get('satellites_used') or 0,
                connected=connected)
            if connected:
                if self._was_connected is False:
                    _LOGGER.info('[GPS] RTK Rover reconnected (precision_ready=%s)', ready)
                self._was_connected = True
            else:
                if self._was_connected is not False:
                    _LOGGER.warning('[GPS] RTK Rover serial disconnected — auto-reconnecting...')
                self._was_connected = False
            return Observation(source='rtk-rover', kind='gps', simulated=False, payload=dict(position.model_dump(),
                quality='valid' if ready else 'invalid', precision_ready=ready,
                altitude=data.get('altitude'), height_ellipsoid_m=data.get('height_ellipsoid_m'),
                vertical_accuracy_m=data.get('vertical_accuracy_m'), fix_type=data.get('fix_status_text'),
                position_timestamp=timestamp.isoformat(), position_age_seconds=age,
                correction_age_s=correction_age, carrier_solution=data.get('carrier_solution'),
                timestamp_basis='rover_receive_time', speed_unit='km/h'))
        except Exception as error:
            if self._was_connected is not False:
                _LOGGER.warning('[GPS] RTK Rover disconnected (%s) — auto-reconnecting...', type(error).__name__)
            self._was_connected = False
            # Coordinates are absent on a fault: never substitute an apparent position at 0,0.
            return Observation(source='rtk-rover', kind='gps', simulated=False,
                payload={'latitude': None, 'longitude': None, 'connected': False, 'quality': 'invalid',
                         'precision_ready': False, 'error': type(error).__name__})

    def close(self):
        pass


def _nmea_to_decimal(coord: str, hemi: str) -> float | None:
    if not coord or not hemi or '.' not in coord:
        return None
    dot = coord.index('.')
    deg_len = dot - 2
    if deg_len <= 0:
        return None
    deg = float(coord[:deg_len])
    minutes = float(coord[deg_len:])
    val = deg + (minutes / 60.0)
    if hemi.upper() in ('S', 'W'):
        val = -val
    return round(val, 8)


def parse_nmea_sentence(line: str, state: dict) -> bool:
    """Parses $GNGGA/$GPGGA and $GNRMC/$GPRMC sentences into `state` dict."""
    text = (line or '').strip()
    if not text.startswith('$') or ',' not in text:
        return False
    if '*' in text:
        text = text.split('*', 1)[0]
    parts = text.split(',')
    tag = parts[0].upper()
    if tag.endswith('GGA') and len(parts) >= 10:
        lat = _nmea_to_decimal(parts[2], parts[3])
        lon = _nmea_to_decimal(parts[4], parts[5])
        fix = int(parts[6]) if parts[6].isdigit() else 0
        sats = int(parts[7]) if parts[7].isdigit() else 0
        hdop = float(parts[8]) if parts[8] else 99.9
        alt = float(parts[9]) if parts[9] else 0.0
        if fix >= 1 and lat is not None and lon is not None:
            fix_map = {1: 'GPS_3D', 2: 'DGPS', 4: 'RTK_FIXED', 5: 'RTK_FLOAT'}
            state.update(
                latitude=lat,
                longitude=lon,
                fix_quality=fix,
                fix_type=fix_map.get(fix, 'GPS'),
                satellites=sats,
                hdop=hdop,
                accuracy=round(max(0.02, hdop * 0.5), 3) if fix < 4 else 0.02,
                altitude=alt,
                precision_ready=fix in (2, 4, 5),
                updated_at=datetime.now(timezone.utc),
            )
            return True
    elif tag.endswith('RMC') and len(parts) >= 9:
        if parts[2].upper() == 'A':
            lat = _nmea_to_decimal(parts[3], parts[4])
            lon = _nmea_to_decimal(parts[5], parts[6])
            speed_knots = float(parts[7]) if parts[7] else 0.0
            heading = float(parts[8]) if parts[8] else 0.0
            if lat is not None and lon is not None:
                state.setdefault('latitude', lat)
                state.setdefault('longitude', lon)
                state.update(
                    speed=round(speed_knots * 1.852, 3),
                    heading=heading % 360.0,
                    updated_at=datetime.now(timezone.utc),
                )
                return True
    return False


class SerialNMEAGPS:
    """Persistent USB serial NMEA reader for u-blox GNSS receivers (e.g. serial:///dev/ttyACM0).

    Keeps the serial descriptor open in raw mode on a background thread so DTR/RTS are never
    toggled every poll interval, and automatically reopens the port if USB power cycles.
    """
    def __init__(self, settings):
        import threading
        self.settings = settings
        raw = settings.rtk_endpoint
        self.port = raw[len('serial://'):] if raw.startswith('serial://') else raw
        self._state: dict = {}
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._was_connected: bool | None = None
        self._thread = threading.Thread(target=self._reader_loop, name='serial-nmea-gps', daemon=True)
        self._thread.start()

    def _configure_raw(self, fd: int) -> None:
        try:
            import termios
            attrs = termios.tcgetattr(fd)
            attrs[0] &= ~(termios.IXON | termios.IXOFF | termios.ICRNL | termios.INLCR | termios.IGNCR)
            attrs[2] |= (termios.CLOCAL | termios.CREAD)
            attrs[3] &= ~(termios.ECHO | termios.ECHONL | termios.ICANON | termios.ISIG | termios.IEXTEN)
            termios.tcsetattr(fd, termios.TCSANOW, attrs)
        except Exception:
            pass

    def _reader_loop(self) -> None:
        import os
        import select
        import time

        while not self._stop.is_set():
            fd = None
            try:
                flags = os.O_RDONLY | os.O_NONBLOCK
                if hasattr(os, 'O_NOCTTY'):
                    flags |= os.O_NOCTTY
                fd = os.open(self.port, flags)
                self._configure_raw(fd)
                buf = b''
                last_data_ts = time.monotonic()
                while not self._stop.is_set():
                    ready, _, _ = select.select([fd], [], [], 0.5)
                    if not ready:
                        if time.monotonic() - last_data_ts > 12.0:
                            break
                        continue
                    chunk = os.read(fd, 4096)
                    if not chunk:
                        break
                    last_data_ts = time.monotonic()
                    buf += chunk
                    if len(buf) > 16384:
                        buf = buf[-4096:]
                    while b'\n' in buf:
                        raw_line, buf = buf.split(b'\n', 1)
                        line = raw_line.decode('ascii', errors='ignore')
                        with self._lock:
                            parse_nmea_sentence(line, self._state)
            except Exception:
                pass
            finally:
                if fd is not None:
                    try:
                        os.close(fd)
                    except Exception:
                        pass
            if not self._stop.is_set():
                time.sleep(1.5)

    def read(self):
        try:
            with self._lock:
                snap = dict(self._state)

            updated = snap.get('updated_at')
            age = (datetime.now(timezone.utc) - updated).total_seconds() if updated else 9999.0
            if snap.get('latitude') is None or age > 10.0:
                raise RuntimeError('No valid NMEA GPS fix')

            position = Position(
                latitude=snap['latitude'],
                longitude=snap['longitude'],
                speed=snap.get('speed', 0.0),
                heading=snap.get('heading', 0.0),
                accuracy=snap.get('accuracy', 1.0),
                satellites=snap.get('satellites', 0),
                connected=True,
            )
            if self._was_connected is False:
                _LOGGER.info('[GPS] Serial u-blox reconnected on %s (sats=%s)', self.port, position.satellites)
            self._was_connected = True
            return Observation(
                source='rtk-rover',
                kind='gps',
                simulated=False,
                payload=dict(
                    position.model_dump(),
                    quality='valid',
                    precision_ready=bool(snap.get('precision_ready', False)),
                    fix_type=snap.get('fix_type', 'GPS'),
                    hdop=snap.get('hdop', 1.0),
                    altitude=snap.get('altitude', 0.0),
                    position_timestamp=updated.isoformat(),
                    position_age_seconds=round(age, 2),
                    speed_unit='km/h',
                ),
            )
        except Exception as error:
            if self._was_connected is not False:
                _LOGGER.warning('[GPS] Serial u-blox disconnected on %s (%s) — auto-reconnecting...', self.port, type(error).__name__)
            self._was_connected = False
            return Observation(
                source='rtk-rover',
                kind='gps',
                simulated=False,
                payload={
                    'latitude': None,
                    'longitude': None,
                    'connected': False,
                    'quality': 'invalid',
                    'precision_ready': False,
                    'error': type(error).__name__,
                },
            )

    def close(self):
        self._stop.set()
