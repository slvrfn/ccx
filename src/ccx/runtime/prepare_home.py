"""Run once after the agent container starts. Prevents start-up package downloads.

OpenCode 1.2.27 runs ``bun install @opencode/plugin`` in each writable config
directory unless node_modules exists and package.json pins the running version.
OpenCode discovers the built-in plugin under OPENCODE_CONFIG_DIR, so ccx seeds
that config directory here.
"""

import json
import os
from pathlib import Path

from ccx.io import atomic_write

VERSION_FILE = Path("/opt/ccx/opencode-version")


def seed_opencode(version: str) -> None:
    # OpenCode discovers the built-in plugin under OPENCODE_CONFIG_DIR, so pin the
    # plugin SDK there. Fall back to the default global config dir if unset.
    env_base = os.environ.get("OPENCODE_CONFIG_DIR")
    base = (
        Path(env_base)
        if env_base
        else Path(os.environ.get("XDG_CONFIG_HOME", Path.home() / ".config")) / "opencode"
    )
    if base.is_symlink():
        return
    base.mkdir(parents=True, exist_ok=True)
    package = base / "package.json"
    data: dict[str, object] = {}
    if package.is_file() and not package.is_symlink():
        try:
            data = json.loads(package.read_text())
        except ValueError:
            data = {}
    dependencies = data.get("dependencies")
    if not isinstance(dependencies, dict):
        dependencies = {}
    if dependencies.get("@opencode/plugin") != version:
        dependencies["@opencode/plugin"] = version
        data["dependencies"] = dependencies
        atomic_write(package, json.dumps(data, indent=2) + "\n", 0o644)
    (base / "node_modules").mkdir(exist_ok=True)


def main() -> None:
    if VERSION_FILE.is_file():
        seed_opencode(VERSION_FILE.read_text().strip())


if __name__ == "__main__":
    main()
