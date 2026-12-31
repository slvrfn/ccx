"""Local comparisons only. Do not instantiate Docker or initialize the home."""

import re
from pathlib import Path
from typing import Any

from ccx import __version__
from ccx.app.inspection import display, issue
from ccx.config import NOT_SHIPPED, Settings, asset_root, inputs, shipped_defaults, template_changes
from ccx.errors import CcxError
from ccx.project import OPENCHAMBER, TERMINAL, TOOL_CHOICES, TOOL_PINS

PINS = ("GRAPHIFY_VERSION", "CLAUDE_CONTEXT_VERSION", "OPENCHAMBER_VERSION", "OPENCODE_IMAGE")
REVIEW = "different/review"


def guards(path: Path) -> dict[str, str]:
    if not path.is_file() or path.read_bytes() != (asset_root() / "Dockerfile").read_bytes():
        return {}
    return dict(re.findall(r'^RUN test "\$(\w+)" = "([\d.]+)"', path.read_text(), re.M))


def check_dockerfile(home: Path, tools: str, ui: str = TERMINAL) -> None:
    """Fail if the user's own Dockerfile cannot build an image with these tools and this UI."""
    path = home / "Dockerfile"
    if not path.is_file() or "Dockerfile" in template_changes(home)[0]:
        return
    for argument, needed, problem in (
        ("CCX_TOOLS", tools != "both", "always installs both claude-context and graphify"),
        ("CCX_UI", ui != TERMINAL, "does not install OpenChamber"),
    ):
        if needed and not re.search(rf"^ARG {argument}\b", path.read_text(), re.M):
            raise CcxError(
                f"{path} was edited and {problem}. Merge the "
                f"lines that use {argument} from {asset_root() / 'Dockerfile'}, or run ccx init "
                "--force to replace all edited templates."
            )


def check_build(settings: Settings, tools: str, ui: str = TERMINAL) -> None:
    check_dockerfile(settings.home, tools, ui)
    _, sources, _ = inputs(settings.home)
    for key, pin in guards(settings.home / "Dockerfile").items():
        used = ui == OPENCHAMBER if key not in TOOL_PINS else TOOL_PINS[key] in TOOL_CHOICES[tools]
        if used and settings.get(key) != pin:
            raise CcxError(
                f"{key}: Dockerfile requires {pin}; correct {sources[key]} or remove the override, then run ccx deps status --check."
            )


def status(home: Path) -> dict[str, Any]:
    assets = asset_root()
    defaults = shipped_defaults()
    values, sources, _ = inputs(home)
    locks = guards(home / "Dockerfile")
    rows = []

    def add(
        component: str,
        expected: str,
        configured: str,
        state: str,
        action: str,
        source: str = "home",
    ) -> None:
        rows.append(
            dict(
                component=component,
                expected=expected,
                configured=configured,
                home_state=state,
                action=action,
                source=source,
            )
        )

    for key in PINS:
        expected = defaults[key]
        state = "compatible" if values[key] == expected else REVIEW
        if key in locks and values[key] != locks[key]:
            state = "incompatible"
        add(
            key,
            expected,
            display(key, values[key]),
            state,
            "remove override; rerun ccx deps status --check"
            if state == "incompatible"
            else "review before rebuilding"
            if state == REVIEW
            else "none",
            sources[key],
        )
    for name in (
        ".env",
        "Dockerfile",
        "compose.yaml",
        ".dockerignore",
        "milvus-user.yaml",
        ".env.example",
    ):
        path = home / name
        state = (
            "missing"
            if not path.is_file()
            else "compatible"
            if name == ".env" or path.read_bytes() == (assets / name).read_bytes()
            else REVIEW
        )
        add(
            name,
            "private" if name == ".env" else "shipped copy",
            "local" if path.is_file() else "absent",
            state,
            "ccx init"
            if state == "missing"
            else "back up and compare before refresh"
            if state == REVIEW
            else "none",
        )
    root = assets.parent
    runtime = "compatible"
    for file in root.rglob("*"):
        if {*NOT_SHIPPED} & {*file.parts} or not file.is_file() or file.suffix == ".pyc":
            continue
        copy = home / "src/ccx" / file.relative_to(root)
        if not copy.is_file():
            runtime = "missing"
            break
        if copy.read_bytes() != file.read_bytes():
            runtime = REVIEW
    add(
        "CCX runtime",
        __version__,
        "src/ccx",
        runtime,
        "none" if runtime == "compatible" else "review, ccx init, rebuild affected projects",
    )
    return dict(
        installed=__version__,
        home=str(home),
        running="not checked",
        components=rows,
        error=issue(home),
    )


def describe(data: dict[str, Any]) -> str:
    lines = [f"CCX {data['installed']}  {data['home']}  running: not checked"]
    for row in data["components"]:
        lines.append(
            "{component}: {home_state}; expected {expected}, configured {configured} ({source}); {action}".format(
                **row
            )
        )
    return "\n".join(lines)
