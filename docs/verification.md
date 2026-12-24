# Code Context CLI Verification Report

## 0.4.2 proxy acceptance and pilot kit, 2026-12-15

**Parser checks passed. Human pilot and live Docker acceptance remain open.** This supersedes the missing-parser notes in earlier reports. No production proxy, network permissions or agent behavior changed. The candidate is unpublished.

| Check | Observed result |
|---|---|
| Squid 7.7 and nginx 1.28.3 with matching stream module | 33 policy tests passed, zero skips. Both native parsers exited 0 in syntax-only mode. The fixture uses local upstreams, isolated temporary paths and package support files. It checks syntax, not traffic or isolation. |
| CI enforcement | The proxy job sets CCX_REQUIRE_PROXY_PARSERS=1. Missing executables fail that job. It installs nginx from the nginx.org repo because the Debian bookworm archive only carries nginx 1.22, which cannot parse the http2 directive; against parsers older than 1.25.1 the test rewrites only that directive to the legacy listen form before parsing. No edits to /etc/hosts or skip on nginx DNS or privilege failures. Tested locally, not on hosted CI. |
| Python 3.12.15 and 3.13.16 | test.sh and build.sh succeeded on both with real Pi 1.7.0, Node 22.22.3 and both proxy parsers. Each suite: 230 passed, two opt-in integrations skipped, 83% coverage. |
| Separate integrations | Both opt-in tests passed on Python 3.12 and Node 22. One Milvus Lite deprecation warning. Compose config --quiet, pins, mirrors and diff checks passed. Only CCX changed version in uv.lock. |
| Pilot tooling | 18 synthetic scorer tests passed, including timing boundaries, missing data, lead checks, incidents and repeated confusion. The blank sheet returns INCOMPLETE (exit 2). No synthetic observations were entered as human results. |
| Installed wheel rehearsal | Outside the checkout, two disposable homes reported different settings paths. A temporary Graphify override failed --check and clearing it restored compatibility. Both projects rendered demo v1, v2 and v1 with matching SHA-256 values at each step, then removed the managed demo. Host rendering does not establish live execution. |

### Outstanding evidence

No developer observations were supplied or collected. Use the [facilitator checklist](pilot/facilitator.md) and [anonymous sheet](pilot/results.csv). Verify real, independent timed tasks and both team leads' rollback evidence before recording a decision. No Docker daemon or approved endpoint fixture was available. The live marker test, Docker smoke, index preservation and cross-project isolation checks in the 0.4.0 section remain required.

## 0.4.1 Pi smoke correction, 2026-12-15

**Pi blocker resolved.** The historical 0.4.0 failure below is superseded. The smoke test reads agent/pi-servers.json, sets CCX_CONFIG_DIR to the agent directory and asserts that no state-root compatibility copy exists. A project-only fixture policy enables registration; local stdio replaces the remote URL before launch. The parent and delegated Pi processes completed the four-call round trip with the expected tool restrictions. Production policy and agent code are unchanged.

| Check | Result |
|---|---|
| Pi 1.7.0, Node 22.22.3 | Seven smoke and agent tests passed, including the default-deny case. |
| Python 3.12.15 and 3.13.16 | test.sh and build.sh passed on each. Each suite had 210 passes, four skips, 83% coverage. Pi ran on both. |
| Installed wheel, separate Python 3.12 environment | ccx --version returned 0.4.1. Init and deps status --check passed. The Pi smoke test passed outside the checkout. |
| Integration suite | Both opt-in integrations passed separately on Python 3.12 and Node 22. One Milvus Lite pkg_resources deprecation warning. |
| Static checks | Pin and mirror comparison, Compose config --quiet, lint, formatting and strict typing passed. Only the root package version changed in uv.lock. |

The other two skipped tests require Squid and nginx. Live Docker and OpenCode acceptance, proxy parser checks and the two-team pilot remain outstanding. This is an unpublished candidate. See the [patch instructions](releases/0.4.1.md) and the outstanding runtime and pilot checks below.

## 0.4.0 developer experience candidate, 2026-12-15

**Not cleared for release.** Local checks passed except the optional Pi smoke fixture described below. No published release, network policy change, dependency upgrade or index migration.

| Gate | Result |
|---|---|
| A. Baseline | Compared 0e735b8 to 1239930: plan files only. Matched source anchors. Python 3.12 baseline test.sh: 203 passed, 5 skipped. build.sh succeeded. Corrected the new Pi characterization input to include MCP command and timeout; 89 targeted tests passed before feature edits. |
| B. Configuration | 68 targeted tests passed; config show --help succeeded. Checked missing home, explicit home, environment precedence, spaces, custom policy directory, hidden sentinel, registered slug and read-only behavior. |
| C. Plugins | 35 targeted tests passed. Tested snapshots, two reopens, changed digest, interrupted render, output edits, conflicts, watcher, lock, Pi and separate projects. No evidence of actual OpenCode loading yet. |
| D. Dependencies | Pin/mirror checker passed, 12 targeted tests passed. Guard mismatches, missing inputs, custom templates and stale runtime covered. uv.lock changed only the CCX version. |
| E. Guides | Guide test passed: internal links, flags, offline commands, fixture checksums and render transitions. All five guides, JS examples and upgrade guide included in the source archive. |
| F. Builds | Python 3.12.15 and 3.13.16: test.sh and build.sh exit 0 on both, 209 passed and 5 skipped each, 83% coverage. Initial policy exception regression corrected. Removed the test harness's UV_PROJECT_ENVIRONMENT override, which conflicted with CCX validation. Version 0.4.0, wheel and sdist confirmed. |
| F. Integrations | Python 3.12 with Node 22.22.3: test-integrations.sh passed both Graphify and semantic integration tests (one warning). Docker Compose config --quiet with .env.example passed. Policy tests: 31 passed, 2 skipped for missing Squid and nginx. |
| F. Offline rehearsal | Outside checkout, installed the baseline wheel, populated a synthetic home, installed 0.4.0 via uv tool, inspected drift before init, ran env check and deps status --check, imported/listed/removed demo and invoked host rendering. Reinstalled 0.3.0 and refreshed runtime. Hashes of .env, custom Dockerfile, policy, project record, native JS and synthetic index marker were unchanged at both checkpoints. No live database was tested. |

### Release blockers and next checks

- **Pi fixture:** real Pi 1.7.0 on Node 22 fails before launch at tests/test_pi_smoke.py:79, FileNotFoundError for the state-root pi-servers.json. Reproduced against the original 0.3.0 wheel. The renderer writes agent/pi-servers.json; the fixture also assumes a web server without supplying an allowing fixture policy. Obtain scope approval to update the smoke test's config path and local fixture policy. Do not add a legacy copy or loosen production policy.
- **Runtime:** Docker CLI and Compose were available for static checks only. No daemon socket or approved endpoints. Run the [interactive marker procedure](guides/opencode-plugins.md) on the pinned image, including the built-in and post-removal checks. Run the proxy CI job with both parsers installed. Run `CCX_RUN_DOCKER_TESTS=1 ./scripts/smoke.sh /path/to/disposable/repository` only with approved endpoints and synthetic code; verify a live upgrade and rollback, retained indexes and isolation.
- **Pilot:** not run. Recruit six developers across at least two teams, including newcomers and upgraders. With images cached, give goal-only tasks. Require at least five of six to find the active file within two minutes, verify an import within five and diagnose a mismatch within five, excluding downloads and indexing. Both leads must match the reviewed digest and roll back. Record only timings and wrong turns, retest repeated confusion, and require no leaks, unintended overwrites or cross-project loads.

## 0.3.0 network hardening

Release candidate: `0.3.0`. Checked on December 11, 2026 in a Linux sandbox with
Python 3.14, Squid 7.7, and nginx 1.28. Docker was not available, so the
container acceptance tests below marked "smoke" were not run for this release.
Run `CCX_RUN_DOCKER_TESTS=1 ./scripts/smoke.sh <disposable repo>` and
`ccx verify <project>` on a Docker host before you rely on the isolation.

### Section 7 tests and where they run

| Test | Unit tests (`tests/`) | `ccx verify` and smoke |
| --- | --- | --- |
| An unlisted public host fails | `test_squid_config_hard_deny_first`, `test_verify_reports_failures` | `proxy_unlisted` is 403 |
| A bare public IP fails | `test_validation_errors_name_file_and_line` (IP host rejected) | `direct_public_ip` false, `proxy_bare_ip` 403 |
| A public DNS lookup fails | `test_docker_command_isolated` (`--dns 127.0.0.1`, internal network only) | `public_dns` false |
| `host.docker.internal`, `169.254.169.254`, and a private address fail | `test_docker_command_isolated`, `test_proxy_and_gateway_containers` | DNS, direct, and proxy checks for each |
| `etcd:2379` and `minio:9000` are not reachable | `test_storage_is_separate_from_project_networks` | `etcd` and `minio` false |
| A listed host works | `test_baseline_only_pypi` | `proxy_listed` is 200 |
| A listed host on an unlisted port fails | `test_merge_order_and_first_source_wins` | `proxy_listed_other_port` is 403 |
| Merge order is correct | `test_merge_order_and_first_source_wins`, `test_policy_dir_setting` | `ccx policy show` |
| The hard deny list wins over an overlay | `test_hard_deny_wins_over_overlay` | `proxy_private`, `proxy_metadata` |
| Each validation error is reported with file and line | `test_validation_errors_name_file_and_line`, `test_duplicate_alias_conflict`, `test_wildcard_warning`, `test_invalid_overlay_stops_before_docker` | `ccx policy check` |
| No overlay file except the baseline in the repository | `test_repository_has_no_other_policy_files` | none |
| Project credentials see only the project's collections | `test_local_provisioner_rest_calls`, `test_verify_detects_cross_project_access` | `milvus.own_collections` |
| Access to another project's collection fails | `test_verify_passes_other_project` | `other_list_status`, `other_query_status` (two projects in smoke) |
| The agent has no real Milvus token, inference key, or embedding key | `test_generated_files_do_not_embed_keys`, `test_verify_detects_real_key_in_environment` | `/proc/*/environ` check |
| Local and remote mode give the same agent config | `test_local_and_remote_agent_config_are_identical` | none |
| `CCX_PROXY_LOG=off` creates no log file | `test_rendered_files_are_private`, `test_log_directory_only_when_logging`, `test_proxy_and_gateway_containers` | smoke checks no `access.log` |
| `CCX_PROXY_LOG=on` lines have only the five fields | `test_log_format_has_five_fields`, `test_denied_counts` | smoke checks the line format |

Other new tests: rendered files are mode 0600 in 0700 directories; the gateway
injects keys and `dbname` and verifies TLS; unsafe keys are rejected; the agent
mounts neither the state root nor the proxy or log files; agent `--read-only`,
tmpfs, and limits; read-only git hooks; label-based `ccx close`; provisioner
password rotation; and the remote stub error. `squid -k parse` and `nginx -t`
run on the rendered configs when the binaries are installed.

### Results in this sandbox

| Check | Result |
| --- | --- |
| `scripts/test.sh` (ruff, ruff format, strict mypy, pytest, `bash -n`) | Passed: 205 tests, 3 skipped (opt-in integrations), 81% statement coverage |
| Rendered Squid config with a local Squid 7.7 | `pypi.org:443` 200; `example.com`, `1.1.1.1`, `localhost`, `pypi.org:8443`, and plain HTTP 403; overlay host on 8443 allowed; `*.github.com` matches `github.com` and `api.github.com` |
| Squid log format and rotation | `2026-12-12T05:13:10+0000 deny example.com 443 default`; `logd.sh` keeps N files |
| Rendered nginx config with a local nginx 1.28 | `nginx -t` passes; the client `Authorization` header is replaced with the real key; non-`/v1/` paths return 404 |
| Long dash character in any file | None |

### Not verified here (Docker needed)

- `ccx verify` and `scripts/smoke.sh` against real containers, including the two
  project Milvus checks and the proxy logging checks.
- Milvus 2.5.6 RBAC behavior, the `dbname` header path, and the root password
  change at first open.
- WP8 step 3: a session with logging on to record every denied host. The known
  one, OpenCode's upgrade check to `registry.npmjs.org`, is from the source code.
- WP7 acceptance: `uv sync`, tests, and `git commit` inside the read-only agent.
- The digest-pinned proxy and gateway images on each target architecture.

## 0.1.3 report

Release candidate: `0.1.3`. Verification performed on October 10, 2026 in a Linux
sandbox with Python 3.12.13 and Node 20.20.2. The Docker runtime specifies Node 22;
Docker was not installed in this sandbox.

### Completed checks

| Check | Result |
| --- | --- |
| Default pytest suite | 115 passed; 2 opt-in integration tests skipped in this invocation |
| Default-suite Python statement coverage | 77%; integration coverage not combined |
| Python MCP regression tests | 7 passed with both host MCP 1.30 and pinned runtime MCP 1.26; all 7 failed before the fix |
| Stdio MCP facade | All four tools invoked over the protocol; server startup and calls run with warnings treated as errors |
| Real Graphify integration | Passed: extraction, custom output, report generation, incremental update, query |
| Real semantic integration | Passed through the Python stdio MCP facade and Node MCP: local Milvus Lite, initial index, status, search, modify/add/delete refresh, export, failed-import rollback, clear |
| Empty-index regressions | Docker build allowlist ignored for semantic indexing; genuine Git exclusion respected; all-excluded source returns a failed snapshot promptly |
| Existing embedding schema | Wrong-dimensional collection rejected; explicit full rebuild restores the test endpoint's dimension |
| Native watcher | Passed: debounce and preservation of events arriving during an active refresh |
| Import success path | Passed with a mocked Milvus boundary: row checks, promotion call, path remapping, ownership marker |
| Archive safety | Passed: checksum corruption, path traversal, symlink, unknown-version and manifest checks |
| Graph cleanup safety | Passed: unmanaged directories are refused |
| Ruff lint and formatting | Passed |
| Strict mypy | Passed across 27 source files |
| Bash syntax | Passed for all supplied scripts |
| JavaScript syntax and pinned upstream export contracts | Passed |
| Python wheel and source distribution build | Passed |
| Clean-environment wheel installation | Passed; `ccx init` and `ccx env check` succeeded |
| Packaged assets | Verified Docker, Compose, hidden environment template, npm lock and runtime requirements are in the wheel |
| npm dependency audit | 0 reported vulnerabilities in the locked adapter tree at verification time |

The live semantic test uses a deterministic local HTTP embedding stub and a real
Milvus Lite process. This validates API/data-flow integration, not retrieval
quality, model behavior, credentials, or the user's endpoint deployment.

The earlier 0.1.0 integration test bypassed the outer Python MCP dispatch layer.
Version 0.1.1 corrects that gap: the same semantic lifecycle now crosses the
Python MCP subprocess before reaching the Node server, and explicit regression
tests cover the reported nested-event-loop error and settings warning. The local
Milvus Lite dependency still emits an unrelated `pkg_resources` deprecation warning.

### Not verified here (0.1.3)

- **Docker image build and Compose startup:** the daemon/CLI was unavailable.
  Service readiness, image tags on the target architecture, volume ownership and
  container-to-host routing require the supplied Docker smoke run.
- **Successful import promotion against standalone Milvus:** Milvus Lite does not
  implement `RenameCollection`. The live test asserts cleanup after that RPC
  fails, rather than pretending a mocked rename is a live round trip.
- **OpenCode TUI and inference:** no real model endpoints or user credentials were
  supplied. Provider loading, interactive approvals and final model responses
  require an operator acceptance run.
- **Platform matrix:** tests ran on Linux/Python 3.12. CI definitions for Python
  3.13 and other jobs are supplied but were not executed by GitHub Actions here.
- **Security certification:** the npm audit is not a full security review. Python
  dependencies, container layers, base-image digests and unused provider paths
  need the operator's normal vulnerability and supply-chain checks.

### Reproduce

```bash
./scripts/test.sh
./scripts/test-integrations.sh
./scripts/build.sh

# After reviewing ~/.code-context-cli/.env and starting Docker:
CCX_RUN_DOCKER_TESTS=1 ./scripts/smoke.sh /path/to/disposable/repository
```

The normal test command deliberately omits Docker and live model calls.
`test-integrations.sh` installs the optional integration group and locked npm
packages, then uses a local embedding stub. The smoke script can transmit the
test repository to the embedding endpoint configured by the operator.

### Release notes

The implementation separates host orchestration, infrastructure adapters,
semantic context, graph context and container entry points. Dependencies are
locked, graph deletion is ownership-guarded, and index success is verified against
stored vectors rather than trusting an upstream progress message alone.

The official OpenCode image provides the version for the Debian-based final
runtime. This explicit architecture adjustment, dense-only vector export, the
first-refresh rebuild after import, and local single-user trust assumptions are
documented in `architecture.md` and `requirements.md`.
