#!/usr/bin/python3
"""Read-only MT5710 radio, registration, driver and network diagnostics."""

import argparse
import contextlib
import csv
import fcntl
import importlib.util
import ipaddress
import json
import os
from pathlib import Path
import platform
import re
import subprocess
import sys
import time


def response_rows(response, prefix):
    rows = []
    for line in response.replace('\r', '\n').splitlines():
        if line.strip().startswith(prefix):
            rows.append(next(csv.reader([line.strip()[len(prefix):].strip()],
                                        skipinitialspace=True)))
    return rows


def response_fields(response, prefix):
    rows = response_rows(response, prefix)
    return rows[0] if rows else []


def response_ok(response):
    return any(line.strip() == 'OK'
               for line in response.replace('\r', '\n').splitlines())


def describe(response):
    if not response_ok(response):
        raise RuntimeError('The modem did not respond successfully to the radio mode query. Check the AT response above.')
    fields = response_fields(response, '^SYSINFOEX:')
    if not fields:
        raise RuntimeError('SYSINFOEX is missing from the response. Cannot determine the current radio mode.')
    if len(fields) < 9:
        raise RuntimeError('Unrecognized SYSINFOEX response format. Check the raw response.')
    modes = ' / '.join(field.strip() for field in (fields[6], fields[8]))
    if fields[0].strip() != '2':
        return 'Normal network service is unavailable. Cannot confirm 5G operation. Reported radio mode: ' + modes
    upper = modes.upper()
    if 'NR-5GC' in upper:
        return 'Currently operating in 5G SA (Standalone) mode.'
    if re.search(r'\bNR\b|\b5G\b', upper):
        return 'Currently operating in 5G mode. Reported radio mode: ' + modes
    if 'LTE' in upper or 'E-UTRAN' in upper:
        return ('Current reported mode is 4G (LTE). This query did not confirm 5G NR. '
                'An NSA NR secondary cell cannot be ruled out using SYSINFOEX alone.')
    return 'Current radio mode: ' + modes + '. Not identified as 5G. Check the raw response for details.'


REGISTRATION = {
    '0': 'not registered and not searching',
    '1': 'registered on the home network',
    '2': 'searching for a network',
    '3': 'registration denied',
    '4': 'registration state unknown',
    '5': 'registered while roaming',
    '6': 'registered for SMS only on the home network',
    '7': 'registered for SMS only while roaming',
    '8': 'emergency service only',
    '9': 'registered on the home network with limited service',
    '10': 'registered while roaming with limited service',
}


def registration(response, prefix):
    fields = response_fields(response, prefix)
    if not response_ok(response) or len(fields) < 2:
        return None
    return fields[1].strip()


ACCESS_TECHNOLOGY = {
    '7': 'E-UTRAN (LTE)',
    '10': 'E-UTRA connected to a 5G core',
    '11': 'NR connected to a 5G core',
    '12': 'NG-RAN',
    '13': 'E-UTRA/NR dual connectivity',
}


def analyze_access(replies, statuses, findings):
    system = response_fields(replies.get('AT^SYSINFOEX', ''), '^SYSINFOEX:')
    operator = response_fields(replies.get('AT+COPS?', ''), '+COPS:')
    modes = ' / '.join(system[index] for index in (6, 8)) if len(system) >= 9 else ''
    normal = response_ok(replies.get('AT^SYSINFOEX', '')) and len(system) >= 9 and system[0] == '2'
    lte = normal and bool(re.search(r'LTE|E-UTRAN', modes, re.I)) and not re.search(r'\bNR\b|\b5G\b', modes, re.I)
    operator_name = operator[2] if len(operator) >= 3 else 'unknown'
    access = operator[3] if len(operator) >= 4 else None
    print('Selected operator: ' + operator_name)
    if access is not None:
        print('COPS access technology: {} ({})'.format(
            access, ACCESS_TECHNOLOGY.get(access, 'see modem manual')))
    roaming_sources = []
    if len(system) >= 3 and system[2] == '1':
        roaming_sources.append('SYSINFOEX')
    for query in ('AT+C5GREG?', 'AT+CEREG?'):
        if statuses.get(query) == '5':
            roaming_sources.append(query)
    if roaming_sources:
        print('Roaming: YES (reported by {})'.format(', '.join(roaming_sources)))
        if lte:
            findings.append('Roaming is active on {} while SYSINFOEX reports LTE. Ask the SIM issuer and visited operator whether this SIM/plan and roaming agreement allow 5G SA/NSA access; LTE roaming success does not guarantee 5G roaming.'.format(operator_name))
    else:
        print('Roaming: not reported by the available responses.')
    if lte:
        findings.append('SYSINFOEX reports LTE{}; current NR operation is not confirmed. Check site NR coverage, antenna/band support and SA/NSA compatibility. An NSA NR secondary cell cannot be excluded by SYSINFOEX alone.'.format(
            ' and COPS AcT=7 also reports LTE' if access == '7' else ''))
        if statuses.get('AT+C5GREG?') in ('1', '5'):
            findings.append('C5GREG reports 5GS registration, but SYSINFOEX currently reports LTE. Registration state is not proof of an active NR radio/data bearer. Repeat the queries under data traffic and inspect NR measurements; a state transition or modem reporting difference is also possible.')
        signal = response_fields(replies.get('AT^HCSQ?', ''), '^HCSQ:')
        if signal and re.search(r'\bNR\b|\b5G\b', signal[0], re.I):
            findings.append('HCSQ reports NR signal measurements while SYSINFOEX reports LTE. Check for NSA operation or a network transition; signal measurements alone do not prove an active NR data bearer.')
    elif normal and re.search(r'\bNR\b|\b5G\b', modes, re.I) and access == '7':
        findings.append('SYSINFOEX reports NR but COPS reports LTE. The responses may span a transition or differ by modem reporting semantics; repeat sampling before drawing a bearer conclusion.')
    preferences = response_fields(replies.get('AT^SYSCFGEX?', ''), '^SYSCFGEX:')
    if preferences:
        print('Network acquisition preference (raw): ' + preferences[0])
        print('Do not interpret SYSCFGEX as an LTE-only lock without the matching firmware manual. The value 0803 was also observed during a verified MT5710 5G SA connection.')


def pdp_addresses(response):
    addresses = {}
    if not response_ok(response):
        return addresses
    for row in response_rows(response, '+CGPADDR:'):
        if not row:
            continue
        context = addresses.setdefault(row[0], [])
        for text in row[1:]:
            try:
                parts = text.split('.')
                address = (ipaddress.IPv6Address(bytes(int(part) for part in parts))
                           if len(parts) == 16 else ipaddress.ip_address(text))
                if not address.is_unspecified:
                    context.append(address)
            except ValueError:
                continue
    return addresses


def section(title):
    print('\n=== ' + title + ' ===', flush=True)


def run(args, timeout=12, display=True):
    if display:
        print('$ ' + ' '.join(args), flush=True)
    try:
        result = subprocess.run(
            args, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
            text=True, errors='replace', timeout=timeout,
            env=dict(os.environ, LC_ALL='C', LANG='C'))
        if display:
            print(result.stdout.rstrip() or '(no output)')
            if result.returncode:
                print('Command exit status: ' + str(result.returncode))
        return result
    except (OSError, subprocess.TimeoutExpired) as error:
        print('Diagnostic command unavailable or timed out: ' + str(error))
        return None


def read(path):
    try:
        return Path(path).read_text().strip()
    except OSError:
        return ''


def inspect_usb(dial, device, findings):
    section('USB device and driver bindings')
    for module in ('option', 'cdc_ncm'):
        run(['modinfo', '-F', 'filename', module])
    aliases = run(['modinfo', '-F', 'alias', 'option'], display=False)
    if aliases is not None and aliases.returncode == 0:
        matches = [line for line in aliases.stdout.splitlines() if '3466' in line.lower()]
        print('option driver aliases for vendor 3466: ' + str(len(matches)))
        for line in matches[:4]:
            print('  ' + line)
        if not matches:
            findings.append('No static option alias for vendor 3466 was found. Check the MT5710 driver, especially after a kernel package reinstall.')
    if device is None:
        findings.append('MT5710 USB device 3466:3301 is absent. Check modem power, USB wiring and enumeration.')
        print('MT5710 USB device (3466:3301): NOT FOUND')
        return []
    print('Device: {} | {} | USB speed: {} Mbit/s'.format(
        device.name, read(device / 'product'), read(device / 'speed') or 'unknown'))
    networks = []
    for interface in dial.interfaces(device):
        descriptor = tuple(read(interface / key) for key in (
            'bInterfaceClass', 'bInterfaceSubClass', 'bInterfaceProtocol'))
        driver = (interface / 'driver').resolve().name if (interface / 'driver').exists() else 'UNBOUND'
        names = sorted(path.name for path in (interface / 'net').glob('*'))
        networks.extend(names)
        print('{} class/subclass/protocol={} driver={} net={}'.format(
            interface.name, '/'.join(descriptor), driver, ','.join(names) or '-'))
        if descriptor == ('ff', '06', '12') and driver != 'option':
            findings.append('The PCUI AT interface is not bound to option. Restore compatible MT5710 serial driver support.')
        if descriptor == ('ff', '03', '16') and driver != 'cdc_ncm':
            findings.append('The NCM interface is not bound to cdc_ncm. Check driver binding and the dialer journal.')
    if not networks:
        findings.append('No network interface was created for this modem. Resolve USB/NCM binding before troubleshooting DHCP.')
    return sorted(set(networks))


def query_modem(dial, device, brief=False):
    if device is None:
        raise RuntimeError('MT5710 USB device (3466:3301) not found.')
    with open('/run/mt5710-5g-dial.lock', 'a') as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise RuntimeError('Dialing or another query is in progress. Try again later.') from None
        port = dial.serial_port(device)
        if port is None:
            raise RuntimeError('The USB modem was detected, but no AT serial port is available. Check MT5710 support in the option driver.')
        holders = subprocess.run(
            ['fuser', str(port)], stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL, text=True, timeout=5)
        if holders.returncode == 0:
            raise RuntimeError('The AT serial port is busy (PID: {}). Close the process using the port and try again.'.format(
                holders.stdout.strip()))
        if holders.returncode != 1:
            raise RuntimeError('Cannot determine whether the AT serial port is available. Check that fuser is working.')
        print('AT serial port: ' + str(port), flush=True)
        replies = {}
        queries = ['AT^SYSINFOEX'] if brief else [
            'AT', 'AT+CFUN?', 'AT+CPIN?', 'AT^SYSINFOEX',
            'AT+COPS?', 'AT+C5GREG?', 'AT+CEREG?', 'AT+CGATT?',
            'AT+CSQ', 'AT+CESQ', 'AT^HCSQ?', 'AT^SYSCFGEX?',
            'AT+CGDCONT?', 'AT^NDISSTATQRY?', 'AT+CGPADDR', 'AT^REJINFO?',
        ]
        at = dial.AT(port)
        try:
            for query in queries:
                try:
                    replies[query] = at.query(query)
                    if not response_ok(replies[query]):
                        print('NOTE: Query was rejected or is unsupported; continuing with other checks.')
                except Exception as error:
                    print('AT transport error: ' + str(error))
                    print('Remaining AT queries skipped to avoid mixing delayed responses. System diagnostics will continue.')
                    break
        finally:
            at.close()
        return replies


def analyze_modem(replies, findings):
    section('Radio and registration assessment')
    try:
        print('Result: ' + describe(replies.get('AT^SYSINFOEX', '')))
    except RuntimeError as error:
        print('Result: UNKNOWN - ' + str(error))
        findings.append('Current radio mode could not be confirmed. Check the AT responses and serial port status.')
    cfun = response_fields(replies.get('AT+CFUN?', ''), '+CFUN:')
    if cfun and cfun[0] != '1':
        findings.append('CFUN is {} rather than 1. Radio functionality may be disabled or restricted; check the modem configuration.'.format(cfun[0]))
    cpin = response_fields(replies.get('AT+CPIN?', ''), '+CPIN:')
    if cpin:
        print('SIM status: ' + cpin[0])
        if cpin[0] != 'READY':
            findings.append('SIM is not READY ({}). Check insertion, SIM PIN/PUK and SIM provisioning.'.format(cpin[0]))
    elif replies.get('AT+CPIN?'):
        findings.append('SIM readiness was not confirmed. Review the CPIN response for SIM/PIN errors.')
    attached = response_fields(replies.get('AT+CGATT?', ''), '+CGATT:')
    if attached:
        print('Packet service attachment: ' + ('attached' if attached[0] == '1' else 'not attached'))
        if attached[0] == '0':
            findings.append('Packet service is detached (CGATT=0). Check registration and operator provisioning before APN/DHCP troubleshooting.')
    statuses = {}
    for query, prefix, name in (
            ('AT+C5GREG?', '+C5GREG:', '5G core registration'),
            ('AT+CEREG?', '+CEREG:', 'EPS/LTE registration')):
        status = registration(replies.get(query, ''), prefix)
        statuses[query] = status
        print('{}: {}'.format(name, REGISTRATION.get(status, 'not available') +
                              (' (stat=' + status + ')' if status is not None else '')))
        if status == '3':
            findings.append(name + ' was denied. Review raw registration/reject information and ask the operator to check SIM subscription, roaming and access restrictions.')
        elif status == '2':
            findings.append(name + ' is still searching. Check antenna connections, site coverage, supported bands and operator availability.')
    if statuses.get('AT+C5GREG?') not in ('1', '5') and statuses.get('AT+CEREG?') in ('1', '5'):
        findings.append('EPS registration succeeded but 5G core registration was not confirmed. Check SA coverage, SIM/plan eligibility and modem preferences. C5GREG alone does not establish whether an NSA NR secondary cell is active.')
    analyze_access(replies, statuses, findings)
    signal_fields = response_fields(replies.get('AT+CSQ', ''), '+CSQ:')
    if signal_fields:
        rssi = signal_fields[0]
        if rssi == '31':
            print('CSQ RSSI: index 31, at the upper reporting limit (>= -51 dBm on the standard CSQ scale).')
        elif rssi == '99':
            print('CSQ RSSI: index 99, unknown or not available.')
        else:
            print('CSQ RSSI index: ' + rssi)
        print('CSQ alone does not identify 4G/5G or NR quality. A high LTE RSSI does not establish usable NR coverage; inspect CESQ/HCSQ and NR RSRP/SINR using the modem manual.')
    contexts = pdp_addresses(replies.get('AT+CGPADDR', ''))
    for context, addresses in contexts.items():
        print('CGPADDR context {}: {}'.format(context, ', '.join(str(addr) for addr in addresses) or 'no usable address reported'))
    if replies.get('AT^NDISSTATQRY?'):
        fields = response_fields(replies['AT^NDISSTATQRY?'], '^NDISSTATQRY:')
        if fields:
            ipv4 = len(fields) > 1 and fields[1] == '1'
            ipv6 = len(fields) > 5 and fields[5] == '1'
            print('NDIS data session: IPv4={}, IPv6={}'.format(
                'connected' if ipv4 else 'not connected',
                'connected' if ipv6 else 'not connected'))
            print('NDIS session flags do not verify host IP addresses or Internet access.')
            if not ipv4 and not ipv6:
                findings.append('No connected NDIS IPv4/IPv6 session was reported. Check registration, APN/PDP contexts and reject information before retrying dialing.')
            if ipv6 and response_ok(replies.get('AT+CGPADDR', '')) and not any(
                    addr.version == 6 for addr in contexts.get(fields[0], [])):
                findings.append('NDIS reports an IPv6 session, but CGPADDR did not provide an IPv6 address for context {}. Check the host interface IPv6 address and route below; the session flag alone does not confirm usable IPv6.'.format(fields[0]))
        elif response_ok(replies['AT^NDISSTATQRY?']):
            findings.append('NDIS query returned OK without session details. A data connection was not confirmed.')
    print('CESQ/HCSQ and SYSCFGEX are shown as raw values; use the MT5710 manual for vendor-specific units, band settings and mode codes.')
    print('REJINFO may describe an earlier failure; compare it with the current registration state and dialer journal.')


def inspect_network(networks, findings, ping=False):
    section('Network interfaces, routes and DNS')
    run(['ip', '-br', 'addr'])
    run(['ip', '-4', 'route', 'show'])
    run(['ip', '-6', 'route', 'show', 'default'])
    run(['ip', '-4', 'route', 'get', '223.5.5.5'])
    run(['nmcli', '-t', '-f', 'DEVICE,TYPE,STATE,CONNECTION', 'device', 'status'])
    for network in networks:
        print('\nModem interface: ' + network)
        carrier = read(Path('/sys/class/net') / network / 'carrier')
        print('Carrier: ' + (carrier or 'unknown'))
        if carrier == '0':
            findings.append(network + ' has no carrier. Check NDIS session status and NCM binding.')
        run(['nmcli', '-f', 'GENERAL,IP4,IP6', 'device', 'show', network])
        result = run(['ip', '-j', 'addr', 'show', 'dev', network], display=False)
        has_address = False
        if result is not None and result.returncode == 0:
            try:
                addresses = [addr for link in json.loads(result.stdout)
                             for addr in link.get('addr_info', []) if addr.get('scope') == 'global']
                has_address = bool(addresses)
                if not has_address:
                    findings.append(network + ' has no global IP address. Check NetworkManager DHCP and the NDIS data session.')
            except (ValueError, TypeError):
                print('Could not parse interface addresses; inspect the ip output above.')
        if ping and has_address:
            result = run(['ping', '-n', '-I', network, '-c', '3', '-W', '2', '223.5.5.5'], timeout=12)
            if result is None or result.returncode:
                findings.append('IPv4 ping through ' + network + ' failed. Check IPv4 addressing, routing and operator access; ICMP filtering is also possible.')
        elif ping:
            print('Ping skipped: no global address was confirmed for this modem interface.')
    if not ping:
        print('Active connectivity probe skipped. Add --ping to test IPv4 connectivity through the modem interface.')


def inspect_logs():
    section('Dialer service and recent logs')
    run(['systemctl', 'show', '5g_dial.service', '-p', 'ActiveState', '-p', 'SubState',
         '-p', 'Result', '-p', 'ExecMainStatus'])
    print('For this oneshot dialer, active/exited after success is normal.')
    print('Selected dialer settings (APN and timeouts):')
    for line in read('/etc/default/5g_dial').splitlines():
        if re.match(r'^\s*(?:APN|DEVICE_TIMEOUT|REGISTRATION_TIMEOUT|ROUTE_METRIC)\s*=', line):
            print('  ' + line)
    run(['journalctl', '-u', '5g_dial.service', '-b', '--no-pager', '-n', '40', '-o', 'short-monotonic'])
    section('Recent modem and USB kernel messages')
    result = run(['dmesg'], display=False)
    if result is not None and result.returncode == 0:
        lines = [line for line in result.stdout.splitlines()
                 if re.search(r'3466|3301|mt571|ttyUSB|\boption\s+\d|driver option\b|cdc_ncm|usb.*(?:error|fail|disconnect)',
                              re.sub(r'^\[\s*[\d.]+\]\s*', '', line), re.I)]
        print('\n'.join(lines[-45:]) or '(no matching kernel messages)')
    elif result is not None:
        print(result.stdout.rstrip())


def diagnose(args):
    section('MT5710 field diagnostics')
    print('Host: {} | Kernel: {}'.format(platform.node(), platform.release()))
    print('Device local time: ' + time.strftime('%Y-%m-%d %H:%M:%S %Z'))
    print('Uptime (seconds): ' + (read('/proc/uptime').split() or ['unknown'])[0])
    print('Device wall-clock time may be incorrect. Journal timestamps below use time since boot.')
    print('Queries only: no dialing, resets, driver rebinding or modem setting changes.')
    spec = importlib.util.spec_from_file_location('mt5710_dial', '/opt/arctec/script/5g_dial.py')
    dial = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(dial)
    dial.log = print
    device = dial.find_device()
    findings = []
    networks = [] if args.brief else inspect_usb(dial, device, findings)
    previous_result = None
    for sample in range(args.samples):
        section('Live AT queries (sample {}/{}, uptime {} seconds)'.format(
            sample + 1, args.samples, (read('/proc/uptime').split() or ['unknown'])[0]))
        replies = {}
        try:
            replies = query_modem(dial, device, args.brief)
        except Exception as error:
            message = 'AT query unavailable: ' + str(error)
            print(message)
            findings.append(message)
        if args.brief:
            print('\nResult: ' + describe(replies.get('AT^SYSINFOEX', '')))
        else:
            analyze_modem(replies, findings)
            try:
                current_result = describe(replies.get('AT^SYSINFOEX', ''))
            except RuntimeError:
                current_result = 'unknown'
            if previous_result is not None and previous_result != current_result:
                findings.append('Radio mode results changed between samples. Compare per-sample AT responses and uptime values for a network transition or intermittent query failure.')
            previous_result = current_result
        if sample + 1 < args.samples:
            time.sleep(args.interval)
    if args.brief:
        return
    inspect_network(networks, findings, args.ping)
    inspect_logs()
    section('Troubleshooting findings')
    if findings:
        for index, finding in enumerate(dict.fromkeys(findings), 1):
            print('{}. {}'.format(index, finding))
    else:
        print('No issue was identified by the checks above. Review the reported radio mode and optional signal/reject responses.')
    print('5G registration, an active data session and Internet access are separate checks.')
    print('If only LTE is reported, verify local 5G coverage, antenna/band compatibility, SIM/plan provisioning and modem network preferences with the operator.')
    print('Capture this report at the affected site while the failure is present; a successful check at another site cannot establish the cause there.')
    print('Diagnostic collection completed. Exit status 0 means collection completed, not that 5G or Internet access passed.')


class Tee:
    def __init__(self, console, output):
        self.console = console
        self.output = output

    def write(self, data):
        self.console.write(data)
        self.output.write(data)
        self.flush()
        return len(data)

    def flush(self):
        self.console.flush()
        self.output.flush()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--brief', action='store_true', help='only query the current radio mode')
    parser.add_argument('--samples', type=int, choices=range(1, 11), default=1,
                        help='number of AT snapshots to collect (default: 1)')
    parser.add_argument('--interval', type=float, default=2,
                        help='delay between AT snapshots in seconds, 0 to 30 (default: 2)')
    parser.add_argument('--ping', action='store_true', help='send three IPv4 pings through each modem interface')
    parser.add_argument('--output', metavar='FILE', help='also save the report to a new file (will not overwrite an existing file)')
    args = parser.parse_args()
    if not 0 <= args.interval <= 30:
        parser.error('--interval must be between 0 and 30 seconds')
    if os.geteuid() != 0:
        raise RuntimeError('Run: sudo /opt/arctec/script/check_5g.py')
    if args.output:
        with open(args.output, 'x', encoding='utf-8') as output:
            with contextlib.redirect_stdout(Tee(sys.stdout, output)), contextlib.redirect_stderr(Tee(sys.stderr, output)):
                diagnose(args)
    else:
        diagnose(args)


if __name__ == '__main__':
    try:
        main()
    except KeyboardInterrupt:
        sys.exit(130)
    except Exception as error:
        print('Query failed: ' + str(error), file=sys.stderr)
        sys.exit(1)
