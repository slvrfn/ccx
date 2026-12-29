"""Compare repository declarations, not a second set of version constants."""

import json
import re
import tomllib
from pathlib import Path

from dotenv import dotenv_values

root = Path(__file__).resolve().parents[1]
assets = root / "src/ccx/assets"
docker = (assets / "Dockerfile").read_text()
defaults = dotenv_values(assets / ".env.example", interpolate=False)
args = dict(re.findall(r"^ARG (\w+)=(\S+)", docker, re.M))
guards = dict(re.findall(r'^RUN test "\$(\w+)" = "([\d.]+)"', docker, re.M))
project = tomllib.loads((root / "pyproject.toml").read_text())
lock = tomllib.loads((root / "uv.lock").read_text())
npm = json.loads((assets / "package.json").read_text())
packages = json.loads((assets / "package-lock.json").read_text())["packages"]
groups = project["dependency-groups"]
mcp = "@zilliz/claude-context-mcp"
gui = "@openchamber/web"
gui_npm = json.loads((assets / "openchamber/package.json").read_text())
gui_packages = json.loads((assets / "openchamber/package-lock.json").read_text())["packages"]


def compare(key: str, *versions: object) -> None:
    if not defaults.get(key) or any(v != defaults[key] for v in (args.get(key), *versions)):
        raise SystemExit(f"{key} mismatch: compare defaults, Dockerfile, manifests and locks")


def requirements(tools: str) -> str:
    """The export for one choice of context tools (see ccx.project.TOOL_CHOICES)."""
    suffix = "" if tools == "both" else f"-{tools}"
    return (assets / f"requirements-container{suffix}.txt").read_text()


def graph(text: str) -> str:
    matches = re.findall(r"^graphifyy(?:\[[^\]]*\])?==([^\s]+)", text, re.M)
    if len(matches) != 1:
        raise SystemExit("GRAPHIFY_VERSION missing or duplicated")
    return matches[0]


compare(
    "GRAPHIFY_VERSION",
    guards.get("GRAPHIFY_VERSION"),
    graph(requirements("both")),
    graph(requirements("graphify")),
    graph("\n".join(groups["graphify"])),
    next((p["version"] for p in lock["package"] if p["name"] == "graphifyy"), None),
)
locked = {(p["name"], p.get("version")) for p in lock["package"]}
own = next(p for p in lock["package"] if p["name"] == project["project"]["name"])
dev = own["dev-dependencies"]
direct = {
    "both": own["dependencies"] + dev["integration"],
    "claude-context": dev["runtime"] + dev["claude-context"],
    "graphify": dev["runtime"] + dev["graphify"],
    "none": dev["runtime"],
}
for tools, dependencies in direct.items():
    shipped = set(re.findall(r"^([\w.-]+)==([^\s;]+)", requirements(tools), re.M))
    names = {name for name, _ in shipped}
    if shipped - locked or {d["name"] for d in dependencies} - names:
        raise SystemExit(f"The {tools} requirements differ from uv.lock: run scripts/lock.sh")
    absent = {"claude-context": {"graphifyy"}, "graphify": {"pymilvus", "milvus-lite"}}
    absent["none"] = absent["claude-context"] | absent["graphify"]
    if found := names & absent.get(tools, set()):
        raise SystemExit(f"The {tools} requirements include {', '.join(sorted(found))}")
compare(
    "CLAUDE_CONTEXT_VERSION",
    guards.get("CLAUDE_CONTEXT_VERSION"),
    npm["dependencies"].get(mcp),
    packages[""]["dependencies"].get(mcp),
    packages.get("node_modules/" + mcp, {}).get("version"),
)
compare(
    "OPENCHAMBER_VERSION",
    guards.get("OPENCHAMBER_VERSION"),
    gui_npm["dependencies"].get(gui),
    gui_packages[""]["dependencies"].get(gui),
    gui_packages.get("node_modules/" + gui, {}).get("version"),
)
compare("OPENCODE_IMAGE")
glab = set(re.findall(r"/cli/-/releases/v([\d.]+)/downloads/glab_([\d.]+)_linux_", docker))
if len({version for pair in glab for version in pair}) != 1:
    raise SystemExit("The Dockerfile must install one version of glab on every architecture")
opencode = (defaults["OPENCODE_IMAGE"] or "").rsplit(":", 1)[-1]
clients = {p["version"] for k, p in gui_packages.items() if k.endswith("/@opencode/client")}
if clients != {opencode}:
    raise SystemExit(f"OpenChamber is made for OpenCode {clients}, but ccx uses {opencode}")
print("Graphify, Claude Context, OpenChamber, OpenCode and glab versions agree.")
