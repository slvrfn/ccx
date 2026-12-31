# src/ccx/assets/

Files that ccx ships: Docker and Compose templates, dependency locks, proxy and gateway templates, the baseline
policy, the shared agents, and the EGM bundle. Code does not belong here, nor do settings of a user or a team.

Never add a `CLAUDE.md` below this folder in `agents/` or `egm/`. Every `agents/*.md` is installed as an agent for
users, and `scripts/update-egm.sh` deletes and rewrites all of `egm/`.

## Which copy ccx uses

- **Templates:** `Dockerfile`, `compose.yaml`, `.dockerignore`, `milvus-user.yaml` and `agents/*.md`. ccx uses the
  copies in `CCX_HOME`, so your edit has no effect until you run `ccx init`, or accept the update that `ccx open`
  offers. Both keep copies that were edited by hand; `ccx init --force` replaces those too. The list is
  `templates()` in `config.py`.
- **Defaults:** `.env.example` has every setting with its default, and ccx reads the shipped file. `ccx init` makes
  the first `.env` from it, with new secrets and with the version pins commented out.
- **Read from the package at each open:** `proxy/`, `gateway/`, `openchamber/nginx.conf.in` and
  `policy/baseline.yaml`. `network/render.py` fills in the `@NAME@` placeholders.
- **Only for the image:** `package*.json`, `openchamber/package*.json`, `requirements-container*.txt` and
  `egm/`. The host reads only `egm/opencode.json`.
- The image tag covers `.py`, `.mjs`, `.json`, `.txt` and `Dockerfile` files. If the image needs another kind of
  file, add it to `Docker.image_tag`. For `egm/`, the checksums in `installation.json` are enough.

## Versions and locks

- After changing dependencies in `pyproject.toml`, or a `package.json` here, run `scripts/lock.sh`, not only
  `uv lock`. The image installs from the exported files, and `scripts/check-pins.py` fails if they differ. Never
  edit the exports or the lock files.
- The versions of Graphify, Claude Context and OpenChamber are in `.env.example`, in an `ARG` and a `RUN test` line
  of the Dockerfile, and in a manifest. `app/dependencies.py` and `check-pins.py` parse those lines, so keep their
  form. OpenCode's version is in `OPENCODE_IMAGE`, and must be the one that OpenChamber's lock uses.
- `glab` is pinned by version and by one checksum for each architecture. Change them together.
- `scripts/update-egm.sh` reads the line `FROM python:... AS runtime` in the Dockerfile.

## Security

- Do not add team hosts to `policy/baseline.yaml`. They belong in a local overlay.
- In `proxy/squid.conf.in`, the hard deny rules stay above `@ALLOW_RULES@`, because the first match wins.
- The rendered gateway configuration holds the real keys. The templates never do.

## Agents (`agents/*.md`)

- The header has only `description`, `mode`, `temperature` and `color`. Do not add permission rules: the roles in
  `opencode/permissions.py` decide what an agent may do.
- Tell an agent in its prompt what its role denies. A model can draw wrong conclusions from a refusal.
- Write an agent's name only in backticks or quotes. ccx renames an agent that the repository also has, and changes
  only names in that form (`opencode/agent_files.py`, `opencode/conflicts.py`).
- Put text about claude-context or graphify between `{{ccx:NAME}}` and `{{ccx:end}}`, because a project can leave out
  either. `CONDITIONS` in `opencode/agent_files.py` lists the names. Sections are not allowed in the header.
- Give a new agent a role in `AGENT_ROLES` in `opencode/permissions.py`. Otherwise ccx guesses one.

## EGM (`egm/`)

Google's Elephant-Goldfish Model, written by upstream's installer. Never edit it. To update it, change the commit in
`scripts/update-egm.sh` and run the script. How ccx connects it is in `opencode/egm.py`.

## Checks

```bash
uv run --no-sync pytest tests/test_check_pins.py tests/test_tools.py         # versions, requirements, Dockerfile
uv run --no-sync pytest tests/test_agent_files.py tests/test_permissions.py  # agents
uv run --no-sync pytest tests/test_egm.py                                    # the bundle is unchanged
uv run --no-sync pytest tests/test_policy.py tests/test_openchamber.py       # proxy, gateway, relay
uv run --no-sync pytest tests/test_config_project.py tests/test_updates.py   # ccx init and template updates
# After an upgrade of OpenCode or EGM. Needs Docker and the OpenCode image:
CCX_RUN_DOCKER_TESTS=1 uv run --no-sync pytest tests/test_opencode_permissions.py
```

`docs/architecture.md`: "Docker runtime decision", "Shared agents and conflicts", "Elephant-Goldfish Model".
`docs/runbook.md`, "Release procedure", has the steps of an upgrade. Skill: `.opencode/skills/ccx-codebase/SKILL.md`.
