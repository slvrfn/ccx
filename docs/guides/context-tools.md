# Help the agent find its way in your code

A coding agent does not know your project. Without help, it searches for words and reads files until it finds something that looks right. In a large project this takes time, fills the agent's limited memory with files that do not matter, and can miss code that uses other words than you do.

To help, ccx prepares two views of your code. The agent is told to use them first, so you can simply ask your question.

## Semantic search: find code by meaning

Semantic search (`claude-context`) compares the meaning of your question with pieces of your code. The words do not have to match. A question about "retrying" can find a function called `with_backoff`.

Use it when you know what the code does, but not what it is called:

- "Where do we retry failed network requests?"
- "How are discounts calculated?"
- "Is there already a helper that formats dates for reports?"

## Code graph: see how code is connected

The code graph (`graphify`) is a map of functions, classes and files, and of what calls or uses what. A text search shows where a name appears. The graph also shows what depends on that place indirectly.

Use it when you want to know what belongs together, or what a change affects:

- "What calls `calculate_total`, directly or indirectly?"
- "What could break if I change the parameters of `load_config`?"
- "Which parts of the project are most connected? Explain how they fit together."

## Use both together

Many real tasks need one after the other: first find the place, then see what depends on it.

> Find where we retry failed requests. Then use the graph to show what depends on that code, and tell me which tests cover it. Do not change anything.

This is a good first step before a change in code that you do not know. If the agent does not use a tool by itself, name it: "use semantic search" or "use the graph".

## When you do not need them

- You know the exact name or text. A normal search is enough, and the agent has one.
- You know the file. Name it in your message.

## Choose the tools for a project

At the first open, ccx asks which tools to include. We recommend `both`: ccx is made for it, and the tools complement each other.

| Choice | The agent gets | It needs | Choose it if |
|---|---|---|---|
| `both` | Semantic search and the code graph | Embedding model, database in Docker | You have no reason against it |
| `claude-context` | Semantic search | Embedding model, database in Docker | You only want to find code |
| `graphify` | The code graph | Nothing else | Your code may not go to the embedding model, or your computer has little memory |
| `none` | Neither | Nothing else | You only want the closed environment |

An embedding model turns code into numbers that can be compared by meaning. The company's server provides it. The isolation and the permissions are the same for every choice.

You can change your mind at any time:

```sh
ccx open . --tools both
```

## Good to know

- **The views can be out of date.** ccx updates them each time you open the project. To update them during a session too, open it with `--watch`, or run `ccx reindex .` in a second terminal.
- **They are hints, not proof.** Code that is connected only at run time, for example through configuration, may be missing. The agent is told to check the real files, and you should check important answers too.
- **Your code is sent to a server.** Semantic search sends pieces of your source code to the embedding model. To leave files out, list them in `.gitignore` or `.contextignore`. The graph is built on your computer, unless you turn on `GRAPHIFY_SEMANTIC_EXTRACTION`.
- **You can use them without the agent.** During a session, run `ccx search . "your question"` or `ccx graph-query . "name"` in a second terminal.
