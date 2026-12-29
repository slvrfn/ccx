# Your first project

This guide takes you from an installed ccx to a first reviewed change. You do not need experience with coding agents. If ccx is not installed yet, follow "Set up" in the [README](../../README.md) first.

Pick a project that you know well, so that you can judge the answers. Commit or stash your own changes before you start. Then `git diff` shows only what the agent did.

## 1. Open the project

From the project's folder, with Docker running:

```sh
ccx open .
```

The first time, ccx asks a few questions. Choose an answer with the up and down keys and press Enter. Esc cancels. ccx remembers your answers. You may not see all of the questions.

| Question | What it means | If you are unsure |
|---|---|---|
| Which context tools should this project include? | How the agent finds its way in your code. See [Context tools](context-tools.md). | `both` |
| The project's own OpenCode config conflicts with ccx | Your team already set up OpenCode in this project. See [Existing OpenCode config](existing-opencode-config.md). | `both` |
| OpenCode permissions for this project | What each agent may do, and when it must ask you. The level `standard` asks before deletions and before Git commands that change something. | `accept` |
| The project's config loosens ccx's permission rules | The project wants the agent to ask you less often. | `enforce`, which keeps the questions |
| Output limit or context size of a model | How much text the model can handle. ccx asks only if the server does not say. | Press Enter for the output limit. Ask your team lead for the context size. |

Then ccx builds the container image and indexes your code. This takes a while the first time. After that, OpenCode opens: a chat in your terminal.

## 2. Ask a question

Start with something that changes nothing:

> Explain what this project does and how its main parts fit together.

The agent looks through the code and answers. Ask follow-up questions as you would ask a colleague. This is a good way to see how well it understands your project.

## 3. Make a small change

Describe a small, real task. The more the agent knows, the better the result:

| Instead of | Write |
|---|---|
| "Fix the login." | "Login fails with an empty error when the password has expired. Show the message 'Password expired' instead, and add a test." |
| "Improve this file." | "Split `parse_order` into smaller functions. Do not change its behavior. The existing tests must still pass." |

Say what should happen, where if you know it, what must not change, and how to check the result.

You are talking to an agent called `orchestrator`. It does not edit files itself. It works like this:

1. It reads the code and shows you a plan.
2. It asks whether to go ahead, and whether to write tests. Nothing changes until you approve. You can also ask for another plan.
3. It gives the work to other agents, runs the checks, and has the result reviewed.
4. It tells you what changed and what is still open.

OpenCode may ask for permission before a command. Read the command, then allow or reject it. If you reject it, the agent looks for another way or asks you.

For a very small edit, a plan can be more than you need. Press Shift+Tab, or type `/agents`, to switch to `build`, which edits directly.

## 4. Review and finish

Type `/exit`. ccx removes the project's containers and keeps your changes, the index and your chats.

Look at the result with `git diff`, run your tests, and commit in your normal terminal. If you do not like a change, undo it with Git as usual.

To continue another day, run `ccx open .` again.

## Useful in the chat

| Type | To |
|---|---|
| `/models` | Choose another model |
| `/agents` | Choose another agent |
| `/new` | Start a new chat. Do this for each new task, because old topics distract the agent |
| `/exit` | Leave |

## Change a setting

Most people do not need this. Settings such as the model server, an API key or a default model are in one private file. This command creates the file if necessary, and the next one shows where it is, as "personal settings":

```sh
ccx init
ccx config show .
```

After a change, exit the agent and open the project again. The [reference](../reference.md) explains every setting.

## If something does not work

These commands change nothing. The first one checks your settings, and the second one checks your installation:

```sh
ccx env check
ccx deps status
```

To check that a running project is really isolated, use a second terminal during a session:

```sh
ccx verify .
```

If the agent has crashed and left containers behind, `ccx close .` removes them. For anything else, look up the symptom in [Troubleshooting](troubleshooting.md).
