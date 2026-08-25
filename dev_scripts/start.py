#!/usr/bin/env python3
import os
import signal
import subprocess
import sys
import time
from pathlib import Path

# Repo root is one level up from dev_scripts
REPO_ROOT = Path(__file__).resolve().parent.parent

# Define services to launch.
SERVICES = [
    {
        "name": "Cost Service (Budget Tracker)",
        "cwd": REPO_ROOT / "promptforge" / "cost-service",
        "command": ["uv", "run", "uvicorn", "main:app", "--host", "0.0.0.0", "--port", "8000", "--reload"],
        "url": "http://localhost:8000",
    },
    {
        "name": "Prompt Service (Prompt Gallery & Versions)",
        "cwd": REPO_ROOT / "promptforge" / "prompt-service",
        "command": ["uv", "run", "uvicorn", "main:app", "--host", "0.0.0.0", "--port", "8001", "--reload"],
        "url": "http://localhost:8001",
    },
    {
        "name": "Rate Limiter (Burst & Budget Gateway)",
        "cwd": REPO_ROOT / "promptforge" / "rate-limiter",
        "command": ["uv", "run", "uvicorn", "main:app", "--host", "0.0.0.0", "--port", "8002", "--reload"],
        "url": "http://localhost:8002",
    },
]


def main():
    processes = []

    def shutdown(signum=None, frame=None):
        print("\n[PromptForge] Stopping all services...")
        for name, proc in processes:
            if proc.poll() is None:
                try:
                    proc.terminate()
                except Exception:
                    pass
        time.sleep(1)
        for name, proc in processes:
            if proc.poll() is None:
                try:
                    proc.kill()
                except Exception:
                    pass
        print("[PromptForge] All services stopped.")
        sys.exit(0)

    signal.signal(signal.SIGINT, shutdown)
    signal.signal(signal.SIGTERM, shutdown)

    print("=" * 65)
    print("  Starting PromptForge Multi-Service Architecture")
    print("=" * 65)

    for service in SERVICES:
        name = service["name"]
        cwd = service["cwd"]
        cmd = service["command"]
        url = service["url"]

        if not cwd.exists():
            print(f"[!] Directory not found for {name}: {cwd}")
            continue

        print(f"[*] Starting {name}...")
        proc = subprocess.Popen(cmd, cwd=str(cwd))
        processes.append((name, proc))
        print(f"    -> Running at {url}")

    print("-" * 65)
    print("Press Ctrl+C to stop all services.")
    print("-" * 65)

    try:
        while True:
            for name, proc in processes:
                ret = proc.poll()
                if ret is not None:
                    print(f"[!] {name} exited unexpectedly with code {ret}")
                    shutdown()
            time.sleep(0.5)
    except KeyboardInterrupt:
        shutdown()


if __name__ == "__main__":
    main()
