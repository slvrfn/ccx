# Distribute a reviewed version

Team leads need a versioned tools repository and an independent review. CCX does not ship a sample plugin; publish your team's own reviewed file there with this setup note, a settings example and a change log. Plugin code runs with agent access to the workspace. Do not copy homes, secrets or generated files into version control.

Record each release in the change log with its SHA-256 and its observable effect, for example:

| Bundle and change log | SHA-256 |
|---|---|
| team-tools/review.js: v1, what it does and how to see it ran | output of `sha256sum review.js` at the approved tag |
| team-tools-v2/review.js: v2, what changed | output of `sha256sum review.js` at the approved tag |

Nonsecret settings example: `GRAPHIFY_COMMIT_OUTPUT=false` and `WATCH_DEBOUNCE_SECONDS=2`. Each developer edits their own private .env as needed. Credentials and overrides stay local. Agree on the context tools too: each developer states them once per project, for example with `ccx open . --tools both`.

Each person checks out the approved tag and compares `sha256sum ../team-tools/review.js` to the change log from their own repository, for example /work/a/payments and /Users/b/src/payments. With the corresponding sibling directories in place, run:

```sh
ccx plugin add ../team-tools/review.js
ccx plugin list --json
```

Both lists must report the same full digest despite different paths and slugs. Only local project snapshots and manifests change until open. Keep payments on v1 and run `ccx plugin add ../team-tools-v2/review.js --project ../billing` for a second project. Verify the effect using the [interactive procedure](opencode-plugins.md). To roll billing back, exit, stop its watcher, import the approved v1 file with --project ../billing --replace and reopen billing.

For bundling, the lead reviews source, locked dependencies, license and build output in a separate build environment. Supply one audited JS module without external runtime packages, check it in an isolated agent, sign off the checksum and retain the previous artifact. Static checks only catch common imports. Decline bundles needing native modules, downloads or broader access. Leads own release and rollback; individuals opt in per project.
