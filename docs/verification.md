# Verification

What the automated checks cover, how to run them, and what they do not prove.

## Commands

| Command | Needs | Covers |
| --- | --- | --- |
| `./scripts/test.sh` | uv | Ruff lint and format, strict mypy, ty, the default pytest suite with coverage, Bash syntax |
| `./scripts/test-integrations.sh` | Node/npm, network for packages | Real Graphify, and the real Claude Context adapter against Milvus Lite with a local embedding stub |
| `uv run python scripts/check-pins.py` | uv | Graphify, Claude Context, OpenCode, and OpenChamber versions agree across defaults, Dockerfile, manifests, and locks, and the container's Python lock has only versions from `uv.lock` and every direct dependency; also part of the default suite |
| `scripts/check-upstream.mjs` | Node, installed npm lock | The pinned npm packages still export what the adapter uses |
| `./scripts/build.sh` | uv | Wheel and source distribution build |
| `ccx verify TARGET` | Docker, a running project | Network isolation and credential scoping |
| `CCX_RUN_DOCKER_TESTS=1 ./scripts/smoke.sh REPO` | Docker, configured endpoints | The full workflow on two disposable copies of `REPO` |

`scripts/smoke.sh` can send the repository's contents to the configured embedding
endpoint. If `INFERENCE_MODEL` is set, it also sends one small chat request, without
repository contents, from the agent container through the gateway. Use disposable, non-sensitive code.

### Tests that skip by default

| Test | Runs when |
| --- | --- |
| `tests/test_graphify_integration.py` | `CCX_TEST_GRAPHIFY=1`; set by `test-integrations.sh` |
| `tests/test_semantic_integration.py` | `CCX_TEST_SEMANTIC=1`; set by `test-integrations.sh` |
| `tests/test_opencode_permissions.py` | `CCX_RUN_DOCKER_TESTS=1`, and the pinned OpenCode image is on this computer. It runs real tool calls from a scripted model in an offline container. Run it after an upgrade of OpenCode or EGM |
| The `test_real_*` tests in `tests/test_openchamber.py` | `CCX_RUN_DOCKER_TESTS=1`. They build the image (network needed), open a project with OpenChamber and a scripted model, and try to get around ccx's permission questions. Run them after an upgrade of OpenCode or OpenChamber |
| `test_with_the_real_gateway` in `tests/test_gitlab.py` | `CCX_RUN_DOCKER_TESTS=1`. It builds the image (network needed) and reviews and comments with the real gateway, `glab`, and Git against a small fake GitLab. Run it after an upgrade of `glab` or nginx |
| `tests/test_gitlab_ci.py` | `.gitlab-ci.yml` exists |
| `test_squid_parses_rendered_config`, `test_nginx_parses_rendered_config` | `squid` or `nginx` is on `PATH`; `CCX_REQUIRE_PROXY_PARSERS=1` makes a missing parser fail instead of skip |

## Network isolation checks

Unit tests check the generated commands and configuration. Only `ccx verify` and the
smoke test check a running stack.

| Property | Unit tests | `ccx verify` result |
| --- | --- | --- |
| An unlisted public host fails | `test_squid_config_hard_deny_first` | `proxy_unlisted` is not 200 |
| A bare public IP fails | `test_validation_errors_name_file_and_line` | `direct_public_ip` false, `proxy_bare_ip` not 200 |
| Public DNS does not resolve | `test_docker_command_isolated` | `public_dns` false |
| The host, metadata address, and private addresses are unreachable | `test_docker_command_isolated`, `test_proxy_and_gateway_containers` | `host_docker_internal_dns`, `direct_metadata`, and `direct_private` false; `proxy_host_gateway`, `proxy_metadata`, and `proxy_private` not 200 |
| etcd and MinIO are unreachable | `test_storage_is_separate_from_project_networks` | `etcd` and `minio` false |
| A listed host works, on listed ports only | `test_baseline_shipped_hosts`, `test_merge_order_and_first_source_wins` | `proxy_listed` is 200, `proxy_listed_other_port` is not |
| The host of `INFERENCE_API_BASE_URL` is allowed, on its port only | `test_inference_host_is_allowed`, `test_squid_defines_every_source` | none; smoke test sends a chat request through the gateway |
| The hard deny list wins over an overlay | `test_hard_deny_wins_over_overlay` | `proxy_private`, `proxy_metadata` |
| An invalid overlay stops before any container change | `test_invalid_overlay_stops_before_docker` | none |
| A project sees only its own collections | `test_local_provisioner_rest_calls`, `test_verify_detects_cross_project_access` | `milvus.own_collections` |
| A project cannot use another project's database | `test_verify_passes_other_project`, `test_verify_checks_each_way_into_another_project`, `test_verify_accepts_only_a_denial` | `other_query_reason` and `other_describe_reason` are `StatusCode.PERMISSION_DENIED` (another error, such as "not found", proves nothing and fails), and `other_collections` is empty (Milvus filters the list and does not reject the call); needs a second registered project |
| The agent holds no real key | `test_generated_files_do_not_embed_keys`, `test_verify_detects_real_key_in_environment` | Scan of `/proc/*/environ` for keys of 8 or more characters |
| Rendered credentials are private | `test_rendered_files_are_private` | none; smoke test checks file modes |
| The gateway passes only what reviews need to GitLab | `test_allowlist`, `test_open_keeps_the_token_in_the_gateway` | `gitlab_unlisted` is `refused`; only with GitLab access |
| Local and remote mode give the same agent configuration | `test_local_and_remote_agent_config_are_identical` | none |
| The proxy logs only when enabled, with five fields | `test_log_directory_only_when_logging`, `test_log_format_has_five_fields`, `test_denied_counts` | none; smoke test checks the log |
| The GUI is reachable only from this computer, with a login and under its own host name | `test_the_relay_is_the_only_published_port`, `test_status_and_verify` | `gui.published`, `gui.without_login` is 401, `gui.foreign_host` is 403 |

`ccx verify` also fails on a Docker Engine older than 26.

## Other coverage

- **Semantic indexing:** the integration test goes through the Python stdio MCP server
  and the Node adapter. It covers first index, status, search, add/modify/delete
  refresh, ignore rules, empty results, a wrong vector dimension, a swapped model with
  the same name and dimension, export, and clear.
- **Embedding changes:** unit tests cover the similarity threshold, renamed and swapped
  models, endpoint failures, each `ccx open` choice, and runs without a terminal.
- **Model discovery:** unit tests use a local HTTP server and cover the default model,
  the key, redirects, invalid responses, and failures before any container change.
- **Import:** unit tests cover the embedding probe, promotion, path remapping, and
  rollback with a fake Milvus, and the file copies and cleanup on the host. The integration test attempts a real import and checks rollback if Milvus Lite
  does not implement a required call.
- **Archives:** corruption, traversal, symlinks, extra members, and unknown versions
  are rejected.
- **Commands:** each command that needs the container runs through the real CLI with
  recorded Docker calls. Destructive commands are checked for the question, for "no", and
  for `--yes`.
- **Watcher:** native watcher tests check that events arriving during a refresh are
  not lost and that the watcher exits when its container is gone. Session-end tests
  check that it stops before the containers are removed, and that a busy watcher keeps
  them.
- **Context tools:** unit tests open a project with each choice. They check the image, services,
  settings, and everything that agents read, that the hardening is the same, and adding and removing
  tools. With `CCX_RUN_DOCKER_TESTS=1`, a real OpenCode shows what it sends to the model for each choice.
  The Docker smoke test builds all four images and removes and adds both tools.
- **Container reuse:** each hashed input that changes forces a rebuild.
- **GUI:** unit tests cover the choice, image, policy, password, ports, relay, and lifetime, and that a
  project without it has nothing of it. With `CCX_RUN_DOCKER_TESTS=1`, real containers show that a session
  in OpenChamber's automatic mode still asks, that roles still deny, and that login, terminal
  connection, restart, and `ccx close` work.
- **Merge requests:** unit tests cover the settings, remotes, allowlist, and `ccx-mr` with real Git repositories,
  including conflicts, renames, merged requests, moved commits, and quick actions. The scripted OpenCode
  session shows that the reviewer cannot edit code and is asked before each comment.
- **Guides:** commands and links in `docs/guides/` are tested, and the plugin guide is
  run without a real OpenCode session.

## What needs a manual check

The default and integration suites do not cover the following. Check them on a Docker
host before relying on a build:

- Image build, Compose startup, volume ownership, and image digests on each target
  architecture.
- Milvus access control, the `dbname` header, and the first root password change.
- Import into standalone Milvus through the project gateway.
- The interactive OpenCode session, tool approvals, and plugin loading; see
  [OpenCode plugins](guides/opencode-plugins.md).
- OpenChamber in a browser: log in, choose the project, send a message, answer a question, and use the
  terminal.
- A review of a real merge request with your GitLab and model, including one comment. The tests use a fake
  GitLab, and do not show how good the review of your model is.
- `uv sync`, tests, and `git commit` inside the read-only agent container.
- Your inference and embedding endpoints, and retrieval quality. Switch
  `EMBEDDING_API_BASE_URL` to a server with another model and check that `ccx open` asks;
  switch to another address of the same model and check that it does not.
- Vulnerability and supply-chain review of dependencies and images.
