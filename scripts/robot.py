"""Deploy this checkout or inspect the robot over a verified, key-authenticated SSH connection.

Usage: python scripts/robot.py status pollen@robot-host
       python scripts/robot.py deploy pollen@robot-host
Set REACHY_SSH_KNOWN_HOSTS if the robot's verified key lives outside ~/.ssh/known_hosts.
"""

from __future__ import annotations

import argparse
import io
import os
import shlex
import subprocess
import tarfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent

REMOTE_COMMON = """
import json, os, pathlib, subprocess, sys, urllib.request
home = pathlib.Path.home()
base = "http://127.0.0.1:8000/api"
def api(path, method="GET"):
    request = urllib.request.Request(base + path, method=method)
    with urllib.request.urlopen(request, timeout=30) as r:
        return json.load(r)
def processes():
    found = []
    for p in pathlib.Path("/proc").iterdir():
        if not p.name.isdigit():
            continue
        try:
            exe = os.readlink(p / "exe")
            if p.stat().st_uid == os.getuid() and (
                "/.codex/packages/" in exe or exe.endswith("/codex-voice-host")
            ):
                found.append({"pid": int(p.name), "executable": exe})
        except OSError:
            pass
    return found
"""

REMOTE_STATUS = (
    REMOTE_COMMON
    + """
report = {"codex_processes": processes()}
for name, path in (("daemon", "/daemon/status"), ("app", "/apps/current-app-status"),
                   ("media", "/media/status")):
    try:
        report[name] = api(path)
    except Exception as exc:
        report[name] = {"error": str(exc)}
report["owned_services"] = subprocess.run(
    ["systemctl", "--user", "list-units", "reachy-codex-*", "--no-pager", "--plain"],
    capture_output=True, text=True, check=False, timeout=10
).stdout
print(json.dumps(report, indent=2))
"""
)

REMOTE_DEPLOY = (
    REMOTE_COMMON
    + """
import importlib.metadata, shutil, tarfile, tempfile, time
if (importlib.metadata.version("reachy-mini") != "1.14.0"
        or api("/daemon/status").get("version") != "1.14.0"):
    raise SystemExit("Robot SDK must be 1.14.0 before deploying this checkout.")
if any("codex-voice-host" in p["executable"] for p in processes()):
    raise SystemExit("Close voice with an antenna tap before deploying.")
current = api("/apps/current-app-status") or {}
name = (current.get("info") or {}).get("name")
active = current.get("state") in ("starting", "running", "stopping", "error")
if active and name != "reachy_codex":
    raise SystemExit("Another app is running; stop it yourself before deploying.")
if active:
    api("/apps/stop-current-app", "POST")
if processes():
    raise SystemExit("Codex is still running. Stop its owner before deploying; nothing was killed.")
old_service = subprocess.run(
    ["systemctl", "--user", "is-enabled", "reachy-voice.service"],
    capture_output=True, text=True, check=False, timeout=10
)
if old_service.stdout.strip() in ("enabled", "enabled-runtime"):
    raise SystemExit("Disable the obsolete reachy-voice.service before deploying.")
destination = home / "reachy-codex"
backup = destination.with_name("reachy-codex-before-deploy-" + str(time.time_ns()))
with tempfile.TemporaryDirectory(prefix="reachy-deploy-", dir=home) as temporary:
    staging = pathlib.Path(temporary)
    with tarfile.open(fileobj=sys.stdin.buffer, mode="r|gz") as archive:
        archive.extractall(staging, filter="data")
    if destination.exists():
        destination.rename(backup)
    staging.rename(destination)
try:
    subprocess.run([sys.executable, "-m", "pip", "install", "--no-deps", "-e", str(destination)],
                   check=True, timeout=120)
except BaseException:
    shutil.rmtree(destination)
    if backup.exists():
        backup.rename(destination)
    raise
print("Deployed to", destination)
if backup.exists():
    print("Previous checkout preserved at", backup)
print("App is stopped; start Reachy Codex in Reachy Mini Control. Voice stays closed until a tap.")
"""
)


def source_archive() -> bytes:
    """Package runtime and docs, excluding local state, caches and AppleDouble files."""
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w:gz") as archive:
        for name in (
            "reachy_codex",
            "scripts",
            "robot",
            "codex",
            "docs",
            "pyproject.toml",
            "uv.lock",
            "README.md",
            "index.html",
            "style.css",
            "LICENSE",
            "AGENTS.md",
            "CLAUDE.md",
        ):
            source = ROOT / name
            if not source.exists():
                continue
            paths = sorted(source.rglob("*")) if source.is_dir() else [source]
            for path in paths:
                if not path.is_file() or path.is_symlink():
                    continue
                if "__pycache__" in path.parts or path.name.startswith("._"):
                    continue
                archive.add(path, arcname=str(path.relative_to(ROOT)), recursive=False)
    return buffer.getvalue()


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("status", "deploy"))
    parser.add_argument("host", help="SSH destination, usually pollen@hostname")
    args = parser.parse_args()
    if args.host.startswith("-"):
        parser.error("host must be an SSH destination")
    command = [
        "ssh",
        "-o",
        "BatchMode=yes",
        "-o",
        "StrictHostKeyChecking=yes",
        "-o",
        "ConnectTimeout=10",
    ]
    if known_hosts := os.environ.get("REACHY_SSH_KNOWN_HOSTS"):
        command += ["-o", f"UserKnownHostsFile={known_hosts}"]
    script = REMOTE_DEPLOY if args.action == "deploy" else REMOTE_STATUS
    remote = shlex.join(["/venvs/apps_venv/bin/python", "-c", script])
    result = subprocess.run(
        [*command, args.host, remote],
        input=source_archive() if args.action == "deploy" else None,
        check=False,
    )
    raise SystemExit(result.returncode)


if __name__ == "__main__":
    main()
