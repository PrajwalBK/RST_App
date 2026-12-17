#!/usr/bin/env python3
"""Edgebox Remote Bridge for Antigravity Agent.
Allows the local Antigravity agent to communicate with and execute diagnostics
on the remote Reach Stacker Edgebox over SSH.
"""
import argparse
import os
import subprocess
import sys
from pathlib import Path

# Default SSH host as defined in ~/.ssh/config or environment variable
DEFAULT_HOST = os.environ.get("RST_EDGE_HOST", "rst-edge")
REMOTE_DIR = os.environ.get("RST_REMOTE_DIR", "/home/arctec/RST_application")


def run_remote(command: str, host: str = DEFAULT_HOST) -> str:
    """Executes a command on the remote Edgebox via SSH."""
    ssh_cmd = ["ssh", host, f"cd {REMOTE_DIR} && {command}"]
    try:
        result = subprocess.run(
            ssh_cmd,
            capture_output=True,
            text=True,
            check=False,
            timeout=60,
        )
        if result.returncode != 0:
            return f"[ERROR {result.returncode}]\n{result.stderr.strip() or result.stdout.strip()}"
        return result.stdout.strip()
    except subprocess.TimeoutExpired:
        return "[ERROR] Remote command timed out after 60s."
    except FileNotFoundError:
        return "[ERROR] SSH client not found on system PATH."
    except Exception as e:
        return f"[ERROR] Failed to execute remote command: {e}"


def main():
    parser = argparse.ArgumentParser(description="Antigravity Edgebox Remote Bridge")
    parser.add_argument("--host", default=DEFAULT_HOST, help="Remote SSH host/alias")
    subparsers = parser.add_subparsers(dest="action", required=True)

    # Status
    subparsers.add_parser("status", help="Get live telemetry and status from edgebox")

    # Logs
    p_logs = subparsers.add_parser("logs", help="Get recent logs from edgebox")
    p_logs.add_argument("--lines", type=int, default=50)

    # Capture
    p_cap = subparsers.add_parser("capture", help="Trigger an OCR capture on the edgebox")
    p_cap.add_argument("--fail", action="store_true", help="Simulate OCR failure")

    # Restart
    subparsers.add_parser("restart", help="Restart the remote Docker stack")

    # Exec (arbitrary remote command)
    p_exec = subparsers.add_parser("exec", help="Run arbitrary command on edgebox")
    p_exec.add_argument("cmd", nargs=argparse.REMAINDER, help="Command to run")

    args = parser.parse_args()

    if args.action == "status":
        print(run_remote("python3 scripts/cli.py status", host=args.host))
    elif args.action == "logs":
        print(run_remote(f"tail -n {args.lines} logs/api/api.jsonl", host=args.host))
    elif args.action == "capture":
        flag = " --fail" if args.fail else ""
        print(run_remote(f"python3 scripts/cli.py capture{flag}", host=args.host))
    elif args.action == "restart":
        print(run_remote("bash scripts/restart.sh --detach", host=args.host))
    elif args.action == "exec":
        cmd_str = " ".join(args.cmd)
        print(run_remote(cmd_str, host=args.host))


if __name__ == "__main__":
    main()

