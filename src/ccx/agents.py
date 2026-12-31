"""Host-side harness SPI. Installed packages may publish a ccx.agents entry point."""

from dataclasses import dataclass
from importlib.metadata import entry_points
from pathlib import Path
from typing import Any, Protocol, cast

from ccx.config import Settings
from ccx.errors import CcxError
from ccx.network.models import Catalog
from ccx.network.policy import Policy
from ccx.opencode.agent_files import Setup
from ccx.opencode.permissions import BUILTIN_TEAM, Team
from ccx.project import Project


@dataclass(frozen=True)
class AgentContext:
    settings: Settings
    project: Project
    state: Path  # writable host path, mounted at /ccx-config (read-only) in the container
    servers: dict[str, dict[str, Any]]  # enabled local MCP servers; command is an argv list
    policy: Policy | None = None  # merged egress policy; None means the baseline only
    catalog: Catalog = Catalog()  # selectable models; empty means INFERENCE_MODEL only
    enforce_permissions: bool = False  # hold the repository's own config to ccx's rules
    # The repository's MCP servers that can pass as ccx's, unless the user allowed that.
    posing: tuple[str, ...] = ()
    setup: Setup = Setup()  # Which agents and config OpenCode gets
    team: Team = BUILTIN_TEAM  # OpenCode's agents and their roles; other adapters ignore it

    def allows(self, host: str, port: int = 443) -> bool:
        return self.policy is not None and self.policy.allows(host, port)


class Agent(Protocol):
    def configure(self, context: AgentContext) -> None: ...
    def command(self, settings: Settings, project: Project) -> list[str]: ...


class OpenCode:
    def configure(self, context: AgentContext) -> None:
        from ccx.opencode.generated import write_opencode_files

        write_opencode_files(context)

    def command(self, settings: Settings, project: Project) -> list[str]:
        return ["opencode", project.mount]


BUILTINS: dict[str, type[Agent]] = {"opencode": OpenCode}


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
