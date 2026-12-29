# Operations and support

Start with `ccx config show .` and `ccx deps status` before init or open refreshes the runtime.
Follow [symptom-based repairs](guides/troubleshooting.md) and [updating an installation](#updating-an-installation).
For plugin incidents exit OpenCode and stop the watcher first. Use [host-side removal](guides/opencode-plugins.md);
never clear a repository's native plugin directory.

## Configuration and first startup

Run `ccx init`, edit `.env`, and use `ccx env check` to identify missing/stale keys.
Environment variables override `.env`. Each `*_API_BASE_URL` is required, allows HTTPS
and IPv6, and is used as-is. Only the service gateway
gets Docker's `host.docker.internal:host-gateway` mapping; the agent reaches the
endpoints as `http://inference:8080/v1` and `http://embedding:8081/v1`.
Endpoint services must listen on an interface reachable from Docker; a service
bound exclusively to host `127.0.0.1` may not be reachable on Linux.

Inference settings only configure OpenCode and optional semantic graph extraction.
Embedding settings only configure Claude Context. Code-only graph extraction is
the default. The shipped `.env.example` values name the organization endpoint and
its embedding model, not public services. `ccx open` loads the inference models from the
endpoint; `INFERENCE_MODEL` sets the default. Replace them if you use other servers.

## Updating an installation

Exit agents and run `ccx watch TARGET --stop` for each active watcher. Back up
`.env`, customized templates, `agents/`, and policy overlays. From the ccx source
directory, install and check the version:

```bash
./scripts/install.sh
ccx --version
```

Then, from a project, inspect drift before refreshing anything:

```bash
ccx deps status
ccx init
ccx env check
ccx deps status --check
ccx open . --update --prepare-only --no-interactive
ccx verify .
```

`ccx open --update` lists what is out of date in a project that an older ccx generated,
then updates it. Without `--update`, `ccx open .` asks first, and changes nothing if you
decline. Repeat this for each project.

`ccx init` refreshes the runtime copy and build manifests, replaces old templates and
agents that you did not edit, and appends new generated secrets to `.env`. It does not
change existing values or edited templates. For rows marked `different/review`, compare your copy with the
one in the installed package's `ccx/assets` directory and merge by hand. Use
`ccx init --force` only when you want to discard your changes to the templates and
the shipped agent files. Changing the embedding model requires a full semantic
rebuild; `ccx open .` detects this and asks.

Project versions such as `OPENCODE_IMAGE` follow the installed ccx, unless `.env` or the
environment sets them. An update reports such an override and keeps it. The shared
service images (`MILVUS_IMAGE`, `ETCD_IMAGE`, `MINIO_IMAGE`, `ATTU_IMAGE`) are set in
`.env` and never change by themselves; upgrade them separately.

### Upgrade Milvus from 2.5

Milvus before 2.6.26 lets a project read the indexes of other projects, and `ccx verify`
reports this as `Milvus other_query_status`. An `.env` from an earlier ccx still has
`MILVUS_IMAGE=milvusdb/milvus:v2.5.6`. Set these values, which belong together because
Attu 3 needs Milvus 2.6:

```dotenv
MILVUS_IMAGE=milvusdb/milvus:v2.6.28
ATTU_IMAGE=zilliz/attu:v3.2.0
ATTU_PORT=8080
```

Run `ccx init` so that `compose.yaml` and `milvus-user.yaml` match the new versions. Then choose one way:

- **Build the indexes again.** This is the simpler way, because indexes come from your code.
  Run `ccx platform down`, delete the volumes `ccx-platform_milvus-data`,
  `ccx-platform_etcd-data` and `ccx-platform_minio-data`, and delete `credentials.json` in each
  `projects/<slug>/`, because its Milvus user is gone. Then run
  `ccx open <path> --update --prepare-only` and `ccx reindex <path> --full` for each project.
- **Keep the data.** Back up the three volumes. Milvus requires 2.5.16 or later before 2.6, so
  first start the platform with `MILVUS_IMAGE=milvusdb/milvus:v2.5.16`. The message queue must
  not change during the upgrade, and 2.6 has another default, so add `mq: {type: rocksmq}` to
  `milvus-user.yaml` before you start 2.6. Open one project with `CCX_ROTATE_ON_OPEN=on`, so
  that ccx removes the default privileges that Milvus stored. ccx does not test this way. See the
  [Milvus upgrade guide](https://milvus.io/docs/v2.6.x/upgrade_milvus_standalone-docker.md).

Run `ccx verify` in a project afterwards. It needs a second project with `claude-context` to
check the isolation between projects.

### Roll back

To roll back, install the previous source tree or wheel the same way, restore the
backed-up templates, and repeat the steps from `ccx init`. Do not restore old
credentials, project records, or database files over current ones.

OpenCode upgrades its session database in the project's HOME volume the first time a
new version opens it, and cannot downgrade it. Before you update OpenCode, back up the
volume of each project whose sessions you may need with the old version.

## Common failures

- **Docker executable or daemon unavailable:** install/start Docker, run
  `docker info`, and confirm the current user has access. Do not run ccx as root.
- **Services unhealthy:** run `ccx platform status`, then
  `docker compose --project-name ccx-platform -f ~/.code-context-cli/compose.yaml
  --env-file ~/.code-context-cli/.env logs --tail 200`.
- **Endpoint refused or timed out:** run `docker logs ccx-<slug>-gw`, check the
  base URL, server binding, firewall, and model names. The gateway resolves and
  connects to the endpoint, not the agent container. Never paste
  API keys or full `docker inspect` output into public bug reports.
- **Embedding configuration changed:** the endpoint returns different vectors from the
  ones in the index. Restore the old settings, run `ccx open <path>` and choose
  `rebuild`, or run `ccx reindex <project> --full`. This is intentionally not an
  incremental update. If you did not change `.env`, ask the endpoint's operator whether
  the model was replaced. If it is the same model, see `SAME_EMBEDDING_COSINE` in the
  [reference](reference.md#change-embedding-service-or-recover-a-failed-semantic-index).
- **Milvus authentication fails with a reused credential:** with the default
  `CCX_ROTATE_ON_OPEN=off`, each open reuses the credential in
  `projects/<slug>/credentials.json`. If that Milvus user was removed out of
  band, gateway authentication fails until the next `ccx open` with
  `CCX_ROTATE_ON_OPEN=on`, or until the credentials file is deleted and the
  project is reopened.
- **Graph extraction failed:** semantic indexing still runs independently.
  Inspect `projects/<slug>/last-refresh.json`, fix parsing/configuration and rerun
  `ccx build-graph`. Code-only operation needs no LLM.
- **Watcher appears stalled:** check `watch.log`, `watch.json`, and `ccx status`.
  A long active index operation delays graceful shutdown. File locks are released
  automatically when processes exit; stale PID values are never used to kill.
- **OpenChamber does not start or answer:** run `ccx open <path>` again; it starts what is missing. Then
  read `docker exec ccx-<slug> cat /home/ccx/.ccx/openchamber.log`, and `docker logs ccx-<slug>-ui` for
  the relay. HTTP 502 means that the relay runs and OpenChamber does not.
- **Import refuses existing data:** use a new registered target or explicitly
  clear the old semantic index and graph after exporting a backup.
- **Interrupted import:** connect Attu to Milvus as `root`, open the project database
  (`ccx_<name>_<digest8>`), and compare the target collection's row count with
  the import manifest before manually dropping it. Never delete a
  collection merely because its name looks old.
- **Dependency version changed:** do not simply override package versions in
  `.env`. Update the adapter, locks, image guards, contracts, and acceptance tests.

## Python dependencies in the container

Project dependencies install into `UV_PROJECT_ENVIRONMENT`
(`/home/ccx/.venvs/project`), with a package cache in `UV_CACHE_DIR`. Both are in the
project's HOME volume, so they persist across opens and stay separate from the
repository's host `.venv` and from ccx's own `/opt/venv`. Both settings must be
non-overlapping absolute paths below `/home/ccx`.

uv's HTTP read timeout (`UV_HTTP_TIMEOUT`) can interrupt a large first sync.
OpenCode's shell tool does not stop it, but moves it to the background after 2 to 10
minutes. `COMMAND_TIMEOUT_SECONDS` changes neither. To watch the first sync, run it
from a host terminal, with the slug from `ccx status`:

```bash
ccx open . --prepare-only --no-interactive
SLUG="replace-with-your-actual-project-slug"
docker exec -it --workdir "/workspace/$SLUG" "ccx-$SLUG" uv sync --locked
docker exec -it --workdir "/workspace/$SLUG" "ccx-$SLUG" uv run --no-sync pytest
```

`uv sync` needs `pypi.org` and `files.pythonhosted.org`, which the baseline policy
allows; other package indexes need an overlay. Use `uv run --no-sync` only after a
sync has completed and while dependencies are unchanged. Completed packages stay in
the cache, so do not clear it after an interrupted sync.

ccx does not request GPU passthrough. Installing CUDA packages does not give the
container GPU access; do not replace required CUDA dependencies with CPU builds
unless the project allows it.

## Writing a local overlay

The baseline policy allows only `pypi.org` and `files.pythonhosted.org`. ccx adds the
host of `INFERENCE_API_BASE_URL`, on the port of that URL. Put other hosts in an overlay outside the ccx repository:

- `$CCX_HOME/policy.d/<name>.yaml` applies to every project.
- `$CCX_HOME/projects/<slug>/policy.yaml` applies to one project.
- `CCX_POLICY_DIR=/abs/path` adds a directory, for example a team checkout.

Never add team-specific hosts to `src/ccx/assets/policy/baseline.yaml`.

EXAMPLE ONLY. Do not copy this file into the ccx repository. Review each host
before you use it; an allowed host can receive data from the agent.

```yaml
# EXAMPLE: $CCX_HOME/policy.d/50-example.yaml
version: 1
http_hosts:
  - host: registry.npmjs.org     # npm install, and the OpenCode upgrade check
  - host: github.com             # git clone and fetch over HTTPS
  - host: codeload.github.com
  - host: artifacts.example.corp
    ports: [443, 8443]
tcp_services:
  - alias: team-db               # agent connects to team-db:5432
    upstream: db.example.corp:5432
    protocol: tcp                # tcp or http
```

Rules:

- `host` is a DNS name. No IP address, scheme, path, or port. Use `ports`.
  `*.example.com` is allowed and prints a warning; it matches every subdomain.
- The proxy allows only HTTPS `CONNECT`. Plain `http://` URLs fail.
- A host that resolves to a private, loopback, link-local, or CGNAT address is
  always denied. For a private service, use a `tcp_services` entry. The gateway
  forwards it; the agent connects to `<alias>:<port>`. `port` defaults to the
  upstream port and must not collide with 8080, 8081, 19530, or another alias.
- An alias is lowercase letters, digits, and hyphens, and cannot be a ccx alias.

Check and apply:

```bash
ccx policy check $CCX_HOME/policy.d/50-example.yaml
ccx policy show .
ccx open . --no-interactive
ccx verify .
```

An error such as `Invalid policy /home/me/.code-context-cli/policy.d/50-example.yaml:6:
host '10.1.2.3' is an IP address` names the file and line. `ccx open` stops
before it changes any container.

## Enabling proxy logging

Logging is off by default. Nothing is written to disk; Squid errors go to
`docker logs ccx-<slug>-proxy`. To turn it on, set `CCX_PROXY_LOG=on` in
`$CCX_HOME/.env` (or in the environment for one command) and run `ccx open`
again. Optional settings: `CCX_PROXY_LOG_DIR` (absolute log root),
`CCX_PROXY_LOG_MAX_MB` (default 10), and `CCX_PROXY_LOG_FILES` (default 5).

The log is `$CCX_HOME/projects/<slug>/logs/access.log` (directory mode 0700).
Only the proxy mounts it. Each line has five fields:

```text
2026-12-12T05:13:10+0000 deny example.com 443 default
2026-12-12T05:13:11+0000 allow pypi.org 443 baseline
```

The last field is `baseline`, `user`, `project`, `settings` (the inference host),
`hard-deny`, or `default` (no rule matched). URL paths, queries, headers, and bodies are never logged.
Set `CCX_PROXY_LOG=off` and run `ccx open` again to stop logging; delete old
log files yourself.

## Debugging a denied host

1. Symptom: a tool reports `403 Forbidden`, `CONNECT tunnel failed`, or a
   proxy error that says `ccx egress proxy: access to <host> is denied by policy`.
2. Turn logging on (see above), repeat the action, then run
   `ccx policy denied .`. It lists each denied `host:port` with its source and
   count.
3. Source `default`: the host is not listed. Add it to an overlay if you trust
   it, then run `ccx open` again.
4. Source `hard-deny`: the destination is an IP address or resolves to a private
   range. Use a DNS name, or a `tcp_services` entry for a private service.
5. A listed host on another port: add the port to `ports`.
6. A plain `http://` request: use `https://`. The proxy does not forward plain HTTP.
7. A name does not resolve at all inside the agent: that is expected for direct
   connections. The tool must use the proxy (`HTTPS_PROXY` is set). Some tools
   ignore proxy variables; configure their proxy setting explicitly.
8. Run `ccx verify .` to confirm the isolation is still correct.

OpenCode may check `registry.npmjs.org` at TUI start. Without an npm overlay this
appears as a `default` deny and is harmless.

## Changing the GitLab token

Tokens expire. `ccx-mr check` and the `mr-reviewer` agent then report that GitLab rejects the token.

1. Create a new token as in [Review a GitLab merge request](guides/review-merge-requests.md), and replace
   `GITLAB_TOKEN` in `.env`.
2. Exit the agent and stop the watcher of each project that uses GitLab, then run `ccx open`. Until then,
   its gateway keeps the old token.
3. Revoke the old token in GitLab.

To end the access, empty `GITLAB_TOKEN` and open each project again. The rendered gateway config holds the
token until then, or until `ccx close`.

## Lifecycle and data retention

`ccx close <project>` removes the agent container, proxy, gateway, internal
network, and rendered proxy files; it keeps volumes and the project's stored
Milvus credential (`projects/<slug>/credentials.json`, mode 0600 inside a 0700
directory). Exiting an interactive session stops the watcher and removes the same
containers and network unless you passed `--keep-alive`; it leaves the rendered proxy
files in place. A project with [OpenChamber](guides/openchamber.md) has no such end: its containers stay
until `ccx close`, which also stops its watcher. If the agent exits with an error, the containers and watcher stay; run
`ccx watch <project> --stop`, then `ccx close`.
`ccx platform down` stops shared services but retains volumes.

If the watcher is still indexing 10 seconds after an interactive exit, ccx leaves the
containers up, because removing them mid-update can force a full reindex. The watcher
stops when the update finishes; then run the `ccx close` command that ccx printed.

A watcher also stops itself when Docker reports that its project container is stopped
or missing, for example after `docker rm`. It checks before each refresh and about
every 30 seconds, and records the reason in `watch.log`. An unreachable Docker daemon
does not stop it.

On reopen, `ccx open` reuses the running agent, proxy, and gateway containers
when `projects/<slug>/stack.json` exists, its content hash still matches
everything that affects the stack, and all of these containers are running, with the relay if the project uses
OpenChamber. The
generated agent configuration is re-seeded and the context refresh still runs.
Any stack-affecting change, a stopped or removed container, or a missing
`stack.json` recreates the full stack, retaining the HOME volume. Stop watchers before reopening so they do not
race container replacement. `--prepare-only` creates the container without
making inference/embedding calls.

`clear-index` clears only vectors and semantic snapshots. `clear-graph` deletes
only the configured repository-local graph directory. Both require confirmation
unless `--yes` is supplied. Repository code is never removed by a ccx command.
Do not set `GRAPHIFY_OUT_DIR` to a directory containing hand-maintained assets.

Graph output directories carry a `.ccx-generated.json` ownership marker. An
existing nonempty directory without that marker is never adopted, rebuilt or
deleted automatically. Move old generated artifacts aside or choose a new
output directory; do not add markers to directories containing source files.

All persisted ccx JSON writes are atomic replace operations. Graphify and
Claude Context manage their own artifacts and recovery behavior. Export bundles
should be backed up separately and retained according to your source-code policy.

## Release procedure

1. Set the ccx version in `pyproject.toml` and `src/ccx/__init__.py`, then update
   dependency pins in `pyproject.toml`, `src/ccx/assets/package.json`,
   `src/ccx/assets/openchamber/package.json` and Docker stages.
2. Run `scripts/lock.sh` and review lock diffs.
3. Run `scripts/test.sh`, optional real Graphify tests, and upstream contracts.
4. Build the wheel and source archive with `scripts/build.sh`.
5. On Linux and macOS Docker hosts, run the Docker smoke test with disposable code.
   It includes `ccx verify` for two projects and the proxy logging checks.
6. Test the TUI and OpenChamber manually, including tool approvals and both inference endpoints. After an
   upgrade of OpenCode or OpenChamber, first run `tests/test_openchamber.py` with `CCX_RUN_DOCKER_TESTS=1`.
7. Export/import a representative project; compare counts, search and graph results.
8. Scan images and packages. Pin every new container image by digest.

Expected telemetry is local status JSON, watcher logs and Docker logs. There is
no ccx analytics endpoint. Dependency tools may have their own telemetry behavior;
review their configurations independently. Do not assume a code-only invocation
makes every third-party component network-isolated.
