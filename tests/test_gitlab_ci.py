"""Guard .gitlab-ci.yml against drift from the real asset locations.

The compose-contract job validates the shipped Docker Compose assets, but its
paths live in .gitlab-ci.yml, which the Python suite never imports. When the
assets moved from the repository root to src/ccx/assets/, CI kept pointing at
the deleted root paths and only failed on the runner. These tests pin the
compose file references in CI to files that actually ship.
"""

import re
from pathlib import Path
from typing import Any

import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parents[1]
pytestmark = pytest.mark.skipif(
    not (REPO_ROOT / ".gitlab-ci.yml").is_file(), reason=".gitlab-ci.yml is not in this checkout"
)
# The compose assets live under src/ccx/assets/; CI must not drift back to the
# root paths that were deleted when the assets moved.
SHIPPED_ASSETS = (
    "src/ccx/assets/.env.example",
    "src/ccx/assets/compose.yaml",
)
# --env-file <path>, --env-file=<path>, -f <path>, --file <path> in a shell line.
COMPOSE_FILE_REF = re.compile(r"""(?:--env-file[= ]|\s(?:--file|-f)[= ])([^\s'"]+)""")


def _ci_config() -> dict[str, Any]:
    return yaml.safe_load((REPO_ROOT / ".gitlab-ci.yml").read_text())


def _compose_refs(job: dict[str, Any]) -> list[str]:
    """Repo-relative file references in a job's docker compose commands."""
    refs = []
    for step in ("before_script", "script"):
        commands = job.get(step) or []
        if isinstance(commands, str):
            commands = [commands]
        for line in commands:
            if "docker compose" not in line:
                continue
            # Drop trailing shell comments before scanning. Splitting at the
            # first '#' is naive (it ignores quoting), but no repository path
            # contains '#', so a real ref can never be truncated this way.
            code = line.split("#", 1)[0]
            refs += [
                # Normalize so refs like ./src/... match the shipped-path literals.
                str(Path(match.group(1)))
                for match in COMPOSE_FILE_REF.finditer(code)
                # Shell variables are resolved by the runner, not the repository.
                if not match.group(1).startswith("$")
            ]
    return refs


def test_compose_contract_points_at_shipped_assets() -> None:
    job = _ci_config()["compose-contract"]
    # Search before_script too, matching _compose_refs' view of the job.
    lines = [*(job.get("before_script") or []), *(job.get("script") or [])]
    validate = [line for line in lines if "docker compose" in line and " config" in line]
    assert validate, f"compose-contract must run docker compose config: {lines}"
    refs = _compose_refs(job)
    for asset in SHIPPED_ASSETS:
        assert asset in refs, f"compose-contract no longer references {asset}: {lines}"


def test_compose_contract_paths_exist() -> None:
    ci = _ci_config()
    jobs = [(name, job) for name, job in ci.items() if isinstance(job, dict)]
    refs = [ref for _, job in jobs for ref in _compose_refs(job)]
    assert refs, "expected at least one docker compose file reference in CI"
    # The missing-ref check resolves against the repository root only; a job
    # with working_dir would invalidate that assumption.
    rooted = [name for name, job in jobs if "working_dir" in job and _compose_refs(job)]
    assert not rooted, f"jobs with compose file refs must not set working_dir: {rooted}"
    missing = [ref for ref in refs if not (REPO_ROOT / ref).is_file()]
    assert not missing, f"CI references repository files that do not exist: {missing}"
