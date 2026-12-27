#!/usr/bin/env bash
# Regenerate src/ccx/assets/egm with the installer of the Elephant-Goldfish Model.
# To update EGM, change the commit, run this, then run tests/test_opencode_permissions.py with
# CCX_RUN_DOCKER_TESTS=1.
# Do not edit the generated files: the point is to ship upstream's adapter as it is.
set -euo pipefail
cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.."
commit=b60338cdfbccfd2783ada25473513f3b2a20ac5f
assets=/opt/ccx/ccx/assets  # The installer writes absolute paths, so use those of the image.
image=$(sed -n 's/^FROM \(python:[^ ]*\) AS runtime$/\1/p' src/ccx/assets/Dockerfile)

work=$(mktemp -d)
trap 'rm -rf -- "$work"' EXIT
mkdir "$work/assets"
git init --quiet "$work/source"
git -C "$work/source" fetch --quiet --depth 1 \
  https://github.com/google/elephant-goldfish-model.git "$commit"
git -C "$work/source" -c advice.detachedHead=false checkout --quiet FETCH_HEAD
docker run --rm --network none --user "$(id -u):$(id -g)" -e PYTHONDONTWRITEBYTECODE=1 \
  -v "$work/source:/source:ro" -v "$work/assets:$assets" "$image" \
  python3 /source/adapters/opencode/install.py --interface v2 "$assets/egm"
rm -rf src/ccx/assets/egm
mv "$work/assets/egm" src/ccx/assets/egm
printf 'EGM %s is in src/ccx/assets/egm.\n' "$commit"
