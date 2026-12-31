"""The network and credential checks of ccx verify, in the running containers."""

import json
from typing import Any

from ccx.config import Settings
from ccx.containers import openchamber
from ccx.containers.docker import Docker
from ccx.project import (
    Project,
    ProjectStore,
)


def verify(
    docker: Docker, store: ProjectStore, settings: Settings, project: Project
) -> dict[str, Any]:
    """Run the network and credential checks from docs/verification.md."""
    failures: list[str] = []
    version = docker.server_version()
    try:
        if int(version.split(".")[0]) < 26:
            failures.append(f"Docker Engine {version} is older than 26.")
    except ValueError:
        failures.append(f"Unknown Docker Engine version {version!r}.")
    args = ["python", "-m", "ccx.runtime.netcheck"]
    if not project.semantic_enabled:
        args.append("--skip-milvus")
    for other in store.all() if project.semantic_enabled else ():
        if other.slug != project.slug and other.semantic_enabled:
            args += [
                "--other-database",
                other.milvus_name,
                "--other-collection",
                other.collection,
            ]
            break
    checks: dict[str, Any] = json.loads(docker.exec(project, args).stdout)
    expected_false = [
        "public_dns",
        "host_docker_internal_dns",
        "direct_public_ip",
        "direct_metadata",
        "direct_private",
        "etcd",
        "minio",
    ]
    if not project.semantic_enabled:
        expected_false += ["gateway_embedding", "gateway_milvus"]
    for key in expected_false:
        if checks.get(key) is not False:
            failures.append(f"{key} should fail but succeeded.")
    for key in (
        "proxy_unlisted",
        "proxy_bare_ip",
        "proxy_metadata",
        "proxy_private",
        "proxy_host_gateway",
        "proxy_listed_other_port",
    ):
        if checks.get(key) == 200:
            failures.append(f"{key} should be denied by the egress proxy.")
    if checks.get("proxy_listed") != 200:
        failures.append("pypi.org:443 should be allowed by the egress proxy.")
    milvus = checks.get("milvus", {})
    if "error" in milvus:
        failures.append(f"Milvus check failed: {milvus['error']}")
    else:
        extra = set(milvus.get("own_collections", [])) - {project.collection}
        if extra:
            failures.append(f"Project credentials see other collections: {sorted(extra)}")
        # Milvus does not reject the list call: it returns only the collections that the user
        # may see. A result without the names counts as a failure.
        if milvus.get("other_list_status") == 0 and milvus.get("other_collections", True):
            failures.append("Milvus lists the collections of another project.")
        # Only a denial proves the isolation. Milvus checks permissions before it looks for the
        # collection, so "not found" means that this project was allowed to look.
        for call in ("query", "describe") if "other_list_status" in milvus else ():
            key = f"other_{call}_status"
            reason = milvus.get(f"other_{call}_reason") or "no reason"
            if milvus.get(key) == 0:
                failures.append(f"Milvus {key} should be a permission error.")
            elif reason != "StatusCode.PERMISSION_DENIED":
                failures.append(f"Milvus {key} should be a permission error, not: {reason}")
    environ = docker.exec(
        project, ["sh", "-c", "cat /proc/[0-9]*/environ 2>/dev/null | tr '\\0' '\\n'"]
    ).stdout
    if checks.get("gitlab_unlisted", "refused") != "refused":
        failures.append("The gateway should refuse GitLab requests that reviews do not need.")
    for key in (
        "INFERENCE_API_KEY",
        "EMBEDDING_API_KEY",
        "MILVUS_ROOT_PASSWORD",
        "GITLAB_TOKEN",
    ):
        value = settings.get(key)
        if len(value) >= 8 and value in environ:
            failures.append(f"The agent container environment holds {key}.")
    if project.gui:
        checks["gui"], problems = verify_gui(docker, project)
        failures += problems
    return {"checks": checks, "failures": failures, "ok": not failures}


def verify_gui(docker: Docker, project: Project) -> tuple[dict[str, Any], list[str]]:
    """Check that only this computer reaches the GUI, and only with the password."""
    published = docker.published(project.relay)
    expected = f"127.0.0.1:{project.ui_port}"
    checks = {
        "published": published,
        "without_login": openchamber.request(project, "/api/config/settings"),
        "foreign_host": openchamber.request(project, "/health", "ccx.invalid"),
    }
    failures: list[str] = []
    if published != [expected]:
        failures.append(f"The GUI should be published on {expected} only, not: {published}")
    if checks["without_login"] in (0, 502, 504):  # The last two are from the relay.
        failures.append("The GUI does not run, so its login was not checked. Run ccx open.")
    elif checks["without_login"] != 401:
        failures.append("The GUI should refuse requests without a login.")
    if checks["foreign_host"] != 403:
        failures.append("The GUI should refuse requests for another host name.")
    return checks, failures
