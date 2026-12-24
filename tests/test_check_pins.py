"""Guard scripts/check-pins.py so pin drift fails the pytest suite, not the runner.

The pin-comparison script is only wired into the GitLab CI pipeline, so nothing
in the Python suite exercised it. When the ``graphifyy[all]`` pin form stopped
matching its regex, the drift went unnoticed until CI ran the script on the
runner. Running it here surfaces the same failure under ``uv run pytest``.
"""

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
