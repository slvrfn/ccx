# First project

New developers need uv, Python 3.12, a working Docker/Compose installation, company-approved endpoints and a disposable synthetic repository. Install the approved wheel from the release directory following the [release guide](../releases/0.1.6.md). Change to the training repository as a non-root user.

```sh
ccx init
ccx config show .
```

Find “personal settings” and edit only that private .env. Enter the inference and embedding hosts or base URLs, ports, models and keys provided by your team. Never paste the file into a ticket. Confirm that no unexpected environment override wins.

```sh
ccx env check
ccx deps status
```

Expect empty missing and unknown_or_stale lists on fresh setup, compatible build inputs and running versions “not checked”. Fix differences using [dependencies](dependencies.md).

Human smoke with approved endpoints:

```sh
ccx open . --prepare-only --no-interactive
ccx verify .
ccx open .
ccx close .
```

Preparation starts services and generates project state but skips indexing. Look for the project slug and verify JSON with ok true. The ordinary open indexes and starts an interactive session. Exit it before close. Close removes the project's containers and internal network, not volumes, indexes, credentials, project records or shared services. Keep generated files out of commits.
