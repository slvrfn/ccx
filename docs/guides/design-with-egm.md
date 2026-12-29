# Design with EGM, then implement

For developers with a configured [first project](first-project.md) who want a change designed and reviewed before anyone writes code. EGM is Google's Elephant-Goldfish Model. The elephant is the agent `egm`, which discusses the change with you and writes a design document. Goldfish are fresh reviewers that see only that document and its sources, not your conversation. What confuses them is what the document leaves out.

| What do I have? | Decision |
|---|---|
| A small, clear change | Use the `orchestrator` agent. It plans in chat. |
| A change with real design decisions | Follow this guide. |
| A review or bug hunt, or many agents on one task | Follow [Ultracode](ultracode.md). |
| An existing design document | Start at step 3. |
| An approved design with an implementation plan | Start at step 5. |

```sh
ccx open .
```

1. Switch to the `egm` agent and run `/egm-brainstorm` with your idea. Goldfish challenge it, and `egm` saves the agreed direction.
2. Run `/egm-draft`. `egm` writes the design section by section and waits for you after each one. Save it in `docs/designs/`, or name another place in the repository.
3. Run `/egm-review docs/designs/NAME.md` and choose how thorough the review should be:

   | Choice | What runs |
   |---|---|
   | Interactive review | All five stages, with a pause after each one |
   | Consolidated report | All five stages without a pause, and one report |
   | Feature spec only | The design without its implementation plan |
   | Implementation plan only | Whether someone could implement it as written |

   For a single stage, name it, for example "stage 6". To pick the reviewers yourself, use `/egm-review-loop`. Each goldfish is a separate session on your inference endpoint, so a full review costs many times more than a single stage.
4. Decide about each finding, or work through them with `/egm-resolve`. Review again if much changed. You approve the design, not the reviewers.
5. Switch to the `design-orchestrator` agent and give it the path of the design. It checks the design against the code, shows its tasks, and asks for your go-ahead. Then it delegates the work and compares the result with the design. If the design turns out to be wrong, it stops and sends you back to `egm`.

If you are not sure which command comes next, use `/egm` and describe what you want. After the code changes, `/egm-drift-report` compares your designs with it.

## Files

| Path | Content |
|---|---|
| `docs/designs/`, or the place that you choose | Designs. Commit them. |
| `.egm/` | Drafts and review reports. ccx adds it to `.gitignore`; delete it when you no longer need the reports. |

`egm` can edit any Markdown file, and everything in `.egm/`. It creates missing folders itself. It cannot edit code. It asks before each write only if the project's [permission level](../reference.md) is `strict`, but always before it changes Markdown that instructs agents, such as `AGENTS.md` or files in `.opencode/` and `.claude/`. Read such a change before you allow it: text in a document that `egm` read could have caused it.

## Limits

- `/egm-lite` can plan and review a small change, but its `exec` step cannot edit code here. Use `orchestrator` or `build` for that.
- `/egm-bootstrap` needs workers that upstream does not support in OpenCode.
- Design formats that need the OpenSpec command line do not work, because it is not in the image.
- Goldfish read only the repository and EGM's own files, never `.env` or `AGENTS.md`. They cannot use the semantic index or the graph.
- A slash command runs text such as an exclamation mark followed by a command in backticks. Do not paste text that you do not trust after one; send it as a normal message.
- "EGM: incomplete review" means that a goldfish skipped a required file or returned nothing. `egm` cannot write a report until that reviewer succeeds. If it keeps failing, start a new session or try another model.
- Upstream calls its OpenCode support experimental. ccx tests it with its own OpenCode version, but with a scripted model, so how well a workflow runs depends on your model.
