#!/usr/bin/env bash
set -euo pipefail
cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.."
uv lock
# The image is built from the installed package, which has no uv.lock.
uv export --quiet --frozen --no-dev --group integration --no-emit-project \
  -o src/ccx/assets/requirements-container.txt
(cd src/ccx/assets && npm install --package-lock-only --ignore-scripts)

