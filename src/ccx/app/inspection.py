"""Read configuration without constructing a runtime."""

import re
from pathlib import Path
from typing import Any

from ccx.config import LEVELS, Settings, asset_root, inputs, shipped_defaults, valid_directory
from ccx.errors import CcxError
from ccx.opencode import conflicts
from ccx.opencode.assignments import LEVEL, level_for
from ccx.opencode.compatibility import config_files
from ccx.project import UI_CHOICES, ProjectStore


def display(key: str, value: str) -> str:
    if key in (
        "GRAPHIFY_COMMIT_OUTPUT",
        "GRAPHIFY_SEMANTIC_EXTRACTION",
    ) and value.lower() in ("true", "false"):
        return value
    if key == "CCX_UI" and value in UI_CHOICES:
        return value
    if key in (
        "GRAPHIFY_VERSION",
        "CLAUDE_CONTEXT_VERSION",
        "OPENCHAMBER_VERSION",
    ) and re.fullmatch(r"[0-9]+\.[0-9]+\.[0-9]+", value):
        return value
    if key == "CCX_AGENT_PERMISSIONS" and value in LEVELS:
        return value
    if key == "OPENCODE_IMAGE" and re.fullmatch(r"ghcr.io/anomalyco/opencode:[0-9.]+", value):
        return value
    return "[hidden]"


def issue(home: Path, semantic: bool = False) -> str:
    """What is wrong with the settings, including those that only claude-context needs."""
    try:
        settings = Settings.load(home)
        if semantic:
            settings.validate_semantic()
    except CcxError as exc:
        return str(exc)
    return ""


def inspect_config(home: Path, target: str) -> dict[str, Any]:
    store = ProjectStore(home)
    project, registered = store.discover(target)
    p = store.location(project)
    values, sources, _ = inputs(home)
    locations = [
        ("personal settings", home / ".env", "edit, then ccx env check"),
        ("shipped baseline", asset_root() / "policy/baseline.yaml", "read only"),
        ("personal policy", home / "policy.d", "review and reopen"),
        ("project policy", p / "policy.yaml", "review and reopen"),
    ]
    extra = values["CCX_POLICY_DIR"]
    if valid_directory(extra):
        locations.append(("CCX_POLICY_DIR", Path(extra).expanduser(), "last overlay; reopen"))
    locations.extend(
        [
            ("OpenCode plugins", p / "plugins/opencode", "ccx plugin add ./review.js"),
            ("agent roles", home / "roles.yaml", "optional; ccx agents list"),
            ("shared agents", home / "agents", "edit and reopen"),
            ("project agents", p / "agents", "optional; ccx agents customize NAME"),
            ("generated", p / "agent", "do not edit; replaced on open"),
        ]
    )
    locations += [
        ("repository OpenCode config", path, "loads after ccx's; see the README")
        for path in config_files(project.path)
    ]
    choice = conflicts.remembered(p, conflicts.find(home, project, values["CCX_START_AGENT"]))
    if choice:
        kept = f"{choice.use}, agents: {choice.agents}" if choice.use == "both" else choice.use
        action = f"{kept}; change with ccx open --repo-config"
        locations.append(("OpenCode config to use", p / conflicts.RECORD, action))
    settings = {}
    for key in shipped_defaults():
        action = (
            "ccx deps status; review before rebuild"
            if key.endswith(("_VERSION", "_IMAGE"))
            else "ccx env check; reopen"
        )
        settings[key] = {
            "value": display(key, values[key]),
            "source": sources[key],
            "action": action,
        }
    level, source = level_for(home, p)
    settings[LEVEL] = {
        "value": display(LEVEL, level),
        "source": source,
        "action": "ccx open --permissions strict, standard or open",
    }
    return {
        "home": str(home),
        "project": project.slug,
        "path": str(project.path),
        "registered": registered,
        "stored": {"tools": project.tools, "ui": project.ui, "graph_out": "[hidden]"}
        if registered
        else None,
        "precedence": "open --agent-scripts/--no-agent-scripts > environment > .env > shipped defaults. Context tools: open --tools > this project's last open. Interface: open --ui > this project's last open > environment > .env. Permission level: open --permissions > environment > this project > .env",
        "paths": [
            {"owner": owner, "path": str(path), "exists": path.exists(), "action": action}
            for owner, path, action in locations
        ],
        "settings": settings,
        "running": "not checked",
        "error": issue(home, registered and project.semantic_enabled),
    }


def describe(report: dict[str, Any]) -> str:
    lines = [
        f"Project  {report['project']}  {report['path']}",
        report["precedence"],
        f"Stored: {report['stored']}",
        "Configured for next open; running: not checked",
    ]
    for row in report["paths"]:
        missing = "" if row["exists"] else " (not created yet)"
        lines.append(f"{row['owner']}  {row['path']}{missing}  {row['action']}")
    for key, row in report["settings"].items():
        if row["value"] != "[hidden]" or row["source"] == "environment":
            lines.append(f"{key}={row['value']} from {row['source']}  {row['action']}")
    return "\n".join([*lines, "Next: ccx init (if needed), ccx env check, ccx deps status"])
