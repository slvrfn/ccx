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
container = (assets / "requirements-container.txt").read_text()
mcp = "@zilliz/claude-context-mcp"


def compare(key: str, *versions: object) -> None:
    if not defaults.get(key) or any(v != defaults[key] for v in (args.get(key), *versions)):
        raise SystemExit(f"{key} mismatch: compare defaults, Dockerfile, manifests and locks")


def graph(text: str) -> str:
    matches = re.findall(r"^graphifyy(?:\[[^\]]*\])?==([^\s]+)", text, re.M)
    if len(matches) != 1:
        raise SystemExit("GRAPHIFY_VERSION missing or duplicated")
    return matches[0]


compare(
    "GRAPHIFY_VERSION",
    guards.get("GRAPHIFY_VERSION"),
    graph(container),
    graph("\n".join(project["dependency-groups"]["integration"])),
    next((p["version"] for p in lock["package"] if p["name"] == "graphifyy"), None),
)
shipped = set(re.findall(r"^([\w.-]+)==([^\s;]+)", container, re.M))
locked = {(p["name"], p.get("version")) for p in lock["package"]}
own = next(p for p in lock["package"] if p["name"] == project["project"]["name"])
direct = {d["name"] for d in own["dependencies"] + own["dev-dependencies"]["integration"]}
if shipped - locked or direct - {name for name, _ in shipped}:
    raise SystemExit("requirements-container.txt differs from uv.lock: run scripts/lock.sh")
compare(
    "CLAUDE_CONTEXT_VERSION",
    guards.get("CLAUDE_CONTEXT_VERSION"),
    npm["dependencies"].get(mcp),
    packages[""]["dependencies"].get(mcp),
    packages.get("node_modules/" + mcp, {}).get("version"),
)
compare("OPENCODE_IMAGE")
print("Graphify, Claude Context and OpenCode versions agree.")
