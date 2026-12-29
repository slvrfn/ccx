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
# What the agent may edit. EGM lets the user save a design anywhere, or work on an existing document.
FILES = ("*.md", f"{SCRATCH}/*")
# Markdown among it that tells agents what to do, also agents outside ccx. Text hidden in a document
# that the agent reads could make it change these files, so the user is asked.
GUIDES = (
    *(f"*{name}.md" for name in ("AGENTS", "CLAUDE", "CLAUDE.local", "GEMINI")),
    *(
        f"*.{folder}/*.md"
        for folder in ("opencode", "claude", "agents", "cursor", "gemini", "github")
    ),
)
# Added to upstream's prompt, because a denied command can look as if the agent cannot write at all.
# True only for the role "designer".
LIMITS = (
    " In this project you can create and edit Markdown files (*.md) anywhere, and any file in"
    f" {SCRATCH}/. Write them with your file tools, which also create missing folders. The user is"
    " asked before you change files that instruct agents, such as AGENTS.md or those in .opencode/."
    " All other edits are denied, and so are shell commands that write files. If a write fails, tell"
    " the user the path and the exact error."
)
# Upstream's setting for the folder of drafts and reports. It reads the line from instructions.
INSTRUCTIONS = f"EGM artifact directory: {SCRATCH}\n"


def config() -> dict[str, Any]:
    """OpenCode config of the adapter."""
    result: dict[str, Any] = read_json(asset_root() / "egm/opencode.json")
    return result


def agents(designer: bool = False) -> dict[str, Any]:
    """The adapter's agents, without the catch-all rule, so that the project's level decides.

    designer is whether they have that role, so that their prompts say what it allows.
    """
    return {
        name: agent
        | {
            "system": agent["system"] + (LIMITS if designer else ""),
            "permissions": [r for r in agent["permissions"] if r != CATCH_ALL],
        }
        for name, agent in config()["agents"].items()
    }


@cache
def reviewers() -> tuple[str, ...]:
    """Agents that the guard registers. They only read, and only egm can start them."""
    (guard,) = config()["plugins"]
    return tuple(guard["options"]["reviewers"])
