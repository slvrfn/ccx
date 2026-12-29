# Use a repository that already has OpenCode config

For developers who open a repository with its own `opencode.json` or `.opencode/`. ccx never edits these files and adds nothing to `.opencode/`.

OpenCode loads the config in this order, and later files win:

1. ccx's config: model list, context tools, permission level, your shared agents.
2. The repository's `opencode.json` or `opencode.jsonc`, then the same files in `.opencode/`, with its agents, commands, skills and plugins.
3. ccx's managed settings: denials, role limits, and what the table below calls fixed.

## If the repository conflicts with ccx

`ccx open` asks which side to use if the repository has an agent with the name of one of your shared agents, starts with another `default_agent`, or has a symbolic link as its `.opencode` or `.opencode/agents`.

| Answer | Use it when |
|---|---|
| `both` | You want the project's setup and your own agents. This is the usual choice. |
| `ccx` | You want the same setup in every project, or do not trust the repository's config. `AGENTS.md` still applies. |
| `repository` | The team's setup should run as it is, without your agents. |

After `both`, choose for agents with the same name:

- `ccx`: keep both, yours as `ccx-NAME`. Your orchestrator and workflows call yours.
- `repository`: keep both. They call the repository's.
- `skip`: use only the repository's.

The answer applies until the conflicts change. To change it, or to answer without a question:

```text
ccx open . --repo-config both --agent-conflicts ccx
ccx open . --repo-config ccx
```

Neither ccx nor the container can read a linked folder outside the repository. The question says so. To use those agents, copy them into the repository.

## What works

| Repository setting | What happens |
|---|---|
| Instructions, skills, agents, commands, local plugins | They work, next to ccx's. |
| An entry for one of your shared agents without a prompt, such as `agent.code-reviewer.model` | It changes your agent in this project. |
| `permission` | Stricter rules apply. For looser ones, `ccx open` asks: `enforce` or `allow`. What ccx denies stays denied. |
| `model` | Kept if the container can use it. Otherwise ccx sets `INFERENCE_MODEL`. Without that, OpenCode picks another model. |
| `model` of an agent or command | Kept, unless you chose another model for the agent with `ccx agents model`. If the container cannot use it, the command or subagent fails, and `ccx open` says so. |
| `enabled_providers`, `disabled_providers` | Fixed for the provider `ccx`, which always stays available. |
| MCP server with the name of a context tool, such as `graphify` | `ccx open` asks. `enforce` keeps ccx's server, also if the repository switches it off. |
| Other MCP servers | They start if their program is in the container and their hosts are in the egress policy. |
| npm plugins, and servers that start with `npx` | They need `registry.npmjs.org`, which the policy blocks by default. |
| `{env:NAME}` | Empty, because the container does not get your variables. Do not put credentials in the repository instead. |

Not used at all: your own `~/.config/opencode`, and config in folders above the one you open. To use the config at the top of a monorepo, open that folder.

`ccx open` lists the parts that do not work. The notes do not stop it. To see which of these files the repository has, use:

```sh
ccx config show .
```

After the first `ccx open`, `ccx policy show .` lists the hosts that the container can reach.

| Note | Smallest repair |
|---|---|
| A model is not available | Use a listed model as `ccx/MODEL`, or remove the setting so that the default model applies. |
| The container cannot reach a host | Confirm the host with the policy owner, then add it to an overlay, as "Network isolation and egress policy" in the [reference](../reference.md) describes. |
| A server needs a program | Add it to your custom Dockerfile, or switch the server off with `"enabled": false`. |

An agent cannot change `opencode.json`, agents, commands or plugins without asking you. This includes commands because OpenCode runs their `` !`shell` `` parts without a permission check. Read the commands of a repository that you do not trust before you use them.
