#!/usr/bin/env python3
"""Run a Windows 11 VM (dockur/windows) inside a GitHub Codespace.

Usage:
    python3 setup_windows.py          # set up (or start again) and wait for RDP
    python3 setup_windows.py --temp   # keep the Windows disk in /tmp (lost on stop)
    python3 setup_windows.py --stop   # shut Windows down cleanly

Optional environment variables: WIN_USER, WIN_PASSWORD, WIN_VERSION
Username and password only take effect on a fresh install.
"""

import argparse
import json
import os
import shutil
import socket
import subprocess
import sys
import time
from pathlib import Path

BASE = Path(__file__).resolve().parent
COMPOSE = BASE / "compose.yml"
PERSIST_DIR = BASE / "windows"
TEMP_DIR = Path("/tmp/windows-storage")

USERNAME = os.environ.get("WIN_USER", "dev")
PASSWORD = os.environ.get("WIN_PASSWORD", "ChangeThis123!")
VERSION = os.environ.get("WIN_VERSION", "11l")

MIN_FREE_GB = 15          # needed for a fresh install
INSTALL_TIMEOUT = 45 * 60  # seconds


def log(msg):
    print(f"[setup] {msg}", flush=True)


def die(msg):
    print(f"[error] {msg}", file=sys.stderr, flush=True)
    sys.exit(1)


def run(*cmd, check=True, quiet=False):
    result = subprocess.run(cmd, cwd=BASE, text=True, capture_output=quiet)
    if check and result.returncode != 0:
        die(f"Command failed: {' '.join(cmd)}\n{result.stderr or ''}")
    return result


def container_state():
    """Return 'running', 'exited', etc., or None if there is no container."""
    r = run("docker", "inspect", "-f", "{{.State.Status}}", "windows",
            check=False, quiet=True)
    return r.stdout.strip() if r.returncode == 0 else None


def remove_container():
    """Shut Windows down cleanly and remove the container (disk is kept)."""
    if container_state() is None:
        return
    log("Removing the old container (your Windows disk is kept)...")
    run("docker", "stop", "-t", "120", "windows", check=False, quiet=True)
    run("docker", "rm", "-f", "windows", quiet=True)


def preflight():
    if os.environ.get("CODESPACES") != "true":
        die("Run this inside a GitHub Codespace, not on your own computer.")
    for device in ("/dev/kvm", "/dev/net/tun"):
        if not os.path.exists(device):
            die(f"{device} is missing. Try a 4-core machine type.")
    if not shutil.which("docker"):
        die("Docker is not installed. Use the default Codespaces image.")
    run("docker", "info", quiet=True)


def machine_size():
    cores = os.cpu_count() or 2
    total_gb = os.sysconf("SC_PAGE_SIZE") * os.sysconf("SC_PHYS_PAGES") / 1024**3
    ram = max(3, min(8, int(total_gb) - 3))
    if cores < 4:
        log(f"WARNING: only {cores} cores. Windows will be slow. Change the "
            "machine type to 4-core at github.com/codespaces.")
    return cores, ram


def free_gb(path):
    return shutil.disk_usage(path).free / 1024**3


def choose_storage(force_temp):
    wanted = [TEMP_DIR] if force_temp else [PERSIST_DIR, TEMP_DIR]

    for folder in wanted:
        if (folder / "data.img").exists():
            log(f"Found an existing Windows disk in {folder}, reusing it.")
            return folder

    for folder in wanted:
        free = free_gb("/tmp" if folder == TEMP_DIR else BASE)
        if free >= MIN_FREE_GB:
            if folder == TEMP_DIR:
                log("WARNING: disk is in /tmp. It is wiped when the Codespace stops.")
            log(f"Using {folder} ({free:.0f} GB free).")
            return folder

    die(f"Less than {MIN_FREE_GB} GB free. Delete files or use a bigger machine.")


def pick_port(candidates):
    for port in candidates:
        with socket.socket() as s:
            s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            try:
                s.bind(("0.0.0.0", port))
                return port
            except OSError:
                log(f"Port {port} is busy, trying the next one.")
    die(f"All of these ports are busy: {list(candidates)}")


def write_compose(storage, cores, ram, web_port, rdp_port):
    def esc(value):  # stop Compose treating $ as a variable
        return value.replace("$", "$$")

    config = {"services": {"windows": {
        "image": "dockurr/windows",
        "container_name": "windows",
        "environment": {
            "VERSION": esc(VERSION),
            "RAM_SIZE": f"{ram}G",
            "CPU_CORES": str(cores),
            "DISK_SIZE": "32G",
            "USERNAME": esc(USERNAME),
            "PASSWORD": esc(PASSWORD),
        },
        "devices": ["/dev/kvm", "/dev/net/tun"],
        "cap_add": ["NET_ADMIN"],
        "ports": [f"{web_port}:8006", f"{rdp_port}:3389"],
        "volumes": [f"{storage}:/storage"],
        "stop_grace_period": "2m",
    }}}

    if COMPOSE.exists():
        shutil.copy(COMPOSE, BASE / "compose.yml.bak")
    # JSON is valid YAML, so Compose reads this fine.
    COMPOSE.write_text(json.dumps(config, indent=2) + "\n")


def update_gitignore():
    path = BASE / ".gitignore"
    lines = path.read_text().splitlines() if path.exists() else []
    missing = [e for e in ("windows/", "compose.yml", "compose.yml.bak")
               if e not in lines]
    if missing:
        path.write_text("\n".join(lines + missing) + "\n")


def rdp_ready(port):
    """True only if Windows answers an RDP handshake (an open port is not enough)."""
    request = bytes.fromhex("030000130ee000000000000100080003000000")
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=5) as s:
            s.sendall(request)
            return s.recv(2) == b"\x03\x00"
    except OSError:
        return False


def wait_for_windows(rdp_port, web_port):
    log("Waiting for Windows. A fresh install can take a long time.")
    log(f"Watch progress: Ports tab -> open port {web_port}.")
    start = time.time()
    last_report = 0
    while time.time() - start < INSTALL_TIMEOUT:
        if rdp_ready(rdp_port):
            return
        if container_state() != "running":
            run("docker", "logs", "--tail", "30", "windows", check=False)
            die("The container stopped. See the log above.")
        minutes = int((time.time() - start) // 60)
        if minutes > last_report:
            last_report = minutes
            log(f"Still working... {minutes} min")
        time.sleep(10)
    die("Timed out. Check the web viewer and 'docker logs windows'.")


def main():
    parser = argparse.ArgumentParser(description="Windows VM in a Codespace")
    parser.add_argument("--stop", action="store_true", help="shut Windows down")
    parser.add_argument("--temp", action="store_true", help="store disk in /tmp")
    args = parser.parse_args()

    preflight()

    if args.stop:
        remove_container()
        log("Windows stopped. Now stop the Codespace to save your free hours.")
        return

    remove_container()  # also fixes a container left without a network
    cores, ram = machine_size()
    storage = choose_storage(args.temp)
    storage.mkdir(parents=True, exist_ok=True)
    web_port = pick_port(range(8006, 8010))
    rdp_port = pick_port(range(3390, 3400))
    write_compose(storage, cores, ram, web_port, rdp_port)
    update_gitignore()

    log(f"Starting Windows with {cores} cores and {ram} GB RAM...")
    run("docker", "compose", "up", "-d")
    wait_for_windows(rdp_port, web_port)

    name = os.environ.get("CODESPACE_NAME", "<codespace-name>")
    print(f"""
=== Windows is ready ===

On your OWN computer (not here), run and keep open:

    gh codespace ports forward {rdp_port}:3389 -c {name}

Then connect Windows App to:  localhost:3389
Username: {USERNAME}
Password: {PASSWORD}
(If you reused an older disk, use the login you set when installing it.)

When finished:  python3 {Path(__file__).name} --stop
""")


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        print("\nStopped waiting. The container, if started, keeps running.")
        sys.exit(130)
