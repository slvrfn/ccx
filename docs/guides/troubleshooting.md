# Start with the symptom

For developers with a local installation. Use the affected repository and the same shell as the failed operation. Diagnostics below do not require editing generated files.

| Symptom | Diagnostic and clue | Smallest repair |
|---|---|---|
| My edit disappeared | `ccx config show .` labels agent/ generated | Move the intended setting to the printed personal file or import the reviewed plugin. |
| Plugin listed but not running | `ccx plugin list` says pending or rendered, not loaded | Exit OpenCode, stop the watcher, reopen with OpenCode and [check the marker](opencode-plugins.md). Remove a broken plugin from the host. |
| Wrong project/home | `ccx config show .` shows a different path | Change directory or set --home before the command. It beats CCX_HOME, then ~/.code-context-cli. |
| Environment overrides file | `ccx config show .` says environment | Remove the unintended shell override and repeat the check. |
| Watcher blocks reopen | `ccx open .` asks to stop the watcher | Exit the agent, use `ccx watch . --stop`, then reopen. Restore watching with --watch if wanted. |
| Watcher stopped by itself | `watch.log` in the project state directory says the project container is gone | Reopen with --watch. Add --keep-alive to keep watching after exit. |
| Container gone after exiting the agent | `ccx status .` shows container_running false | Expected. Reopen, and add --keep-alive to keep containers after exit. |
| Semantic search blocked | The error says the embedding model or its vectors changed | Restore the previous embedding settings, or run `ccx open .` and choose rebuild. |
| Build pin mismatch | `ccx deps status` says incompatible | Restore the expected value at the winning source, then [check dependencies](dependencies.md). |
| `mr-reviewer` refuses to review | Its message names the reason: a missing setting, no remote on the GitLab host, or a rejected token | Correct `.env` or the remote, then exit the session and run `ccx open .`. See [merge requests](review-merge-requests.md). |
| `ccx-mr` or `glab` not found | `ccx deps status` says different/review for the Dockerfile | Merge the lines about `glab` and `ccx-mr` from the shipped Dockerfile into yours, then reopen. |
| Access denied | `ccx policy show .` shows effective rules; `ccx policy denied .` shows counts when logging is enabled | Confirm the intended destination with the policy owner. Do not widen permissions or disable isolation. |

Back up private inputs before changing them. Restore those copies to undo, then repeat the original diagnostic and verify the clue is gone. Reopen to regenerate project files. Rebuild for changed image inputs. A shared platform restart affects other projects and requires coordinated service changes. Reserve full reindexing for relevant embedding or index changes, not plugin edits.
