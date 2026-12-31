# Architecture and integration contracts

## Boundaries

Click owns argument parsing and presentation. `Application` owns orchestration;
`Docker`, `ClaudeContext`, and `Graphify` own infrastructure. The `Runner` protocol
allows command construction to be tested without starting processes. The two
context integrations do not depend on each other.

Host state is in `CCX_HOME`, defaulting to `~/.code-context-cli`. Each project
gets a path-derived slug, a Docker container, a named HOME volume, and a state
directory. Repository source is the only writable host bind mount in the agent
container. Generated agent configuration (`projects/<slug>/agent/`) is mounted
read-only at `/ccx-config`, and the project's agent definitions
(`projects/<slug>/rendered-agents/`) are mounted read-only at their host path so that the link to them
resolves. The Docker socket is never mounted in any container.

The source path is resolved before slug generation. Symlink aliases therefore
refer to one project. Relocating a repository changes its identity. The container
mount is `/workspace/<slug>`, which is also the Claude Context collection key
input. The collection naming algorithm is version-specific and isolated in
`collection_name` in `src/ccx/project.py`.

## Context tools

`project.json` records whether a project includes Claude Context (`semantic_enabled`) and Graphify
(`graph_enabled`). `Project.tools` is the choice as `ccx open --tools` names it, and `TOOL_CHOICES` in
`project.py` maps each choice to its tools. A record without `semantic_enabled` is from an older ccx
and includes Claude Context. A project without a record has never been asked.

| Part | Depends on the choice |
| --- | --- |
| Image | `CCX_TOOLS` in the Dockerfile; one image tag for each choice |
| Platform, Milvus database, embedding and Milvus routes, `context-net` | Only with Claude Context |
| `EMBEDDING_*` and Milvus settings | Checked by `Settings.validate_semantic`, only with Claude Context |
| `runtime.env`, MCP servers, `.gitignore` entry | Only for included tools |
| `CONTEXT.md`, `ccx-context` skill and plugin, agents | Text for included tools only; no skill without tools |
| Egress policy, container flags, credentials, inference route | The same for every choice |
| Permission rules | The same, except that every call to the name of an absent tool asks |

The permission rules name both tools for every choice. They are rules, not instructions: a repository
can add its own MCP server called `graphify`, and without ccx's server that name deserves no trust.
Gateway aliases and ports of absent tools stay reserved, so an overlay cannot take them before the
tool is added.

`project.json` always describes the containers that run. `ccx open` therefore saves a changed choice
only after `Docker.ensure`. A new project is saved first, so that `ccx close` works after a partial start.

`CCX_GRAPH_OUT` tells the semantic index to leave out a graph that Graphify left. It depends on
`Project.graph_kept`, not on whether the directory exists: `runtime.env` is part of the stack hash, so
the next open after a deletion would recreate the containers and end other sessions. The value is
decided at the first open without Graphify and stays, also after `ccx clear-graph`.

ccx's own source, including both adapters, is in every image. The tools and their packages are not.

**Agents.** `opencode/agent_files.py` renders the user's agents for each project. Sections such as
`{{ccx:graphify}}...{{ccx:end}}` keep the text about a tool in the prompt that it belongs to. A file in
`projects/<slug>/agents/` replaces the shared one. The repository's own agent with the same name wins
over both. ccx reads rules from the source files, so sections are not allowed in the header.

**Removal.** `ccx open` asks about the data first, then starts the containers without the tool, and
deletes last. By then nothing can write to the data, and an earlier error loses nothing. `clear-index`
and `clear-graph` use the same code for an absent tool. They hold `operation.lock` and read the choice
again, so no open can add the tool meanwhile. The graph is
deleted on the host after the ownership check. `LocalMilvusProvisioner.drop_index` drops the
collection as `root`, and `runtime/forget_index.py` deletes Claude Context's snapshot from the HOME
volume in a container without a network. Otherwise, adding the tool again would look for changes
against vectors that are gone. ccx builds that container's image before it deletes anything. From the
drop until the snapshot is gone, `index-dropped.json` is in the project's state. While it exists, every
refresh is a full build and `ccx open` does not compare the embedding model. A remote provisioner may implement `drop_index`; without it, ccx keeps
the index and says so. A failed deletion does not bring the tool back; ccx prints the command to retry.

## Synchronization

Host refresh operations hold a per-project operation lock. Inside the container,
all semantic MCP calls, graph builds, clears, and transfers hold the same
per-project HOME lock. This serializes separate CLI and OpenCode MCP processes.
It is not a distributed lock across hostile containers or users.

FastMCP tool entry points are async, but delegate the complete synchronous operation
to an AnyIO worker thread. File locks, blocking subprocesses and the upstream MCP
client's own event loop stay on that worker; calling `asyncio.run()` directly
inside the server's event-loop thread is forbidden. Transport regression tests
exercise this boundary, not only the underlying helper functions.

The native watcher uses a background event observer and a foreground refresh
loop. The observer never performs indexing. Events are queued while indexing
runs and coalesced after a configurable quiet period. A separate lock prevents
duplicate watchers. A launch-token stop file avoids killing a reused PID.
Watchers do not restart automatically after reboot; opt in again with `ccx watch`.

A watcher does not outlive its containers. `Application.end_session` stops it before
removing them, and leaves them running if an index update is still active after 10
seconds. For containers removed any other way, the watcher asks `Docker.gone` before
each refresh and every 30 seconds while idle, and exits when Docker confirms that the
container is stopped or missing. An unreachable daemon is not confirmation. One
observation is enough because `ccx open` refuses to recreate containers while a
watcher runs.

An OpenCode Graphify MCP server is read-oriented and Graphify owns its read-time
reload/cache behavior. Its externally confirmed mutation tools are not serialized
through the Python facade. Do not approve direct graph mutation concurrently
with a build; use source changes plus `ccx build-graph` instead.

## Claude Context compatibility seam

The official `index_codebase` handler starts asynchronous indexing, rejects
already-indexed paths unless forced, and its server entrypoint creates a periodic
sync timer ([upstream handlers](https://raw.githubusercontent.com/zilliztech/claude-context/master/packages/mcp/src/handlers.ts),
[upstream entrypoint](https://raw.githubusercontent.com/zilliztech/claude-context/master/packages/mcp/src/index.ts)).
Our narrow JS entrypoint uses the pinned handlers without starting that timer.
Python keeps the MCP connection open and waits for the Node server's actual
background-task promise. It does not poll disk snapshots as its completion signal:
upstream can leave a snapshot at `indexing/100%` after an empty task completes.
Zero-chunk completion becomes an explicit failed index instead of a usable result.
For an existing index, a one-shot JS adapter invokes `Context.reindexByChange`.

This design intentionally imports internal package modules. It is more fragile
than a public API, so `0.1.15` is locked, version overrides fail the image build,
and `scripts/check-upstream.mjs` verifies the expected exports. Upgrades need
contract tests and a live Milvus smoke test.

The Milvus SDK is pinned separately to `2.5.10`. The database adapter normalizes
both modern numeric and legacy status codes, records failed writes that upstream
indexing may catch internally, and verifies stored row counts before reporting
success. A failed incremental update requires an explicit full rebuild so a
possibly advanced Merkle snapshot cannot silently hide lost changes.

OpenAI-compatible embedding endpoints use `OPENAI_BASE_URL`; the embedding class
detects dimensions for custom models rather than assuming a standard OpenAI
dimension ([embedding implementation](https://raw.githubusercontent.com/zilliztech/claude-context/master/packages/core/src/embedding/openai-embedding.ts)).

### Embedding compatibility

Vectors from different models cannot be compared, even with equal model names and
dimensions. The container cannot see an endpoint change, because its base URL is always
the gateway alias. So the runtime compares vectors:

- A successful first or full index stores the vector of a fixed phrase (the probe) in
  `embedding.json`, with the provider, model name, and base URL.
- Each refresh and search embeds the phrase again and stops if the cosine similarity is
  below `SAME_EMBEDDING_COSINE` (`.env`, default 0.99) or the dimension differs.
  This costs one short embedding request.
- An incremental refresh keeps the original probe, so gradual drift cannot go unnoticed.
- An unreachable endpoint is reported as such, never as a changed model.
- An index without a stored probe is refused until `ccx reindex --full`.

`ccx open` runs the check first (`runtime/embedding_check.py`, not an MCP tool) and asks
the user what to do. The watcher and agent tool calls never ask; they return an error.
The probe is a sample: a server that treats the phrase the same but differs on other
input is not detected.

Exports include the probe, and import compares it with the live endpoint. Export and
import refuse an index or bundle without one.

Before preparing or reusing a collection, ccx probes the embedding endpoint and
compares its vector dimension with an existing schema. An incompatible collection
is not overwritten automatically; a project-specific full rebuild is required.
Semantic ignore-file discovery skips `.dockerignore` but retains other upstream
ignore-file sources. Docker build-context exclusions must not substitute for
`.gitignore` or `.contextignore` rules protecting source from indexing.

## Graphify compatibility seam

Graphify `extract` supports custom output, force, backend, and code-only flags
([extract reference](https://docs.graphify.com/reference/extract)).
The tested package is `graphifyy==0.9.83`; `graphify update <root>` is code-only and
uses `GRAPHIFY_OUT`, rather than accepting `--out`. Semantic mode therefore uses
cache-aware `extract --backend openai` on each refresh. Code-only is the default
and does not require an inference call. `update` also adds a node for each Markdown page
and heading, which `extract` keeps. The first semantic refresh after code-only ones
therefore passes `--force`, as `--full` does, and rebuilds the graph without them.

The read allowlist is explicit: query, nodes, neighbors, communities, hub nodes,
statistics, and shortest path. Other Graphify tools and `clear_index` ask at every
permission level. `index_codebase` is always allowed, including its `force` parameter.

## OpenCode permissions

The [reference](reference.md#agent-permissions) describes levels and roles. This section
explains how ccx makes them hold. It follows OpenCode 2.6.7 and must be checked again on an
upgrade; `tests/test_opencode_permissions.py` does that with the real OpenCode.

OpenCode loads the file in `OPENCODE_CONFIG` first, then the repository's
`opencode.json` and `.opencode/`, then the managed settings in `/etc/opencode`. For each
agent, it uses the last rule that matches, in this order: its own defaults, the rules for all
agents, and the agent's own rules, each in load order. A subagent does not inherit limits from
the agent that started it, and "Allow always" is saved for the project, not the agent.

| What | Where ccx writes it | Can a repository loosen it? |
| --- | --- | --- |
| Level | `permission` in `agent/opencode.json` | Only what ccx asks about, after a question at `ccx open` |
| The level's denials | Managed policies, `tool.use` | No |
| Limits of a role | Managed `agents.<name>.permissions`, which load last | No |
| The user's model for an agent | Managed `agents.<name>.model` | No |
| Edits to OpenCode's config, agents, commands, and plugins | Managed policies, `experimental.tool.auto`: always asks and is never saved | No |
| Comments with `ccx-mr comment` | The same policy. For a shell command, it compares the text, so another spelling avoids it | No |
| The level's questions, with `enforce` | Managed policies, `experimental.tool.auto` | No |
| Delegation limits | Managed `experimental`, `automations`, and `plugins` | No |
| ccx's model provider | Managed policy, `provider.use` | No |

The managed settings are in `agent/managed/`, mounted read-only at `/etc/opencode`.

- **Levels** (`opencode/permissions.py`) come from one table with a column per level, so no level can be
  looser than a stricter one.
- **Roles** (`opencode/permissions.py`) deny first and then list exceptions. Because these rules load
  last, they would undo stricter rules of the repository or the agent. Each exception therefore
  gets the strictest of the level and those rules, and narrower rules inside it are repeated. Only
  the reading commands of the read-only shell do not take the level's questions; `mkdir`, which
  `designer` adds, does.
  Where ccx cannot express what two patterns share, it chooses the stricter result.
  Rules for nested subagents depend on the agent's `mode`, because OpenCode's rules belong to an
  agent and not to its depth.
- **Assignment** (`opencode/assignments.py`) lists the agents on the host, without running code from the
  repository, and suggests a role from the name and description. An agent's own rules can only make
  the suggestion stricter. ccx writes rules only for agents that exist: OpenCode would create the
  others. The shared agents therefore count only in a session that has them. They are read before
  the repository's config, because the order of the files decides which rules apply.
- **OpenCode's plugin `opencode.config.agent`** applies the agents' rules. A repository can switch
  it off, so the managed settings always switch it on.
- **Tools that never ask:** moving a session needs no permission in OpenCode, and edit rules are
  relative to the session's folder, so `limited` denies that tool to every agent. The tool that
  creates a git worktree does not ask either; read-only roles and `strict` deny it.
- **Redirections:** the read-only shell relies on OpenCode to include them in the text it checks,
  also after a pipe or a group. `test_read_only_shell` tries over 20 forms.

`CCX_AGENT_DELEGATION=limited` (the default) sets `experimental.subagent_depth` to 2 and
`automations` to `false`, and turns off OpenCode's built-in `opencode.tool.cross-session` plugin.
That plugin's tools create and prompt sessions without requesting a permission, so an `ask` rule
would not cover them. `full` keeps OpenCode's defaults.

- **Commands** are protected like agents, because OpenCode runs the shell parts of a command file
  without checking a permission, also for a read-only agent.

### Repository config that does not work

`opencode/overrides.py` asks whether the repository loosens ccx's rules. `opencode/compatibility.py` asks whether its
config works in the container. It only reads, and prints notes in `ccx open`:

- **Providers:** OpenCode turns `enabled_providers` into a denial of all others, which would leave no
  model. The managed policy allows `ccx` again.
- **Default model:** the last file that sets `model` wins, so ccx's own is only a default. If the
  repository's model is certainly not available, ccx repeats `INFERENCE_MODEL` in the managed
  settings. OpenCode would silently take the first listed model instead.
- **Models of agents and commands** are only reported. A command or subagent with a model that is not
  available fails; a primary agent falls back. There is no note if the user chose another model for the
  agent with `ccx agents model`.
- **Models that the user chose** are in the project's `permissions.json`, under `Agent.model_key`:
  `repository:NAME` if the repository defines or replaces the agent, and otherwise its original name. `Team`
  carries them to the managed settings. OpenCode merges that entry with the agent's other settings field by
  field. ccx leaves out a model that the endpoint does not list, and remembers it as `unlisted`. A subagent
  without a model gets the one of the session that starts it.
- **"Not available"** means: a `ccx/` model that is not listed, a provider that ccx switches off, a
  `baseURL` that the egress policy blocks, or any other provider while no overlay allows a host.

### Shared agents and conflicts

`agent/opencode/agents` is a link to `rendered-agents/`. It exists only for a session, and is copied with
the rest of `agent/opencode/` into OpenCode's global config folder, which OpenCode loads before the
repository. Do not put these agents in `/etc/opencode/agents`: OpenCode would then apply their own rules
after the role limits.

`opencode/conflicts.py` finds agents that both sides define, another default agent, and linked agent folders. A
JSON entry without a prompt is not a conflict, because it only changes ccx's agent. The answer becomes an
`agent_files.Setup`, which decides what is rendered, which agents get rules, and what OpenCode loads:

- **`ccx` for the repository's config** sets `OPENCODE_CONFIG_PROJECT_DISABLE`. OpenCode then also skips
  the repository's `AGENTS.md`, so ccx adds that file, or `CLAUDE.md`, to its own `instructions`. The
  checks of the repository's rules and models do not run, because nothing of them is loaded.
- **`ccx` for the agents** renders `ccx-NAME.md`, changes the name in the other shared agents, and sets
  `default_agent` in the managed settings, because a repository's would win otherwise.
- **Roles** of renamed agents are found and saved under the original name (`Agent.original`), so a rename
  does not ask for a role again.

The question comes before the one about roles, because the answer decides which agents exist. The choice
and a digest of the conflicts are in `projects/<slug>/repo-config.json`. Without a terminal, ccx uses both
and leaves out its own version, and does not save that.

### Scripts that start agents

`CCX_AGENT_SCRIPTS=true`, or `--agent-scripts` for one open, sets `experimental.codemode_agents` in
the managed settings. OpenCode then
offers `agent()`, `agent.start()`, and `llm()` inside its `execute` tool. The flag is not in
OpenCode's documentation, so ccx relies on what `tests/test_opencode_permissions.py` shows for 2.6.7:

- `agent()` and `agent.start()` check the same `subagent` rules as the tool, including the question
  that `strict` asks. The new session gets the rules of its own agent.
- EGM's guard rejects them in both directions: `egm` cannot start other agents from a script, and
  other agents cannot start its reviewers.
- Tools inside a script, such as `tools.shell`, follow the rules of the agent that runs it.
- OpenCode starts all agents at once: 40 in a manual check. The limit of 6 is only in the prompt of
  `ultracode`. The script blocks its agent until it ends; one that ran for 150 seconds completed.

With `limited`, ccx writes the flag also when it is `false`. With `full`, it writes an `experimental`
block only when the setting is on, because OpenCode then ignores the repository's block.

The prompt of `ultracode` contains scripts for the agent to adapt. The tests run them in OpenCode's script
runtime, which supports only a part of JavaScript. After an upgrade, check that `agent()` still has
the options that the prompt uses.

`opencode/overrides.py` finds looser rules before `ccx open` writes anything. It reads the repository's
config in OpenCode's order and compares results, not text: for each pair of a ccx question and
a looser repository rule it builds commands that both match, and evaluates them with and
without the repository. It runs on the host, so the repository's plugins do not run before
the user has decided.

It also reports MCP servers that can pass as a context tool. OpenCode 2.6.7 reads them from `mcp` and
`mcp.servers`, replaces characters other than letters, digits, `_` and `-` with `_`, and joins the names
of server and tool with `_`. A repository's entry replaces ccx's entry with the same name; a managed one
replaces the repository's completely, including its environment. So `enforce` adds ccx's server to the
managed settings. That does not help against a server `graphify_query` with a tool `graph`, which wins
over ccx's `graphify_query_graph`; then every call of that tool asks.

`enforce` writes the level's questions as OpenCode *policies* into the managed settings. Managed
policies outrank all others, apply after agent rules and permission plugins, and can only tighten,
so a repository's stricter rules survive. Loading ccx's rules last would undo those. OpenCode does
not save approvals for `experimental.tool.auto`, and its policies cannot distinguish agents, so
enforcing is a choice and not the default. The choice and a digest of the looser rules are in
`projects/<slug>/repo-permissions.json`. The confirmed level, roles, and test files are in
`projects/<slug>/permissions.json`.

None of this is a security boundary: an agent with shell access can start OpenCode with
other settings. OpenCode's server can outlive the TUI in a container that is kept alive, so
these settings and the managed files are part of the stack hash, and a change recreates the
containers.

Configuration and plugin files use the documented OpenCode formats
([MCP configuration](https://opencode.ai/docs/mcp-servers/),
[plugin API](https://opencode.ai/docs/plugins/)).

## Elephant-Goldfish Model

`src/ccx/assets/egm/` is the output of upstream's own installer, made by `scripts/update-egm.sh` from a
pinned commit. It is not edited: `installation.json` has a digest of every file, and
`tests/test_egm.py` compares them. The installer writes absolute paths, so the script uses the path
that the files have in the image, `/opt/ccx/ccx/assets/egm`. They are read-only there.

Upstream's guard plugin registers the reviewers, removes inherited instructions and all tools but
`read` and `glob` from them, and rejects a review if a required file was not read. ccx connects it as
follows (`opencode/egm.py`, `opencode/generated.py`, `opencode/permissions.py`):

| What | Where | Why |
| --- | --- | --- |
| `skills`, `agents`, `commands` | `agent/opencode.json` | Upstream's `default_agent` is left out, so `CCX_START_AGENT` decides |
| No catch-all rule for `egm` | `agents()` in `opencode/egm.py` | Upstream's first rule asks before everything. An agent's rules load after the level's, so `ls` would ask even in `open`. Upstream's narrower rules stay |
| Sentences about what `egm` may write | `LIMITS` in `opencode/egm.py`, added to its prompt | Upstream does not know the role. Added only while `egm` is a `designer`. After a denied command, a model can conclude that it cannot write at all |
| The guard | Managed `plugins` | A repository could turn off a plugin from `opencode.json`. Managed plugins also load last, so the guard can remove what ccx's and the user's plugins add |
| Role `designer` for `egm` | Managed `agents` | Limits edits to Markdown and `.egm/`, because EGM lets the user save a design anywhere. Files that instruct agents (`GUIDES`) ask, because injected text in a document could make `egm` change them. `mkdir` is allowed, because models often create a folder first. The role does not deny starting agents: that would hide the tool, and the guard allows only its reviewers |
| Reviewers may start, and read their bundle | Level rules, at every level | Otherwise `strict` asks, and with `enforce` its policies outrank the guard |
| No rules for the reviewers | | OpenCode would create the agents from them, even without the guard |
| `EGM artifact directory: .egm` | `agent/EGM.md`, an instruction file | Upstream's setting. Reports must be in the repository, because reviewers cannot read elsewhere |

Upstream pins OpenCode 2.4.5. The guard depends on OpenCode internals, such as the text of the read
tool and of background results, and earlier OpenCode updates broke it. With 2.6.7, upstream's probe
passes 48 of 49 checks. The other one expects the guard to reject an empty review itself; OpenCode now
reports an error first, and the guard rejects the review for that reason. After an upgrade of OpenCode
or EGM, run `tests/test_opencode_permissions.py`. If it fails, do not patch the bundle silently: keep
the older version or decide how to replace the adapter.

## GitLab merge requests

`network/gitlab.py` finds the projects at `ccx open`: the remotes whose host is that of `GITLAB_URL`. The result is
part of the policy (`Policy.gitlab`), from which the gateway's route, its alias `gitlab-api`, and the
container's environment follow. If there is no access, the container gets only the reason
(`CCX_GITLAB_PROBLEM`), which `ccx-mr check` prints.

**Gateway.** `network/render.py` writes an nginx `map` over `METHOD:URI` with one anchored pattern for each kind of
request, and everything else gets 403:

| Allowed, only for the repository's projects | For |
| --- | --- |
| `GET` of the project and of anything below `merge_requests` | Reading |
| `POST` to `merge_requests/N/discussions`, `.../discussions/ID/notes`, and `.../notes` | Comments |
| `git-upload-pack` | Fetching |

- The patterns see `$request_uri`, the URI as the client wrote it, and nginx forwards the same text. So
  no decoding or `..` can lead past them.
- The client's headers are dropped, except for five harmless ones. Otherwise, `Sudo`, `Job-Token`, or
  `X-HTTP-Method-Override` could change who acts or what happens.
- The token goes into `PRIVATE-TOKEN` for the API, and into Basic authentication for Git.
- nginx looks up GitLab's name for each request. A fixed name would stop nginx, and with it every
  `ccx open`, while GitLab cannot be resolved, for example without a VPN.
- The gateway does not read bodies. A comment with a quick action such as `/merge` would pass, so
  `ccx-mr comment` refuses it. An agent whose shell is not read-only could post without `ccx-mr`; then
  only the role of the token limits what happens. That is why the guide recommends Reporter.

**Container.** `runtime/merge_request.py` (`ccx-mr`) reads through the API, fetches with Git, and posts with
`glab mr note create`, which finds the position of a line in the diff. Upstream calls that command
experimental, so the version is pinned. `ccx-mr` runs with `python -P`, and Git without hooks, so a repository
cannot replace its modules or run code through it. The trial merge is `git merge-tree --write-tree`: it
writes objects, but no branch or file. Comments come from files in `.ccx-review/`, because the
read-only shell denies `>` even in quotes, and quoting would change the text.

**Goldfish.** EGM's guard starts its reviewers only for `egm`, and only for design documents. `mr-goldfish` is
therefore an agent of ccx with the role `reviewer`. That it does not see the conversation follows from how
OpenCode starts subagents. That it does not learn the reviewer's opinion depends on the prompt of `mr-reviewer`.

## Projects from an older ccx

Each open writes `projects/<slug>/generated.json`: the ccx version, a digest of the
installed package, and the shipped default settings. It holds no user values. On the next
open, `app/updates.py` compares it with the installed ccx before anything is written, and
`ccx open` asks before it continues. The digest is needed because two builds can have the
same version. Generated files without a readable record count as older.

`templates.json` in the ccx home holds the digest of the shipped version behind each
editable template. A copy that still matches it was not edited and can be replaced; other
copies are kept and reported once.

Running an old project without an update is not supported: the host commands and the
runtime in the image must come from the same ccx build.

## Docker runtime decision

The official OpenCode image uses Alpine and musl. Graphify and PyMilvus pull scientific/native Python dependencies. To avoid fragile
Alpine source builds, the Dockerfile uses the official image as a version stage,
then installs that exact official OpenCode npm release in Debian with Python 3.12
and Node 22. It asserts the executable's version after installation. This is not
a byte-for-byte reuse of the official image's musl executable.

The image installs Python packages that `uv.lock` pins, so the integration tests run the same
versions. The groups `runtime`, `claude-context` and `graphify` in `pyproject.toml` say what each
[context tool](#context-tools) needs; `integration` combines them. `scripts/lock.sh` exports
one file with hashes for each choice, because the image is built from the installed ccx package, which
does not contain `uv.lock`. `requirements-container.txt` is the one for both tools.
`scripts/check-pins.py` fails if an export has a version that is not in `uv.lock`, lacks a direct
dependency, or contains an absent tool.
Node dependencies use `npm ci` and `package-lock.json`. The project base-image
tags are pinned to versions; the proxy and gateway images are pinned by digest. For production supply-chain hardening, resolve and
approve multi-architecture image digests in your registry and scan all dependency
layers. No vulnerability-free claim is made.

The npm manifest explicitly overrides `glob`, `langsmith`, `qs`, `uuid`, and `zod` to
patched versions. These transitive changes are locked and included in the live semantic
integration test; unused embedding-provider paths are not thereby certified. `glob` and
`zod` are newer major versions than Claude Context declares: it never imports `glob`, and
`zod` 4 still ships the `zod/v3` API that LangChain loads. `npm ci` still reports
`prebuild-install` and `node-domexception` as deprecated. They come from `faiss-node` and
`@google/genai`, whose newest releases still need them, and have no known advisory.

## Portable snapshots and failure semantics

ZIP exports include dense vector schema and rows, metadata and graph artifacts.
Checksums detect corruption; they are not signatures and do not establish trust.
Extraction rejects duplicate members, symlinks, traversal, excess size and
unlisted data. Import checks the embedding probe and dimension before creating
the target collection, inserts rows in batches, builds the index, and checks the
row count. It does not use a staging collection, because
`RenameCollection` needs a cluster-level privilege that project users do not have.

Import refuses any existing target collection or graph. It drops the target
collection and graph on exceptions. A process kill, disk failure, or rollback
API failure can leave a partial target collection; the runbook covers inspection.
There is no transaction spanning Milvus and the
filesystem and no distributed snapshot transaction across separate backends.

Raw chunk content is never path-rewritten. Stored metadata and graph references
are remapped. Snapshot information is retained for diagnostics, but path-dependent
Merkle state is not blindly restored. The first semantic refresh after import
is a full rebuild; existing search remains available until that refresh.

## Network design

### Topology

`ccx open` creates these items for each project. All carry the labels
`ccx.managed=true` and `ccx.slug=<slug>`, and the containers also carry
`ccx.role=<role>`. `ccx close` removes them, and so does the normal end of an
interactive session unless `--keep-alive` is given.

| Item | Networks | Purpose |
| --- | --- | --- |
| `ccx-<slug>-int` | Docker `--internal` network | No default route, no external DNS |
| `ccx-<slug>-proxy` (Squid) | int (alias `egress-proxy`), `ccx-egress` | HTTPS `CONNECT` to listed hosts only |
| `ccx-<slug>-gw` (nginx) | int (one alias per route), `ccx-egress`, and `context-net` in local mode | Model endpoints, Milvus, GitLab, `tcp_services` |
| `ccx-<slug>` (agent) | int only | OpenCode, MCP servers, project tools |
| `ccx-<slug>-ui` (nginx) | `ccx-egress`, int | Only with [OpenChamber](#gui): publishes it on `127.0.0.1` |

The agent runs with `--dns 127.0.0.1`, so public names do not resolve. Docker's
embedded DNS still resolves the aliases on the internal network. The agent has
no `host.docker.internal` entry and does not join `context-net`. The gateway
gets `host.docker.internal:host-gateway`, because the default model endpoints are
on the host. The proxy does not get it.

`etcd` and `minio` are on the `ccx-storage` network. Only Milvus joins both
`ccx-storage` and `context-net` (alias `milvus-upstream`). A gateway on
`context-net` therefore cannot reach etcd or MinIO.

There are no host firewall rules (no iptables, nftables, or `DOCKER-USER`). The
isolation depends on Docker internal networks only. A later change to a network
flag can remove it. `ccx verify`, the unit tests, and `scripts/smoke.sh` check it.

The proxy, gateway, and agent all run with `--cap-drop=ALL`,
`--security-opt no-new-privileges`, a non-root user, and `--read-only` with
tmpfs for writable paths. The agent also gets `--pids-limit`, `--memory`, and
`--cpus`, and read-only `.git/hooks` and `.git/config` when
`CCX_PROTECT_GIT_HOOKS=true`. The proxy and gateway images are pinned by digest.

### GUI

[OpenChamber](https://github.com/openchamber/openchamber) is an optional interface for OpenCode
(`Project.ui`, `ccx open --ui openchamber`). It must not change what an agent can do or reach.

```text
browser -> 127.0.0.1:PORT -> ccx-<slug>-ui (nginx) -> ccx-<slug>:3000 OpenChamber
                                                        -> 127.0.0.1:4096 opencode serve
```

**In the agent container.** OpenChamber has a terminal, a Git view and a file editor. In the agent
container these have the same mounts, network and limits as the agent. On the host they would be a way
around all of them.

**Relay.** Docker does not publish ports of a container that is only on an internal network. The relay
is on both networks and does publish one, on `127.0.0.1` only. It uses the gateway's image and
restrictions, has no credentials, and has one fixed target. It refuses every host name except `127.0.0.1` and
`localhost`, so a website cannot reach OpenChamber by pointing its own name at this address. The gateway
is not used for this, because it holds the real credentials.

**Processes.** `docker exec -d` runs `ccx.runtime.openchamber`, which starts `opencode serve` and
OpenChamber and ends both when one ends. OpenCode's server gets a new random password at each start.
It has the same environment, `/ccx-config` and `/etc/opencode` as in the terminal, so levels, roles and
EGM's guard apply. OpenChamber does not start or configure OpenCode (`OPENCODE_SKIP_START`).

**Permission questions.** OpenChamber can answer them itself ("Safety" and "Accept everything"). It does
this in its server and in an OpenCode plugin that it can add to OpenCode's config. ccx blocks this
with OpenChamber's administrator policy, `/etc/openchamber/policy.json`, which its settings and API
cannot change: `permissionModes` has only `ask`, and `enterpriseMode` turns off tunnels, pairing with
other devices, account sync, provider sign-in and extensions. `allowNetworkAccess` must be on, because
the relay is another container. With `CCX_AGENT_DELEGATION=limited`, the managed settings also remove the
plugin (`-openchamber`), because it gives agents tools to start sessions and schedules.
`tests/test_openchamber.py` tries to get around both.

**Image.** OpenChamber needs a newer Node.js than ccx gives to projects. Both are in `/opt/openchamber`, which
is not on `PATH`. The build argument `CCX_UI` chooses the last stage, so other projects' images do not
contain them. `scripts/check-pins.py` fails if OpenChamber's OpenCode client has another version than
`OPENCODE_IMAGE`: after an upgrade of OpenCode, upgrade OpenChamber too.

**Lifetime.** `ccx open` returns while OpenChamber runs, so nothing marks the end of a session.
The links to the user's shared agents and the containers stay until `ccx close`.

### Container reuse

`ccx open` records a content hash of everything that affects the project's
running stack in `projects/<slug>/stack.json`. The hashed inputs are the ccx
runtime image tag (content-addressed), `runtime.env`, the rendered squid proxy
configs, the rendered nginx gateway config, gateway aliases, `SIDECAR_MODE`,
the resource limits (`CCX_MEMORY`, `CCX_CPUS`, `CCX_PIDS_LIMIT`), git hook
protection and the computed read-only `.git` mounts, the project's
`rendered-agents/` contents, the proxy log settings, the digest-pinned egress proxy and
gateway images (`CCX_PROXY_IMAGE`, `CCX_GATEWAY_IMAGE`), the project path
and mount, and for the GUI its port, policy, password, and relay configuration.

On a later open of the same project, a matching hash and all three containers
(agent, proxy, gateway), and the GUI's relay if there is one, still running let ccx reuse them: no `docker rm`, no
network recreation, and no container re-creation. The generated agent
configuration is still re-seeded into the container, and the semantic and graph
refresh still runs. The full stack is recreated as before when any hashed input
changes, when any of these containers is not running, or when `stack.json` is
missing. Both `ccx close` and the end of an interactive session remove the
containers but keep `stack.json`, so reuse applies after `--keep-alive` or
`--no-interactive`. An interactive open after an unattended one, or the reverse, still
recreates them: the managed settings have rules for the shared agents only in a session
that has them, and a running OpenCode server would keep the earlier settings.
With `CCX_ROTATE_ON_OPEN=on` the password changes on every open, the rendered
gateway configuration changes with it, and the stack is recreated each time.

### Credentials

The agent receives only the placeholder `ccx-gateway-managed` for
`CCX_INFERENCE_API_KEY`, `OPENAI_API_KEY`, `MILVUS_TOKEN`, and `GITLAB_TOKEN`. The gateway
replaces the client `Authorization` header with the real key for `/v1/` paths
and returns 404 for other paths. For Milvus, it replaces the gRPC
`authorization` metadata with the project user and sets `dbname`. For GitLab, see
[above](#gitlab-merge-requests). The real
values live in `projects/<slug>/proxy/gateway/nginx.conf` (mode 0600, in a 0700
directory), which only the gateway mounts. The project Milvus credential is
additionally stored in `projects/<slug>/credentials.json`. `ccx verify` reads
`/proc/*/environ` of every agent process and fails if a real key is present.

Keys are written into the nginx configuration, so ccx rejects keys that contain
whitespace, quotes, backslashes, `$`, `;`, or braces at load time.

### Model discovery

`src/ccx/network/models.py` requests `<INFERENCE_API_BASE_URL>/models` on the host, after the
policy is loaded and before any container change. The list goes into `opencode.json`.
Only the default model goes into `runtime.env`, so a changed list does not recreate the
stack, with one exception: the managed settings name the models of agents, and replace a repository's default model
that is not available. If one of these models leaves the list or comes back, the stack is recreated.
Without a list (`Catalog.loaded` is false), `assignments.available` and `compatibility.kept_model` repeat the
decisions of the last open, so that an outage does not end a running session. `INFERENCE_MODEL` overrides the default model. ccx does not guess a default from
several models.

Only chat models go into the list. No server reports a model's type directly, so `_is_chat`
combines four checks: `EMBEDDING_MODEL`, also behind a provider prefix; `supported_methods`;
`architecture.output_modalities`; and the name. The name is needed because Bifrost passes on the
other two for only some providers, and not for an OpenAI-compatible server behind it. A model
without these fields and with an ordinary name counts as a chat model. `INFERENCE_MODEL` skips
all checks but the first, so that users can bring back a model that ccx leaves out by mistake.

Bifrost serves its own model list at `<root>/v1/models`, where `<root>` is the configured
path without a trailing `/v1` and `/openai`. ccx requests that first. A list with an
`extra_fields` object identifies Bifrost; otherwise ccx uses the generic list. ccx follows
`next_page_token`; if a later page fails, it keeps the loaded models and prints a warning.

For every server, the reported context sizes and output limits go into the options of the
context size plugin. For Bifrost, the tool and image support goes into the `ccx` provider in
`opencode.json`.

The gateway serves Bifrost's list at `/bifrost/v1/models`, so that checks in the container read
the same values. The route exists for every agent and server, because the gateway configuration
is part of the stack hash: a route that depended on detection would recreate the containers and
end running sessions. On other servers it returns an error or the normal list, and the check
then uses `/v1/models`.

ccx does not use the community plugin `opencode-bifrost-plugin`: its npm dependencies take
about 200 MB in each project, and the terminal part of version 0.7.0 does not load.

### Context sizes

`src/ccx/runtime/context-sizes/` is an OpenCode plugin for all endpoints. `sizes.mjs` holds
the store (`~/.ccx/context-sizes.json` in the home volume) and the comparison; `ccx open`
runs it with `docker exec`, so both follow the same rules. `server.mjs` applies the stored
size, or else the server's limits from its options. The limits are not in the provider block
of `opencode.json`: OpenCode applies that block after plugins, so it would override a size
that the user kept.
The store also holds the output limits that the user chose. `tui.mjs` watches the selected
model, shows the dialogs, and adds the `/limits` command. A limit that cannot be saved gives a
warning and does not stop `ccx open`.

### Policy model

`src/ccx/network/policy.py` loads the baseline, then `$CCX_HOME/policy.d/*.yaml`, then
`$CCX_HOME/projects/<slug>/policy.yaml`, then `$CCX_POLICY_DIR/*.yaml`. The baseline
lists `pypi.org` and `files.pythonhosted.org`. Last, ccx adds the host and port of
`INFERENCE_API_BASE_URL` with the source `settings`, unless it is an IP address or not a
valid DNS name. A missing file is not an error. Overlays only add entries. For an `http_hosts` entry that
occurs in more than one source, the first source keeps its label. The loader
rejects IP hosts, a bare `*` or broad wildcard, schemes and paths, ports outside
1 to 65535, invalid aliases, reserved aliases (`inference`, `embedding`,
`milvus`, `gitlab-api`, `egress-proxy`, and others), one alias with two different upstreams,
and gateway port collisions. Each error names the file and line. Wildcards
such as `*.example.com` give a warning.

Model traffic does not depend on these entries. ccx derives one
gateway route for each from `INFERENCE_API_BASE_URL` (and the embedding
equivalent, `EMBEDDING_API_BASE_URL`): `inference:8080` and `embedding:8081`.

`src/ccx/network/render.py` turns the policy into `squid.conf` and `nginx.conf`. Squid
evaluates, in order: deny bare IP hosts, deny the hard deny list (`dst` on the
resolved address: IPv4 private, loopback, link-local, CGNAT, `0.0.0.0/8`, and
IPv6 `::1`, `fe80::/10`, `fc00::/7`), deny non-`CONNECT`, allow each listed host
and port, deny all. A listed name that resolves to a private address is still
denied. ccx does not list `::/128` or `::ffff:0:0/96`: Squid treats those as
matching every IPv4 address. Squid does not decrypt TLS.

### Logging

With `CCX_PROXY_LOG=off` the proxy has `access_log none` and no log mount.
With `on`, only the proxy mounts the log directory (mode 0700) at
`/var/log/ccx`. A small log daemon (`logd.sh`) writes lines with five fields
(time, `allow` or `deny`, host, port, rule source) and rotates by size. The rule
source is `baseline`, `user`, `project`, `settings`, `hard-deny`, or `default` (no rule
matched). Paths, queries, headers, and bodies are not visible to the proxy
because it only sees `CONNECT`, and they are not logged.

### Sidecar scoping

**Database selection.** Claude Context 0.1.15 `MilvusConfig` has only
`address`, `username`, `password`, `token`, and `ssl`; it has no database
option. Milvus 2.5.6 `database_interceptor.go` fills an empty `DbName` in a
request from the `dbname` gRPC metadata. Decision: the gateway sets `dbname` to
the project's database `ccx_<name>_<digest8>` on every call. Each project has
its own database, and the agent configuration does not change.

**RBAC.** In Milvus 2.5.6 (`constant.go`), `CreateCollection`,
`DropCollection`, and `ShowCollections` are database-level privileges;
`RenameCollection` is cluster-level. Collection-level grants would break
indexing, because `index_codebase` (`checkCollectionLimit`) creates and drops a
`dummy_collection_<ts>`. Decision: one role per project with the built-in
privilege groups `DatabaseAdmin` and `CollectionAdmin` on its own database
only (`collection *`). See the Milvus docs on
[privileges](https://milvus.io/docs/v2.5.x/grant_privileges.md),
[users and roles](https://milvus.io/docs/v2.5.x/users_and_roles.md), and
[authentication](https://milvus.io/docs/v2.5.x/authenticate.md).
`milvus-user.yaml` sets `common.security.authorizationEnabled: true`. It also sets
`enablePublicPrivilege: false`: Milvus otherwise grants the `public` role, which every user
has, `DescribeCollection`, `ListAliases`, and `IndexDetail` on all databases at each start.
`LocalMilvusProvisioner` revokes those grants if an earlier start stored them.
Milvus has no privilege for `HasCollection`: a project that knows the exact names of another
project's database and collection can still learn that the collection exists.
`LocalMilvusProvisioner` uses the Milvus REST API on host loopback as `root`:
it changes the default root password to `MILVUS_ROOT_PASSWORD` on first use,
and creates the database, role, and grants. `CCX_ROTATE_ON_OPEN` in the ccx
home `.env` (values `on` or `off`, shipped default `off`, validated strictly)
controls the project user's password. With `off`, the user and password are
created on the first `ccx open` and reused on later opens; the credential is
stored in `projects/<slug>/credentials.json`, mode 0600 inside a 0700
directory, and `ccx close` keeps it, so close/open cycles reuse it too. With
`on`, every `ccx open` issues a new password, the previous password stops
working, and the stored copy is overwritten.
Any other value fails configuration validation with a clear error. The
tradeoff: `off` keeps the gateway configuration stable across opens, so
reopens are fast and the container stack can be reused, but the Milvus
credential lives on disk and persists across opens. Set `on` when you want
fresh credentials per open at the cost of recreating the container stack on
every open.

**gRPC filtering.** Not needed with Milvus 2.6.26 or later. Database-level RBAC
rejects a request that names another project's database in its body, so the gateway
does not parse gRPC messages. Earlier versions, and all of 2.5, check the privilege
against the `dbname` metadata but use the database in the body
(`privilege_interceptor.go`). Because the gateway always sets `dbname` to the project's
own database, every project could then read the others. `ccx verify` checks this with raw
gRPC requests; do not lower `MILVUS_IMAGE` below 2.6.26.

Import cannot use `RenameCollection` (cluster-level), so it writes rows
directly into the target collection and drops it on failure.

### Local and remote mode

`SIDECAR_MODE=local` uses the shared platform. `SIDECAR_MODE=remote` routes the
`milvus` alias to `MILVUS_REMOTE_ADDRESS` with TLS verification, and does not
start the platform. The agent configuration is the same in both modes (tested).
The remote `Provisioner` is an interface with a stub in `src/ccx/network/provision.py`. A
remote owner supplies a package with the
entry point group `ccx.provisioners`, name `remote`. Until then, remote mode
stops with a clear error.

### OpenCode outbound calls

For OpenCode, ccx sets `autoupdate: false` and `share: "disabled"` in
`opencode.json`, and `OPENCODE_DISABLE_AUTOUPDATE` and
`OPENCODE_DISABLE_MODELS_FETCH` in `runtime.env`. `OPENCODE_CONFIG_DIR` is
`/home/ccx/.config/ccx-opencode`, which must be writable because OpenCode stores its
own state there. Each open replaces it with a copy of the read-only
`/ccx-config/opencode`, then `ccx.runtime.prepare_home` adds a `package.json` that
pins `@opencode/plugin` to the image's OpenCode version and an empty `node_modules`.
This is a precaution against a dependency install at startup: OpenCode 2.6.7 also loads
the ccx plugins without these files.

ccx does not set `OPENCODE_DISABLE_SHARE`, `OPENCODE_DISABLE_LSP_DOWNLOAD`, or
`OPENCODE_DISABLE_DEFAULT_PLUGINS`: OpenCode 2.6.7 does not read them. That version
accepts an `lsp` setting but has no code that starts or downloads a language server. Its
built-in plugins include the read, edit, and shell tools, so they cannot be turned off as
a group.

Node tools use the proxy through `NODE_USE_ENV_PROXY=1`. `NO_PROXY` lists the
gateway aliases, `egress-proxy`, and localhost.

## Trust and non-goals

This is a local single-user development tool, not a hostile multi-tenant service.
Model endpoints and allowed hosts may receive code. Local Milvus requires
authentication and is bound to loopback. Anyone with Docker access can inspect
environment variables, the gateway configuration, and volumes.

Known limits:

- The isolation depends on Docker internal networks. There are no host
  firewall rules.
- An allowed public host, `pypi.org` for example, can receive data that the
  agent sends to it. Keep the baseline small.
- With the default `CCX_ROTATE_ON_OPEN=off`, the project Milvus credential
  persists in `credentials.json` on disk across opens. Set `on` to issue a
  fresh password at every open.
- There is no internal package mirror. `uv sync` needs `pypi.org` and
  `files.pythonhosted.org`. A project that uses npm needs `registry.npmjs.org`
  in a local overlay.
- OpenCode may check `registry.npmjs.org` for updates at TUI start, before it reads
  `autoupdate`. Without an npm overlay the proxy denies the request, which has no
  effect on the session.
- A `.opencode` directory that the user owns in the repository is writable, so
  OpenCode can run `bun install` there. Without npm in the policy this fails
  and OpenCode continues.
- The remote provisioner is a stub.
- An agent that can use a shell can read the GUI's password and the key of OpenCode's server, and then
  answer its own permission questions. The permission rules are not a security boundary; the container
  is.
- `ccx verify` requires Docker Engine 26 or later and fails on older versions.

Do not expose ports to the internet or mount untrusted repositories with privileged
host credentials.

Not included: distributed queues, HTTP control plane, GPU provisioning, endpoint
model serving, guaranteed offline installation, unattended destructive cleanup,
Windows-native process support, or Kubernetes.
