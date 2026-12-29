# Run many agents on one task with ultracode

For developers with a configured [first project](first-project.md) who want a more thorough result than one agent gives, and accept a much higher token use. The `ultracode` agent follows the idea of the mode with the same name in Claude Code: the agent writes a script that starts other agents, has different agents try to refute what they found, and repeats until nothing new appears. Only the result comes back into the conversation.

| What do I want? | Decision |
|---|---|
| A small, clear change | Use the `orchestrator` agent. |
| A change with real design decisions | Follow [Design with EGM](design-with-egm.md). |
| An audit, a bug hunt, or a search of unknown size | Follow this guide. |
| A large or risky change that several agents should check | Follow this guide. |

1. Exit any running session of this project.
2. Open the project with scripted agents. They are off by default because the OpenCode feature behind them is experimental.

```sh
ccx open . --agent-scripts
```

3. Switch to the `ultracode` agent and describe the task. For example: "Find bugs in the retry logic of the HTTP client. Do not change anything."
4. The agent looks around, says about how many agents it will use, and starts. Research and reviews run without a question.
5. If the task changes files, it shows one plan with files, tests, and risks, and asks for one go-ahead. After that it works to the end: it edits, runs your checks, reviews its own changes, and fixes what is confirmed.
6. Read the report. Confirmed findings, open ones, and what was not covered are separate.

The flag applies to one open, and to every agent in it. To turn it on for all projects, set `CCX_AGENT_SCRIPTS=true` in the `.env` file of your ccx home, normally `~/.code-context-cli/.env`. `--no-agent-scripts` then turns it off for one open.

Exit the session before you open the project again with another choice, because ccx then recreates its containers.

## What still limits it

Your permission level and the agents' roles apply to every agent that a script starts. `ultracode` cannot edit files itself. In `strict`, OpenCode asks before each agent that can edit, so expect many questions. See "Agent permissions" in the [reference](../reference.md).

## Limits

- **Cost:** a bug hunt with five angles and three rounds starts 15 agents, plus those that check the findings. Name a narrow scope first.
- **Models:** all agents use the model of your session. `explore` and `command-runner` often do well with a smaller one, which costs less. Choose the models from a list, before you open the project:

  ```sh
  ccx agents
  ```

  "Models of agents" in the [reference](../reference.md) has the details.

- **Load:** the agent is told to run 6 agents at a time. OpenCode does not enforce that. If your endpoint has a low rate limit, ask for fewer.
- **Waiting:** you cannot continue the conversation while a script runs. If you interrupt it, its agents stop and its intermediate results are lost.
- **Not included:** there are no saved workflows, no resuming of an interrupted script, and no keyword. You choose the agent instead.
- **Without scripted agents,** `ultracode` still works, but it starts each agent with a separate tool call, and every result fills its context.
- **Your model matters.** ccx tests the scripts and the permissions with a scripted model. How well yours writes and adapts them is something you need to try.
