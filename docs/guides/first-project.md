# First project

New developers need uv, Python 3.12, a working Docker/Compose installation, company-approved endpoints and a disposable synthetic repository. Install CCX by running `./scripts/install.sh` from its source directory, or install the approved wheel with `uv tool install --python 3.12 PATH_TO_WHEEL`. To update an existing installation, see the [runbook](../runbook.md). Change to the training repository as a non-root user.

```sh
ccx init
ccx config show .
```

Find “personal settings” and edit only that private .env. Enter the inference base URL, model and key provided by your team, and the embedding ones if you want semantic search. Never paste the file into a ticket. Confirm that no unexpected environment override wins.

```sh
ccx env check
ccx deps status
```

Expect empty missing and unknown_or_stale lists on fresh setup, compatible build inputs and running versions “not checked”. Fix differences using [dependencies](dependencies.md).

Human smoke with approved endpoints:

```sh
ccx open . --tools both --prepare-only --no-interactive
ccx verify .
ccx open .
ccx close .
```

`--tools` states which context tools the project includes: `both`, `claude-context`, `graphify` or `none`. Without it, the first open asks. ccx remembers the choice.

Preparation starts services and generates project state but skips indexing. Look for the project slug and verify JSON with ok true. The ordinary open indexes and starts an interactive session. Exiting it removes the project's containers and internal network; add --keep-alive to keep them. Close does the same removal at any time and also deletes the rendered proxy files. Neither removes volumes, indexes, credentials, project records or shared services. Keep generated files out of commits.
