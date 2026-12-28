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
ccx open "$WORK/source" --tools both --no-interactive --rebuild
ccx status "$WORK/source"
ccx search "$WORK/source" "main entry point"
ccx graph-status "$WORK/source"
printf '\n# ccx smoke edit\n' >> "$WORK/source/ccx_smoke.py"
ccx reindex "$WORK/source"
ccx export "$WORK/source" "$WORK/context.zip"
ccx open "$WORK/restore" --tools both --prepare-only --no-interactive
ccx import "$WORK/restore" "$WORK/context.zip" --yes
ccx search "$WORK/restore" "main entry point"
ccx reindex "$WORK/restore"
ccx watch "$WORK/source" --interval 1
printf '\ndef ccx_smoke():\n    return 42\n' >> "$WORK/source/ccx_smoke.py"
sleep 5
ccx watch "$WORK/source" --stop
ccx status "$WORK/source"

# Network hardening (docs/verification.md). Two projects are open now,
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

# One small chat request from the agent container: gateway, TLS, key and model work together.
docker exec -i "$AGENT" python - <<'PY'
import json
import os
import urllib.error
import urllib.request

model = os.environ.get("CCX_INFERENCE_MODEL")
if not model:
    print("Skipped the chat request: INFERENCE_MODEL is not set.")
    raise SystemExit
body = {"model": model, "max_tokens": 16, "messages": [{"role": "user", "content": "Say hi"}]}
request = urllib.request.Request(
    os.environ["CCX_INFERENCE_BASE_URL"] + "/chat/completions",
    json.dumps(body).encode(),
    {"Content-Type": "application/json"},
)
try:
    with urllib.request.urlopen(request, timeout=120) as response:
        choices = json.load(response).get("choices")
except urllib.error.HTTPError as exc:
    raise SystemExit(f"The chat request failed: HTTP {exc.code}") from None
if not choices:
    raise SystemExit("The chat request returned no choices.")
print(f"Chat request to {model} succeeded.")
PY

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

# One project with every choice of context tools. Removing a tool and its data and adding it again
# must build a new index.
PLAIN="$WORK/plain"
cp -R -- "$1" "$PLAIN"
# Prints what the project's container has of each tool.
installed() {
  docker exec "$(container_of "$PLAIN")" sh -c '
    command -v graphify >/dev/null && echo graphify
    ls /opt/ccx/node_modules/@zilliz >/dev/null 2>&1 && echo claude-context
    python -c "import pymilvus" 2>/dev/null && echo pymilvus
    true' | tr '\n' ' '
}
expect() {
  ccx open "$PLAIN" --tools "$1" --no-interactive
  [[ "$(installed)" == "$2" ]] || { echo "--tools $1 installed: $(installed)"; exit 1; }
  ccx verify "$PLAIN"
}
expect none ""
expect graphify "graphify "
expect claude-context "claude-context pymilvus "
expect both "graphify claude-context pymilvus "
ccx search "$PLAIN" "main entry point"
# Deleting a graph that Graphify left must not recreate the containers at the next open.
expect claude-context "claude-context pymilvus "
id_of() { docker inspect --format '{{.Id}}' "$(container_of "$PLAIN")"; }
BEFORE="$(id_of)"
ccx clear-graph "$PLAIN" --yes
expect claude-context "claude-context pymilvus "
[[ "$(id_of)" == "$BEFORE" ]] || { echo 'Deleting the graph recreated the containers'; exit 1; }
expect none ""
ccx clear-index "$PLAIN" --yes
expect both "graphify claude-context pymilvus "
ccx search "$PLAIN" "main entry point"
# A deletion that stopped halfway: the next index is a new one.
expect none ""
DROPPED="$CCX_HOME_DIR/projects/$(slug_of "$PLAIN")/index-dropped.json"
echo '{}' > "$DROPPED"
expect both "graphify claude-context pymilvus "
ccx search "$PLAIN" "main entry point"
[[ ! -e "$DROPPED" ]] || { echo 'The index was not rebuilt'; exit 1; }
# The GUI: same isolation, an address on this computer only, and nothing left after going back.
ccx open "$PLAIN" --ui openchamber | grep -F 'OpenChamber: http://127.0.0.1:'
ccx verify "$PLAIN"
ccx status "$PLAIN" | python3 -c 'import json,sys; assert json.load(sys.stdin)["gui"]["ready"]'
RELAY="$(container_of "$PLAIN")-ui"
docker inspect "$RELAY" >/dev/null
ccx open "$PLAIN" --ui terminal --no-interactive
if docker inspect "$RELAY" >/dev/null 2>&1; then echo 'The GUI relay still exists'; exit 1; fi
ccx verify "$PLAIN"
echo "Smoke workflow completed. Inspect results, then remove fixtures/containers deliberately: $WORK"

