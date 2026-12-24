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

Install the package in ccx's host Python environment (for example with
`uv tool inject code-context-cli my-package`). Install its executable in the
project image, for example by customizing the initialized Dockerfile. Run
`ccx open . --agent my-harness --rebuild`. A third-party entry point executes
trusted code on the host; only install adapters you trust. Built-in names are reserved.

`configure` runs under the project lock before Docker startup, including for
`--no-interactive`. It must be idempotent. The host state directory is mounted
read-only at `/ccx-config`; write namespaced config there, not into user-owned
harness files. Only enabled servers are supplied. Their command arrays use
container paths and timeouts are milliseconds. Translate units, forward the
required runtime environment for stdio children, and restrict or gate mutations
according to the harness's permissions model. The example shows configuration
shape only, not a permission policy.

`command` runs only for interactive opening. Return arguments, not shell text;
Docker sets the working directory to `project.mount`. Point the harness at
`/ccx-config/CONTEXT.md` and use the container's `CCX_INFERENCE_BASE_URL`,
`CCX_INFERENCE_MODEL`, and `CCX_INFERENCE_API_KEY` rather than embedding secrets.
Embedding credentials are separate. See `src/ccx/agents.py` for both built-ins.
