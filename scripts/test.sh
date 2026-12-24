#!/usr/bin/env bash
set -euo pipefail
cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.."
# The container runtime exports PYTHONPATH=/opt/ccx, a stale installed copy of
# ccx that would shadow the working-tree source (see tests/conftest.py). Prefer
# the repository's own src/ so every tool below imports the code under change.
export PYTHONPATH="$PWD/src${PYTHONPATH:+:$PYTHONPATH}"
uv sync --locked --group dev
uv run ruff check src tests
uv run ruff format --check src tests
uv run mypy src/ccx
uv run ty check
uv run pytest --cov=ccx --cov-report=term-missing "$@"
for script in scripts/*.sh; do bash -n "$script"; done

