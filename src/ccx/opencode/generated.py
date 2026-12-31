"""Idempotent generated configuration. Secrets live in 0600 runtime.env, not JSON."""

import json
import shutil
from collections.abc import Collection, Mapping, Sequence
from pathlib import Path
from typing import Any

from ccx.agents import Agent, AgentContext, OpenCode
from ccx.config import Settings, safe_home_root
from ccx.containers.openchamber import PLUGIN as GUI_PLUGIN
from ccx.errors import CcxError
from ccx.io import atomic_write, read_json, write_json
from ccx.network.gitlab import Access
from ccx.network.models import Catalog, Model
from ccx.network.policy import GATEWAY_PORTS, GITLAB_ALIAS, PROXY_ALIAS, PROXY_PORT, Policy
from ccx.opencode import agent_files, compatibility, egm
from ccx.opencode.agent_files import Setup
from ccx.opencode.overrides import (
    legacy_rules,
    links_into,
    policies,
    poses_as,
)
from ccx.opencode.permissions import (
    BUILTIN_TEAM,
    Team,
    native,
    permission_rules,
    protected_policies,
)
from ccx.project import CONTEXT_TOOLS, GRAPH, SEMANTIC, TOOL_CHOICES, Project
from ccx.runtime.merge_request import SCRATCH

# Real keys live only in the service gateway. The agent container gets these values.
DUMMY_KEY = "ccx-gateway-managed"
INFERENCE_URL = f"http://inference:{GATEWAY_PORTS['inference']}/v1"
EMBEDDING_URL = f"http://embedding:{GATEWAY_PORTS['embedding']}/v1"
GITLAB_ADDRESS = f"{GITLAB_ALIAS}:{GATEWAY_PORTS[GITLAB_ALIAS]}"
MILVUS_ADDRESS = f"milvus:{GATEWAY_PORTS['milvus']}"
PROXY_URL = f"http://{PROXY_ALIAS}:{PROXY_PORT}"
CONTEXT_SIZES = "/opt/ccx/ccx/runtime/context-sizes"
OPENCODE_CONFIG_DIR = "/home/ccx/.config/ccx-opencode"
# Outbound calls that ccx does not need. See docs/architecture.md.
OPENCODE_FLAGS = {
    "OPENCODE_DISABLE_AUTOUPDATE": "true",
    "OPENCODE_DISABLE_MODELS_FETCH": "true",
}
# Built-in plugin with the tools that create and prompt other sessions. They never request a
# permission, so an "ask" rule has no effect on them.
CROSS_SESSION_PLUGIN = "opencode.tool.cross-session"
# Built-in plugin that applies the rules of each agent. A repository could turn it off.
AGENT_RULES_PLUGIN = "opencode.config.agent"

SEMANTIC_SERVER = "The claude-context MCP server exposes a pre-built semantic index (tools search_code, get_indexing_status, index_codebase)."
GRAPH_SERVER = "The graphify MCP server exposes a pre-built code graph (tools query_graph, get_node, get_neighbors, get_community, god_nodes, graph_stats, shortest_path)."
SEMANTIC_USE = 'Use claude-context for natural-language "where/how is X implemented" discovery.'
GRAPH_USE = "Use graphify for dependencies, call/relationship structure, module or community layout, impact analysis (what calls or depends on a symbol), and locating where a symbol lives."
ONE_TOOL = "THIS CODEBASE HAS A PRE-BUILT MCP TOOL THAT IS ALREADY CONNECTED AND COSTS NO EXTRA MODEL COMPUTE: USE IT BEFORE GREPPING OR READING MANY FILES TO UNDERSTAND THE CODEBASE."
# What agents read about the context tools, by Project.tools.
TOOL_GUIDANCE = {
    "both": f"""THIS CODEBASE HAS TWO PRE-BUILT MCP TOOLS THAT ARE ALREADY CONNECTED AND COST NO EXTRA MODEL COMPUTE: USE THEM BEFORE GREPPING OR READING MANY FILES TO UNDERSTAND THE CODEBASE. {SEMANTIC_SERVER} {GRAPH_SERVER} Consult them first.
{GRAPH_USE} {SEMANTIC_USE}
Cross-check tool results against the actual source files, because either index may be stale.
Graph mutation and semantic clear_index require explicit human approval.
Do not launch graphify watch: ccx owns the one combined file watcher.
""",
    SEMANTIC: f"""{ONE_TOOL} {SEMANTIC_SERVER} Consult it first.
{SEMANTIC_USE}
Cross-check tool results against the actual source files, because the index may be stale.
Semantic clear_index requires explicit human approval.
""",
    GRAPH: f"""{ONE_TOOL} {GRAPH_SERVER} Consult it first.
{GRAPH_USE}
Cross-check tool results against the actual source files, because the graph may be stale.
Graph mutation requires explicit human approval.
Do not launch graphify watch: ccx owns the file watcher.
""",
    "none": "",
}
SKILL_DESCRIPTION = {
    "both": "Select semantic or structural code context",
    SEMANTIC: "Find code by meaning",
    GRAPH: "Explore code structure and dependencies",
}
ENVIRONMENT_GUIDANCE = """Container project Python dependencies belong to UV_PROJECT_ENVIRONMENT, not /opt/venv or the host repository's .venv. Do not use uv pip --system or install into /opt/venv. For a large, missing, or incomplete dependency set, ask the user to finish one explicit uv sync before running tests, then use uv run --no-sync while dependencies are unchanged; never clean the uv cache in response to an interrupted sync.
The container has no GPU passthrough by default. Do not rewrite PyTorch/CUDA requirements or select a CPU-only backend without checking the project's requirements with the user.
"""


def guidance(project: Project) -> str:
    """The instructions that every agent of a project gets."""
    return TOOL_GUIDANCE[project.tools] + ENVIRONMENT_GUIDANCE


def _model_config(model: Model) -> dict[str, Any]:
    config: dict[str, Any] = {"name": model.id}
    if model.tools is not None:
        config["tool_call"] = model.tools
    if model.images is not None:
        inputs = ["text", "image"] if model.images else ["text"]
        config["modalities"] = {"input": inputs, "output": ["text"]}
    return config


def _size_options(catalog: Catalog) -> dict[str, Any]:
    # Not in the provider block: OpenCode applies limits from there after plugins, so they would
    # override a size that the user chose to keep.
    limits = {
        model.id: {"context": model.context, "output": model.output}
        for model in catalog.models
        if model.context or model.output
    }
    return {"ask": catalog.bifrost, "limits": limits}


def _servers(
    project: Project, semantic: dict[str, Any], graph: dict[str, Any]
) -> dict[str, dict[str, Any]]:
    servers = {SEMANTIC: semantic, GRAPH: graph}
    return {tool: servers[tool] for tool in TOOL_CHOICES[project.tools]}


def opencode_config(
    settings: Settings,
    project: Project,
    semantic: dict[str, Any],
    graph: dict[str, Any],
    catalog: Catalog | None = None,
    team: Team = BUILTIN_TEAM,
    trusted: Collection[str] | None = None,
    guides: Sequence[str] = (),
) -> dict[str, Any]:
    """trusted is as for permission_rules. The default is the project's context tools. guides are
    files of the repository with instructions, if OpenCode does not read them by itself."""
    mcp = _servers(project, semantic, graph)
    model = settings.get("INFERENCE_MODEL")
    start = settings.get("CCX_START_AGENT")
    catalog = catalog or Catalog((Model(model),) if model else ())
    adapter = egm.config()
    # The user can give egm another role, with other limits.
    designer = any(m.name == egm.AGENT and m.role.name == "designer" for m in team.members)
    return {
        "$schema": "https://opencode.ai/config.json",
        "autoupdate": False,
        "disabled_providers": list(compatibility.BLOCKED_PROVIDERS),
        "share": "disabled",
        # Without a default, OpenCode uses its own model selection.
        **({"model": f"ccx/{model}"} if model else {}),
        # OpenCode uses its own default if there is no such agent.
        **({"default_agent": start} if start else {}),
        "provider": {
            "ccx": {
                "npm": "@ai-sdk/openai-compatible",
                "name": "Bifrost" if catalog.bifrost else "CCX inference",
                "options": {
                    "baseURL": INFERENCE_URL,
                    "apiKey": "{env:CCX_INFERENCE_API_KEY}",
                },
                "models": {entry.id: _model_config(entry) for entry in catalog.models},
            }
        },
        "plugins": [{"package": CONTEXT_SIZES, "options": _size_options(catalog)}],
        # Its default agent is left out, and its plugin is in the managed settings.
        **{key: adapter[key] for key in ("skills", "commands")},
        "agents": egm.agents(designer),
        "mcp": mcp,
        "permission": permission_rules(
            settings.values.get("CCX_AGENT_PERMISSIONS", ""),
            team.readers,
            TOOL_CHOICES[project.tools] if trusted is None else trusted,
        ),
        "instructions": ["/ccx-config/CONTEXT.md", "/ccx-config/EGM.md", *guides],
    }


def managed_config(
    settings: Settings,
    enforce: bool = False,
    team: Team = BUILTIN_TEAM,
    trusted: Collection[str] = CONTEXT_TOOLS,
    pinned: Mapping[str, Any] | None = None,
    model: str = "",
    start: str = "",
    gui: bool = False,
) -> dict[str, Any]:
    """OpenCode's managed settings, mounted at /etc/opencode.

    OpenCode loads them after the repository's own config, so a repository cannot undo them. They
    hold what the level denies, the limits of each agent's role, and the models that the user chose
    for agents. With enforce, they also hold the level's questions. That is not the default, because
    OpenCode then offers no "Allow always".
    trusted is as for permission_rules. pinned are MCP servers that a repository cannot replace.
    model replaces the default model of a repository, if that one is not available, and start its
    default agent, if the user prefers ccx's. gui is whether the project uses OpenChamber.
    """
    level = settings.values.get("CCX_AGENT_PERMISSIONS", "")
    # Anything but an explicit "full" stays limited.
    limited = settings.values.get("CCX_AGENT_DELEGATION") != "full"
    rules, models = team.rules(level, limited), team.models
    # OpenCode's agent() in scripts. It checks the same rules and depth as the subagent tool.
    scripts = settings.values.get("CCX_AGENT_SCRIPTS", "").lower() == "true"
    statements = policies(legacy_rules(permission_rules(level, team.readers, trusted)))
    if not enforce:
        statements = [item for item in statements if item["action"] == "tool.use"]
    config: dict[str, Any] = {
        "$schema": "https://opencode.ai/config.json",
        # EGM's guard is here because a repository could turn it off, too.
        "plugins": [AGENT_RULES_PLUGIN, *egm.config()["plugins"]],
        # "enabled_providers" in a repository would otherwise deny ccx's provider, the only one.
        "policies": [
            {"action": "provider.use", "resource": "ccx", "effect": "allow"},
            *statements,
            *protected_policies(level),
        ],
        "agents": {
            # OpenCode merges these with the agent's other settings.
            name: {
                **({"permissions": native(rules[name])} if name in rules else {}),
                **({"model": f"ccx/{models[name]}"} if name in models else {}),
            }
            for name in dict.fromkeys([*rules, *models])
        },
        **({"mcp": dict(pinned)} if pinned else {}),
        **({"model": f"ccx/{model}"} if model else {}),
        **({"default_agent": start} if start else {}),
    }
    if limited:
        config["plugins"].append(f"-{CROSS_SESSION_PLUGIN}")
        if gui:  # One click there adds a plugin with tools that start and prompt sessions, too.
            config["plugins"].append(f"-{GUI_PLUGIN}")
        config["automations"] = False
        # Two levels; roles let only read-only agents start on the second. OpenCode uses only this
        # "experimental" block, except for all_flags, which would turn on the other experiments.
        config["experimental"] = {
            "subagent_depth": 2,
            "all_flags": False,
            "codemode_agents": scripts,
        }
    elif scripts:  # Otherwise the repository's own block counts.
        config["experimental"] = {"codemode_agents": True}
    return config


def gitlab_environment(access: Access) -> dict[str, str]:
    """What glab and ccx-mr need. They reach GitLab only through the gateway."""
    if not access.projects:
        return {"CCX_GITLAB_PROBLEM": access.problem} if access.problem else {}
    return {
        "CCX_GITLAB_URL": access.url,
        "CCX_GITLAB_PROJECTS": ",".join(access.projects),
        "GITLAB_HOST": access.host,
        "GITLAB_API_HOST": GITLAB_ADDRESS,
        "GLAB_API_PROTOCOL": "http",
        "GITLAB_TOKEN": DUMMY_KEY,  # glab sends no request without one.
        "GLAB_NO_PROMPT": "true",
        "GLAB_CHECK_UPDATE": "false",
        "GLAB_SEND_TELEMETRY": "false",
    }


def write_project_files(
    settings: Settings,
    project: Project,
    state: Path,
    semantic: dict[str, Any],
    graph: dict[str, Any],
    agent: Agent | None = None,
    policy: Policy | None = None,
    catalog: Catalog | None = None,
    enforce_permissions: bool = False,
    team: Team = BUILTIN_TEAM,
    posing: tuple[str, ...] = (),
    setup: Setup = Setup(),  # noqa: B008 (frozen)
) -> None:
    """Write agent files to state/agent (mounted read-only) and runtime.env to state.

    The agent container mounts only state/agent. It never sees runtime.env as a file,
    the policy files, the rendered proxy and gateway configs, or the proxy log.
    """
    servers = _servers(project, semantic, graph)
    config = state / "agent"
    config.mkdir(parents=True, exist_ok=True, mode=0o700)
    (agent or OpenCode()).configure(
        AgentContext(
            settings,
            project,
            config,
            servers,
            policy,
            catalog or Catalog(),
            enforce_permissions,
            posing,
            setup,
            team,
        )
    )
    atomic_write(config / "CONTEXT.md", guidance(project), 0o644)
    aliases = ["inference"] + (["embedding", "milvus"] if project.semantic_enabled else [])
    access = policy.gitlab if policy else Access()
    aliases += [GITLAB_ALIAS] if access.projects else []
    aliases += [s.alias for s in (policy.tcp if policy else [])]
    no_proxy = ",".join([*aliases, PROXY_ALIAS, "localhost", "127.0.0.1"])
    included: dict[str, str] = {}
    # Not whether the directory exists now: a change here recreates the project's containers.
    if project.graph_enabled or (project.semantic_enabled and project.graph_kept):
        included["CCX_GRAPH_OUT"] = project.graph_out
    if project.semantic_enabled:
        included |= {
            "OPENAI_API_KEY": DUMMY_KEY,
            "OPENAI_BASE_URL": EMBEDDING_URL,
            "EMBEDDING_PROVIDER": "OpenAI",
            "EMBEDDING_MODEL": settings.get("EMBEDDING_MODEL"),
            "SAME_EMBEDDING_COSINE": settings.get("SAME_EMBEDDING_COSINE"),
            "MILVUS_ADDRESS": MILVUS_ADDRESS,
            "MILVUS_TOKEN": DUMMY_KEY,
            "HYBRID_MODE": "false",
            "CCX_CONTEXT_VERSION": settings.get("CLAUDE_CONTEXT_VERSION"),
        }
    if project.graph_enabled:
        included |= {
            "CCX_GRAPH_ENABLED": "true",
            "CCX_GRAPH_SEMANTIC": settings.get("GRAPHIFY_SEMANTIC_EXTRACTION"),
            "CCX_GRAPH_VERSION": settings.get("GRAPHIFY_VERSION"),
            "GRAPHIFY_OUT": project.graph_out,
            "GRAPHIFY_NO_TIPS": "1",
        }
    values = {
        "HOME": str(safe_home_root()),
        "CCX_SAFE_HOME": str(safe_home_root()),
        "OPENCODE_CONFIG": "/ccx-config/opencode.json",
        "OPENCODE_CONFIG_DIR": OPENCODE_CONFIG_DIR,
        **OPENCODE_FLAGS,
        "HTTP_PROXY": PROXY_URL,
        "HTTPS_PROXY": PROXY_URL,
        "http_proxy": PROXY_URL,
        "https_proxy": PROXY_URL,
        "NO_PROXY": no_proxy,
        "no_proxy": no_proxy,
        # Node 22 fetch() honors the proxy variables only with this flag.
        "NODE_USE_ENV_PROXY": "1",
        "CCX_PROJECT_PATH": project.mount,
        "CCX_INFERENCE_API_KEY": DUMMY_KEY,
        "CCX_INFERENCE_BASE_URL": INFERENCE_URL,
        "CCX_INFERENCE_MODEL": settings.get("INFERENCE_MODEL"),
        "CCX_INDEX_TIMEOUT": settings.get("INDEX_TIMEOUT_SECONDS"),
        # Flush python/graphify output per line so the host streams build progress live.
        "PYTHONUNBUFFERED": "1",
        **included,
        **gitlab_environment(access),
        **({} if setup.repository else {"OPENCODE_CONFIG_PROJECT_DISABLE": "1"}),
    }
    for key in (
        "UV_CACHE_DIR",
        "UV_PROJECT_ENVIRONMENT",
        "UV_HTTP_TIMEOUT",
        "UV_CONCURRENT_DOWNLOADS",
        "UV_LINK_MODE",
    ):
        values[key] = settings.get(key)
    # Cache and project paths were validated by settings.load(); forward them
    # unchanged (they already sit under CCX_SAFE_HOME, matching HOME).
    if any("\n" in v or "\r" in v for v in values.values()):
        raise CcxError("Environment values must not contain line breaks.")
    atomic_write(state / "runtime.env", "".join(f"{k}={v}\n" for k, v in values.items()))
    if project.graph_enabled and not settings.boolean("GRAPHIFY_COMMIT_OUTPUT"):
        update_ignore(project, [f"/{project.graph_out}/"])
    if access.projects:
        update_ignore(project, [f"/{SCRATCH}/"])


def write_opencode_files(context: AgentContext) -> None:
    from ccx.opencode.plugins import render

    render(context.state.parent)
    project = context.project
    # A server with exactly the name of ccx's is replaced. Others can still win over single tools.
    doubtful = {poses_as(name) for name in context.posing if name not in context.servers}
    replaced = context.setup.repository and compatibility.replaced_model(
        project.path, context.catalog, context.policy
    )
    trusted = [tool for tool in TOOL_CHOICES[project.tools] if tool not in doubtful]
    pinned = {name: context.servers[name] for name in context.posing if name in context.servers}
    atomic_write(context.state / "EGM.md", egm.INSTRUCTIONS, 0o644)
    update_ignore(project, [f"/{egm.SCRATCH}/"])
    write_json(
        context.state / "opencode.json",
        opencode_config(
            context.settings,
            project,
            context.servers.get(SEMANTIC, {}),
            context.servers.get(GRAPH, {}),
            context.catalog if context.catalog.models else None,
            context.team,
            trusted,
            [] if context.setup.repository else guides(project),
        ),
    )
    write_json(
        context.state / "managed/opencode.json",
        managed_config(
            context.settings,
            context.enforce_permissions,
            context.team,
            trusted,
            pinned,
            context.settings.get("INFERENCE_MODEL") if replaced else "",
            context.setup.start,
            project.gui,
        ),
    )
    # OPENCODE_CONFIG_DIR is read-only in the container, so OpenCode skips its
    # dependency install there. Nothing is written to the repository's .opencode.
    base = context.state / "opencode"
    atomic_write(base / "plugins/ccx-context.js", plugin(project), 0o644)
    # OpenCode's global folder in the container is a copy of this one. The link leads to files that
    # are mounted there read-only, at the same path.
    (base / "agents").unlink(missing_ok=True)
    if context.setup.shared:
        (base / "agents").symlink_to(context.state.parent / agent_files.RENDERED)
    if project.tools == "none":
        shutil.rmtree(base / "skills/ccx-context", ignore_errors=True)
    else:
        atomic_write(base / "skills/ccx-context/SKILL.md", skill(project), 0o644)


def guides(project: Project) -> list[str]:
    """The repository's instructions for agents. OpenCode ignores them with its other config, but
    they describe the project and not OpenCode."""
    names = (name for name in ("AGENTS.md", "CLAUDE.md") if (project.path / name).is_file())
    return [f"{project.mount}/{name}" for name in names][:1]


def skill(project: Project) -> str:
    description = SKILL_DESCRIPTION[project.tools]
    return f"---\nname: ccx-context\ndescription: {description}\n---\n{guidance(project)}"


def plugin(project: Project) -> str:
    return (
        'import { Plugin } from "@opencode/plugin"\n\n'
        "export default Plugin.define({\n"
        '  id: "ccx-context",\n'
        "  async setup(ctx) {\n"
        '    await ctx.session.hook("context", (event) => {\n'
        f'      event.system.push({{ type: "text", text: {json.dumps(guidance(project))} }});\n'
        "    })\n"
        "  }\n"
        "})\n"
    )


def update_ignore(project: Project, patterns: list[str]) -> None:
    ignore = project.path / ".gitignore"
    if ignore.is_symlink():
        raise CcxError("Refusing symlink .gitignore.")
    text = ignore.read_text() if ignore.exists() else ""
    missing = [p for p in patterns if p not in text.splitlines()]
    if missing:
        atomic_write(
            ignore,
            text.rstrip("\n") + "\n\n# ccx generated artifacts\n" + "\n".join(missing) + "\n",
            0o644,
        )


def unlink_shared_agents(settings: Settings, project: Project, state: Path) -> None:
    """Remove the links that an older ccx recorded in state, then drop the record.

    Only links to the shared agents are removed; the project's own files and links
    are left alone. Safe to call when no record exists.
    """
    record_path = state / "shared-agents.json"
    if not record_path.exists():
        return
    names = read_json(record_path)
    target_dir = project.path / ".opencode" / "agents"
    for name in names:
        target = target_dir / name
        if links_into(target, state / agent_files.RENDERED, settings.home / "agents"):
            target.unlink()
    record_path.unlink(missing_ok=True)
