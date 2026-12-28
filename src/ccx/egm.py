"""The Elephant-Goldfish Model: Google's OpenCode adapter. Its files are shipped without changes.

assets/egm is the output of scripts/update-egm.sh. The agent egm drafts design documents, and
upstream's guard plugin starts read-only reviewers ("goldfish") that do not see the conversation.
"""

from functools import cache
from typing import Any

from ccx.config import asset_root
from ccx.io import read_json

AGENT = "egm"
BUNDLE = "/opt/ccx/ccx/assets/egm/bundle"  # In the image. The adapter contains this path.
SCRATCH = ".egm"  # In the repository, because the guard lets reviewers read only there.
# Upstream asks before everything that its other rules do not name. An agent's rules load after those
# of the level, so this one would replace the level, and hold back the role's read-only shell.
CATCH_ALL = {"action": "*", "resource": "*", "effect": "ask"}
FILES = ("docs/designs/*", f"{SCRATCH}/*")  # What the agent may edit.
# Upstream's setting for the folder of drafts and reports. It reads the line from instructions.
INSTRUCTIONS = f"EGM artifact directory: {SCRATCH}\n"


def config() -> dict[str, Any]:
    """OpenCode config of the adapter."""
    result: dict[str, Any] = read_json(asset_root() / "egm/opencode.json")
    return result


def agents() -> dict[str, Any]:
    """The adapter's agents, without the catch-all rule, so that the project's level decides."""
    return {
        name: agent | {"permissions": [r for r in agent["permissions"] if r != CATCH_ALL]}
        for name, agent in config()["agents"].items()
    }


@cache
def reviewers() -> tuple[str, ...]:
    """Agents that the guard registers. They only read, and only egm can start them."""
    (guard,) = config()["plugins"]
    return tuple(guard["options"]["reviewers"])
