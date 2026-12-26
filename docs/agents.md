# Adding a coding harness

Implement the two methods of `ccx.agents.Agent` in a host Python package.
ccx owns registration, Docker, credentials, indexing, graph selection, and the watcher.
The adapter translates context into native harness configuration and returns a launch argv.

```python
from ccx.agents import AgentContext
from ccx.config import Settings
from ccx.io import write_json
from ccx.project import Project


class MyHarness:
    def configure(self, context: AgentContext) -> None:
        # Example for a harness that accepts standard stdio MCP server definitions.
        servers = {
            name: {"command": s["command"][0], "args": s["command"][1:]}
            for name, s in context.servers.items()
        }
        write_json(context.state / "my-harness.json", {"mcpServers": servers})

    def command(self, settings: Settings, project: Project) -> list[str]:
        return ["my-harness", "--config", "/ccx-config/my-harness.json"]
```

Register the class (or another zero-argument factory) in your package:

```toml
[project.entry-points."ccx.agents"]
my-harness = "my_package.adapter:MyHarness"
```

Install the package in ccx's host Python environment, for example with
`uv tool install --force --python 3.12 --with my-package /path/to/ccx`. Install its
executable in the project image, for example by customizing the initialized Dockerfile. Run
`ccx open . --agent my-harness --rebuild`. A third-party entry point executes
trusted code on the host; only install adapters you trust. Built-in names are reserved.

`configure` runs under the project lock before Docker startup, including for
`--no-interactive`. It must be idempotent. `context.state`
(`projects/<slug>/agent/` on the host) is mounted read-only at `/ccx-config`; write namespaced config there, not into user-owned
harness files. `context.allows(host, port)` reports whether the project's egress
policy permits a host; use it before registering a remote server. Only enabled servers are supplied. Their command arrays use
container paths and timeouts are milliseconds. Translate units, forward the
required runtime environment for stdio children, and restrict or gate mutations
according to the harness's permissions model. The example shows configuration
shape only, not a permission policy.

ccx's permission levels and roles are for OpenCode. For other harnesses, ccx asks no
permission questions, `--permissions` is an error, and `context.team` holds only OpenCode's
built-in agents. `context.settings.get("CCX_AGENT_PERMISSIONS")` is the user's default level, if
the harness has something similar.

`context.catalog.models` holds the models that the inference endpoint lists. The default model is
`context.settings.get("INFERENCE_MODEL")`. It is empty if the user set none and the
endpoint lists several; then `CCX_INFERENCE_MODEL` is empty too. Raise `CcxError` in
`configure` if the harness needs a default.

`command` runs only for interactive opening. Return arguments, not shell text;
Docker sets the working directory to `project.mount`. Point the harness at
`/ccx-config/CONTEXT.md` and use the container's `CCX_INFERENCE_BASE_URL`,
`CCX_INFERENCE_MODEL`, and `CCX_INFERENCE_API_KEY`. The key is a placeholder: the
service gateway adds the real credential, which never enters the container. When the
command returns successfully, ccx stops the watcher and removes the project containers
unless `--keep-alive` was given. See `src/ccx/agents.py` for the built-in
OpenCode adapter.
