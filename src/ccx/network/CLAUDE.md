# src/ccx/network/

What a project may reach, and the Squid, nginx and credentials that hold it to that. Everything here runs on the
host. Starting containers and networks belongs in `containers/`, and the checks inside the container
(`ccx verify`) in `runtime/netcheck.py`.

## Modules

- `gitlab.py`: finds the repository's GitLab projects from its Git remotes. It never contacts GitLab.
- `policy.py`: loads, validates and merges the egress policy. Also the gateway's aliases and ports.
- `render.py`: turns the policy into `squid.conf` and `nginx.conf`, and writes the config of the GUI's relay.
- `provision.py`: a Milvus database, role and user for each project, through Milvus's admin API on loopback.
- `models.py`: asks the inference endpoint for its chat models, and finds the default model. `CONTEXT_FIELDS` must
  match `FIELDS` in `runtime/context-sizes/sizes.mjs`.

## Rules

**One policy, two configurations.** `policy.py` decides and `render.py` only renders. A new way out must be in
`Policy`, so that `ccx policy show` lists it and `aliases()` gives it a name on the internal network.

- Overlays, such as `policy.d/` in the ccx home, only add entries. ccx adds the inference host itself.
- In Squid, the hard deny list stays before every allow rule. It checks the resolved address, so an allowed name
  cannot lead into a private network.
- `RESERVED_ALIASES` and all `GATEWAY_PORTS` stay reserved, also if a project leaves out a tool. Otherwise, adding
  the tool later could collide with an overlay.

**Credentials stay in the gateway.** For a project, ccx writes real keys only to `proxy/gateway/nginx.conf`, and its
Milvus credential also to `credentials.json`. The agent container mounts neither and gets placeholders.

- Check each value that you write into nginx, as `HEADER_SAFE` and `SAFE_NAME` do. Another character could change
  the configuration.
- `nginx.conf` is part of the stack hash. A route that depends on what a server answers would recreate the
  containers and end running sessions, so the Bifrost route exists for every server.
- `remove_proxy_files` keeps the folders: Docker Desktop does not find a mounted folder again if it was recreated.
- `models.py` sends the real key. Keep redirects off, and show only the address in errors, because the path may
  hold a secret.

**GitLab.** `gitlab_requests()` in `render.py` is the allowlist, and everything else gets 403. Extend it only for
what a review needs. Add each new request and its near misses to `test_allowlist`.

- The patterns see the URI as the client wrote it, and nginx forwards the same text. Keep them anchored, and let
  nothing like `..` match.
- The client's headers are dropped except for five, because one such as `Sudo` could change who acts.
- `GITLAB_REFUSAL` must contain "ccx gateway", because `runtime/netcheck.py` looks for that text.

**Milvus.** Isolation between projects needs Milvus 2.6.26 or later, so do not lower `MILVUS_IMAGE` below it.
With `SIDECAR_MODE=remote`, the remote owner's package supplies the `Provisioner` as the entry point `remote` in
the group `ccx.provisioners`. That makes the protocol a public interface: keep additions optional, like
`drop_index`.

**Imports.** `gitlab.py` imports no other module of this package, because `policy.py` imports it. Do not import
`opencode/` or `containers/docker.py` here, because both import this package. The allowed exceptions are constants:
`GUI_PORT` from `containers/openchamber.py` and `PROJECT` from `runtime/merge_request.py`.

## Checks

```bash
uv run --no-sync pytest tests/test_policy.py           # policy, Squid, nginx, provisioner
uv run --no-sync pytest tests/test_gitlab.py           # remotes, allowlist, ccx-mr
uv run --no-sync pytest tests/test_models.py
uv run --no-sync pytest tests/test_service_network.py  # credentials and policy in ccx open and verify
# Real gateway and glab; needs Docker, and network access to build the image:
CCX_RUN_DOCKER_TESTS=1 uv run --no-sync pytest tests/test_gitlab.py
```

`test_squid_parses_rendered_config` and its nginx twin skip if the program is not installed. Run the Docker test
after an upgrade of nginx or `glab`; the version and checksums of `glab` are in `assets/Dockerfile`.

See `docs/architecture.md`, "Network design" (mainly "Credentials", "Model discovery", "Policy model" and "Sidecar
scoping") and "GitLab merge requests", and "Isolation and credentials" in `.opencode/skills/ccx-review/SKILL.md`.
