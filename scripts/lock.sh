#!/usr/bin/env bash
set -euo pipefail
cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.."
uv lock
# The image is built from the installed package, which has no uv.lock.
uv export --quiet --frozen --no-dev --group integration --no-emit-project \
  -o src/ccx/assets/requirements-container.txt
# Projects can leave out context tools. Their images get only what the others need.
for tool in claude-context graphify; do
  uv export --quiet --frozen --only-group runtime --only-group "$tool" --no-emit-project \
    -o "src/ccx/assets/requirements-container-$tool.txt"
done
uv export --quiet --frozen --only-group runtime --no-emit-project \
  -o src/ccx/assets/requirements-container-none.txt
for directory in src/ccx/assets src/ccx/assets/openchamber; do
  (cd "$directory" && npm install --package-lock-only --ignore-scripts)
done

