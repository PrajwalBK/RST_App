"""Read-only SIG200 sickv1 REST client and continuous BOOTP auto-reconnector."""
from __future__ import annotations
import logging
import math
import socket
from urllib.parse import urlparse

import httpx
from backend.schemas import Observation, SensorReading

SICK_OUI = b'\x00\x06\x77'
_LOGGER = logging.getLogger('rst')


def _detect_local_subnet_ip(target_ip: str = '192.168.0.1', default_ip: str = '192.168.0.55') -> str:
    """Detect the local interface IPv4 address on the same /24 subnet as target_ip."""
    prefix = '.'.join(target_ip.split('.')[:3]) + '.'
    try:
        for info in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET):
            ip = info[4][0]
            if ip.startswith(prefix) and ip != target_ip:
                return ip
    except OSError:
        pass
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        sock.connect((target_ip, 80))
        ip = sock.getsockname()[0]
        if ip.startswith(prefix) and ip != target_ip:
            return ip
    except OSError:
        pass
    finally:
        sock.close()
    return default_ip


class SIG200BootpResponder:
    """Monitors UDP port 67 for SICK SIG200 BOOTP broadcasts and assigns its static IP."""

    def __init__(self, target_ip: str = '192.168.0.1', server_ip: str | None = None):
        self.target_ip = target_ip
        self.server_ip = server_ip
        self._bind_warned = False

    def step(self, timeout: float = 1.0) -> bool:
        server_ip = self.server_ip or _detect_local_subnet_ip(self.target_ip)
        recv_s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        caught = None
        try:
            recv_s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            recv_s.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
            recv_s.bind(('0.0.0.0', 67))
            recv_s.settimeout(timeout)
            data, _ = recv_s.recvfrom(4096)
            if len(data) >= 34 and data[28:31] == SICK_OUI:
                caught = data
                self._bind_warned = False
        except socket.timeout:
            self._bind_warned = False
            return True
        except OSError as error:
            if not self._bind_warned:
                _LOGGER.warning('[SIG200] BOOTP listener unavailable on UDP 67: %s', error)
                self._bind_warned = True
            return True
        finally:
            recv_s.close()

        if not caught:
            return True

        mac = caught[28:34]
        send_s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            send_s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            send_s.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
            send_s.bind((server_ip, 67))

            hdr = bytearray(236)
            hdr[0] = 2
            hdr[1] = 1
            hdr[2] = 6
            hdr[3] = 0
            hdr[4:8] = caught[4:8]
            hdr[10:12] = b'\x80\x00'
            hdr[16:20] = socket.inet_aton(self.target_ip)
            hdr[20:24] = socket.inet_aton(server_ip)
            hdr[28:34] = mac

            vendor = bytearray(64)
            vendor[0:4] = b'\x63\x82\x53\x63'
            vendor[4:10] = b'\x01\x04' + socket.inet_aton('255.255.255.0')
            vendor[10:16] = b'\x03\x04' + socket.inet_aton(server_ip)
            vendor[16] = 0xFF

            send_s.sendto(bytes(hdr) + bytes(vendor), ('255.255.255.255', 68))
            _LOGGER.info(
                '[SIG200] Assigned %s via BOOTP (MAC %s)',
                self.target_ip,
                ':'.join(f'{b:02x}' for b in mac),
            )
        except OSError as error:
            _LOGGER.warning('[SIG200] Failed sending BOOTP reply from %s: %s', server_ip, error)
        finally:
            send_s.close()
        return True


class SIG200UC30:
    source = 'uc30'
    NO_TARGET_RAW = 32760     # 0x7FF8: SICK UC30 IO-Link "no target / >3400 mm" code
    BLIND_ZONE_RAW = -32760   # 0x8008: SICK UC30 IO-Link "blind zone / <350 mm" code (flush on container)

    def __init__(self, settings, transport=None):
        self.settings, self.transport = settings, transport
        self._was_connected: bool | None = None
        self._active_port: int | None = None
        self._client: httpx.Client | None = None

    def _get_client(self, auth):
        if self._client is None:
            self._client = httpx.Client(timeout=3.0, transport=self.transport, auth=auth, follow_redirects=False)
        return self._client

    def _reset_client(self):
        if self._client is not None:
            try:
                self._client.close()
            except Exception:
                pass
            self._client = None

    def _query_port(self, settings, auth, port: int):
        client = self._get_client(auth)
        response = client.post(settings.sig200_endpoint.rstrip('/') + '/iolink/sickv1/readPort',
            json={'header': {'portNumber': port - 1}, 'data': {'processData': 'in'}})
        response.raise_for_status()
        return response.json()

    @staticmethod
    def _parse_uc30(body, settings):
        if body['header']['status'] != 0 or body['data']['isValid'] is not True:
            raise ValueError('Invalid IO-Link process data')
        raw = body['data']['processDataIn']
        if not isinstance(raw, list) or len(raw) != 4 or any(type(x) is not int or not 0 <= x <= 255 for x in raw):
            raise ValueError('Unexpected UC30 process-data layout')
        value = int.from_bytes(bytes(raw[:2]), 'big', signed=True)
        scale = int.from_bytes(bytes(raw[2:3]), 'big', signed=True)
        if scale != settings.uc30_expected_scale_byte or settings.uc30_scale_mm is None:
            raise ValueError('UC30 scaling does not match commissioned configuration')
        return raw, value, scale

    def read(self):
        settings = self.settings
        auth = (settings.sig200_username, settings.sig200_password.get_secret_value()) if settings.sig200_username else None
        active_port = self._active_port or settings.sig200_port
        try:
            body = self._query_port(settings, auth, active_port)
            try:
                raw, value, scale = self._parse_uc30(body, settings)
            except ValueError:
                if self.transport is not None or (body.get('header', {}).get('status') == 0 and body.get('data', {}).get('isValid') is True):
                    raise
                # Current port has no valid sensor (e.g., replacement plugged into another port S1-S4); auto-scan remaining ports.
                found = None
                for candidate_port in (1, 2, 3, 4):
                    if candidate_port == active_port:
                        continue
                    try:
                        candidate_body = self._query_port(settings, auth, candidate_port)
                        parsed = self._parse_uc30(candidate_body, settings)
                        found = (candidate_port, parsed)
                        break
                    except Exception:
                        continue
                if found is None:
                    raise
                active_port, (raw, value, scale) = found
                self._active_port = active_port
                _LOGGER.info('[SIG200] Auto-detected replacement UC30 sensor on Port S%s', active_port)
            raw_distance = value * settings.uc30_scale_mm
            no_target = value == self.NO_TARGET_RAW or raw_distance > 3400.0
            blind_zone = value == self.BLIND_ZONE_RAW
            distance = 3400.0 if no_target else (350.0 if blind_zone else raw_distance)
            valid = no_target or blind_zone or (350 <= distance <= 3400)
            payload = SensorReading(model='UC30-21416B', value=distance if valid else None,
                unit='mm', quality='valid' if valid else 'invalid').model_dump()
            payload.update(raw_bytes=raw, scale_byte=scale, port=active_port, out_of_range=no_target, blind_zone=blind_zone)
            if self._was_connected is False:
                _LOGGER.info('[SIG200] Reconnected on Port S%s (distance=%s mm)', active_port, distance)
            self._was_connected = True
            return Observation(source=self.source, kind='sensor', simulated=False, payload=payload)
        except Exception as error:
            self._reset_client()
            if self._was_connected is not False:
                _LOGGER.warning('[SIG200] Disconnected (%s) — auto-reconnecting...', type(error).__name__)
            self._was_connected = False
            # Emit a fresh explicit fault so an old valid reading cannot keep triggering.
            return Observation(source=self.source, kind='sensor', simulated=False,
                payload=dict(SensorReading(model='UC30-21416B', value=None, unit='mm',
                    connected=False, quality='invalid', errors=1).model_dump(), error=type(error).__name__))


class SIG200Evidence:
    """Read commissioned Logic Editor outputs. Never assumes UC30 proves a lock/load."""
    def __init__(self, settings, transport=None):
        self.settings, self.transport = settings, transport

    def read_all(self):
        settings = self.settings
        try:
            auth = (settings.sig200_username, settings.sig200_password.get_secret_value()) if settings.sig200_username else None
            with httpx.Client(timeout=2, transport=self.transport, auth=auth, follow_redirects=False) as client:
                def read(name):
                    response = client.post(settings.sig200_endpoint.rstrip('/') + '/api/crown/ac/GetRestDataOut',
                        json={'data': {'Offset': settings.sig200_evidence_offsets[name]}})
                    response.raise_for_status()
                    body = response.json()
                    if body['header']['status'] != 0:
                        raise ValueError('SIG200 logic output unavailable')
                    return body['data']['Value']
                valid_before = read('valid')
                locked, load = read('locked'), read('load_kg')
                if valid_before != 1 or read('valid') != 1 or locked not in (0, 1):
                    raise ValueError('Invalid physical evidence')
                if type(load) not in (int, float) or not math.isfinite(load) or load < 0:
                    raise ValueError('Invalid load value')
            values = [(bool(locked), 'digital'), (load, 'kg')]
            return [Observation(source=source, kind='sensor', simulated=False,
                payload=SensorReading(model='SIG200 commissioned logic output', value=value, unit=unit).model_dump())
                for source, (value, unit) in zip(('physical-lock', 'physical-load'), values)]
        except Exception as error:
            return [Observation(source=source, kind='sensor', simulated=False,
                payload=dict(SensorReading(model='SIG200 commissioned logic output', value=None,
                    connected=False, quality='invalid', errors=1).model_dump(), error=type(error).__name__))
                for source in ('physical-lock', 'physical-load')]
