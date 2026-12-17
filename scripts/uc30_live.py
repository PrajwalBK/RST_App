#!/usr/bin/env python3
"""Live real-time UC30 distance monitor via SICK SIG200 REST API (http://192.168.0.1).
Works with standard Python 3 (zero external dependencies) on both Windows and EdgeBox Linux.
"""

import argparse
import json
import socket
import struct
import sys
import time
import urllib.error
import urllib.request

SICK_OUI = b"\x00\x06\x77"


def assign_sig200_bootp(server_ip: str = "192.168.0.55", target_ip: str = "192.168.0.1", timeout: float = 20.0) -> bool:
    """Listens on UDP 67 for any SICK SIG200 BOOTP broadcast and assigns target_ip."""
    print(f"Waiting up to {timeout:.0f}s for SICK SIG200 (00:06:77:*) BOOTP request...")
    recv_s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    recv_s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    recv_s.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
    recv_s.bind(("0.0.0.0", 67))
    recv_s.settimeout(1.0)

    caught = None
    t0 = time.time()
    while time.time() - t0 < timeout:
        try:
            data, _ = recv_s.recvfrom(4096)
            if len(data) >= 34 and data[28:31] == SICK_OUI:
                caught = data
                break
        except socket.timeout:
            pass
    recv_s.close()

    if not caught:
        return False

    mac = caught[28:34]
    send_s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    send_s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    send_s.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
    send_s.bind((server_ip, 67))

    hdr = bytearray(236)
    hdr[0] = 2
    hdr[1] = 1
    hdr[2] = 6
    hdr[3] = 0
    hdr[4:8] = caught[4:8]
    hdr[10:12] = b"\x80\x00"
    hdr[16:20] = socket.inet_aton(target_ip)
    hdr[20:24] = socket.inet_aton(server_ip)
    hdr[28:34] = mac

    vendor = bytearray(64)
    vendor[0:4] = b"\x63\x82\x53\x63"
    vendor[4:10] = b"\x01\x04" + socket.inet_aton("255.255.255.0")
    vendor[10:16] = b"\x03\x04" + socket.inet_aton(server_ip)
    vendor[16] = 0xFF

    send_s.sendto(bytes(hdr) + bytes(vendor), ("255.255.255.255", 68))
    send_s.close()
    print(f"Assigned {target_ip} to SICK SIG200 via BOOTP! Waiting 2s for link...")
    time.sleep(2.0)
    return True


def read_sig200_port(url: str, port: int, timeout: float = 2.0) -> dict:
    data = json.dumps({"header": {"portNumber": port - 1}, "data": {"processData": "in"}}).encode("utf-8")
    req = urllib.request.Request(url, data=data, headers={"Content-Type": "application/json"}, method="POST")
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


def monitor_uc30(endpoint: str = "http://192.168.0.1", port: int = 1, interval: float = 0.25, count: int = 0):
    url = f"{endpoint.rstrip('/')}/iolink/sickv1/readPort"

    print(f"=== SICK UC30 Live Distance Monitor ({endpoint} | Port S{port}) ===")
    print("Press Ctrl+C to stop.\n")

    samples = 0
    try:
        while count == 0 or samples < count:
            samples += 1
            try:
                body = read_sig200_port(url, port)
                if body.get("header", {}).get("status") != 0:
                    msg = body.get("header", {}).get("message", "Unknown error")
                    print(f"[{time.strftime('%H:%M:%S')}] Port S{port} Error: {msg}                    ", end="\r", flush=True)
                else:
                    raw = body["data"]["processDataIn"]
                    valid = body["data"]["isValid"]
                    dist_mm = int.from_bytes(bytes(raw[:2]), "big", signed=True)
                    dist_cm = dist_mm / 10.0
                    dist_m = dist_mm / 1000.0
                    q1_active = bool(raw[3] & 0x01) if len(raw) > 3 else False
                    bar_len = max(0, min(30, int((dist_mm / 3400.0) * 30)))
                    bar = "#" * bar_len + "-" * (30 - bar_len)
                    line = (
                        f"[{time.strftime('%H:%M:%S')}] "
                        f"Distance: {dist_mm:4d} mm ({dist_cm:5.1f} cm | {dist_m:5.3f} m) "
                        f"| [{bar}] | Q1={int(q1_active)} | Valid={valid}   "
                    )
                    if count > 0:
                        print(line)
                    else:
                        print(line, end="\r", flush=True)
            except Exception as exc:
                print(f"[{time.strftime('%H:%M:%S')}] Connection error: {exc}                  ", end="\r", flush=True)
            time.sleep(interval)
    except KeyboardInterrupt:
        print("\nStopped live UC30 monitor.")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Live SICK UC30 ultrasonic distance viewer")
    parser.add_argument("--endpoint", default="http://192.168.0.1", help="SIG200 URL (default: http://192.168.0.1)")
    parser.add_argument("--port", type=int, default=1, choices=[1, 2, 3, 4], help="SIG200 IO-Link Port S1-S4 (default: 1)")
    parser.add_argument("--interval", type=float, default=0.25, help="Poll interval in seconds (default: 0.25)")
    parser.add_argument("--count", type=int, default=0, help="Number of samples (0 = continuous live stream)")
    parser.add_argument("--bootp", action="store_true", help="Assign 192.168.0.1 to SIG200 via BOOTP before reading")
    parser.add_argument("--server-ip", default="192.168.0.55", help="Local Ethernet IP for BOOTP (default: 192.168.0.55)")
    args = parser.parse_args()
    if args.bootp:
        assign_sig200_bootp(server_ip=args.server_ip)
    monitor_uc30(args.endpoint, args.port, args.interval, args.count)
