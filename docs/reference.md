# ccx reference

Every command, option and setting of ccx `0.1.0`. You do not need this page to get started: read the
[README](../README.md) and [First project](guides/first-project.md) first, and look things up here later.

Use `ccx config show [TARGET] [--json]` before editing and `ccx deps status [--json] [--check]` before rebuilding.
Neither command initializes a home or checks running versions. A completed dependency report exits 0;
inspection errors exit 1, and --check also fails on missing inputs or proven incompatibility.

## Contents

- [What ccx manages](#what-ccx-manages)
- [Requirements and installation](#requirements-and-installation)
- [First-time setup](#first-time-setup)
- [Command conventions and quick reference](#command-conventions-and-quick-reference)
- [Global options](#global-options)
- [Setup and platform commands](#setup-and-platform-commands)
- [Inspecting configuration and dependencies](#inspecting-configuration-and-dependencies)
- [Opening and configuring projects](#opening-and-configuring-projects)
- [Managing OpenCode plugins](#managing-opencode-plugins)
- [Shared OpenCode agents](#shared-opencode-agents)
- [Design documents with EGM](#design-documents-with-egm)
- [GitLab merge requests](#gitlab-merge-requests)
- [Searching and inspecting context](#searching-and-inspecting-context)
- [Refreshing context](#refreshing-context)
- [Watching file changes](#watching-file-changes)
- [Exporting, importing, and clearing data](#exporting-importing-and-clearing-data)
- [Closing, verifying, and inspecting the policy](#closing-verifying-and-inspecting-the-policy)
- [Network isolation and egress policy](#network-isolation-and-egress-policy)
- [Configuration reference](#configuration-reference)
- [Project Python environments and large dependency downloads](#project-python-environments-and-large-dependency-downloads)
- [Common workflows](#common-workflows)
- [State, generated files, and permissions](#state-generated-files-and-permissions)
- [Troubleshooting](#troubleshooting)
- [Development and testing](#development-and-testing)
- [Limitations and further documentation](#limitations-and-further-documentation)

## What ccx manages

There are two independent kinds of code context. Use semantic search to locate
implementations by meaning, and use the graph to explore structural relationships.
Both are optional: you [choose them per project](#context-tools) at the first `ccx open`.
The isolation, egress policy, credential handling, and permissions are the same either way.

| Component | Role | When it is used |
| --- | --- | --- |
| OpenCode | Default interactive coding assistant | `ccx open .` |
| Claude Context | Code chunks, embeddings, and semantic search | Projects that include `claude-context` |
| Graphify | Structural graph, communities, and reports | Projects that include `graphify` |
| Milvus | Stores semantic vectors | Shared by the projects that include `claude-context`, with separate collections |
| MinIO and etcd | Storage and metadata services for Milvus | Started with the shared platform |
| Attu | Optional Milvus administration UI | `ccx platform up --ui` |
| Combined watcher | Refreshes both enabled backends after file changes | Opt in with `--watch` or `ccx watch` |
| Egress proxy | Allows HTTPS only to hosts in the egress policy | One per project, started by `ccx open` |
| Service gateway | Forwards to the model endpoints, Milvus, and policy services; holds the real credentials | One per project, started by `ccx open` |
| OpenChamber | Optional [GUI for OpenCode](#a-gui-in-the-browser) in the browser, with a small relay container | `ccx open . --ui openchamber` |

Each repository has a project container and persistent HOME volume. The project
container joins only its own internal network. It reaches the internet only
through the egress proxy and reaches services only through gateway aliases.

When you exit an interactive session, ccx stops the project's watcher and removes its
agent container, proxy, gateway, and internal network. It keeps the HOME volume and
indexes. Pass `--keep-alive` to leave the containers and watcher running. The shared
platform is separate and keeps running.

## Requirements and installation

Use a non-root Linux or macOS account with Python 3.12+, `uv`, and a running Docker
Engine/Desktop installation with Compose v2. Native Windows is not supported by
this implementation; use WSL2 with the repository on its Linux filesystem.

- **Model endpoints:** provide an OpenAI-compatible inference endpoint for OpenCode
  and, only for projects that include `claude-context`, an embedding endpoint. ccx does not install or serve models.
- **Network access:** initial installation and image builds download dependencies
  and container images. This is not an offline installation bundle.
- **Repository trust:** the project container can write to the mounted repository.
  Only open repositories you trust, and review where your model endpoints send code.
- **Permissions:** do not use `sudo ccx`. The image maps the host user's non-root
  UID/GID so generated repository files are not owned by root.

From the extracted project directory, use the following installation method:

```bash
# Recommended: install the CLI as an isolated uv tool.
./scripts/install.sh
ccx --version
ccx --help
```

The installation script must be run from the supplied project tree, not from the
repository you want to analyze. After installation, `ccx` can be invoked from any
directory; if your shell cannot find it, refresh your shell and check the executable
directory configured by `uv`.

## First-time setup

Initialize the application home, then edit the active configuration. The default
home is `~/.code-context-cli`; a target repository's own `.env` is not ccx's
configuration file.

```bash
ccx init
# Edit ~/.code-context-cli/.env with your editor.
ccx env check
docker info
docker compose version
```

Configure these values at a minimum, using model identifiers your servers actually
provide. The example addresses are the shipped defaults; they do not start model
servers or guarantee that those services exist.

```dotenv
INFERENCE_API_BASE_URL=http://bifrost.cluster.desedev.com/openai/v1
INFERENCE_API_KEY=
INFERENCE_MODEL=

EMBEDDING_API_BASE_URL=http://bifrost.cluster.desedev.com/openai/v1
EMBEDDING_API_KEY=
EMBEDDING_MODEL=qwen-embed-4B
```

Each `*_API_BASE_URL` is a complete base URL. The embedding values are required only for
projects that include `claude-context`. The shipped default
points at the organization endpoint; point the setting at your own
OpenAI-compatible endpoint as needed. `ccx open` loads the model list from the
inference endpoint, and OpenCode offers its chat models. Set `INFERENCE_MODEL` to
preselect one; see [model selection](#model-selection). Apart from that request, only
the service gateway uses these URLs; the agent sees `http://inference:8080/v1` and
`http://embedding:8081/v1` and never receives the real keys.

```bash
# Register, choose the context tools, index, and enter OpenCode.
ccx open /absolute/path/to/repository
```

The first open can take longer because it builds an image and creates the initial
indexes. If the project includes `claude-context`, it also starts the shared platform. To
initialize context without entering OpenCode, state the tools:

```bash
ccx open /absolute/path/to/repository --tools both --no-interactive
ccx status /absolute/path/to/repository
```

`ccx env check` checks configuration key drift and configuration parsing. It does
not test API keys, model availability, Docker connectivity, or endpoint health. Its
`claude_context` entry is `ok`, or says why no project could include `claude-context`.

## Command conventions and quick reference

`PATH` means an existing repository directory. `TARGET` means either that registered
repository's path or its generated slug; `ccx open` requires a path, not a slug.

```bash
ccx open "/home/me/projects/my app" --tools both --no-interactive
ccx status "/home/me/projects/my app"

# From inside the registered repository:
ccx status .
ccx search . "where is authentication implemented?"

# You can also use the actual slug printed by ccx open:
# ccx status my-app-<eight-character-hash>
```

The slug is derived from the resolved absolute path, not just the directory name.
Run commands from the registered repository root when using `.`, and quote paths
with spaces and multiword queries. Paths containing commas or newlines are rejected.

Command-reference examples demonstrate individual alternatives unless described
as a workflow. Before copying a whole block, check its comments and the lifecycle
requirements, especially for watcher startup and destructive operations.

| Command | Purpose | Important options |
| --- | --- | --- |
| `ccx init` | Create/update application-home files | `--force` |
| `ccx env check` | Report missing and unknown `.env` keys | No command-specific options |
| `ccx config show [TARGET]` | Show settings, their sources, and file locations; read-only | `--json` |
| `ccx deps status` | Compare local build inputs with the installed release; read-only | `--json`, `--check` |
| `ccx plugin list` | List CCX-managed OpenCode plugins | `--project`, `--json` |
| `ccx plugin add FILE` | Import a reviewed standalone `.js` plugin for the next open | `--project`, `--replace` |
| `ccx plugin remove NAME` | Remove an imported plugin | `--project` |
| `ccx agents` | Choose a model and a role for each OpenCode agent from lists | `--project` |
| `ccx agents list` | Show the permission level, each agent's role and own model, and the test files | `--project`, `--json` |
| `ccx agents set NAME ROLE` | Give an OpenCode agent a role | `--project` |
| `ccx agents model NAME [MODEL]` | Give an OpenCode agent its own model in a project, or show the available models | `--reset`, `--project` |
| `ccx agents customize NAME` | Give a project its own copy of a shared agent | `--project` |
| `ccx agents tests PATTERN...` | Set the files that testers may edit | `--project` |
| `ccx platform up` | Start shared services and wait for health checks | `--ui` |
| `ccx platform status` | Show Compose service status | No command-specific options |
| `ccx platform down` | Stop shared platform services; retain volumes | `--yes` |
| `ccx open PATH` | Register/configure/start a project and normally refresh it | `--tools`, `--ui`, `--agent`, `--watch`, `--interval`, `--no-interactive`, `--prepare-only`, `--rebuild`, `--keep-alive`, `--reindex-on-change`, `--update`, `--permissions`, `--repo-permissions`, `--repo-config`, `--agent-conflicts`, `--agent-scripts`, `--no-agent-scripts` |
| `ccx status TARGET` | Show project, container, watcher, and context status | No command-specific options |
| `ccx search TARGET QUERY` | Search indexed code semantically | No command-specific options |
| `ccx graph-status TARGET` | Read local graph status and counts | No command-specific options |
| `ccx graph-query TARGET QUERY` | Query the existing graph through Graphify | No command-specific options |
| `ccx reindex TARGET` | Refresh semantic context and the enabled graph | `--full`, `--yes` |
| `ccx build-graph TARGET` | Refresh only the graph | `--full` |
| `ccx watch TARGET` | Start or stop the combined watcher | `--interval`, `--stop` |
| `ccx export TARGET DESTINATION` | Write a context backup ZIP | No command-specific options |
| `ccx import TARGET SOURCE` | Restore a context backup into an empty target | `--yes` |
| `ccx clear-index TARGET` | Delete semantic context only | `--yes` |
| `ccx clear-graph TARGET` | Delete ccx-owned graph output only | `--yes` |
| `ccx close TARGET` | Remove the project container, proxy, gateway, and network; keep volumes | No command-specific options |
| `ccx verify TARGET` | Check network isolation and credential scoping of a running project | No command-specific options |
| `ccx policy check [PATH]` | Validate and print the merged egress policy; starts no containers | Optional overlay file or directory |
| `ccx policy show TARGET` | Print the policy that applies to one project | No command-specific options |
| `ccx policy denied TARGET` | Print denied destinations from the proxy log, with counts | No command-specific options |

Every public command and command group supports `--help`. There is no `ccx help`
subcommand; use `ccx --help`, `ccx platform --help`, or `ccx open --help`.

## Global options

Global options appear before the subcommand. They are separate from the options
accepted by `open`, `watch`, or other individual commands.

| Option | Behavior | Example |
| --- | --- | --- |
| `--home PATH` | Override the application-home directory | `ccx --home /home/me/ccx-state status .` |
| `--version` | Print the installed ccx version and exit | `ccx --version` |
| `--help` | Print command-group help and exit | `ccx --help` |

Application-home selection is `--home PATH`, then `CCX_HOME`, then
`~/.code-context-cli`. Use the same home consistently for registration and later
operations:

```bash
export CCX_HOME="$HOME/.ccx-work"
ccx init
ccx open /path/to/repository --no-interactive
ccx status /path/to/repository
```

A different home is not a completely isolated Docker deployment. This version uses
the fixed Compose project name `ccx-platform`, network `context-net`, and path-derived
project container names, so separate homes can still affect the same Docker resources.

## Setup and platform commands

### `ccx init [--force]`

Creates the application home, templates, image-build inputs, and a private `.env`
if none exists. A fresh `.env` receives a generated MinIO password; initialization
does not start Docker services or contact your model endpoints.

| Option | Default | Effect |
| --- | --- | --- |
| `--force` | Off | After backup and review only: replace `compose.yaml`, `Dockerfile`, `milvus-user.yaml`, `.dockerignore`, and the shipped agent files in `agents/`, even if you edited them. Normal init creates missing ones, replaces old copies that you did not edit, and always refreshes runtime files and build manifests. |

```bash
ccx init
# Only after comparing and backing up the templates and agents/: ccx init --force
```

Existing `.env` values and project state are preserved, including when `--force`
is used. The example environment file and packaged build inputs are refreshed on
initialization. New generated secrets are appended to an existing `.env`, but other
new keys are not; compare it with `.env.example` after updating.

In a new `.env`, the versions that each project uses (`OPENCODE_IMAGE`,
`GRAPHIFY_VERSION`, `CLAUDE_CONTEXT_VERSION`, `CCX_PROXY_IMAGE`, and
`CCX_GATEWAY_IMAGE`) are commented out, so they follow the installed ccx release.
Uncomment one only to override it.

### `ccx env check`

Reports key differences between the active home `.env` and the shipped template.
Configuration values are validated for normal operations, but this command
does not print secrets or perform connection tests.

```bash
ccx env check
```

An aligned file produces:

```json
{
  "missing": [],
  "unknown_or_stale": [],
  "claude_context": "ok"
}
```

Missing keys can still receive shipped defaults, and environment variables can
override file values. The report compares file keys, not just effective settings;
nonempty lists do not themselves cause a nonzero exit status.

### `ccx platform up [--ui]`

Starts Milvus, MinIO, and etcd in the background and waits for service health checks.
This command also initializes any missing application-home files. It does not replace
existing ones.

| Option | Default | Effect |
| --- | --- | --- |
| `--ui` | Off | Include the optional Attu Compose profile |

```bash
ccx platform up
ccx platform up --ui
ccx platform status
```

Default host bindings are loopback-only: Milvus uses port `19530`, the MinIO console
uses `9001`, and Attu uses `8080` when enabled. Browse Attu at `http://127.0.0.1:8080`
or the MinIO console at `http://127.0.0.1:9001`; use your configured ports if changed.
The console login uses `MINIO_ROOT_USER` and `MINIO_ROOT_PASSWORD` from the active
configuration.

### `ccx platform status`

Displays Docker Compose's service-status output. This is a shared-platform view,
not a list of all per-repository OpenCode containers.

```bash
ccx platform status
docker ps --filter label=ccx.managed=true
```

The second command is ordinary Docker, not a ccx subcommand. Use it when you need
to see project containers across repositories.

### `ccx platform down [--yes]`

Requests confirmation before stopping shared services and retains their named
volumes. It affects the common platform, so other projects can lose access to
semantic search while it is down.

| Option | Default | Effect |
| --- | --- | --- |
| `--yes` | Off | Skip the confirmation prompt |

```bash
# Stop each active watcher before shutting down its backing services.
ccx watch /path/to/repository --stop
ccx platform down

# Noninteractive equivalent, after deliberately choosing to stop shared services:
ccx platform down --yes
```

This does not stop detached watchers or replace the separate project-container
lifecycle. The ccx command does not explicitly enable the `ui` profile during
shutdown; if you need a profile-inclusive Compose shutdown, run:

```bash
docker compose --project-name ccx-platform \
  --env-file "${CCX_HOME:-$HOME/.code-context-cli}/.env" \
  -f "${CCX_HOME:-$HOME/.code-context-cli}/compose.yaml" \
  --profile ui down
```

That Docker command retains volumes because it omits `--volumes`. Do not add
volume-deletion options unless you intend to delete persistent platform data.

## Inspecting configuration and dependencies

These commands read local files only. They do not initialize the home, contact
services, or check running versions, and they hide values that may be private.

### `ccx config show [TARGET] [--json]`

Prints the project slug and path, the files that own each kind of setting, the
precedence order, and settings with their source. `TARGET` defaults to the current
directory and does not need to be registered. It exits 1 if the configuration is
invalid, and still prints the report.

### `ccx deps status [--json] [--check]`

Compares version pins, templates, manifests, and the runtime copy in the
application home with the installed release. Each row is `compatible`, `missing`,
`different/review`, or `incompatible`, with a next action. `--check` exits 1 if
any row is `missing` or `incompatible`.

```bash
ccx config show .
ccx deps status --check
```

## Opening and configuring projects

`ccx open .` starts OpenCode, the built-in agent. To use another harness, implement the
[Agent adapter interface](agents.md) and select it with `--agent NAME`. All agents use
the same project container, configured inference endpoint, and indexes, so switching agents
does not require a full reindex. Stop any running ccx watcher before reopening the project.

### `ccx open PATH [OPTIONS]`

Registers the path, writes the selected agent's configuration, builds or reuses the image,
and starts the project container. With `claude-context`, it also starts the shared platform.
Normally it then refreshes the included context tools before launching the agent.

| Option | Default | Behavior |
| --- | --- | --- |
| `--agent NAME` | `opencode` | Select a built-in or installed adapter; see `ccx open --help` |
| `--tools CHOICE` | Ask at the first open, then keep | `both`, `claude-context`, `graphify` or `none`: set and remember the project's [context tools](#context-tools) |
| `--ui CHOICE` | `CCX_UI` at the first open, then keep | `terminal` or `openchamber`: set and remember [how you use OpenCode](#a-gui-in-the-browser) in this project |
| `--watch` | Off | Start the detached combined watcher after setup |
| `--interval SECONDS` | `WATCH_DEBOUNCE_SECONDS`, initially `5` | Set watcher quiet-period debounce; CLI minimum is `0.1` seconds |
| `--no-interactive` | Off | Prepare the chosen agent but do not launch its interface |
| `--prepare-only` | Off | Skip initial semantic/graph refresh after configuring and starting the container |
| `--rebuild` | Off | Invoke the Docker image build even if the expected image already exists |
| `--keep-alive` | Off | Leave the project containers and any watcher running after the interactive session ends |
| `--reindex-on-change` | Off | If the embedding model changed, rebuild the semantic index without asking |
| `--update` | Off | Update a project from an older ccx without asking |
| `--permissions` | Ask once | `strict`, `standard` or `open`: set and remember how much OpenCode agents ask in this project |
| `--repo-permissions` | Ask | `enforce` or `allow`: decide without asking if the repository's OpenCode config loosens ccx's permission rules |
| `--repo-config` | Ask on a conflict | `both`, `ccx` or `repository`: set and remember [whose OpenCode config](#conflicts-with-the-repositorys-opencode-config) to use |
| `--agent-conflicts` | Ask on a conflict | `ccx`, `repository` or `skip`: with `both`, whose version of an agent ccx's agents call |
| `--agent-scripts` | Use `CCX_AGENT_SCRIPTS` if neither flag is supplied | Let OpenCode agents [start other agents from scripts](#scripts-that-start-agents), for this opening |
| `--no-agent-scripts` | Not selected | Turn that off for this opening |

```bash
ccx open .                              # Refresh and enter OpenCode
ccx open . --no-interactive             # Refresh and return to the shell
ccx open . --tools claude-context       # Semantic search without the graph, from now on
ccx open . --tools none                 # Only the isolated environment
ccx open . --ui openchamber             # OpenCode in the browser, from now on
ccx open . --keep-alive                 # Keep containers and any watcher after exiting
ccx open . --watch --interval 2         # Interactive, with watching
ccx open . --watch --no-interactive     # Headless setup with a detached watcher
ccx open . --agent-scripts              # Let the ultracode agent write scripts in this session
ccx open . --prepare-only --no-interactive
ccx open . --rebuild --no-interactive
```

- **Exit behavior:** when the interactive session ends normally, ccx stops the
  project's watcher, then removes the agent, proxy, and gateway containers and the internal network. The HOME volume,
  indexes, graph, and Milvus credential are kept, and the next `open` recreates the
  rest. If the agent exits with an error, ccx reports it and leaves the containers
  and watcher in place; use `ccx watch TARGET --stop`, then `ccx close`.
- **Exiting during indexing:** if the watcher is still indexing 10 seconds after you
  exit, ccx leaves the containers running so the index is not damaged, and prints the
  `ccx close` command to run later. The watcher stops when the update finishes.
- **Watching across exit:** to keep watching after the session, combine `--watch` with
  `--keep-alive`, or use `--no-interactive`.
- **Questions:** choose with the up and down keys and Enter. Where an answer has consequences, nothing
  is selected at first, so Enter alone does nothing. Esc cancels, or goes back if you are changing the
  suggested permissions; Ctrl+C always cancels. If the output is not a terminal, or `TERM` is `dumb`,
  you type the answers instead. That also helps with a screen reader: `TERM=dumb ccx open .`
- **Projects from an older ccx:** if a different ccx build generated the project, ccx
  lists what is out of date before it changes anything: versions, new or changed
  settings, and the templates that all projects share. It then asks whether to update.
  An update rebuilds the image and recreates the project's containers; sessions,
  indexes, `.env` values, and templates you edited are kept. If you decline, ccx stops
  and changes nothing. Without a terminal or with `--no-interactive`, it stops with an
  error unless you pass `--update`. Each project is asked separately.
- **Agent permissions:** the first open shows the permission level, new agents with a suggested
  role, and the test files, and asks you to accept or change them; see
  [Agent permissions](#agent-permissions). With `--no-interactive`, ccx uses its suggestions.
- **Conflicts with the repository's OpenCode config:** if both have an agent with the same name, or
  start with a different one, ccx asks which to use; see
  [Conflicts](#conflicts-with-the-repositorys-opencode-config). With `--no-interactive`, it uses
  both, without your agents that the repository also has, unless you chose earlier.
- **Looser permission rules in the repository:** if the repository's own OpenCode config
  loosens ccx's permission rules, ccx lists the differences before it changes anything
  and asks what to do; see [Repository permission overrides](#repository-permission-overrides).
  Without a terminal or with `--no-interactive`, it stops with an error unless you pass
  `--repo-permissions` or chose earlier.
- **Changed embedding model:** before refreshing, ccx compares the embedding endpoint
  with the one that built the index. If the vectors differ, it asks whether to
  `rebuild` the semantic index, `skip` it, or `cancel`. After `skip`, the graph is still
  refreshed, semantic search stays blocked, and `--watch` does not start a watcher.
  `cancel` leaves the index unchanged and removes any containers this command started.
  Without a terminal or with `--no-interactive`, ccx stops with an error unless you pass
  `--reindex-on-change`. `--prepare-only` skips the check.
- **Container reuse:** reopening reuses the running agent, proxy, and gateway
  containers when nothing stack-affecting has changed, the recorded `stack.json`
  hash still matches, and all three are still running. Changing between
  `--no-interactive` and an interactive open recreates them, because only the
  latter has the shared agents and their permission rules. So does opening with another choice
  for `--agent-scripts`. The generated agent
  configuration is still re-seeded and the context refresh still runs. Any
  stack-affecting change, a stopped container, or a missing `stack.json` removes
  and recreates the full stack. Exit active OpenCode sessions and stop its
  watcher first. The repository bind mount and persistent HOME volume survive;
  arbitrary container-layer changes do not.
- **Preparation versus interaction:** `--prepare-only` does not imply
  `--no-interactive`. Pair them to prepare an import target without launching
  OpenCode, and do not add `--watch` if you want it to remain unindexed.
- **Image versus index rebuild:** `--rebuild` is not `reindex --full` and does not
  disable Docker layer caching. It is an image-build operation, not a forced
  semantic or graph rebuild.
- **Interval without watching:** `--interval` alone does not start a watcher.
  With `open`, it only matters when `--watch` is also supplied.
- **Generated configuration:** reopening rewrites ccx-owned configuration,
  instructions, skill, and plugin files. Do not expect hand edits to those
  generated files to survive another `open`.

### Context tools

The first `ccx open` of a project asks which context tools to include. ccx remembers the answer.

| Choice | Includes | Needs |
| --- | --- | --- |
| `both` | Semantic search and the code graph | An embedding endpoint; the shared platform |
| `claude-context` | Semantic search | An embedding endpoint; the shared platform |
| `graphify` | The code graph | Nothing else |
| `none` | Only the isolated environment | Nothing else |

A tool that is not included is absent: it is not in the project's image, is not configured or
indexed, and its services are not started for the project. The instructions that ccx generates and
the [shared agents](#shared-opencode-agents) do not mention it. Commands that need it say how to
add it.

- **Without a terminal** or with `--no-interactive`, a first open needs `--tools`. Otherwise it stops
  with an error before any change.
- **Add a tool** with `ccx open . --tools both`. `--tools` always states the complete set. ccx builds
  the image for that choice, starts what it needs, and indexes the project.
- **Remove a tool** in the same way, for example with `--tools none`. If the tool left an index or a
  graph, ccx asks whether to keep or delete it. Without a terminal it keeps the data and prints the
  command that deletes it: `ccx clear-index` or `ccx clear-graph`. Both also work after the tool is
  gone. To delete an index, ccx starts the shared platform if necessary. If that stops halfway, run
  the command again. Otherwise, adding the tool again builds a new index.
- **If the open fails** before the new containers start, the project keeps its previous tools. Run the
  command with `--tools` again.
- **A graph that Graphify left** stays out of the semantic index. ccx decides this when you remove
  Graphify, or at the first open without it. If a project never had Graphify, a `graphify-out/` that
  appears later, for example from a branch, is indexed like other files.
- **Shared platform:** ccx never stops it by itself. When no project uses `claude-context` any
  longer, it suggests `ccx platform down`.
- **Projects from an older ccx** keep `claude-context`, and Graphify if their last open had it.
- **An edited `Dockerfile`** in the ccx home must use `CCX_TOOLS` like the shipped one. Otherwise ccx
  accepts only `both` and says what to merge.

### A GUI in the browser

`ccx open . --ui openchamber` starts [OpenChamber](https://github.com/openchamber/openchamber), a
browser interface for OpenCode, instead of the terminal. The [guide](guides/openchamber.md) shows how
to use it. ccx remembers the choice for the project, and `--ui terminal` changes it back. `CCX_UI` is
the choice for new projects. ccx never asks about it.

- **Only for OpenCode.** With another `--agent`, `--ui openchamber` is an error, and so is a remembered
  `openchamber`. `CCX_UI` is ignored.
- **The command returns.** It prints the address and the password, and OpenChamber keeps running with
  its containers until `ccx close`. So `--keep-alive` has no further effect. `--no-interactive`
  prepares the project without starting OpenChamber.
- **Opening again** while it runs refreshes the context, starts what is missing, and prints the address
  again. A changed setting recreates the containers, which interrupts agents that are working. If a
  watcher runs, stop it first, as always; `ccx status` also shows the address.
- **Address:** `http://127.0.0.1:PORT`. Each project keeps its own port, the first free one from
  `CCX_UI_PORT`. If another program uses it later, ccx takes another one and says so. Only this
  computer can reach it.
- **Password:** created once for each project and stored in `projects/<slug>/openchamber/password`. To
  replace it, delete the file and open the project again.
- **Rules:** permission levels, roles, managed settings, the egress policy, and credentials are the same
  as in the terminal. In addition, ccx gives OpenChamber a policy that turns off its automatic answers to
  permission questions, remote access, workflows, extensions, and sign-in to other model providers.
- **Image:** only projects with this choice have OpenChamber in their image. An edited `Dockerfile` in
  the ccx home must use `CCX_UI` like the shipped one.
- **Files:** settings and login sessions are in the project's HOME volume. The log is
  `~/.ccx/openchamber.log` in the container.

### Working inside OpenCode

After `ccx open` enters the terminal UI, ask the assistant to use the project's context
tools: semantic search for implementation discovery, Graphify for relationships and impact analysis.
For example, ask “Use semantic search to find token validation” or “Use the graph
to identify callers of the authentication function.”

### Agent permissions

Two things decide what an OpenCode agent may do:

- The project's **level** says how much OpenCode asks you, and what it never allows.
- The agent's **role** says what the agent is for. A reviewer never edits files, for example.

A role only limits. The one exception is the read-only shell: its reading commands run without a
question, even in `strict`. Rules in an agent's own file can also be
stricter. Looser ones cannot change what the level denies or the role limits, but they can answer
what the level only asks about. For a repository's files, ccx asks you about that; see
[Repository permission overrides](#repository-permission-overrides).

The first `ccx open` of a project shows the level, new agents, and the test files it found. Accept them, change them, or cancel without a change. ccx remembers the
answers and asks again only about something new: an agent, a change to an agent's own rules or
mode, or another kind of test file. Without a terminal or with `--no-interactive`, ccx uses its
suggestions, prints them, and stores nothing.

#### Levels

| | `strict` | `standard` | `open` |
| --- | --- | --- | --- |
| Read and search files, semantic search and indexing, graph queries | Yes | Yes | Yes |
| Read `.env` files with the read tool | Asks | Asks | Yes |
| Edit files, run commands, use other tools | Asks | Yes | Yes |
| Git commands that change state, `rm`, `dd`, `eval`, `find -delete` | Asks | Asks | Yes |
| Git commands that can lose or publish work: `push`, `reset --hard`, `clean`, `rebase`, `restore`, `checkout .`, `commit --amend`, `branch -D`, and similar | Asks | Asks | Asks |
| `clear_index`, Graphify mutation tools | Asks | Asks | Asks |
| `glab mr list`, `view` and `diff`, `ccx-mr check` and `fetch` | Asks | Yes | Yes |
| Other `glab` and `ccx-mr` commands | Asks | Asks | Asks |
| Post a comment to GitLab with `ccx-mr comment` | Asks every time | Asks every time | Asks every time |
| Edit OpenCode's own config, agents, and plugins in the repository | Asks every time | Asks every time | Asks every time |
| `rm -rf` and similar, scripts piped into `sh` or `bash`, `webfetch`, `websearch` | No | No | No |

```bash
ccx open . --permissions strict    # Set and remember the level of this project
```

`CCX_AGENT_PERMISSIONS` in `.env` is the level that ccx suggests for new projects. As an
environment variable, it replaces the remembered level for one run. `ccx config show .` shows the
level and where it comes from. In `strict`, "Allow always" has no effect for edits and file reads,
because OpenCode would save it for every file.

#### Roles

| Role | Edits | Shell | Starts other agents | Agents |
| --- | --- | --- | --- | --- |
| `coordinator` | None | Read-only | Any | `orchestrator`, `design-orchestrator`, `ultracode` |
| `reviewer` | None | Read-only | Read-only ones | `code-reviewer`, `mr-goldfish`, `plan`, `explore` |
| `tester` | Test files | By level | Read-only ones | `test-writer` |
| `implementer` | By level | By level | Any | `build`, `general` |
| `designer` | Markdown files, and `.egm/`. Asks before files that instruct agents | Read-only, and `mkdir` by level | Any; `egm` only its own reviewers | `egm` |
| `command-runner` | None | By level | None | `command-runner` |
| `mr-reviewer` | Drafts in `.ccx-review/` | Read-only, and by level `glab mr list`, `view` and `diff`, and `ccx-mr` | Read-only ones | `mr-reviewer` |

- **Read-only shell:** `git status`, `diff`, `log`, `show`, `blame`, `ls-files`, `rev-parse`,
  `merge-base` and `branch --show-current`, and `ls`, `pwd`, `cat`, `head`, `tail`, `wc` and
  `grep`. These run without a question at every level, but naming a `.env` file asks in `strict`
  and `standard`. Everything else is denied. So is any command that contains `>`, even in quotes,
  unless it only ends in `2>/dev/null` or `2>&1`. A `designer` can also run `mkdir`, as the level
  allows. OpenCode does not check where the folder is, but only the repository is on your computer.
- **Subagents:** an agent whose `mode` is `subagent` or `all` can only start read-only agents, and
  only if its role is `implementer` or `coordinator`. This also holds when you start it yourself.
  `CCX_AGENT_DELEGATION=full` lifts it.
- **Plan:** OpenCode's `plan` agent can still write its own plans, outside the repository.

```bash
ccx agents                                # Choose models and roles from lists
ccx agents list                           # Level, agents, roles, and test files
ccx agents set db-expert reviewer         # Give an agent another role
ccx agents tests "tests/*" "*.spec.ts"    # Choose the files that testers may edit
```

Exit the agent and stop the watcher first; a change applies at the next `ccx open`. In a file
pattern, `*` also matches subfolders. The role of an agent in your ccx home applies to all
projects. The role of a repository's agent, or of one that the repository changes, applies only to
that project.

ccx suggests a role for an agent that it does not know. `ccx agents` marks it as `suggested`. To confirm it,
press `r` on the agent and choose the role. Nothing is selected at first; Esc leaves it open.

If you and the repository both have an agent with the same name, these commands
change nothing for it until you
[choose which to use](#conflicts-with-the-repositorys-opencode-config).

Define your own roles in `~/.code-context-cli/roles.yaml`. A key that you leave out gets the
strictest value. The names of the roles above are taken:

```yaml
docs-writer:
  edit: ["docs/*", "*.md"]   # true, false, tests, or a list of files
  shell: read-only           # level or read-only
  start_agents: false        # true, false, or read-only
```

OpenCode starts with the `orchestrator` agent, which plans and delegates but does not edit. Set
`CCX_START_AGENT=build` to start with OpenCode's standard agent. If a repository
has its own `default_agent`, ccx [asks which to use](#conflicts-with-the-repositorys-opencode-config).

#### Models of agents

Every agent uses the model that you choose for the session, with `INFERENCE_MODEL` or `/models`, unless
its file names another. This includes the agents that `orchestrator` starts. To give agents their own
models, run `ccx agents` in the repository. It shows a table of all agents:

| Key | What it does |
| --- | --- |
| Up, down | Choose an agent |
| `m` | Choose its model. Type a part of the name to filter the list |
| `r` | Choose its role |
| Enter | Choose both, first the model |
| `s` | Save. Before that, nothing is written |
| Esc | Go back from a list, or leave the table. ccx asks before it discards changes |
| Ctrl+C | Leave at once without saving |

Without a full terminal (see "Questions" under `ccx open`), you type the number or name of an agent, then
its model and role, and `save` or `cancel` at the end.

For scripts, or for a single change, there are commands without questions:

```bash
ccx agents model code-reviewer               # Show its model, and those of the endpoint
ccx agents model code-reviewer MODEL         # Use another one, with its name from that list
ccx agents model code-reviewer --reset       # Use the model of the session again
```

A typical choice is a strong model for `general` and `code-reviewer`, and a small, fast one for `explore`
and `command-runner`, which only runs builds, tests and linters.

- **Scope:** the choice applies to one project, also for your shared agents, from the next `ccx open`.
  Exit the agent and stop the watcher first.
- **Precedence:** it replaces a `model` in the agent's file and in the repository's OpenCode config. In the
  chat, you can still choose another model for an agent that you talk to, and ask for one for a subagent.
- **Agents with the same name:** your choice follows your own agent, also if ccx renames it because the
  repository [has one with that name](#conflicts-with-the-repositorys-opencode-config). The repository's
  agent has its own choice, and starts without one. This also holds if a repository replaces a built-in
  agent such as `general`. If it only changes some settings of the agent, your choice stays.
- **The endpoint must list the model.** Without a model list, you cannot choose a model, only go back to that
  of the session.
- **If the endpoint no longer lists the model,** `ccx open` prints a note and does not use your choice in that
  session, so that the agent does not fail. ccx keeps the choice for when the model is back. Both changes recreate
  the containers, which ends a session in another terminal.
- **If the list cannot be loaded at `ccx open`,** for example in an outage, and `INFERENCE_MODEL` is set, ccx uses
  your choices without checking them, and says so. A running session goes on.
- **Not for EGM's reviewers.** They use the model of the session with `egm`, which can have its own.

#### What these rules do not do

They keep a helpful agent on track. They are not a security boundary; the container and the egress
policy provide the isolation.

- Shell rules compare text, so an unusual spelling avoids them. OpenCode does not check `export`,
  so a variable such as `GIT_EXTERNAL_DIFF` can make an allowed command run another program. A
  tester, command-runner or implementer can also write any file through the shell.
- Roles limit edits, shell commands, and starting agents, but not the tools of other MCP servers.
- A plugin in the repository can answer OpenCode's questions, unless you choose `enforce` below.
  It cannot allow what is denied.
- An agent that is added during a session has no role until the next `ccx open`. The level's
  denials apply to it at once.
- OpenCode refuses commands that it cannot parse, without asking.

### Repository permission overrides

For everything else in a repository's OpenCode config, such as models, providers and MCP servers,
see [Existing OpenCode config](guides/existing-opencode-config.md).

OpenCode adds the rules from a repository's `opencode.json` and `.opencode/` after ccx's
rules, and the last match wins. ccx locks what the level denies and what each role limits, so a
repository cannot change those. It can allow what the level only asks about. When it does,
`ccx open` shows which rules differ and asks:

| Choice | Result |
| --- | --- |
| `enforce` | ccx keeps its questions, for every agent and plugin. Stricter rules in the repository still apply. OpenCode offers no "Allow always" for commands that ccx asks about, so expect more questions. With `strict`, that includes the read-only shell commands |
| `allow` | The repository's rules apply. What ccx denies stays denied |
| `cancel` | ccx stops and changes nothing |

ccx remembers the choice for the project and asks again when the looser rules or the level
change. To change it, use `ccx open . --repo-permissions enforce` or `allow`. To decide for all
projects, set `CCX_REPO_PERMISSIONS` to `enforce` or `allow` instead of `ask`.

The question also comes if the repository defines an MCP server that can pass as one of ccx's
[context tools](#context-tools), such as `graphify`, or `graphify_query`, whose tool `graph` would
become `graphify_query_graph`. It also comes if the repository switches off the server of a tool that
the project includes; then `enforce` keeps ccx's server on, and `allow` leaves it off:

| Choice | The project includes the tool | It does not |
| --- | --- | --- |
| `enforce` | ccx's server replaces one with the same name. If the repository's only starts with the name, every call of that tool asks | The repository's server works, and every call asks |
| `allow` | The repository's server can replace ccx's, and its calls follow ccx's rules for that tool | The repository's server works. Its calls ask, unless the repository's rules allow them |

These rules limit what the agent calls. OpenCode starts the repository's MCP servers by itself,
without a question; the container and the egress policy limit what they can do.

- **When ccx checks:** only at `ccx open`. Changes to the config during a session are
  noticed at the next open. `CCX_REPO_PERMISSIONS=enforce` applies all the time. The option
  `--repo-permissions enforce` is remembered only if there are looser rules; otherwise it applies
  to that open.
- **What it cannot see:** permission changes made by plugin code, or by OpenCode config in
  the container's home volume. `enforce` also covers these.
- **Files it cannot check,** such as rules that use `{env:NAME}` or links that leave the
  repository, are listed and cause the same question. So does an agent whose name contains
  characters such as `*`, because ccx cannot limit it.
- **Agents that the repository defines or changes** also need a role; see
  [Agent permissions](#agent-permissions).

### Agent delegation

`CCX_AGENT_DELEGATION` controls how far agents may hand work on by themselves:

| Value | Subagents start subagents | Agents create, prompt, or move sessions | Automations (timers, schedules) |
| --- | --- | --- | --- |
| `limited` (default) | Only read-only ones, one more level | No | Off |
| `full` | As their role allows, one more level | Yes, without asking | On, agents can create them without asking |

OpenCode does not request a permission before an agent creates, prompts or moves a session, or
creates an automation that sends a prompt, so with `full` this also happens without a question in
`strict`. The tools used in those sessions still follow the permission rules, but a role no longer
holds: an `orchestrator` that cannot edit can start a session with an agent that can.

A repository's own OpenCode config cannot loosen `limited`, because ccx supplies it as
OpenCode's managed settings, which load last. For the same reason, OpenCode may ignore
other `experimental` settings in the repository's config. With `full`, the repository's
config decides. Like the permission rules, `limited` is a guardrail: an agent that can
run shell commands could start another OpenCode process with other settings.

#### Scripts that start agents

With `ccx open . --agent-scripts`, agents can write scripts that start other agents and combine their
results. The shared agent [`ultracode`](guides/ultracode.md) is made for it. The flag applies to
one open; `CCX_AGENT_SCRIPTS=true` in `.env` turns it on for every project, and `--no-agent-scripts`
turns it off again for one open. It uses OpenCode's `codemode_agents`, which OpenCode calls
experimental, so it is off by default.

- **Limits still hold.** An agent that a script starts has its own role, and the level asks the same
  questions. A script cannot start an agent that its author could not start directly.
- **It applies to the whole session,** not only to `ultracode`.
- **OpenCode does not limit how many agents a script starts at once.** `ultracode` is told to
  run 6 at a time, but that is an instruction, not a limit that ccx enforces.
- **A repository** cannot turn it on with `limited`. With `full` it can. If you combine `full` with
  this setting, OpenCode ignores other `experimental` settings in the repository's config.

## Managing OpenCode plugins

`ccx plugin add FILE` stores a snapshot of a reviewed, self-contained `.js` file
for one project and prints its SHA-256. The plugin is rendered on the next
`ccx open`; editing the original file afterwards changes nothing until you import
it again with `--replace`. `ccx plugin remove NAME` undoes the import on the next
open. Exit the agent and stop the watcher before changing plugins.

```bash
ccx plugin add ../team-tools/review.js
ccx plugin list
ccx open .
ccx plugin remove review
```

- **Names** come from the file name without `.js`: a lowercase letter, then up to 63
  lowercase letters, digits, or hyphens. `ccx-context` and `ccx-user-*` are reserved.
- **`list`** shows `pending add`, `pending update`, `pending removal`, or `rendered`.
  It covers CCX-managed plugins only and does not prove that OpenCode loaded one.
- **Trust:** ccx never runs plugin code on the host, but a plugin has the agent's
  access to the workspace. Other agents do not use OpenCode plugins.

See [OpenCode plugins](guides/opencode-plugins.md) for the full walkthrough.

## Shared OpenCode agents

`ccx init` installs eight OpenCode agent definitions in `agents/` under the
application home: `orchestrator`, `design-orchestrator`, `ultracode`, and `mr-reviewer` (primary), `code-reviewer`,
`test-writer`, `command-runner`, and `mr-goldfish` (subagents). `orchestrator` plans a change with you in chat and delegates it;
`design-orchestrator` delegates a finished design document; `ultracode` runs many agents that check
each other, and works best with [`--agent-scripts`](#scripts-that-start-agents); `mr-reviewer` reviews
[GitLab merge requests](#gitlab-merge-requests), with `mr-goldfish` if you want. You can edit them or add your own `*.md` files there. What they may do comes from
the project's level and their role; see [Agent permissions](#agent-permissions).

You can add permission rules to these files. Because the files are yours, ccx does not ask about
them: a rule that allows an edit or command answers what the level would ask, even in `strict`.
Only `enforce` keeps those questions. Roles and denials always hold. If you edited an agent that an
older ccx installed, it still has its old rules; remove its `permission` block to follow the level.

An agent's name may contain only unaccented letters, digits, and `.`, `_` or `-`. ccx leaves out
others and prints a note, because it cannot limit them.

### Text for one context tool

The files serve all projects, and projects can include different [context tools](#context-tools). Put
text about a tool between markers, and only projects with that tool get it:

```text
- Read the callers first.{{ccx:graphify}} Use graphify to find them.{{ccx:end}}
```

The conditions are `claude-context`, `graphify`, `both`, `any` (at least one of them), and `one`
(exactly one). Sections can span lines and contain other sections. They work only below the header. A
line that a section leaves empty is removed. ccx stops with the file and line if a section is not
valid. If an agent still mentions a tool that the project does not include, `ccx open` prints a note.

### Another version for one project

```bash
ccx agents customize code-reviewer
```

This copies the shared agent to `projects/<slug>/agents/` in the application home. Edit the copy: it
replaces the shared agent in this project only. Delete it to use the shared agent again. A new file in
that folder adds an agent for this project. The role of such an agent also applies only to this
project. The copy does not get later changes of the shared agent.

### How agents reach OpenCode

Every `ccx open` writes the project's version of each agent to `projects/<slug>/rendered-agents/`, so an
edit takes effect at the next open. An interactive `ccx open` gives them to OpenCode through its global
config folder in the container. ccx writes nothing into the repository's `.opencode/`, and removes the
links that an older version left there. With `--no-interactive`, OpenCode does not get these agents and
starts with its own default agent.

OpenCode loads the repository's config after your agents. So an entry in the repository's
`opencode.json` can change one of them, such as its `model`. Its role still applies.

### Conflicts with the repository's OpenCode config

`ccx open` asks what to use if:

- the repository has an agent with the name of one of yours, with its own prompt
- the repository sets another `default_agent` than `CCX_START_AGENT`
- `.opencode` or `.opencode/agents` is a symbolic link, or not a folder

| Choice | `--repo-config` | Result |
| --- | --- | --- |
| Both | `both` | The repository's config and your agents. ccx then asks about agents with the same name |
| ccx's | `ccx` | OpenCode ignores the repository's settings, agents, commands, skills, plugins, and MCP servers. Its `AGENTS.md`, or `CLAUDE.md` if there is none, still applies |
| The repository's | `repository` | The repository's config without your agents |

With `both`, the second choice covers all agents with the same name, here `code-reviewer`:

| `--agent-conflicts` | Available | ccx's agents call | OpenCode starts with |
| --- | --- | --- | --- |
| `ccx` | `code-reviewer` and yours as `ccx-code-reviewer` | `ccx-code-reviewer` | `CCX_START_AGENT` |
| `repository` | The same | `code-reviewer` | The repository's `default_agent`, if any |
| `skip` | Only the repository's | `code-reviewer` | The repository's `default_agent`, if any |

A renamed agent keeps its role. ccx changes its name in your other agents only where it is in backticks
or quotes, such as `` `code-reviewer` ``; your files stay as they are.

ccx remembers the answer for the project and asks again when the conflicts change. To change it, use the
options. `ccx open . --repo-config ccx` also works without a conflict.

## Design documents with EGM

Every OpenCode project includes Google's
[Elephant-Goldfish Model](https://github.com/google/elephant-goldfish-model) (EGM). It separates
design from review:

1. The `egm` agent drafts a design document with you.
2. Fresh, read-only reviewers check the document without seeing your conversation. You choose how
   many review stages or which reviewers run.
3. You approve the design, and `design-orchestrator` implements it.

Start with `/egm`, or follow [Design with EGM](guides/design-with-egm.md). `orchestrator` stays
the starting agent.

- **Files:** designs go in `docs/designs/` unless you name another place, drafts and reports in
  `.egm/`. `ccx open` adds `/.egm/` to the repository's `.gitignore`. `egm` can edit Markdown files
  anywhere and any file in `.egm/`, but nothing else. It asks before it changes Markdown that
  instructs agents, at every level: `AGENTS.md`, `CLAUDE.md`, `CLAUDE.local.md`, `GEMINI.md`, and
  files in `.opencode/`, `.claude/`, `.agents/`, `.cursor/`, `.gemini/` or `.github/`, also in
  subfolders. A run without anyone to answer cannot change them. In `standard` and `open`, "Allow
  always" there counts for all of these files, except agents and commands in `.opencode/`, because
  OpenCode saves it for every file.
- **Commands:** `/egm`, `/egm-brainstorm`, `/egm-draft`, `/egm-review`, `/egm-review-loop`,
  `/egm-resolve`, `/egm-lite`, `/egm-bootstrap`, and `/egm-drift-report`. The guide lists what does
  not work in ccx.
- **Permissions:** `egm` follows the project's [level](#levels) and its role. It also always asks before
  it reads a `.env` file with the read tool, or anything outside the repository.
- **Status:** ccx ships the files of upstream's OpenCode adapter without changes, but leaves out its
  rule that asks before everything. Upstream calls the adapter experimental.
- **Other harnesses** do not get EGM from ccx.

## GitLab merge requests

The `mr-reviewer` agent reviews merge requests of the repository's GitLab projects. Follow
[Review a GitLab merge request](guides/review-merge-requests.md) for the setup and a walkthrough.

- **Access:** needs `GITLAB_URL` and `GITLAB_TOKEN`, and a Git remote on the host of `GITLAB_URL`. Every
  matching remote counts, also a fork. ccx reads them at `ccx open`, so open the repository again after
  a change. Without access, the agent refuses and says what is missing.
- **In the container:** `glab`, and `ccx-mr`, which the agent uses:

  | Command | What it does |
  | --- | --- |
  | `ccx-mr check` | Reports whether the token works, or what is missing |
  | `ccx-mr fetch 42` | Fetches the merge request and its destination branch to `refs/ccx/mr/42/`, and prints the changes, a trial merge, and how the local files differ. Also accepts the URL |
  | `ccx-mr comment 42 --file PATH --line N --body DRAFT` | Posts the text of a file in `.ccx-review/`. `--old-line` is for a removed line; without `--file`, it is a comment on the whole merge request |

  With several GitLab projects, add `--project group/name` or use the URL.
- **Comments:** `ccx-mr comment` refuses if the merge request has new commits since `fetch`, and if a line
  is a GitLab quick action such as `/merge`.
- **Limits of the gateway:** see [Network isolation](#network-isolation-and-egress-policy).

## Searching and inspecting context

### `ccx search TARGET QUERY`

Searches the existing semantic index using the configured embedding endpoint.
It requires a running project container and does not implicitly refresh stale code.

```bash
ccx search . "where are API requests authenticated?"
ccx search /path/to/repository "retry logic after a network timeout"
```

This CLI requests up to 20 results from its semantic adapter. There is no public
`--limit` option in this version, and results are printed as returned text rather
than a promised stable JSON schema.

### `ccx graph-query TARGET QUERY`

Passes the query to Graphify using the configured graph file. The project must
have Graphify enabled, a running container, and an existing graph.

```bash
ccx graph-query . "authentication"
ccx graph-query . "payment"
```

The query is one positional argument, so quote multiword text. This is Graphify's
query/traversal interface, not a guarantee of an LLM-written answer; ccx does not
forward arbitrary Graphify CLI flags.

### `ccx status TARGET`

Prints JSON with the project slug/path, container-running state, collection name,
watcher-running state, graph-enabled setting, and graph information. For a project with
OpenChamber, `gui` has its address, the file with its password, and whether it answers. If the project
container is running, it also attempts to retrieve semantic indexing status.

```bash
ccx status .
ccx status /path/to/repository > project-status.json
```

Semantic failures can appear as an `error` field inside otherwise successful
status output. Inspect the content rather than treating exit status zero as proof
that every backend is healthy or up to date.

### `ccx graph-status TARGET`

Reads graph metadata directly from the registered repository's output directory.
It reports whether Graphify is enabled and whether the graph exists, plus node
count, edge count, and the graph file's last-modified time when available.

```bash
ccx graph-status .
```

Unlike `graph-query`, this command does not need a running project container or
an inference endpoint. The timestamp is file metadata, not proof that every
current source edit has been indexed.

## Refreshing context

Semantic indexing does not read `.dockerignore`: Docker build allowlists
are not semantic source exclusions. Use `.gitignore` or `.contextignore` for
indexing-specific exclusions, and review files listed only in
`.dockerignore` before sending source to an embedding endpoint.

An index run that finds no chunks fails with an explicit error. Check for supported
file extensions and for `.gitignore` or `.contextignore` rules that exclude all
source, then run `ccx reindex TARGET --full`.

### `ccx reindex TARGET [--full] [--yes]`

Refreshes semantic context and, if enabled, the graph. It requires a running
project container; there is no public `--semantic-only` option.

| Option | Default | Behavior |
| --- | --- | --- |
| `--full` | Off | Rebuild semantic context and force graph extraction instead of normal incremental behavior |
| `--yes` | Off | Skip the confirmation required by `--full`; has no additional effect on an ordinary refresh |

```bash
ccx reindex .                 # Normal refresh
ccx reindex . --full          # Ask before a full rebuild
ccx reindex . --full --yes    # Deliberately confirmed, noninteractive rebuild
```

An existing semantic index normally uses file-change-based indexing. A first
index is built from scratch, and an imported index deliberately performs a full
semantic rebuild on its first refresh even without `--full`.

If one backend fails, ccx still attempts the other and records the results in
`projects/<slug>/last-refresh.json` under the application home. A failed semantic
index or a changed embedding model requires an explicit full rebuild; see the
recovery workflow below.

### `ccx build-graph TARGET [--full]`

Refreshes only the graph and leaves the semantic index untouched. Graphify must
be enabled and the project container must be running.

| Option | Default | Behavior |
| --- | --- | --- |
| `--full` | Off | Force graph extraction rather than normal cached/update behavior |

```bash
ccx build-graph .
ccx build-graph . --full
```

In code-only mode, an existing graph uses `graphify update`. With semantic graph
extraction enabled, refresh uses cache-aware extraction against the inference
endpoint. Unlike `reindex --full`, `build-graph --full` does not prompt for
confirmation and has no `--yes` option.

## Watching file changes

### `ccx watch TARGET [--interval SECONDS] [--stop]`

Starts a detached host process that watches repository changes and refreshes both
enabled context backends. There is no watcher or periodic semantic sync timer by
default; start one explicitly when you want automatic refreshes.

| Option | Default | Behavior |
| --- | --- | --- |
| `--interval SECONDS` | `WATCH_DEBOUNCE_SECONDS`, initially `5` | Quiet time after the latest event before refreshing; CLI minimum `0.1` |
| `--stop` | Off | Request graceful shutdown instead of starting a watcher |

```bash
ccx watch .
ccx status .
ccx watch . --stop

# Start again with a different quiet period:
ccx watch . --interval 2
```

Only one watcher may run per project. To change its interval, stop it and start
it again; a second start reports “Watcher is already running” rather than updating
the existing process.

```bash
ccx watch . --stop
ccx watch . --interval 10
```

- **Debounce:** an interval of five means “wait for five quiet seconds,” not
  “reindex every five seconds.” Watching itself does not perform an immediate
  initial refresh; use `open` or `reindex` first when needed.
- **Events during work:** changes arriving while a refresh runs remain queued.
  One observer feeds one refresh loop, rather than running a separate graph watcher.
- **Ignored paths:** the configured graph output, `.git`, `.opencode`, virtual
  environments, `node_modules`, common caches, `dist`, and `build` are excluded.
  Names beginning with `.env` and suffixes `.pem`, `.key`, `.swp`, `.tmp`, and
  `.pyc` are also excluded by the watcher.
- **Failure handling:** failed refreshes are logged and retried after another
  quiet interval. Stop a repeatedly failing watcher while fixing the underlying
  problem; watching does not automatically override a required full rebuild.
- **Graceful stop:** active indexing finishes before shutdown. The stop command
  can report that a stop was requested while the operation is still finishing;
  check `ccx status` before reopening or clearing anything.
- **Lifetime:** exiting an interactive session stops the watcher unless you used
  `--keep-alive`. A watcher also stops itself, with a line in `watch.log`, when Docker
  reports that the project container is stopped or missing; it checks before each
  refresh and about every 30 seconds. It keeps running if Docker is only unreachable.
  It does not restart after a host reboot. A running watcher blocks `ccx open`.

The exclusions above describe watcher triggers, not a comprehensive secret scanner
or a replacement for each backend's indexing rules. Inspect the repository and
endpoint policy before allowing code to leave your machine.

## Exporting, importing, and clearing data

### `ccx export TARGET DESTINATION`

Writes a versioned ZIP with collection schema, vector rows, graph artifacts when
present, metadata, checksums, and an informational semantic snapshot. It requires
a running project container and an existing semantic collection; graph-only export
is not exposed.

```bash
ccx export . "$HOME/backups/my-project-context.zip"
```

The destination must not already exist, and parent directories are created as
needed. There is no overwrite flag. For a quieter backup window, stop the watcher
and avoid source edits or direct Graphify mutations while exporting.

The archive excludes the active `.env`, API keys, and the repository as a complete
source tree, but its vector rows contain code chunks and its graph can contain
source-derived text. Treat exports as confidential code data; checksums detect
corruption but are not signatures or proof of authenticity.

### `ccx import TARGET SOURCE [--yes]`

Restores a bundle into an already registered, running project container. The
target semantic collection and configured graph output directory must not exist,
and its watcher must be stopped.

| Option | Default | Behavior |
| --- | --- | --- |
| `--yes` | Off | Skip the import confirmation; does not authorize overwriting existing data |

```bash
# Prepare a new target without creating indexes or opening the assistant.
ccx open /path/to/target-repository --prepare-only --no-interactive
ccx import /path/to/target-repository "$HOME/backups/my-project-context.zip"
ccx search /path/to/target-repository "authentication"
```

Import validates the archive, the Claude Context version, and the embedding model
before writing anything. An export contains the vector of a fixed test phrase, and
import refuses the bundle if your endpoint returns a different vector for that phrase.
It also refuses a bundle without a valid test vector: rebuild that index with
`ccx reindex --full` and export it again. Use a compatible source checkout.

The imported index is intended to be searchable before a refresh. Its first
subsequent semantic refresh is a full rebuild because path-dependent Merkle
snapshots are not restored blindly; ordinary `ccx open` also refreshes, so use
`--prepare-only` if you need to reopen before that rebuild.

### `ccx clear-index TARGET [--yes]`

Deletes only the project's semantic index and associated semantic state, leaving
graph artifacts and source files intact. The watcher must be stopped, and the project
container must be running, unless the project no longer includes `claude-context`.

```bash
ccx watch . --stop
ccx clear-index .             # Confirmation prompt
ccx clear-index . --yes       # Skip that prompt
```

After clearing, semantic search has no usable index until you rebuild or import
one. An ordinary `ccx reindex .` also refreshes the graph if it is enabled.

### `ccx clear-graph TARGET [--yes]`

Deletes the configured graph output directory while leaving semantic vectors and
source files outside that directory intact. The watcher must be stopped, the directory must
carry ccx's ownership marker, and the project container must be running, unless the project no
longer includes `graphify`.

```bash
ccx watch . --stop
ccx clear-graph .             # Confirmation prompt
ccx clear-graph . --yes       # Skip that prompt
ccx build-graph .             # Rebuild, if Graphify is enabled
```

Do not put hand-maintained files in a ccx-owned graph directory: clearing it removes
the whole directory. ccx refuses unmanaged directories and symlink output paths;
never bypass the protection by manually adding a marker to a source directory.

## Closing, verifying, and inspecting the policy

### `ccx close TARGET`

Removes the project's agent container, egress proxy, service gateway, OpenChamber's relay, internal
network, and rendered proxy files. It keeps the HOME volume, indexes, graph,
and the stored Milvus credential (`credentials.json`). Stop the watcher first; for a project with
OpenChamber, `close` stops it itself.
Exiting an interactive session does the same, except that the rendered proxy files
stay in the state directory; use `close` after `--keep-alive` or `--no-interactive`.
`ccx open` creates everything again; with `CCX_ROTATE_ON_OPEN=off` (the
default) it reuses the stored credential instead of issuing a new password.

### `ccx verify TARGET`

Runs the network checks from [verification](verification.md#network-isolation-checks) inside the
running agent container and prints JSON. It fails if a public host, a bare IP
address, public DNS, `host.docker.internal`, the metadata address, a private
address, `etcd`, or `minio` is reachable; if `pypi.org:443` is blocked; if the
project can list or query another registered project's collection; or if a real
key appears in any agent process environment. It also fails on a Docker Engine
older than 26, or if the GitLab route passes on a request that reviews do not need. The cross-project check needs a second registered project. For a project with OpenChamber,
it also fails if its port is reachable from other computers, or if it answers without a login or under
another host name.

### `ccx policy check [PATH]`, `ccx policy show TARGET`, `ccx policy denied TARGET`

`check` validates the baseline, your user overlays, and the inference host, and adds `PATH` (a file
or directory) if given. `show` prints the policy for one project, including its
project overlay. Both print JSON, print warnings (for example, for wildcards) on
standard error, and start no containers. `denied` reads the proxy log and prints
each denied `host:port` with its rule source and count. If logging is off, it
tells you how to turn it on.

## Network isolation and egress policy

`ccx open` creates these items for each project:

1. An internal Docker network `ccx-<slug>-int`. It has no default route.
2. An egress proxy `ccx-<slug>-proxy` (Squid). It joins the internal network and
   the normal network `ccx-egress`. The agent reaches it as `egress-proxy:3128`.
3. A service gateway `ccx-<slug>-gw` (nginx). It joins the internal network and
   the networks that reach its upstreams. The agent reaches it through the aliases
   `inference`, `embedding`, `milvus`, `gitlab-api` (only with GitLab access), and each
   `tcp_services` alias.
4. The agent container. It joins the internal network only. It does not join
   `context-net` and does not get `host.docker.internal`. Public DNS names do not
   resolve inside it.
5. Only with [OpenChamber](#a-gui-in-the-browser): a relay `ccx-<slug>-ui` (nginx) on the internal network
   and `ccx-egress`. It passes requests from `127.0.0.1` on your computer to OpenChamber in the agent
   container, and holds no credentials.

The agent container holds no real credential. The inference key, embedding key, GitLab token,
and the project's Milvus password are only in the gateway configuration under
`$CCX_HOME/projects/<slug>/proxy/` (mode 0600), which the agent never mounts.
The Milvus credential is additionally stored in
`$CCX_HOME/projects/<slug>/credentials.json`; `CCX_ROTATE_ON_OPEN=off` (the
default) reuses it on later opens, and `on` issues a new password each open.

The GitLab route passes on only these requests, and only for the GitLab projects that the repository's
remotes name: reading the project and its merge requests, posting comments to a merge request, and
fetching with Git. It answers 403 to all others, such as merging, approving, pushing, and reading other
projects. `ccx policy show .` lists the projects.

The egress policy controls which HTTPS hosts the proxy allows. The baseline
contains `pypi.org` and `files.pythonhosted.org`. ccx also allows the host of
`INFERENCE_API_BASE_URL`, on the port of that URL only (80 for `http://` and 443 for
`https://` unless the URL has a port). If you change the URL, the previous host is no
longer allowed. An IP address gets no entry; the model still works, because model
traffic uses the service gateway. Add other hosts in a local overlay; see [writing a local overlay](runbook.md#writing-a-local-overlay).
Overlays are read in this order:

1. `src/ccx/assets/policy/baseline.yaml` (shipped with ccx)
2. `$CCX_HOME/policy.d/*.yaml`, sorted by file name
3. `$CCX_HOME/projects/<slug>/policy.yaml`
4. `$CCX_POLICY_DIR/*.yaml`, if set

Overlays can add entries but cannot remove baseline entries. The proxy always
denies private, loopback, link-local, carrier-grade NAT, and IPv6 local ranges,
even if an overlay lists a host that resolves to them. Use a `tcp_services` entry
for a private destination. An invalid overlay stops `ccx open` and names the file
and line. Policy changes take effect on the next `ccx open`.

```bash
ccx policy check ~/my-overlay.yaml   # validate before use
ccx open . --no-interactive          # apply
ccx verify .                         # confirm isolation
```

## Configuration reference

Settings come from the active application home's `.env`, not from the shell's
current repository. For recognized keys, process environment variables override
the file, and file values override shipped defaults.

Boolean values must be `true` or `false` (case-insensitive); timeouts/debounce
must be positive finite numbers, and ports must be integers in `1..65535`.
The `.env` parser does not expand `${OTHER_VARIABLE}` references, and runtime
environment values must not contain line breaks.

### Inference and embedding endpoints

| Variable | Shipped default | Purpose |
| --- | --- | --- |
| `INFERENCE_API_BASE_URL` | `http://bifrost.cluster.desedev.com/openai/v1` | Required complete HTTP(S) base URL for the inference API |
| `INFERENCE_API_KEY` | Empty | Inference credential for the configured endpoint |
| `INFERENCE_MODEL` | Empty | Optional default model; overrides the default, not the list loaded from the endpoint |
| `EMBEDDING_API_BASE_URL` | `http://bifrost.cluster.desedev.com/openai/v1` | Complete HTTP(S) base URL for the embedding API; required by projects with `claude-context` |
| `EMBEDDING_API_KEY` | Empty | Embedding credential for the configured endpoint |
| `EMBEDDING_MODEL` | `qwen-embed-4B` | Exact embedding model identifier |
| `SAME_EMBEDDING_COSINE` | `0.99` | Lowest cosine similarity, above 0 and below 1, at which the endpoint still counts as the model that built the index |

The `EMBEDDING_*` settings matter only for projects that include `claude-context`. Both
`*_API_BASE_URL` settings are used verbatim as the base URL with trailing slashes removed. Include the required API prefix such as `/v1`
yourself, and do not put credentials in the URL.

#### GitLab

| Variable | Shipped default | Purpose |
| --- | --- | --- |
| `GITLAB_URL` | Empty | Address of the GitLab instance, such as `https://gitlab.example.com`. No path. HTTPS needs a certificate from a public authority |
| `GITLAB_TOKEN` | Empty | Token for [merge request reviews](#gitlab-merge-requests). Requires `GITLAB_URL`. Use a project access token with the role Reporter and the scopes `api` and `read_repository`, or `read_api` and `read_repository` for reviews without comments |

#### Model selection

`ccx open` requests `INFERENCE_API_BASE_URL` + `/models` from the host, with
`INFERENCE_API_KEY` if it is set, and without following redirects. For
`host.docker.internal` it requests `127.0.0.1`.

OpenCode offers only chat models. ccx leaves out:

- the model named by `EMBEDDING_MODEL`, with or without a provider in front (`provider/model`);
- models that the server reports as unable to chat or to write text;
- models whose name shows another purpose, such as `text-embedding-3-small`, `bge-m3`,
  `qwen3-reranker-8b`, `whisper-1` or `tts-1`.

Few servers report what a model is for, so an image model with an unusual name can still
appear. If ccx leaves out a model that can chat, set `INFERENCE_MODEL` to its exact name.

| `INFERENCE_MODEL` | Chat models in the list | Result |
| --- | --- | --- |
| Set | Loaded | OpenCode offers all of them and preselects this one, even if it is not listed |
| Set | None, or no list | ccx prints a warning, and OpenCode offers only this model |
| Empty | One | That model is the default |
| Empty | Several | OpenCode offers all of them and uses its own selection |
| Empty | None, or no list | `ccx open` stops before it changes any container |

`GRAPHIFY_SEMANTIC_EXTRACTION=true` needs one model. If `INFERENCE_MODEL` is
empty and several chat models are listed, `ccx open` stops and asks you to set it.

#### Bifrost endpoints

If the endpoint is a [Bifrost](https://github.com/maximhq/bifrost) gateway, `ccx open`
detects it from the model list; there is no setting. ccx then reads Bifrost's own model
list and passes its details to OpenCode: the context and output limits, and whether the
model supports tools and images. OpenCode needs no plugin or download for this. A new model
appears at the next `ccx open`.

If Bifrost does not say whether a model supports tools, ccx assumes that it does. A model
that does not report image support gets text only.

#### Context sizes and output limits

ccx stores the context size of each model that you use, separately for each project, and
compares it with the size that the inference server reports. It checks the default model
and [those of agents](#models-of-agents) at `ccx open`, and OpenCode checks the selected model at startup and when you switch models.

| Server reports | Stored | Result |
| --- | --- | --- |
| A size | Nothing | The size is stored |
| A size | Another size | You confirm which one to use |
| Nothing | A size | The stored size is used |
| Nothing | Nothing | Bifrost only: you enter a size |

If you keep a stored size that differs, later checks only show a notice until the server's
value changes. Without a terminal, `ccx open` prints a warning and changes nothing. Other
agents are not included in these checks.

The output limit is the most that a model can write in one reply. If Bifrost reports none,
ccx asks once per model, with a default filled in: 32,000 tokens, or half the context size if
that is less. Your value must be below the context size, and it stays in use even if the server
reports another one later. A limit that comes from the server is reduced to half the context
size if it is higher. Other servers' reported limits are used in the same way, but ccx never
asks for a limit that they do not report.

To change either value, select the model in OpenCode and run `/limits`. The change applies from
the next prompt.

An `.env` file from an earlier ccx may contain `INFERENCE_MODEL=dese/code`. That value
stays the default model until you clear it.

Model URLs are used by the service gateway container. On Linux, a model server bound only to
host `127.0.0.1` may not be reachable through the host-gateway mapping; configure
an appropriate reachable interface and firewall rather than assuming container
`localhost` refers to your host. With Docker Desktop, use `host.docker.internal` for a server
on your own computer, for example `http://host.docker.internal:8000/v1`.

### Graph and timing behavior

| Variable | Shipped default | Purpose |
| --- | --- | --- |
| `GRAPHIFY_OUT_DIR` | `graphify-out` | Repository-relative generated output directory |
| `GRAPHIFY_SEMANTIC_EXTRACTION` | `false` | Enable inference-backed graph extraction instead of code-only extraction |
| `GRAPHIFY_COMMIT_OUTPUT` | `false` | `true` stops ccx from adding the graph output directory to `.gitignore` |
| `WATCH_DEBOUNCE_SECONDS` | `5` | Default watcher quiet period |
| `INDEX_TIMEOUT_SECONDS` | `3600` | Semantic MCP/indexing and in-container graph-operation time budget |
| `COMMAND_TIMEOUT_SECONDS` | `3600` | Host-side noninteractive Docker-exec time budget |

`GRAPHIFY_OUT_DIR` must stay inside the repository and cannot be the repository
root, a traversal path, `.git`, `.opencode`, or a symlink path. Existing nonempty
unmanaged directories are refused; use a fresh dedicated directory.

`GRAPHIFY_COMMIT_OUTPUT=true` does not run Git or commit files. It skips adding
the graph output pattern to `.gitignore`; it does not remove an entry from an earlier
opening, so review `.gitignore` yourself if you change the setting.

The timeout variables do not override every operation. Image builds have a
30-minute host timeout, Compose calls a 10-minute host timeout with a 180-second
health wait, and interactive OpenCode sessions do not use the noninteractive
Docker-exec timeout.

### Shared services

| Variable | Shipped default | Purpose |
| --- | --- | --- |
| `MILVUS_PORT` | `19530` | Loopback host port for Milvus; project containers still use `milvus:19530` internally |
| `MINIO_CONSOLE_PORT` | `9001` | Loopback host port for the MinIO console |
| `ATTU_PORT` | `8080` | Loopback host port for Attu when enabled |
| `MINIO_ROOT_USER` | `ccx` | MinIO administrator user |
| `MINIO_ROOT_PASSWORD` | Generated by `ccx init` | MinIO administrator password and platform storage credential |

Milvus authentication is on (`milvus-user.yaml`). On the first visit, Attu asks you to
create its own admin account. Then connect it to Milvus as the user `root` with
`MILVUS_ROOT_PASSWORD`. Attu stores its accounts and saved connections in the `attu-data`
volume. Each project uses its own database, role, and user.
By default the project password is created on the first `ccx open` and reused
on later opens, including across `ccx close`; `CCX_ROTATE_ON_OPEN=on` instead
issues a new password on every open and the previous one stops working. The
stored credential lives in `projects/<slug>/credentials.json` (mode 0600).

The example template contains password placeholders, which `ccx init` replaces.
Avoid changing storage credentials casually after data exists; treat
credential rotation and service-image upgrades as coordinated platform changes.

### Network isolation, proxy, and gateway

| Variable | Shipped default | Purpose |
| --- | --- | --- |
| `MILVUS_ROOT_PASSWORD` | Generated by `ccx init` | Milvus root password. ccx sets it on first use and creates one database, role, and user per project |
| `SIDECAR_MODE` | `local` | `local` uses the shared platform. `remote` uses `MILVUS_REMOTE_ADDRESS` and a remote provisioner |
| `MILVUS_REMOTE_ADDRESS` | Empty | Remote Milvus `host:port` (TLS) for `SIDECAR_MODE=remote` |
| `CCX_PROXY_IMAGE` | `ubuntu/squid:7.2-26.04@sha256:27ff...faa1ab` | Egress proxy image, pinned by digest |
| `CCX_GATEWAY_IMAGE` | `nginxinc/nginx-unprivileged:1.30.6-alpine@sha256:f511...cdf03` | Service gateway image, pinned by digest |
| `CCX_POLICY_DIR` | Empty | Extra absolute directory of policy overlays, read last |
| `CCX_PROXY_LOG` | `off` | `on` writes a proxy access log for the project |
| `CCX_PROXY_LOG_DIR` | Empty | Absolute log root. Default is `$CCX_HOME/projects/<slug>/logs` |
| `CCX_PROXY_LOG_MAX_MB` | `10` | Rotate the access log at this size |
| `CCX_PROXY_LOG_FILES` | `5` | Number of log files to keep, including the current file |
| `CCX_PIDS_LIMIT` | `1024` | Process limit of the agent container |
| `CCX_MEMORY` | `8g` | Memory limit of the agent container |
| `CCX_CPUS` | `4` | CPU limit of the agent container |
| `CCX_PROTECT_GIT_HOOKS` | `true` | Mount `.git/hooks` and `.git/config` read-only in the agent container |
| `CCX_ROTATE_ON_OPEN` | `off` | `on` issues a new project Milvus password at every `ccx open`; `off` creates it once and reuses it |
| `CCX_AGENT_PERMISSIONS` | `standard` | How much OpenCode agents ask in new projects: `strict`, `standard` or `open` |
| `CCX_REPO_PERMISSIONS` | `ask` | When a repository's OpenCode config allows what the level asks about: `ask` at `ccx open`, always `enforce` the questions, or `allow` it without a check |
| `CCX_START_AGENT` | `orchestrator` | The agent that OpenCode starts with. Empty for OpenCode's own default |
| `CCX_UI` | `terminal` | How new projects use OpenCode: `terminal`, or `openchamber` for the [GUI](#a-gui-in-the-browser) |
| `CCX_UI_PORT` | `3900` | First port to try for a project's GUI, on `127.0.0.1` |
| `CCX_AGENT_DELEGATION` | `limited` | How far OpenCode agents may delegate on their own; `full` allows new sessions and automations, and does not hold agents to their role |
| `CCX_AGENT_SCRIPTS` | `false` | `true` lets agents start other agents from scripts, for `ultracode`. Experimental in OpenCode; can use many model requests at once. `ccx open --agent-scripts` or `--no-agent-scripts` replaces it for one open |

`CCX_PROXY_IMAGE` and `CCX_GATEWAY_IMAGE` must include an `@sha256:` digest. API keys
must not contain whitespace, quotes, backslashes, `$`, `;`, or braces, because the
gateway writes them into its configuration. Log lines contain only time, action, host, port, and rule source;
URL paths, queries, headers, and bodies are never logged.

### Project Python environments and large dependency downloads

ccx forwards the settings below to the project container. The dedicated
environment and cache persist in its HOME volume rather than using the host
repository's `.venv` or ccx's own `/opt/venv`; see the
[Python dependencies in the container](runbook.md#python-dependencies-in-the-container)
for setup and recovery.

| Variable | Shipped default | Purpose |
| --- | --- | --- |
| `UV_CACHE_DIR` | `/home/ccx/.cache/uv` | Persistent uv package cache |
| `UV_PROJECT_ENVIRONMENT` | `/home/ccx/.venvs/project` | Container-side Python environment |
| `UV_HTTP_TIMEOUT` | `300` | HTTP-read timeout in seconds |
| `UV_CONCURRENT_DOWNLOADS` | `2` | Limit competing downloads |
| `UV_LINK_MODE` | `copy` | Cross-filesystem-compatible package installation |

OpenCode's shell tool waits 2 minutes for a command by default, and at most 10
minutes if the assistant asks for more. A command that is still running then moves
to the background and reports back when it ends; it is not stopped. No ccx setting,
including `COMMAND_TIMEOUT_SECONDS`, changes these limits.

After a successful explicit `uv sync`, ask the assistant to use `uv run --no-sync`
for repeated runs while dependencies remain unchanged. Never use that flag as
a substitute for finishing an incomplete install, and do not routinely clean
the cache or replace CUDA requirements merely to make a failing install shorter.

### Pinned package and image versions

| Variable | Shipped default |
| --- | --- |
| `OPENCODE_IMAGE` | `ghcr.io/anomalyco/opencode:2.6.7` |
| `OPENCHAMBER_VERSION` | `2.12.1` |
| `CLAUDE_CONTEXT_VERSION` | `0.1.15` |
| `GRAPHIFY_VERSION` | `0.9.83` |
| `MILVUS_IMAGE` | `milvusdb/milvus:v2.6.28` |
| `ETCD_IMAGE` | `quay.io/coreos/etcd:v3.5.18` |
| `MINIO_IMAGE` | `pgsty/minio:RELEASE.2026-08-04T00-00-00Z` |
| `ATTU_IMAGE` | `zilliz/attu:v3.2.0` |

These are maintenance controls, not a promise that arbitrary versions work.
The Dockerfile explicitly requires the pinned Claude Context, Graphify and OpenChamber
versions; changing those values alone fails the build. Update the adapter,
dependency locks, image guards, and tests together. The image also contains `glab` 1.141.0. Its version and
checksums are in the Dockerfile only.

### When changes take effect

New CLI processes load current host configuration, but an existing container keeps
the environment from its creation and a watcher keeps its startup settings.
Changing `.env` alone does not update either running process.

| Changed setting | Recommended action |
| --- | --- |
| Inference endpoint, API key, or model | Stop watcher, exit OpenCode, reopen project |
| GitLab URL or token, or the repository's remotes | Stop watcher, exit OpenCode, reopen project |
| Embedding endpoint or model | Stop watcher and reopen; ccx offers a rebuild if the vectors changed |
| Graph enablement, output directory, or extraction mode | Stop watcher and reopen; pass `--tools` to add or remove the graph |
| Watcher interval | Stop/start watcher, or pass `--interval` at startup |
| uv directories/download limits | Exit OpenCode, stop watcher and reopen the container; finish initial project sync if using a new environment |
| Packaged image/runtime contents | Refresh templates as appropriate and use `open --rebuild` |
| Shared service ports/images/credentials | Plan a shared-platform restart and check every affected project |
| Egress policy overlays, logging, or resource limits | Exit the assistant and run `ccx open` again |

If you need a one-command environment override to reach the container, apply it
to `open`, which regenerates the runtime configuration. Applying a new model
variable only to `search` or `reindex` does not replace the existing container
environment.

## Common workflows

### Normal development with automatic refresh

Open the repository with watching enabled, then use either OpenCode or separate
terminal commands against the same registered project. Exiting OpenCode stops the
watcher and removes the containers; add `--keep-alive` to keep both running.

```bash
ccx open /path/to/repository --watch --interval 3

# In another terminal, during the session:
ccx status /path/to/repository
ccx search /path/to/repository "request validation"

# Only after --keep-alive, when you are done:
ccx watch /path/to/repository --stop
ccx close /path/to/repository
```

### Headless indexing and queries

Use `--no-interactive` for shell-driven workflows that do not need the OpenCode
terminal UI. This still starts the project container and performs the normal
context refresh.

```bash
ccx open /path/to/repository --no-interactive
ccx search /path/to/repository "error handling"
ccx graph-query /path/to/repository "errors"
ccx reindex /path/to/repository
```

### Change embedding service or recover a failed semantic index

Stop the watcher and edit the active `.env` before recreating the container.
If the new endpoint returns different vectors, `ccx open` in a terminal asks whether to
rebuild. If it serves the same model, nothing needs rebuilding and ccx does not ask.

```bash
ccx watch /path/to/repository --stop
# Exit any active session and edit the active home .env.
ccx open /path/to/repository
```

In a script, use `ccx open /path/to/repository --no-interactive --reindex-on-change`.
To recover a failed index, or to rebuild as a separate step, reopen without refreshing
and then request the full rebuild. `--full` also rebuilds the graph.

```bash
ccx watch /path/to/repository --stop
# Exit any active OpenCode session and edit the active home .env.
ccx open /path/to/repository --prepare-only --no-interactive
ccx reindex /path/to/repository --full
ccx status /path/to/repository
ccx watch /path/to/repository
```

ccx compares vectors, not names or URLs. Each refresh and search embeds one short test
phrase and compares it with the vector saved when the index was built. This also
detects a server that switches models without changing its address. An index without a
saved vector cannot be checked, so ccx refuses to use it until a full reindex.

If ccx reports a change for what you know is the same model, for example with different
quantization, set `SAME_EMBEDDING_COSINE` in `.env` slightly below the similarity shown
in the message, then reopen the project. Setting it too low lets incompatible vectors mix.

### Restore over a previously indexed project

There is intentionally no overwrite-import option. Back up first, explicitly
clear both targets, then import into the now-empty project.

```bash
ccx watch /path/to/repository --stop
ccx export /path/to/repository /safe/location/before-restore.zip
ccx clear-index /path/to/repository
ccx clear-graph /path/to/repository
ccx import /path/to/repository /safe/location/desired-context.zip
ccx search /path/to/repository "authentication"
```

The export filename must be new. Keep the project container running throughout
this sequence, and remember that a subsequent refresh rebuilds imported semantic
snapshots.

### Stop work and resume later

Exit OpenCode. This stops the watcher and removes the project containers unless you
opened with `--keep-alive` or `--no-interactive`; in those cases stop them yourself. With
[OpenChamber](#a-gui-in-the-browser), always use `ccx close`.

```bash
# After --keep-alive or --no-interactive:
ccx watch /path/to/repository --stop
ccx close /path/to/repository

ccx platform down               # optional; affects every project

# Later, recreate/reopen the project and start shared services:
ccx open /path/to/repository
```

Named volumes persist across these operations. Stopping the shared platform does
not erase indexes, but it interrupts semantic operations for other projects.

## State, generated files, and permissions

The following layout shows the default application home and the files you will
most often inspect. Replace the home path if using `CCX_HOME` or `--home`.

```text
~/.code-context-cli/
  .env                         Active configuration and secrets
  .env.example                 Reference template
  compose.yaml                 Shared platform definition
  Dockerfile                   Project image definition
  src/ccx/                     Installed runtime copied into the build context
  agents/*.md                  Shared OpenCode agents; editable
  roles.yaml                   Your own agent roles (you create it)
  agent-roles.json             Roles you chose for agents that you added to agents/
  policy.d/*.yaml              Optional user egress overlays (you create them)
  milvus-user.yaml             Milvus settings; enables authentication
  templates.json               Shipped version behind each editable template
  projects/<slug>/
    project.json               Registered source path, context tools, and interface
    credentials.json           Project Milvus user and password; mode 0600
    stack.json                 Content hash for container stack reuse
    generated.json             Which ccx build generated the project
    permissions.json           Permission level, agent roles, agent models, and test files
    repo-config.json           Your choice between the repository's OpenCode config and ccx's
    repo-permissions.json      Your choice about the repository's looser rules and its MCP servers
    index-dropped.json         Only while the deletion of an index is not finished
    policy.yaml                Optional project egress overlay (you create it)
    agents/                    Optional agent versions for this project only
    rendered-agents/           Agents as this project gets them; mounted read-only
    agent/                     Mounted read-only at /ccx-config in the agent
      opencode.json            Generated provider, MCP, and permission configuration
      CONTEXT.md               Generated assistant guidance
      opencode/                Skill, plugins, and a link to the agents; copied into the container
      managed/                 OpenCode managed settings; mounted at /etc/opencode
    plugins/                   Imported plugin snapshots and manifests
    runtime.env                Generated agent environment; no real credentials
    proxy/                     Mode 0700; never mounted in the agent
      squid/squid.conf         Egress proxy rules
      gateway/nginx.conf       Gateway routes; contains the real credentials
      relay/nginx.conf         Only with OpenChamber: the relay to it
    openchamber/               Only with OpenChamber; mounted read-only at /etc/openchamber
      policy.json              What OpenChamber may do
      password                 Login password; mode 0600
    logs/access.log            Only when CCX_PROXY_LOG=on
    last-refresh.json          Latest refresh results/errors, not an event history
    watch.log                  Appended watcher errors/output
    watch.json                 Watcher metadata while active
    operation.lock             Host-operation lock file
    watch.lock                 Watcher exclusivity lock file
```

Inside the repository, ccx manages the files below and, by default, adds relevant
patterns to `.gitignore`. Review those changes just as you would any generated
project files. The OpenCode skill and plugin are in the state directory, not the
repository.

```text
<repository>/
  graphify-out/                Or your GRAPHIFY_OUT_DIR
    .ccx-generated.json        Ownership guard; do not forge it
    graph.json                Queryable graph
    GRAPH_REPORT.md            Generated graph report
    ...                       Other Graphify output/cache/visualization files
  .ccx-review/                Drafts of comments on merge requests; only with GitLab access
```

The repository is mounted at `/workspace/<slug>` in container `ccx-<slug>`, and the
named volume `ccx-<slug>-home` persists `/home/ccx`. It holds semantic snapshots and
runtime state such as `.context` and `.ccx`; platform volumes separately persist
Milvus, MinIO, and etcd data.

Do not share `.env`, the `proxy/` and `openchamber/` directories, `credentials.json`, full container
inspection output, or unreviewed logs publicly. The local shared platform is not
a hardened multi-tenant service, and anyone with Docker access can inspect
container environments, the gateway configuration, and volumes.

## Troubleshooting

Start with the relevant status commands, then inspect the most specific log.
The table distinguishes configuration, lifecycle, and data problems so you do not
reach for a destructive rebuild unnecessarily.

| Symptom | What to check or do |
| --- | --- |
| `ccx` not found | Check your `uv` executable installation path and refresh your shell |
| Project not registered | Run `ccx open PATH`; use the same application home and repository root |
| Project container is not running | Reopen with `--no-interactive`, or add `--prepare-only` when preserving an import target |
| Docker executable/daemon unavailable | Run `docker info` and `docker compose version`; start Docker and check user access |
| Platform services unhealthy | Run `ccx platform status` and inspect Compose logs |
| Endpoint refused/timed out | Check container-reachable URL, listening interface, port, firewall, API key, and model identifier |
| Embedding configuration changed | Restore the previous embedding settings, or run `ccx open PATH` and choose `rebuild` |
| Previous index failed | Stop watcher, then `ccx reindex TARGET --full` |
| Watcher is already running | `ccx watch TARGET --stop`, wait for shutdown, then restart with the desired interval |
| Stop requested but watcher still running | Let the active indexing call finish; inspect status and watcher logs before reopening |
| `This project does not include ...` | Run the `ccx open PATH --tools ...` command in the message if you want the tool |
| OpenChamber does not start or answer | Run `ccx open PATH` again. For its log, run `docker exec ccx-SLUG cat /home/ccx/.ccx/openchamber.log` |
| `mr-reviewer` refuses to review | Read the reason: `docker exec ccx-SLUG ccx-mr check` prints it again. Correct `.env` or the remotes and reopen |
| Unmanaged graph directory refused | Choose a new dedicated output directory or move old generated artifacts aside; do not forge a marker |
| Graph missing or stale | Run `ccx build-graph TARGET`; use `--full` when deliberately forcing extraction |
| Import target already exists | Export a backup, stop watcher, then explicitly clear the index and graph |
| Import embedding/dimension/version mismatch | Use a compatible environment or rebuild locally instead of forcing import |
| Missing/unknown environment keys | Compare the active `.env` with `.env.example`; `ccx init` appends newly added generated secrets; `init --force` does not merge other values |
| Settings seem unchanged after editing `.env` | Reopen the project and restart the watcher; container environments are not hot-reloaded |
| Image rebuild did not rebuild indexes | Use `ccx reindex TARGET --full`; `open --rebuild` is a different operation |

To inspect logs, substitute the real slug printed by `ccx open` or `ccx status`.
If you selected the home only through `--home`, set the shell variable below to
that same path before using these ordinary shell commands.

```bash
CCX_STATE="${CCX_HOME:-$HOME/.code-context-cli}"
SLUG="replace-with-your-actual-project-slug"

tail -n 100 "$CCX_STATE/projects/$SLUG/watch.log"
cat "$CCX_STATE/projects/$SLUG/last-refresh.json"

docker compose --project-name ccx-platform \
  --env-file "$CCX_STATE/.env" \
  -f "$CCX_STATE/compose.yaml" \
  logs --tail 100 milvus minio etcd
```

Most modifying commands require a running project container and a healthy shared
platform. Graph status is local-only, and stopping an existing watcher does not
require the container to be running.

For scripting, inspect JSON content as well as the process exit status.
`status` can embed a semantic error, `env check` can report drift without failing,
and declining some confirmation prompts returns without making changes; `--yes`
only suppresses the prompt on commands that explicitly provide it.

## Development and testing

The host application and orchestration are Python, with a small pinned JavaScript
adapter for Claude Context internals. Keep integration-specific code at those
boundaries so upstream upgrades do not spread changes across the CLI.

```text
src/ccx/
  cli.py                    Command parsing and presentation
  service.py                Project and multi-backend workflows
  config.py, project.py     Configuration and project identity
  process.py, docker.py     Process and Docker adapters
  agents.py, generated.py   Agent adapters and generated configuration
  policy.py, render.py      Egress policy and proxy/gateway configuration
  provision.py              Per-project Milvus credentials
  plugins.py                OpenCode plugin snapshots and rendering
  openchamber.py            Optional GUI: its policy, password and port
  inspection.py             Read-only configuration report
  dependencies.py           Read-only dependency report
  semantic.py               Claude Context host adapter
  graph/                    Graphify adapter and output ownership
  runtime/                  Container MCP, indexing, graph, and transfer entry points
  watch.py                  Native observer, queue, debounce, graceful stop
  transfer.py               Archive creation and safe validation/extraction
  assets/                   Docker/Compose, proxy, policy, and agent templates; dependency locks
tests/                      Unit, contract, native watcher, and optional integration tests
scripts/                    Installation, maintenance, and validation commands
docs/                       Architecture, operations, requirements, and verification
```

| Script | Purpose |
| --- | --- |
| `scripts/install.sh` | Install the current project as a Python 3.12 `uv` tool |
| `scripts/test.sh` | Sync dev dependencies; run lint, formatting, mypy, ty, tests, coverage, and Bash syntax checks |
| `scripts/test-integrations.sh` | Test real Graphify and Node/Milvus Lite using a local embedding stub |
| `scripts/build.sh` | Build the wheel and source distribution in `dist/` |
| `scripts/lock.sh` | Regenerate host/runtime/npm dependency locks |
| `scripts/check-pins.py` | Check that version pins agree across defaults, Dockerfile, manifests, and locks |
| `scripts/smoke.sh PATH` | Docker/model-endpoint workflow against disposable copies of a repository; requires explicit opt-in |
| `scripts/check-upstream.mjs` | Verify expected exports against the installed pinned npm adapter dependencies |

```bash
uv sync --locked --group dev
uv run ccx --help
./scripts/test.sh
./scripts/test-integrations.sh
./scripts/build.sh

# Requires Docker and reviewed model-endpoint configuration:
CCX_RUN_DOCKER_TESTS=1 ./scripts/smoke.sh /path/to/disposable/repository
```

The normal test suite does not require Docker or paid model services. The optional
integration script needs Node/npm and a compatible Milvus Lite binary. If Lite does not
implement a call that import needs, the test checks rollback instead of a round trip,
so import still needs acceptance testing against standalone Milvus.

To build the container image directly from the source tree, use the command below.
For normal operation, prefer `ccx open`, which supplies the environment, network,
bind mounts, persistent HOME, and generated configuration.

```bash
docker build \
  -f src/ccx/assets/Dockerfile \
  --build-arg CCX_UID="$(id -u)" \
  --build-arg CCX_GID="$(id -g)" \
  -t ccx-opencode:local .
```

The hidden command `_watch-run TARGET --interval SECONDS --token TOKEN` is an
internal launcher used by `ccx watch`, not a supported manual workflow. It also
accepts `--help`, but users should let ccx generate its token and manage its lock.

## Limitations and further documentation

This version does not provide `list`, `doctor`, `logs`, overwrite-import,
query-limit, or semantic-only-refresh subcommands/options. Use the documented
status commands and explicit Docker/shell inspection where needed instead of
assuming those features exist.

- **Docker runtime:** the official OpenCode image supplies the release version;
  the final runtime uses Debian and the matching official npm release for Python
  binary-dependency compatibility.
- **Vector format:** the implementation uses dense embeddings with hybrid/BM25
  disabled. Export/import is designed around that schema.
- **Backup consistency:** export is not a distributed transaction spanning every
  possible semantic and graph writer. Quiesce activity for important backups.
- **Deployment validation:** passing local tests is not evidence that your Docker
  deployment, real endpoints, credentials, or interactive tool approvals have
  passed acceptance testing.
- **Licensing:** ccx is released under the [MIT License](../LICENSE). Third-party packages
  retain their own licenses. The bundled EGM files are under the
  [Apache License 2.0](../src/ccx/assets/egm/bundle/LICENSE).

Continue with the documents below for implementation details and recorded
verification boundaries. They complement this command reference rather than
changing the CLI behavior.

- [Architecture and integration contracts](architecture.md)
- [Operations runbook](runbook.md)
- [Agent adapters](agents.md)
- [Requirements and where they are implemented](requirements.md)
- [Verification checks and what they cover](verification.md)
