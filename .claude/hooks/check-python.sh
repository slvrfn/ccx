#!/usr/bin/env bash
# PostToolUse hook: format an edited Python file with ruff, then type-check it with ty.
# One script, because Claude Code runs matching hooks in parallel and ty must see the formatted file.
# Exit code 2 shows stderr to Claude.
set -uo pipefail

file=$(jq -r '.tool_input.file_path // empty')
root=$CLAUDE_PROJECT_DIR

case "$file" in
  "$root"/*.py) ;;
  *) exit 0 ;;
esac
cd "$root" || exit 1

uv run --no-sync ruff format --force-exclude "$file" || exit

# Only src, like [tool.ty] in pyproject.toml.
case "$file" in
  "$root"/src/*) uv run --no-sync ty check --force-exclude --output-format concise "$file" >&2 || exit 2 ;;
esac
