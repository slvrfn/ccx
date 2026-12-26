"""Idempotent generated configuration. Secrets live in 0600 runtime.env, not JSON."""

import json
from pathlib import Path
from typing import Any

from ccx.agents import Agent, AgentContext, OpenCode
from ccx.config import Settings, safe_home_root
from ccx.errors import CcxError
from ccx.graph.serve import READ_TOOLS
from ccx.io import atomic_write, read_json, write_json
from ccx.models import Catalog, Model
from ccx.overrides import legacy_rules, policies
from ccx.policy import GATEWAY_PORTS, PROXY_ALIAS, PROXY_PORT, Policy
from ccx.project import Project

# Real keys live only in the service gateway. The agent container gets these values.
DUMMY_KEY = "ccx-gateway-managed"
INFERENCE_URL = f"http://inference:{GATEWAY_PORTS['inference']}/v1"
EMBEDDING_URL = f"http://embedding:{GATEWAY_PORTS['embedding']}/v1"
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
LEGACY_FILES = ("opencode.json", "CONTEXT.md")

GUIDANCE = """THIS CODEBASE HAS TWO PRE-BUILT MCP TOOLS THAT ARE ALREADY CONNECTED AND COST NO EXTRA MODEL COMPUTE: USE THEM BEFORE GREPPING OR READING MANY FILES TO UNDERSTAND THE CODEBASE. The claude-context MCP server exposes a pre-built semantic index (tools search_code, get_indexing_status, index_codebase). The graphify MCP server exposes a pre-built code graph (tools query_graph, get_node, get_neighbors, get_community, god_nodes, graph_stats, shortest_path). Consult them first.
Use graphify for dependencies, call/relationship structure, module or community layout, impact analysis (what calls or depends on a symbol), and locating where a symbol lives. Use claude-context for natural-language "where/how is X implemented" discovery.
Cross-check tool results against the actual source files, because either index may be stale.
Graph mutation and semantic clear_index require explicit human approval.
Do not launch graphify watch: ccx owns the one combined file watcher.
Container project Python dependencies belong to UV_PROJECT_ENVIRONMENT, not /opt/venv or the host repository's .venv. Do not use uv pip --system or install into /opt/venv. For a large, missing, or incomplete dependency set, ask the user to finish one explicit uv sync before running tests, then use uv run --no-sync while dependencies are unchanged; never clean the uv cache in response to an interrupted sync.
The container has no GPU passthrough by default. Do not rewrite PyTorch/CUDA requirements or select a CPU-only backend without checking the project's requirements with the user.
"""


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


def permission_rules(settings: Settings) -> dict[str, Any]:
    """The policy for CCX_AGENT_PERMISSIONS, in the format of OpenCode's "permission" key."""
    # settings.get() raises on a missing key; validation in config.py guarantees
    # CCX_AGENT_PERMISSIONS, so the fallback here is defensive only.
    mode = settings.values.get("CCX_AGENT_PERMISSIONS") or "permissive"
    if mode == "strict":
        permission: dict[str, Any] = {
            "*": "ask",
            "read": "allow",
            "glob": "allow",
            "grep": "allow",
            "claude-context_*": "ask",
            "claude-context_search_code": "allow",
            "claude-context_get_indexing_status": "allow",
            "claude-context_index_codebase": "allow",
            "claude-context_clear_index": "ask",
            "graphify_*": "ask",
        }
    else:
        # Permissive default for the contained agent environment: allow most
        # tools and bash commands, but git state-changing commands and
        # destructive MCP tools still require approval.
        permission = {
            "*": "allow",
            "claude-context_clear_index": "ask",
            "graphify_*": "ask",
            "webfetch": "deny",
            "websearch": "deny",
            "task": {
                "*": "ask",
                "explore": "allow",
                "general": "allow",
                "builder": "allow",
                "test-writer": "ask",
                "code-reviewer": "allow",
            },
            "bash": {
                "*": "allow",
                "git add*": "ask",
                "git am*": "ask",
                "git apply*": "ask",
                "git bisect*": "ask",
                "git checkout*": "ask",
                "git cherry-pick*": "ask",
                "git clean*": "ask",
                "git commit*": "ask",
                "git config*": "ask",
                "git fast-import*": "ask",
                "git filter-branch*": "ask",
                "git filter-repo*": "ask",
                "git gc*": "ask",
                "git merge*": "ask",
                "git mv*": "ask",
                "git notes*": "ask",
                "git prune*": "ask",
                "git pull*": "ask",
                "git push*": "ask",
                "git rebase*": "ask",
                "git reflog*": "ask",
                "git replace*": "ask",
                "git restore*": "ask",
                "git revert*": "ask",
                "git rm*": "ask",
                "git reset*": "ask",
                "git stash*": "ask",
                "git submodule*": "ask",
                "git switch*": "ask",
                "git symbolic-ref*": "ask",
                "git tag*": "ask",
                "git update-ref*": "ask",
                "git worktree*": "ask",
                "rm *": "ask",
                "rm -rf*": "deny",
                "rm -fr*": "deny",
                "find * -delete*": "ask",
                "dd *": "ask",
                "curl * | *": "deny",
                "wget * | *": "deny",
                "eval *": "ask",
            },
        }
    permission.update({f"graphify_{name}": "allow" for name in READ_TOOLS})
    return permission


def opencode_config(
    settings: Settings,
    project: Project,
    semantic: dict[str, Any],
    graph: dict[str, Any],
    catalog: Catalog | None = None,
) -> dict[str, Any]:
    mcp = {"claude-context": semantic}
    if project.graph_enabled:
        mcp["graphify"] = graph
    model = settings.get("INFERENCE_MODEL")
    catalog = catalog or Catalog((Model(model),) if model else ())
    return {
        "$schema": "https://opencode.ai/config.json",
        "autoupdate": False,
        "disabled_providers": ["openai", "anthropic", "gemini", "opencode"],
        "share": "disabled",
        # Without a default, OpenCode uses its own model selection.
        **({"model": f"ccx/{model}"} if model else {}),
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
        "mcp": mcp,
        "permission": permission_rules(settings),
        "instructions": ["/ccx-config/CONTEXT.md"],
    }


def managed_config(settings: Settings, enforce: bool = False) -> dict[str, Any]:
    """OpenCode's managed settings, mounted at /etc/opencode.

    OpenCode loads them after the repository's own config, so a repository cannot undo them.
    With enforce, that includes the permission rules. It is not the default, because OpenCode
    then offers no "Allow always" for them.
    """
    config: dict[str, Any] = {"$schema": "https://opencode.ai/config.json"}
    # Anything but an explicit "full" stays limited.
    if settings.values.get("CCX_AGENT_DELEGATION") != "full":
        config |= {
            "automations": False,
            "experimental": {"subagent_depth": 1},
            "plugins": [f"-{CROSS_SESSION_PLUGIN}"],
        }
    if enforce:
        config["policies"] = policies(legacy_rules(permission_rules(settings)))
    return config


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
) -> None:
    """Write agent files to state/agent (mounted read-only) and runtime.env to state.

    The agent container mounts only state/agent. It never sees runtime.env as a file,
    the policy files, the rendered proxy and gateway configs, or the proxy log.
    """
    servers = {"claude-context": semantic}
    if project.graph_enabled:
        servers["graphify"] = graph
    config = state / "agent"
    config.mkdir(parents=True, exist_ok=True, mode=0o700)
    for name in LEGACY_FILES:  # Older layouts kept these in the state root.
        (state / name).unlink(missing_ok=True)
    (agent or OpenCode()).configure(
        AgentContext(
            settings, project, config, servers, policy, catalog or Catalog(), enforce_permissions
        )
    )
    atomic_write(config / "CONTEXT.md", GUIDANCE, 0o644)
    aliases = ["inference", "embedding", "milvus"] + [
        s.alias for s in (policy.tcp if policy else [])
    ]
    no_proxy = ",".join([*aliases, PROXY_ALIAS, "localhost", "127.0.0.1"])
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
        "CCX_GRAPH_OUT": project.graph_out,
        "CCX_GRAPH_ENABLED": str(project.graph_enabled).lower(),
        "CCX_INFERENCE_API_KEY": DUMMY_KEY,
        "CCX_INFERENCE_BASE_URL": INFERENCE_URL,
        "CCX_INFERENCE_MODEL": settings.get("INFERENCE_MODEL"),
        "OPENAI_API_KEY": DUMMY_KEY,
        "OPENAI_BASE_URL": EMBEDDING_URL,
        "EMBEDDING_PROVIDER": "OpenAI",
        "EMBEDDING_MODEL": settings.get("EMBEDDING_MODEL"),
        "SAME_EMBEDDING_COSINE": settings.get("SAME_EMBEDDING_COSINE"),
        "MILVUS_ADDRESS": MILVUS_ADDRESS,
        "MILVUS_TOKEN": DUMMY_KEY,
        "HYBRID_MODE": "false",
        "CCX_INDEX_TIMEOUT": settings.get("INDEX_TIMEOUT_SECONDS"),
        # Flush python/graphify output per line so the host streams build progress live.
        "PYTHONUNBUFFERED": "1",
        "CCX_GRAPH_SEMANTIC": settings.get("GRAPHIFY_SEMANTIC_EXTRACTION"),
        "CCX_GRAPH_VERSION": settings.get("GRAPHIFY_VERSION"),
        "CCX_CONTEXT_VERSION": settings.get("CLAUDE_CONTEXT_VERSION"),
        "GRAPHIFY_OUT": project.graph_out,
        "GRAPHIFY_NO_TIPS": "1",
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
    if not settings.boolean("GRAPHIFY_COMMIT_OUTPUT"):
        update_ignore(project, [f"/{project.graph_out}/"])


def write_opencode_files(context: AgentContext) -> None:
    from ccx.plugins import render

    render(context.state.parent)
    project = context.project
    write_json(
        context.state / "opencode.json",
        opencode_config(
            context.settings,
            project,
            context.servers["claude-context"],
            context.servers.get("graphify", {}),
            context.catalog if context.catalog.models else None,
        ),
    )
    write_json(
        context.state / "managed/opencode.json",
        managed_config(context.settings, context.enforce_permissions),
    )
    # OPENCODE_CONFIG_DIR is read-only in the container, so OpenCode skips its
    # dependency install there. Nothing is written to the repository's .opencode.
    base = context.state / "opencode"
    files = {
        "skills/ccx-context/SKILL.md": SKILL,
        "plugins/ccx-context.js": PLUGIN,
    }
    for relative, content in files.items():
        atomic_write(base / relative, content, 0o644)
    remove_legacy_opencode_files(project)


SKILL = (
    "---\nname: ccx-context\ndescription: Select semantic or structural code context\n---\n"
    + GUIDANCE
)
PLUGIN = (
    'import { Plugin } from "@opencode/plugin"\n\n'
    "export default Plugin.define({\n"
    '  id: "ccx-context",\n'
    "  async setup(ctx) {\n"
    '    await ctx.session.hook("context", (event) => {\n'
    f'      event.system.push({{ type: "text", text: {json.dumps(GUIDANCE)} }});\n'
    "    })\n"
    "  }\n"
    "})\n"
)


def remove_legacy_opencode_files(project: Project) -> None:
    """Remove files that earlier ccx versions wrote to <repo>/.opencode.

    Keep anything user-owned.
    """
    base = project.path / ".opencode"
    if base.is_symlink() or not base.is_dir():
        return
    for relative, markers in (
        ("skills/ccx-context/SKILL.md", ("name: ccx-context",)),
        ("plugins/ccx-context.js", ("export const CcxContext", 'id: "ccx-context"')),
    ):
        path = base / relative
        if any(p.is_symlink() for p in (path, path.parent, path.parent.parent)):
            continue
        if not path.is_file():
            continue
        head = path.read_text(errors="replace")[:200]
        if any(marker in head for marker in markers):
            path.unlink()
    for directory in (base / "skills/ccx-context", base / "skills", base / "plugins", base):
        if directory.is_dir() and not directory.is_symlink() and not any(directory.iterdir()):
            directory.rmdir()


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


def link_shared_agents(settings: Settings, project: Project, state: Path) -> list[Path]:
    """Symlink shared OpenCode agents into the project, never overwriting user-owned ones.

    Reads custom agents from ``settings.home / "agents"`` and symlinks each
    ``*.md`` file into ``project.path / ".opencode" / "agents"``. Any agent name
    that already exists in the project is skipped. Returns the created targets
    and records their names in ``state / "shared-agents.json"`` so
    :func:`unlink_shared_agents` can remove exactly those symlinks later.
    """
    source_dir = settings.home / "agents"
    if not source_dir.is_dir():
        return []
    target_dir = project.path / ".opencode" / "agents"
    if target_dir.is_symlink():
        raise CcxError(f"Refusing to symlink agents through symlink: {target_dir}")
    target_dir.mkdir(parents=True, exist_ok=True)
    created: list[Path] = []
    for source in sorted(source_dir.glob("*.md")):
        target = target_dir / source.name
        if target.exists() or target.is_symlink():
            continue  # conflicting agent name; never overwrite user-owned agent
        target.symlink_to(source)
        created.append(target)
    write_json(state / "shared-agents.json", [p.name for p in created])
    return created


def unlink_shared_agents(state: Path, project: Project) -> None:
    """Remove the shared agent symlinks recorded in state, then drop the record.

    Only symlinks are removed; regular files owned by the project are left alone.
    Safe to call when no record exists.
    """
    record_path = state / "shared-agents.json"
    if not record_path.exists():
        return
    names = read_json(record_path)
    target_dir = project.path / ".opencode" / "agents"
    for name in names:
        target = target_dir / name
        if target.is_symlink():
            target.unlink()
    record_path.unlink(missing_ok=True)
