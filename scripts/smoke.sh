#!/usr/bin/env bash
set -euo pipefail
[[ "${CCX_RUN_DOCKER_TESTS:-0}" == 1 ]] || {
  echo 'Opt in with CCX_RUN_DOCKER_TESTS=1. This may send code to configured endpoints.'; exit 2;
}
[[ $# == 1 && -d "$1" ]] || { echo "Usage: $0 /path/to/disposable/repository"; exit 2; }
command -v docker >/dev/null
docker info >/dev/null
WORK="$(mktemp -d)"
# Retain the fixture on failure for diagnostics. Never delete the caller's source.
cp -R -- "$1" "$WORK/source"
cp -R -- "$1" "$WORK/restore"
echo "Smoke-test fixtures: $WORK"
ccx open "$WORK/source" --no-interactive --rebuild
ccx status "$WORK/source"
ccx search "$WORK/source" "main entry point"
ccx graph-status "$WORK/source"
printf '\n# ccx smoke edit\n' >> "$WORK/source/ccx_smoke.py"
ccx reindex "$WORK/source"
ccx export "$WORK/source" "$WORK/context.zip"
ccx open "$WORK/restore" --prepare-only --no-interactive
ccx import "$WORK/restore" "$WORK/context.zip" --yes
ccx search "$WORK/restore" "main entry point"
ccx reindex "$WORK/restore"
ccx watch "$WORK/source" --interval 1
printf '\ndef ccx_smoke():\n    return 42\n' >> "$WORK/source/ccx_smoke.py"
sleep 5
ccx watch "$WORK/source" --stop
ccx status "$WORK/source"

# Network hardening (docs/verification.md section 7). Two projects are open now,
# so verify also checks that each project cannot reach the other's database.
CCX_HOME_DIR="${CCX_HOME:-$HOME/.code-context-cli}"
slug_of() { ccx status "$1" | python3 -c 'import json,sys; print(json.load(sys.stdin)["project"])'; }
container_of() { ccx status "$1" | python3 -c 'import json,sys; print(json.load(sys.stdin)["container"])'; }
SOURCE_SLUG="$(slug_of "$WORK/source")"
AGENT="$(container_of "$WORK/source")"
ccx verify "$WORK/source"
ccx verify "$WORK/restore"
ccx policy check >/dev/null
ccx policy show "$WORK/source" >/dev/null

# The agent container mounts no policy, rendered, or log files, and no Docker socket.
MOUNTS="$(docker inspect --format '{{json .Mounts}}' "$AGENT")"
for forbidden in /proxy /logs policy docker.sock; do
  if grep -q -- "$forbidden" <<<"$MOUNTS"; then
    echo "Agent container mounts $forbidden: $MOUNTS"; exit 1
  fi
done
# Rendered files are private to the host user.
find "$CCX_HOME_DIR/projects/$SOURCE_SLUG/proxy" -type f ! -perm 600 ! -name logd.sh -print \
  | grep -q . && { echo 'Rendered proxy files must be mode 0600'; exit 1; }

# Logging off (default): no log directory and a hint from policy denied.
LOG_DIR="$CCX_HOME_DIR/projects/$SOURCE_SLUG/logs"
[[ ! -e "$LOG_DIR/access.log" ]] || { echo "Proxy log exists while logging is off"; exit 1; }
ccx policy denied "$WORK/source" | grep -q 'CCX_PROXY_LOG=on'

# Logging on: a denied request appears once with the five-field format.
CCX_PROXY_LOG=on ccx open "$WORK/source" --prepare-only --no-interactive
docker exec "$AGENT" python -c 'from ccx.runtime.netcheck import connect_via_proxy as c; print(c("example.com:443"))' | grep -q 403
sleep 2
grep -E '^[^ ]+ deny example\.com 443 default$' "$LOG_DIR/access.log"
CCX_PROXY_LOG=on ccx policy denied "$WORK/source" | grep -q 'example.com:443'
# Back to the default.
ccx open "$WORK/source" --prepare-only --no-interactive
echo "Smoke workflow completed. Inspect results, then remove fixtures/containers deliberately: $WORK"

