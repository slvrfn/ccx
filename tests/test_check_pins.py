"""Guard scripts/check-pins.py so pin drift fails the pytest suite, not the runner.

The pin-comparison script is only wired into the GitLab CI pipeline, so nothing
in the Python suite exercised it. When the ``graphifyy[all]`` pin form stopped
matching its regex, the drift went unnoticed until CI ran the script on the
runner. Running it here surfaces the same failure under ``uv run pytest``.
"""

import json
import shutil
import subprocess
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
CHECK_PINS = REPO_ROOT / "scripts" / "check-pins.py"


def test_check_pins_reports_no_drift() -> None:
    """The script exits non-zero on any version mismatch; surface that here."""
    # sys.executable is the synced dev interpreter, so it has every package the
    # script imports (python-dotenv is a main dependency).
    result = subprocess.run(
        [sys.executable, str(CHECK_PINS)],
        capture_output=True,
        text=True,
        # The script resolves every path from its own location, so cwd is only
        # belt-and-braces.
        cwd=REPO_ROOT,
    )
    assert result.returncode == 0, (
        f"scripts/check-pins.py reported pin drift:\n"
        f"--- stdout ---\n{result.stdout}\n--- stderr ---\n{result.stderr}"
    )


def test_openchamber_needs_the_same_opencode(tmp_path: Path) -> None:
    for name in ("scripts", "src/ccx/assets"):
        shutil.copytree(REPO_ROOT / name, tmp_path / name)
    for name in ("pyproject.toml", "uv.lock"):
        shutil.copy(REPO_ROOT / name, tmp_path / name)
    script = tmp_path / "scripts/check-pins.py"

    def check() -> subprocess.CompletedProcess[str]:
        return subprocess.run([sys.executable, str(script)], capture_output=True, text=True)

    assert check().returncode == 0
    lock = tmp_path / "src/ccx/assets/openchamber/package-lock.json"
    packages = json.loads(lock.read_text())
    (client,) = [key for key in packages["packages"] if key.endswith("/@opencode/client")]
    packages["packages"][client]["version"] = "2.0.0"
    lock.write_text(json.dumps(packages))
    assert "OpenChamber is made for OpenCode {'2.0.0'}" in check().stderr
