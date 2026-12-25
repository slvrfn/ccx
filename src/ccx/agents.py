"""Host-side harness SPI. Installed packages may publish a ccx.agents entry point."""

from dataclasses import dataclass
from importlib.metadata import entry_points
from pathlib import Path
from typing import Any, Protocol, cast

from ccx.config import Settings
from ccx.errors import CcxError
from ccx.graph.serve import READ_TOOLS
from ccx.io import write_json
from ccx.models import Catalog
from ccx.policy import Policy
from ccx.project import Project

WEB_SEARCH_HOST = "mcp.exa.ai"


@dataclass(frozen=True)
class AgentContext:
    settings: Settings
    project: Project
    state: Path  # writable host path, mounted at /ccx-config (read-only) in the container
    servers: dict[str, dict[str, Any]]  # enabled local MCP servers; command is an argv list
    policy: Policy | None = None  # merged egress policy; None means the baseline only
    catalog: Catalog = Catalog()  # selectable models; empty means INFERENCE_MODEL only

    def allows(self, host: str, port: int = 443) -> bool:
        return self.policy is not None and self.policy.allows(host, port)


class Agent(Protocol):
    def configure(self, context: AgentContext) -> None: ...
    def command(self, settings: Settings, project: Project) -> list[str]: ...


class OpenCode:
    def configure(self, context: AgentContext) -> None:
        from ccx.generated import write_opencode_files

        write_opencode_files(context)

    def command(self, settings: Settings, project: Project) -> list[str]:
        return ["opencode", project.mount]


class Pi:
    def configure(self, context: AgentContext) -> None:
        if not context.settings.get("INFERENCE_MODEL"):
            raise CcxError(
                "Pi needs one model, and the inference endpoint lists several. Set INFERENCE_MODEL."
            )
        servers: dict[str, Any] = {}
        for name, server in context.servers.items():
            command, *args = server["command"]
            allowed = READ_TOOLS if name == "graphify" else ("search_code", "get_indexing_status")
            servers[name] = {
                "command": command,
                "args": args,
                "timeout": server["timeout"] / 1000,
                "exposure": "hidden",
                "toolExposure": dict.fromkeys(allowed, "direct"),
                "env": {
                    k: "${" + k + "}"
                    for k in (
                        "PYTHONPATH",
                        "CCX_PROJECT_PATH",
                        "CCX_GRAPH_OUT",
                        "CCX_INDEX_TIMEOUT",
                        "EMBEDDING_PROVIDER",
                        "EMBEDDING_MODEL",
                        "SAME_EMBEDDING_COSINE",
                        "OPENAI_BASE_URL",
                        "OPENAI_API_KEY",
                        "MILVUS_ADDRESS",
                        "HYBRID_MODE",
                    )
                },
            }
        # Web search reaches a public host through the egress proxy. Register it only
        # when a local overlay allows that host, so a normal session has no denied request.
        if context.allows(WEB_SEARCH_HOST):
            servers["web"] = {
                "url": f"https://{WEB_SEARCH_HOST}/mcp?tools=web_search_exa",
                "exposure": "hidden",
                "toolExposure": {"web_search_exa": "direct"},
            }
        write_json(context.state / "pi-servers.json", servers)

    def command(self, settings: Settings, project: Project) -> list[str]:
        return [
            "pi",
            "-e",
            "/opt/ccx/ccx/runtime/pi-context.mjs",
            "-e",
            "/opt/ccx/ccx/runtime/pi-subagent.mjs",
            "--model",
            "ccx/" + settings.get("INFERENCE_MODEL"),
            "--append-system-prompt",
            "/ccx-config/CONTEXT.md",
        ]


BUILTINS: dict[str, type[Agent]] = {"opencode": OpenCode, "pi": Pi}


def agent_names() -> list[str]:
    return sorted(set(BUILTINS) | {ep.name for ep in entry_points(group="ccx.agents")})


def get_agent(name: str) -> Agent:
    if name in BUILTINS:
        return BUILTINS[name]()
    matches = list(entry_points(group="ccx.agents", name=name))
    if len(matches) != 1:
        raise CcxError(
            f"Unknown or ambiguous agent {name!r}. Available: {', '.join(agent_names())}"
        )
    return cast(Agent, matches[0].load()())
