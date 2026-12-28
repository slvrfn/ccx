"""Host side of OpenChamber, the optional browser GUI for OpenCode (ccx open --ui openchamber).

It runs in the agent container (see runtime/openchamber.py), so it has the same limits as OpenCode
in a terminal. A relay container publishes it on the host's loopback interface.
"""

import http.client
import socket
from collections.abc import Collection
from pathlib import Path

from ccx.config import generate_secret
from ccx.errors import CcxError
from ccx.io import atomic_write, write_json
from ccx.project import Project

GUI_PORT = 3000  # In the agent container and in the relay.
CONFIG_DIR = "/etc/openchamber"  # Where OpenChamber looks for its administrator policy.
# OpenChamber's own plugin for OpenCode. It gives agents tools that start and prompt sessions.
PLUGIN = "openchamber"
# OpenChamber ignores its user settings and environment for what this file decides. Whatever is
# not listed is off: remote access, other machines, webhooks, extensions and account sync.
POLICY = {
    "enterpriseMode": True,
    "organization": "ccx",
    # The relay reaches OpenChamber through the project's internal network.
    "allowNetworkAccess": True,
    # The other modes answer OpenCode's permission questions without the user.
    "permissionModes": ["ask"],
    "permissionDefaultMode": "ask",
    "workflows": {"enabled": False, "autoApprove": "never", "webhooksReadOnly": True},
    "hideBuiltinSkillCatalogs": True,
    "opencodeBinary": "/usr/local/bin/opencode",
}


def directory(state: Path) -> Path:
    return state / "openchamber"


def password_file(state: Path) -> Path:
    return directory(state) / "password"


def url(project: Project) -> str:
    return f"http://127.0.0.1:{project.ui_port}"


def write_files(state: Path) -> None:
    """Write the policy, and a password at the first open. The container mounts both read-only."""
    root = directory(state)
    root.mkdir(parents=True, exist_ok=True, mode=0o700)
    root.chmod(0o700)
    write_json(root / "policy.json", POLICY)
    if not password_file(state).exists():
        atomic_write(password_file(state), generate_secret())


def free(port: int) -> bool:
    """Whether a relay can listen on this port of the loopback interface."""
    with socket.socket() as probe:
        probe.settimeout(1)
        # On macOS, bind succeeds next to a program that listens on all interfaces.
        if probe.connect_ex(("127.0.0.1", port)) == 0:
            return False
    with socket.socket() as probe:
        probe.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            probe.bind(("127.0.0.1", port))
        except OSError:
            return False
    return True


def choose_port(first: int, reserved: Collection[int]) -> int:
    """The first free port. reserved are those of other projects, which may be closed now."""
    for port in range(first, min(first + 1000, 65536)):
        if port not in reserved and free(port):
            return port
    raise CcxError(f"No free port for the GUI from {first} on. Set CCX_UI_PORT to another one.")


def request(project: Project, path: str, host: str = "") -> int:
    """The HTTP status of a request without a login, or 0 if nothing answers."""
    connection = http.client.HTTPConnection("127.0.0.1", project.ui_port, timeout=5)
    try:
        connection.request("GET", path, headers={"Host": host} if host else {})
        return connection.getresponse().status
    except (OSError, http.client.HTTPException):
        return 0
    finally:
        connection.close()
