# Who changes which dependency?

Developers need the approved wheel and access to their own home. Maintainers also need the CCX source, Python 3.12, uv, Node 22 and a disposable branch.

| Intent | Owner and inputs | Action |
|---|---|---|
| Application packages | Repository team, its own manifest and lock | Follow that app's package manager instructions. Never run CCX lock.sh there. |
| CCX release | Developer, approved wheel or source tree and matching assets | Follow "Updating an installation" in the [runbook](../runbook.md). |
| Python packages, host and container | Maintainer, pyproject.toml and uv.lock | Review constraints, use `uv lock --upgrade-package NAME`, run `./scripts/lock.sh` to update the container's lock, test and rebuild. |
| Graphify | Maintainer, integration group in pyproject.toml, Dockerfile and .env.example | Align pins, regenerate locks, test adapter and rebuild. |
| Claude Context MCP | Maintainer, assets/package.json, package-lock.json, overrides, guard and .env.example | Align, lock and integration-test. This is not a plugin catalog. |
| EGM | Maintainer, the commit in scripts/update-egm.sh | Change the commit, run the script, then run tests/test_opencode_permissions.py with Docker. Never edit assets/egm by hand. |
| OpenCode/service images | Maintainer, Dockerfile, .env.example, Compose | Check the version and interactive plugin startup; coordinate shared services separately. |

Developer diagnosis, from the affected project:

```sh
ccx config show .
ccx deps status
ccx deps status --check
```

An accidental GRAPHIFY_VERSION override can show incompatible with source environment. Run `unset GRAPHIFY_VERSION` in that shell and correct the launcher. If the source is .env, back it up and restore the expected value there instead. Repeat the checks. Expect compatible, not a registry lookup. Nothing is written by inspection. Compare custom Dockerfiles manually; different/review is not proof of incompatibility. Reopen if needed, rebuilding only when the image inputs changed. Undo by restoring the reviewed settings.

Maintainer exercise in a disposable CCX branch only: for a reviewed Graphify candidate, search `rg GRAPHIFY_VERSION src/ccx/assets --hidden` and `rg graphifyy pyproject.toml`. Set that same approved version in the integration group, Dockerfile ARG and test guard and assets/.env.example. Do not change the shipped pins just to try this lesson.

```sh
./scripts/lock.sh
uv run python scripts/check-pins.py
git diff --stat
./scripts/test.sh
./scripts/test-integrations.sh
./scripts/build.sh
```

Expect agreement across defaults, guards, locks and both distributions. lock.sh regenerates multiple locks; it is not an upgrade-all command. Reject unrelated churn. Review the adapter tests and rebuild in a disposable project before approval. Discard the exercise branch to undo.
