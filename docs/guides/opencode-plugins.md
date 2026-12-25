# Add, upgrade and undo an OpenCode plugin

For developers with a configured [first project](first-project.md). CCX does not ship a sample plugin. Use a self-contained JavaScript file that your team lead has reviewed and published with a checksum, as described in [team setup](team-setup.md). This guide calls it `review.js`, with version one in `../team-tools` and version two in `../team-tools-v2` beside the target repository. Ask the lead what observable, harmless effect each version has so you can confirm it ran.

| What do I have? | Decision |
|---|---|
| Built-in ccx-context | Leave it alone. |
| Reviewed standalone JS | Import a snapshot. |
| npm package or TypeScript | Request a reviewed self-contained JS build or wait for packaging support. Not every package can be bundled. |
| Python harness adapter | See [agent adapters](../agents.md). |

From the target repository, exit the agent and stop any active watcher before each change. All opens are interactive human smoke tests.

```sh
ccx plugin add ../team-tools/review.js
ccx plugin list
ccx open .
# Exit OpenCode.
ccx plugin add ../team-tools-v2/review.js --replace
ccx plugin list
ccx open .
# Exit again, even if the plugin failed.
ccx plugin remove review
ccx plugin list
ccx open .
```

Compare each printed digest with the checksum in the team's change log. The digest changes when you replace version one with version two. Expect pending add, pending update and pending removal respectively. Rerun list after each open: rendered, rendered, then only the built-in. Editing the original file does nothing until you import it again. List covers CCX only, not native discovery. All three commands accept `--project PATH` instead of the current directory. List accepts `--json`. The plugin name is the file name without `.js`. Use lowercase names beginning with a letter, up to 64 letters, digits and hyphens. Avoid ccx-context and ccx-user- names.

CCX stores snapshots in the project's plugins/opencode, records hashes in plugins/imports.json and plugins/rendered.json, and renders ccx-user-review.js under agent/opencode/plugins. Do not edit these copies. Removal plus a fresh OpenCode open undoes the import. Other agents do not render OpenCode plugins.

For live verification on the pinned image, use a disposable home volume. Check for the plugin's documented effect before and after each launch: exactly one occurrence per launch, none after removal. If the effect is a file in the container home, inspect it during the session from another terminal with `docker exec ccx-SLUG`, substituting the printed slug. Confirm the built-in context guidance and tools remain available. A rendered file or noninteractive run proves neither load nor execution.
