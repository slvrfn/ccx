# ccx

ccx runs an AI coding agent on your project, safely and with a good view of your code.

You describe what you want in plain language. The agent reads your code, proposes a plan, makes the
change and runs the tests. ccx adds three things to it:

- **A closed environment.** The agent runs in a container. It can change the project you open, but it
  cannot see the rest of your computer, and it can reach only approved internet hosts.
- **Tools to find its way in your code.** The agent can search by meaning and follow how code is
  connected, instead of guessing which files to read.
- **A ready setup.** The company's models, sensible permissions and a set of agents are already
  configured.

The agent itself is [OpenCode](https://opencode.ai), a chat in your terminal.

## Set up

You need:

- macOS, Linux, or Windows with WSL2
- [Docker](https://docs.docker.com/get-started/get-docker/), version 26 or later with Compose, and running
- [uv](https://docs.astral.sh/uv/getting-started/installation/), which installs ccx
- A connection to the company network, where the models run

Install ccx once:

```bash
git clone <ccx-repository-url> ccx
cd ccx
./scripts/install.sh
```

Then open a project:

```bash
cd /path/to/your/project
ccx open .
```

The first time, ccx asks some questions. Answer `both` for the context tools and `accept` for the
permissions. It then builds a container image and indexes your code, so the first start takes much
longer than later ones. When the chat appears, you are ready.

[Your first project](docs/guides/first-project.md) explains each question and walks through a first
session. Start there if you have never used a coding agent.

## Try it

Type one of these into the chat. The first two change nothing.

1. **Get an overview:** "Explain what this project does and how its main parts fit together."
2. **Find something:** "Where do we check that a user is logged in? Show me the files."
3. **Make a small change:** "Add a test for the date parsing function. Follow the style of the existing
   tests."

For a change, the agent first shows you a plan and waits until you approve it. Type `/exit` when you are
done, then review the result with `git diff`.

## Why the context tools help

Without help, an agent looks for words. If you ask about "retries" and your code calls it `backoff`, it
may miss the right file or read many wrong ones. ccx prepares two views of your code that the agent uses
by itself:

| Tool | Good for | Ask, for example |
| --- | --- | --- |
| Semantic search (`claude-context`) | Finding code when you do not know its name | "Where do we retry failed requests?" |
| Code graph (`graphify`) | Seeing how code is connected | "What would be affected if I change this function?" |

[Context tools](docs/guides/context-tools.md) has more examples and explains when to use which.

## Commands for every day

Run these in your project's folder.

| Command | What it does |
| --- | --- |
| `ccx open .` | Updates the index and starts the agent |
| `ccx open . --watch` | The same, and keeps the index up to date while files change |
| `ccx status .` | Shows whether the project is running and indexed |
| `ccx search . "question"` | Searches by meaning without the agent. Use a second terminal during a session |
| `ccx close .` | Removes leftover containers, for example after an error |

`ccx --help` and `ccx open --help` list everything else.

## How it works

```text
 Your computer
┌────────────────────────────────────────────────────────────────┐
│                                                                │
│  Your project  <──────>  Agent container                       │
│  (the only folder        OpenCode, semantic search, code graph │
│   it can change)              │                  │             │
│                               v                  v             │
│                           Gateway          Internet filter     │
│                               │                  │             │
└───────────────────────────────┼──────────────────┼─────────────┘
                                v                  v
                         Company models      Approved hosts
```

- **When you open a project,** ccx updates the index and starts the agent container, a gateway to the
  models, and a filter that blocks all internet hosts that are not approved. Access keys stay in the
  gateway, so the agent never sees them.
- **When you exit,** ccx removes these containers. Your code changes, the index and your chat history
  stay, so the next start is faster. A shared database for semantic search keeps running in Docker;
  `ccx platform down` stops it for all projects.
- **What leaves your computer:** your messages and the code that the agent reads go to the company's
  models. With semantic search, pieces of your source code also go to the company's embedding model,
  which makes them searchable. With a GitLab token, comments that you approve go to your GitLab.
- **What ccx stores:** its settings are in `~/.code-context-cli`. In your project it creates
  `graphify-out/` for the code graph and adds it and `/.egm/` to `.gitignore`, and `/.ccx-review/` if you
  use GitLab.

## Good to know

- **You are the reviewer.** The agent can be wrong and sound sure. Read its changes as you would read a
  colleague's.
- **It can read the whole project folder,** including files that Git ignores. Do not keep real
  passwords there.
- **Permissions are not the wall.** They make the agent ask before risky steps, such as deleting files.
  The container and the internet filter are what isolates it.
- **Commit and push yourself,** in your normal terminal.
- **Do not use `sudo ccx`.** Run it as your normal user.

## Where next

| I want to | Read |
| --- | --- |
| Go through a first session step by step | [Your first project](docs/guides/first-project.md) |
| Get more out of search and the code graph | [Context tools](docs/guides/context-tools.md) |
| Fix a problem | [Troubleshooting](docs/guides/troubleshooting.md) |
| Look up a command or setting | [Reference](docs/reference.md) |
| Use the agent in the browser instead of the terminal | [OpenChamber](docs/guides/openchamber.md) |
| Open a project that already has OpenCode config | [Existing OpenCode config](docs/guides/existing-opencode-config.md) |
| Let the agent reach another internet host | [Writing a local overlay](docs/runbook.md#writing-a-local-overlay) |
| Update ccx | [Updating an installation](docs/runbook.md#updating-an-installation) |

Later, for bigger tasks:

| I want to | Read |
| --- | --- |
| Design a change and have it reviewed before coding | [Design with EGM](docs/guides/design-with-egm.md) |
| Have many agents work on one task and check each other | [Ultracode](docs/guides/ultracode.md) |
| Review a GitLab merge request, with comments that you approve | [Merge requests](docs/guides/review-merge-requests.md) |
| Add an OpenCode plugin | [OpenCode plugins](docs/guides/opencode-plugins.md) |

For team leads and maintainers: [team setup](docs/guides/team-setup.md),
[dependencies](docs/guides/dependencies.md), [operations](docs/runbook.md),
[architecture](docs/architecture.md), [agent adapters](docs/agents.md), and
[development and testing](docs/reference.md#development-and-testing).

ccx is released under the [MIT License](LICENSE).
