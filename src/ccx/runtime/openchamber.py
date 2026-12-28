"""Runs OpenChamber and its OpenCode server in the agent container.

``run`` starts both and stays until one of them ends, then stops the other one. If they run already,
it makes OpenCode read its config again. ``wait`` returns when the GUI is ready.
"""

import argparse
import base64
import fcntl
import json
import os
import secrets
import signal
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path
from types import FrameType
from typing import Any

from ccx.io import atomic_write, write_json

SERVER_PORT, GUI_PORT = 4096, 3000
SERVER_URL = f"http://127.0.0.1:{SERVER_PORT}"
ROOT = Path("/opt/openchamber")
PASSWORD = Path("/etc/openchamber/password")
RUN = Path("/tmp/ccx-openchamber")  # Gone with the container, like the processes.
LOG = Path.home() / ".ccx/openchamber.log"
READY_SECONDS = 90.0
START_SECONDS = 5.0  # After that, run() must have the lock.
SERVER = ["opencode", "serve", "--hostname", "127.0.0.1", "--port", str(SERVER_PORT)]
GUI = [
    str(ROOT / "bin/node"),
    str(ROOT / "node_modules/@openchamber/web/build/bin/cli.js"),
    *("serve", "--foreground", "--port", str(GUI_PORT), "--host", "0.0.0.0"),
]


def fetch(url: str, password: str = "") -> Any:
    """The JSON at a local URL, or None if there is none."""
    request = urllib.request.Request(url)
    if password:
        login = base64.b64encode(f"opencode:{password}".encode()).decode()
        request.add_header("Authorization", f"Basic {login}")
    # Without the egress proxy that the environment names.
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(request, timeout=5) as response:
            return json.load(response)
    except (OSError, ValueError):
        return None


def seed_settings(project: str) -> None:
    """Add the project at the first start. Later, the file belongs to the user."""
    data = Path(os.environ.get("OPENCHAMBER_DATA_DIR", Path.home() / ".config/openchamber"))
    path = data / "settings.json"
    if path.exists():
        return
    identity = "path_" + base64.urlsafe_b64encode(project.encode()).decode().rstrip("=")
    write_json(
        path,
        {
            "projects": [{"id": identity, "path": project}],
            "activeProjectId": identity,
            "lastDirectory": project,
        },
    )


def run() -> int:
    RUN.mkdir(mode=0o700, exist_ok=True)
    secret = RUN / "server-password"
    with (RUN / "lock").open("w") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            env = {**os.environ, "OPENCODE_SERVER_PASSWORD": secret.read_text()}
            return subprocess.run(
                ["opencode", "reload", "--server", SERVER_URL], env=env
            ).returncode
        password = secrets.token_urlsafe(32)
        atomic_write(secret, password)
        seed_settings(os.environ["CCX_PROJECT_PATH"])
        return supervise(password)


def supervise(password: str) -> int:
    LOG.parent.mkdir(parents=True, exist_ok=True)
    env = {**os.environ, "OPENCODE_SERVER_PASSWORD": password}
    # OpenChamber must not start an OpenCode of its own, because that one lacks ccx's config.
    external = {"OPENCODE_SKIP_START": "true", "OPENCODE_PORT": str(SERVER_PORT)}
    login = {"OPENCHAMBER_UI_PASSWORD_FILE": str(PASSWORD)}
    children: list[subprocess.Popen[bytes]] = []

    def stop(signum: int, frame: FrameType | None) -> None:
        raise SystemExit(128 + signum)

    signal.signal(signal.SIGTERM, stop)
    with LOG.open("wb") as log:
        try:
            children.append(subprocess.Popen(SERVER, env=env, stdout=log, stderr=log))
            while children[0].poll() is None and not fetch(f"{SERVER_URL}/api/info", password):
                time.sleep(0.2)
            children.append(
                subprocess.Popen(GUI, env={**env, **external, **login}, stdout=log, stderr=log)
            )
            while all(child.poll() is None for child in children):
                time.sleep(1)
            return 1
        finally:
            for child in children:
                child.terminate()
            for child in children:
                try:
                    child.wait(10)
                except subprocess.TimeoutExpired:
                    child.kill()


def running() -> bool:
    """Whether a run() is active. It holds the lock for as long as it lives."""
    try:
        with (RUN / "lock").open() as lock:
            fcntl.flock(lock, fcntl.LOCK_SH | fcntl.LOCK_NB)
        return False
    except FileNotFoundError:
        return False
    except BlockingIOError:
        return True


def wait() -> int:
    start = time.monotonic()
    while time.monotonic() < start + READY_SECONDS:
        health = fetch(f"http://127.0.0.1:{GUI_PORT}/health")
        if isinstance(health, dict) and health.get("isOpenCodeReady"):
            return 0
        if time.monotonic() > start + START_SECONDS and not running():
            break
        time.sleep(0.3)
    tail = LOG.read_text(errors="replace")[-2000:] if LOG.exists() else ""
    print(f"OpenChamber did not start. Last log lines:\n{tail}", file=sys.stderr)
    return 1


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("command", choices=("run", "wait"))
    raise SystemExit({"run": run, "wait": wait}[parser.parse_args().command]())


if __name__ == "__main__":
    main()
