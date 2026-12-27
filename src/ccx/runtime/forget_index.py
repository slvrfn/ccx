"""Forget a deleted semantic index. Needs no claude-context, only the project's HOME volume.

Otherwise adding claude-context again would look for changes against vectors that are gone.
"""

import shutil
from pathlib import Path


def main() -> None:
    home = Path.home()
    for path in (
        home / ".context/mcp-codebase-snapshot.json",
        home / ".ccx/embedding.json",
        home / ".ccx/imported.json",
    ):
        path.unlink(missing_ok=True)
    shutil.rmtree(home / ".context/merkle", ignore_errors=True)


if __name__ == "__main__":
    main()
