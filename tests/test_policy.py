import base64
import io
import json
import os
import re
import shutil
import stat
import subprocess
from pathlib import Path
from typing import Any

import pytest
from click.testing import CliRunner

from ccx import policy, provision
from ccx.cli import cli
from ccx.config import Settings, asset_root
from ccx.errors import CcxError
from ccx.project import Project, ProjectStore
from ccx.render import (
    MilvusRoute,
    log_daemon,
    nginx_config,
    remove_proxy_files,
    squid_config,
    write_proxy_files,
)

ROUTE = MilvusRoute("milvus-upstream:19530", False, "ccx_db_1:pw-1234", "ccx_db_1")


def write(path: Path, text: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)
    return path


def user_overlay(settings: Settings, name: str, text: str) -> Path:
    return write(settings.home / "policy.d" / name, text)


def test_baseline_shipped_hosts(settings: Settings) -> None:
    # The baseline covers the package indexes only. The inference host comes from the
    # shipped default of INFERENCE_API_BASE_URL, on the port of that URL.
    merged = policy.load(settings)
    assert {(r.host, r.port, r.source) for r in merged.http} == {
        ("pypi.org", 443, "baseline"),
        ("files.pythonhosted.org", 443, "baseline"),
        ("bifrost.cluster.desedev.com", 80, "settings"),
    }
    assert merged.tcp == []
    assert merged.aliases() == ["inference", "embedding", "milvus"]


def with_endpoint(settings: Settings, url: str) -> Settings:
    return Settings(settings.home, {**settings.values, "INFERENCE_API_BASE_URL": url})


@pytest.mark.parametrize(
    ("url", "port"),
    [
        ("https://LLM.example.com/v1", 443),
        ("http://llm.example.com/v1", 80),
        ("https://llm.example.com:8443/v1", 8443),
    ],
)
def test_inference_host_is_allowed(settings: Settings, url: str, port: int) -> None:
    merged = policy.load(with_endpoint(settings, url))
    rules = [(r.host, r.port, r.origin) for r in merged.http if r.source == "settings"]
    # Exactly one rule: the shipped default host is no longer allowed.
    assert rules == [("llm.example.com", port, "INFERENCE_API_BASE_URL")]


@pytest.mark.parametrize(
    "url", ["http://10.0.0.1:8000/v1", "http://[::1]:8000/v1", "http://my_host/v1", "http://*.a.b/"]
)
def test_inference_host_without_dns_name_gets_no_rule(settings: Settings, url: str) -> None:
    merged = policy.load(with_endpoint(settings, url))
    assert all(r.source == "baseline" for r in merged.http)
    assert merged.endpoints[0].base_url == url.rstrip("/")


def test_inference_host_keeps_existing_label(settings: Settings) -> None:
    user_overlay(settings, "a.yaml", "version: 1\nhttp_hosts:\n  - host: llm.example.com\n")
    merged = policy.load(with_endpoint(settings, "https://llm.example.com/v1"))
    assert [r.source for r in merged.http if r.host == "llm.example.com"] == ["user"]


def test_squid_defines_every_source(settings: Settings) -> None:
    text = squid_config(policy.load(settings), logging=False)
    assert "act_allow src_settings" in text
    used = set(re.findall(r"\bsrc_\w+", text))
    assert used <= set(re.findall(r"^acl (src_\w+) ", text, re.M))
    assert {f"src_{source}" for source in policy.SOURCES} <= used


def test_repository_has_no_other_policy_files() -> None:
    root = Path(__file__).resolve().parents[1]
    found = [
        p.relative_to(root).as_posix()
        for p in root.rglob("*.yaml")
        if ".venv" not in p.parts and "policy" in p.as_posix()
    ]
    assert found == ["src/ccx/assets/policy/baseline.yaml"]
    for path in root.rglob("*"):
        if ".venv" in path.parts or not path.is_file() or path.suffix not in (".yaml", ".yml"):
            continue
        text = path.read_text()
        assert "registry.npmjs.org" not in text and "mcp.exa.ai" not in text, path


def test_merge_order_and_first_source_wins(settings: Settings, project: Project) -> None:
    user_overlay(
        settings,
        "10-team.yaml",
        "version: 1\nhttp_hosts:\n  - host: PyPI.org\n  - host: registry.npmjs.org\n",
    )
    write(
        settings.home / "projects" / project.slug / "policy.yaml",
        "version: 1\nhttp_hosts:\n  - host: registry.npmjs.org\n  - host: api.example.com\n"
        "    ports: [443, 8443]\n",
    )
    merged = policy.load(settings, project.slug)
    labels = {(r.host, r.port): r.source for r in merged.http}
    assert labels[("pypi.org", 443)] == "baseline"
    assert labels[("registry.npmjs.org", 443)] == "user"
    assert labels[("api.example.com", 8443)] == "project"
    assert merged.allows("API.example.com", 8443)
    assert not merged.allows("api.example.com", 80)
    # Other projects do not see this project's file.
    assert not policy.load(settings, "other").allows("api.example.com")


def test_policy_dir_setting(settings: Settings, tmp_path: Path) -> None:
    write(tmp_path / "team/a.yaml", "version: 1\nhttp_hosts:\n  - host: github.com\n")
    extra = Settings(settings.home, {**settings.values, "CCX_POLICY_DIR": str(tmp_path / "team")})
    assert policy.load(extra).allows("github.com")


@pytest.mark.parametrize(
    ("body", "message"),
    [
        ("http_hosts:\n  - host: 10.0.0.1\n", "IP address"),
        ("http_hosts:\n  - host: '*'\n", "not a valid wildcard"),
        ("http_hosts:\n  - host: '*.com'\n", "too broad"),
        ("http_hosts:\n  - host: https://pypi.org\n", "scheme or path"),
        ("http_hosts:\n  - host: pypi.org/simple\n", "scheme or path"),
        ("http_hosts:\n  - host: pypi.org\n    ports: [70000]\n", "1..65535"),
        ("http_hosts:\n  - host: pypi.org\n    ports: [0]\n", "1..65535"),
        ("tcp_services:\n  - alias: Bad_Alias\n    upstream: db.corp:5432\n", "alias"),
        ("tcp_services:\n  - alias: milvus\n    upstream: db.corp:5432\n", "reserved"),
        ("tcp_services:\n  - alias: db\n    upstream: http://db.corp:5432\n", "scheme"),
        ("tcp_services:\n  - alias: db\n    upstream: db.corp:8080\n", "collides"),
        ("unknown: 1\n", "unknown keys"),
    ],
)
def test_validation_errors_name_file_and_line(settings: Settings, body: str, message: str) -> None:
    path = user_overlay(settings, "bad.yaml", "version: 1\n" + body)
    with pytest.raises(CcxError, match=message) as error:
        policy.load(settings)
    assert f"{path}:" in str(error.value)
    if "  - " in body:
        assert f"{path}:3" in str(error.value)


def test_version_required(settings: Settings) -> None:
    user_overlay(settings, "bad.yaml", "http_hosts: []\n")
    with pytest.raises(CcxError, match="version must be 1"):
        policy.load(settings)


def test_duplicate_alias_conflict(settings: Settings) -> None:
    service = "version: 1\ntcp_services:\n  - alias: db\n    upstream: {}:5432\n"
    user_overlay(settings, "a.yaml", service.format("db1.corp"))
    user_overlay(settings, "b.yaml", service.format("db1.corp"))
    assert [s.alias for s in policy.load(settings).tcp] == ["db"]
    user_overlay(settings, "b.yaml", service.format("db2.corp"))
    with pytest.raises(CcxError, match="already maps to db1.corp:5432"):
        policy.load(settings)


def test_wildcard_warning(settings: Settings) -> None:
    user_overlay(settings, "w.yaml", "version: 1\nhttp_hosts:\n  - host: '*.github.com'\n")
    merged = policy.load(settings)
    assert merged.warnings and "every subdomain" in merged.warnings[0]
    assert merged.allows("api.github.com") and not merged.allows("github.com.evil.org")


def test_squid_config_hard_deny_first(settings: Settings) -> None:
    text = squid_config(policy.load(settings), logging=False)
    for network in ("10.0.0.0/8", "169.254.0.0/16", "127.0.0.0/8", "172.16.0.0/12", "fc00::/7"):
        assert network in text
    assert text.index("http_access deny hard_deny") < text.index("http_access allow")
    assert "http_access deny !CONNECT" in text
    assert text.rstrip().endswith("http_access deny all") or "http_access deny all" in text
    assert "access_log none" in text and "logfile_daemon" not in text
    assert "dstdomain -n pypi.org" in text


def test_hard_deny_wins_over_overlay(settings: Settings) -> None:
    # localhost resolves to 127.0.0.1. Listing it must not allow it.
    user_overlay(settings, "l.yaml", "version: 1\nhttp_hosts:\n  - host: localhost\n")
    text = squid_config(policy.load(settings), logging=False)
    lines = text.splitlines()
    deny = lines.index("http_access deny hard_deny act_deny src_hard")
    allow = next(
        i for i, line in enumerate(lines) if "allow CONNECT" in line and "src_user" in line
    )
    assert deny < allow


def test_log_format_has_five_fields(settings: Settings) -> None:
    text = squid_config(policy.load(settings), logging=True)
    line = next(item for item in text.splitlines() if item.startswith("logformat ccx"))
    assert len(line.split()[2:]) == 5
    assert "access_log daemon:/var/log/ccx/access.log logformat=ccx" in text
    daemon = log_daemon(settings)
    assert str(int(settings.get("CCX_PROXY_LOG_MAX_MB")) * 1024 * 1024) in daemon
    assert "@" not in daemon.replace("$@", "")


def test_nginx_config_injects_keys_and_database(settings: Settings) -> None:
    configured = Settings(
        settings.home,
        {
            **settings.values,
            "INFERENCE_API_KEY": "real-inference-key",
            "EMBEDDING_API_KEY": "real-embedding-key",
            "INFERENCE_API_BASE_URL": "https://llm.corp.example/v1",
        },
    )
    user_overlay(
        configured,
        "svc.yaml",
        "version: 1\ntcp_services:\n  - alias: team-db\n    upstream: db.corp:5432\n",
    )
    text = nginx_config(policy.load(configured), configured, ROUTE)
    assert 'proxy_set_header Authorization "Bearer real-inference-key";' in text
    assert 'proxy_set_header Authorization "Bearer real-embedding-key";' in text
    assert "proxy_ssl_verify on;" in text and "proxy_ssl_name llm.corp.example;" in text
    assert base64.b64encode(b"ccx_db_1:pw-1234").decode() in text
    assert 'grpc_set_header dbname "ccx_db_1";' in text
    assert "grpc_pass grpc://milvus-upstream:19530;" in text
    assert "listen 5432;" in text and "proxy_pass db.corp:5432;" in text
    assert "http2 on;" in text


def test_nginx_route_for_the_bifrost_model_list(settings: Settings) -> None:
    configured = Settings(
        settings.home,
        {
            **settings.values,
            "INFERENCE_API_KEY": "real-inference-key",
            "INFERENCE_API_BASE_URL": "https://llm.corp.example/openai/v1",
        },
    )
    merged = policy.load(configured)
    text = nginx_config(merged, configured, ROUTE)
    route = text.split("location = /bifrost/v1/models {")[1].split("}")[0]
    assert "proxy_pass https://llm.corp.example:443/v1/models;" in route
    assert "Bearer real-inference-key" in route and "proxy_ssl_verify on;" in route
    # Other traffic keeps the configured path.
    assert "proxy_pass https://llm.corp.example:443/openai/v1/;" in text
    assert "= /v1/models" not in text and text.count("/bifrost/") == 1


def test_nginx_rejects_unsafe_key(settings: Settings) -> None:
    bad = Settings(settings.home, {**settings.values, "INFERENCE_API_KEY": 'a";\ninclude x'})
    with pytest.raises(CcxError, match="not allowed"):
        nginx_config(policy.load(bad), bad, ROUTE)


def test_remote_route_uses_tls(settings: Settings) -> None:
    remote = Settings(
        settings.home,
        {**settings.values, "SIDECAR_MODE": "remote", "MILVUS_REMOTE_ADDRESS": "m.corp:443"},
    )
    route = provision.milvus_route(remote, provision.Credentials("tok", "ccx_a"))
    text = nginx_config(policy.load(remote), remote, route)
    assert "grpc_pass grpcs://m.corp:443;" in text and "grpc_ssl_verify on;" in text


def mode(path: Path) -> int:
    return stat.S_IMODE(path.stat().st_mode)


def test_rendered_files_are_private(settings: Settings, tmp_path: Path) -> None:
    squid, gateway = write_proxy_files(tmp_path, policy.load(settings), settings, ROUTE)
    for path in (squid / "squid.conf", squid / "ERR_CCX_DENIED", gateway / "nginx.conf"):
        assert mode(path) == 0o600
    assert mode(tmp_path / "proxy") == 0o700
    assert not (squid / "logd.sh").exists()
    on = Settings(settings.home, {**settings.values, "CCX_PROXY_LOG": "on"})
    write_proxy_files(tmp_path, policy.load(on), on, ROUTE)
    assert mode(squid / "logd.sh") == 0o700
    write_proxy_files(tmp_path, policy.load(settings), settings, ROUTE)
    assert not (squid / "logd.sh").exists()
    remove_proxy_files(tmp_path)
    assert not (tmp_path / "proxy").exists()


def test_remove_proxy_files_keeps_credentials_and_stack(settings: Settings, tmp_path: Path) -> None:
    # remove_proxy_files only rmtree's the proxy directory; the credential and
    # the stack record are siblings and must survive so reuse keeps working.
    squid, gateway = write_proxy_files(tmp_path, policy.load(settings), settings, ROUTE)
    credentials = write(tmp_path / "credentials.json", '{"token": "t", "database": "d"}\n')
    stack = write(tmp_path / "stack.json", '{"hash": "abc"}\n')
    assert squid.is_dir() and gateway.is_dir()
    remove_proxy_files(tmp_path)
    assert not (tmp_path / "proxy").exists()
    assert credentials.is_file() and stack.is_file()


def parser_binary(name: str) -> Path:
    binary = shutil.which(name)
    if not binary:
        if os.getenv("CCX_REQUIRE_PROXY_PARSERS") == "1":
            pytest.fail(f"Required parser not installed: {name}")
        pytest.skip(f"{name} is not installed")
    return Path(binary)


def nginx_version(binary: Path) -> tuple[int, int, int]:
    result = subprocess.run([binary, "-v"], capture_output=True, text=True, check=True)
    match = re.search(r"nginx/(\d+)\.(\d+)\.(\d+)", result.stderr)
    assert match, result.stderr
    major, minor, patch = (int(part) for part in match.groups())
    return major, minor, patch


def legacy_http2(text: str) -> str:
    # Rewrite the http2 directive to the legacy listen parameter form accepted
    # by nginx older than 1.25.1, so the parse test works on any installed
    # parser. The renderer's emitted form is pinned by the content test.
    rewritten, count = re.subn(r"listen (\d+);\n\s*http2 on;\n", r"listen \1 http2;\n", text)
    assert count == 1, f"expected one http2 directive, found {count}"
    return rewritten


def test_squid_parses_rendered_config(settings: Settings, tmp_path: Path) -> None:
    squid = parser_binary("squid")
    user_overlay(settings, "w.yaml", "version: 1\nhttp_hosts:\n  - host: '*.github.com'\n")
    text = squid_config(policy.load(settings), logging=False)
    text = text.replace("deny_info ERR_CCX_DENIED", "deny_info ERR_ACCESS_DENIED")
    # Allow a distro package unpacked without installing or starting its service.
    prefix = squid.resolve().parents[1]
    if prefix != Path("/usr") and (prefix / "share/squid/mime.conf").is_file():
        text += (
            f"\nmime_table {prefix}/share/squid/mime.conf\n"
            f"icon_directory {prefix}/share/squid/icons\n"
            f"unlinkd_program {prefix}/lib/squid/unlinkd\n"
        )
    config = write(tmp_path / "squid.conf", text)
    result = subprocess.run(
        [squid, "-k", "parse", "-f", str(config)],
        capture_output=True,
        text=True,
        check=False,
        timeout=20,
    )
    assert result.returncode == 0, result.stderr
    assert "FATAL" not in result.stderr + result.stdout


def test_legacy_http2_rewrite() -> None:
    rendered = "  server {\n    listen 19530;\n    http2 on;\n    location / {\n"
    assert legacy_http2(rendered) == "  server {\n    listen 19530 http2;\n    location / {\n"
    with pytest.raises(AssertionError, match="expected one http2 directive"):
        legacy_http2("  server {\n    listen 19530;\n")


def test_nginx_parses_rendered_config(settings: Settings, tmp_path: Path) -> None:
    nginx = parser_binary("nginx")
    user_overlay(
        settings,
        "s.yaml",
        "version: 1\ntcp_services:\n  - alias: db\n    upstream: 127.0.0.1:5432\n",
    )
    # Test the real renderer with synthetic local upstreams, independent of
    # Docker DNS, host configuration, and the developer's endpoint settings.
    local = Settings(
        settings.home,
        {
            **settings.values,
            "INFERENCE_API_BASE_URL": "http://127.0.0.1:8000/v1",
            "EMBEDDING_API_BASE_URL": "http://127.0.0.1:8001/v1",
            "INFERENCE_API_KEY": "fixture",
            "EMBEDDING_API_KEY": "fixture",
        },
    )
    route = MilvusRoute("127.0.0.1:19530", False, ROUTE.token, ROUTE.database)
    merged = policy.load(local)
    text = nginx_config(merged, local, route)
    if nginx_version(nginx) < (1, 25, 1):
        text = legacy_http2(text)
    module = nginx.resolve().parents[1] / "lib/nginx/modules/ngx_stream_module.so"
    text = text.replace("/tmp/", f"{tmp_path}/")
    if module.exists():
        text = f"load_module {module};\n" + text
    config = write(tmp_path / "nginx.conf", text)
    result = subprocess.run(
        [nginx, "-t", "-p", str(tmp_path), "-c", str(config), "-e", "stderr"],
        capture_output=True,
        text=True,
        check=False,
        timeout=20,
    )
    output = result.stderr
    assert result.returncode == 0, output
    assert "test is successful" in output


def with_root(settings: Settings, **values: str) -> Settings:
    return Settings(
        settings.home,
        {**settings.values, "MILVUS_ROOT_PASSWORD": "root-Secret-1", **values},
    )


class FakeResponse(io.BytesIO):
    def __enter__(self) -> "FakeResponse":
        return self

    def __exit__(self, *args: object) -> None:
        self.close()


def counting_milvus(calls: list[str]) -> Any:
    """A urlopen stub that records every REST path and answers with empty lists."""

    def fake(request: Any, timeout: float) -> FakeResponse:
        path = request.full_url.rsplit("/v2/vectordb/", 1)[1]
        calls.append(path)
        data: Any = [] if path.endswith("list") else {}
        return FakeResponse(json.dumps({"code": 0, "data": data}).encode())

    return fake


def test_local_provisioner_rest_calls(
    settings: Settings, project: Project, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[tuple[str, dict[str, Any], str]] = []

    def fake(request: Any, timeout: float) -> FakeResponse:
        path = request.full_url.rsplit("/v2/vectordb/", 1)[1]
        calls.append((path, json.loads(request.data), request.headers["Authorization"]))
        data: Any = [] if path.endswith("list") else {}
        return FakeResponse(json.dumps({"code": 0, "data": data}).encode())

    monkeypatch.setattr(provision, "urlopen", fake)
    settings = with_root(settings)
    credentials = provision.LocalMilvusProvisioner(settings).provision(project)
    name = project.milvus_name
    paths = [c[0] for c in calls]
    assert "databases/create" in paths and "roles/create" in paths
    grants = [c[1] for c in calls if c[0] == "roles/grant_privilege_v2"]
    assert {g["privilege"] for g in grants} == {"DatabaseAdmin", "CollectionAdmin"}
    assert all(g["dbName"] == name and g["roleName"] == name for g in grants)
    assert ("users/grant_role", {"userName": name, "roleName": name}) in [
        (c[0], c[1]) for c in calls
    ]
    root = settings.get("MILVUS_ROOT_PASSWORD")
    assert all(c[2] == f"Bearer root:{root}" for c in calls)
    assert credentials.database == name
    assert credentials.token.startswith(f"{name}:") and root not in credentials.token


def test_provisioner_rotates_password(
    settings: Settings, project: Project, monkeypatch: pytest.MonkeyPatch
) -> None:
    created: list[str] = []

    def fake(request: Any, timeout: float) -> FakeResponse:
        path = request.full_url.rsplit("/v2/vectordb/", 1)[1]
        body = json.loads(request.data)
        if path == "users/create":
            created.append(body["password"])
        data: Any = [project.milvus_name] if path.endswith("list") else {}
        return FakeResponse(json.dumps({"code": 0, "data": data}).encode())

    monkeypatch.setattr(provision, "urlopen", fake)
    rotating = with_root(settings, CCX_ROTATE_ON_OPEN="on")
    provisioner = provision.LocalMilvusProvisioner(rotating)
    first = provisioner.provision(project)
    second = provisioner.provision(project)
    assert len(set(created)) == 2
    # With rotation on, the stored copy always holds the newest token.
    state = ProjectStore(settings.home).location(project)
    assert json.loads((state / "credentials.json").read_text()) == {
        "token": second.token,
        "database": project.milvus_name,
    }
    assert second.token == f"{project.milvus_name}:{created[1]}"
    assert first.token != second.token


def test_provisioner_rotation_off_reuses_stored_credentials(
    settings: Settings, project: Project, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert settings.get("CCX_ROTATE_ON_OPEN") == "off"  # The shipped default.
    calls: list[str] = []
    monkeypatch.setattr(provision, "urlopen", counting_milvus(calls))
    provisioner = provision.LocalMilvusProvisioner(with_root(settings))
    first = provisioner.provision(project)
    assert calls, "the first open must provision through Milvus"
    calls.clear()
    second = provisioner.provision(project)
    # Rotation off: the second open makes zero REST calls and reuses the token.
    assert calls == []
    assert second == first
    state = ProjectStore(settings.home).location(project)
    stored = state / "credentials.json"
    assert json.loads(stored.read_text()) == {"token": first.token, "database": first.database}
    assert mode(stored) == 0o600
    assert mode(state) == 0o700


@pytest.mark.parametrize(
    "payload",
    [
        "{not json\n",
        '{"database": "ccx_db_1"}\n',
        '{"token": "", "database": "ccx_db_1"}\n',
        '{"token": "ccx_db_1:pw", "database": ""}\n',
        '["not", "an", "object"]\n',
    ],
)
def test_provisioner_rotation_off_repairs_unusable_credentials(
    settings: Settings, project: Project, monkeypatch: pytest.MonkeyPatch, payload: str
) -> None:
    calls: list[str] = []
    monkeypatch.setattr(provision, "urlopen", counting_milvus(calls))
    state = ProjectStore(settings.home).location(project)
    state.mkdir(parents=True, exist_ok=True)
    (state / "credentials.json").write_text(payload)
    credentials = provision.LocalMilvusProvisioner(with_root(settings)).provision(project)
    # Corrupt, incomplete or empty credentials fall through to the full flow
    # and the file is rewritten with valid credentials.
    assert calls
    assert json.loads((state / "credentials.json").read_text()) == {
        "token": credentials.token,
        "database": credentials.database,
    }


def full_provision_calls() -> list[str]:
    """The REST sequence a from-scratch provisioning makes against a fresh Milvus."""
    return [
        "users/list",  # ensure_root_password probe
        "databases/list",
        "databases/create",
        "roles/list",
        "roles/create",
        "roles/grant_privilege_v2",  # DatabaseAdmin
        "roles/grant_privilege_v2",  # CollectionAdmin
        "users/list",  # drop-if-present check
        "users/create",
        "users/grant_role",
    ]


def test_provisioner_rotation_off_rejects_foreign_project_credentials(
    settings: Settings, project: Project, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[str] = []
    monkeypatch.setattr(provision, "urlopen", counting_milvus(calls))
    state = ProjectStore(settings.home).location(project)
    state.mkdir(parents=True, exist_ok=True)
    (state / "credentials.json").write_text(
        json.dumps(
            {
                # A well-formed token for this project, but the database belongs
                # to another project: the stored copy must not be reused.
                "token": f"{project.milvus_name}:stale-password",
                "database": "ccx_other_project_deadbeef",
            }
        )
    )
    credentials = provision.LocalMilvusProvisioner(with_root(settings)).provision(project)
    assert calls == full_provision_calls()  # Reuse was rejected, full flow ran.
    stored = json.loads((state / "credentials.json").read_text())
    assert stored == {"token": credentials.token, "database": credentials.database}
    assert stored["database"] == project.milvus_name
    assert credentials.token.startswith(f"{project.milvus_name}:")


def test_provisioner_rotation_off_rejects_foreign_token_prefix(
    settings: Settings, project: Project, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[str] = []
    monkeypatch.setattr(provision, "urlopen", counting_milvus(calls))
    state = ProjectStore(settings.home).location(project)
    state.mkdir(parents=True, exist_ok=True)
    (state / "credentials.json").write_text(
        json.dumps(
            {
                # Right database, but the token names a different Milvus user:
                # the stored copy must not be reused.
                "token": "root:stale-password",
                "database": project.milvus_name,
            }
        )
    )
    credentials = provision.LocalMilvusProvisioner(with_root(settings)).provision(project)
    assert calls == full_provision_calls()  # Reuse was rejected, full flow ran.
    stored = json.loads((state / "credentials.json").read_text())
    assert stored == {"token": credentials.token, "database": credentials.database}
    assert credentials.token.startswith(f"{project.milvus_name}:")


def test_remote_stub_error(settings: Settings, project: Project) -> None:
    remote = Settings(
        settings.home,
        {**settings.values, "SIDECAR_MODE": "remote", "MILVUS_REMOTE_ADDRESS": "m.corp:443"},
    )
    with pytest.raises(CcxError, match="ccx.provisioners"):
        provision.get_provisioner(remote).provision(project)
    with pytest.raises(CcxError, match="per-project token"):
        provision.RemoteGraphStoreStub().token(project)


def test_cli_policy_check_starts_nothing(tmp_path: Path) -> None:
    home = tmp_path / "home"
    overlay = write(tmp_path / "o.yaml", "version: 1\nhttp_hosts:\n  - host: '*.github.com'\n")
    result = CliRunner().invoke(cli, ["--home", str(home), "policy", "check", str(overlay)])
    assert result.exit_code == 0, result.output
    data = json.loads(result.stdout)
    assert {"host": "*.github.com", "port": 443} in [
        {"host": r["host"], "port": r["port"]} for r in data["http_hosts"]
    ]
    assert "every subdomain" in result.stderr
    bad = write(tmp_path / "bad.yaml", "version: 1\nhttp_hosts:\n  - host: 1.2.3.4\n")
    result = CliRunner().invoke(cli, ["--home", str(home), "policy", "check", str(bad)])
    assert result.exit_code != 0 and f"{bad}:3" in str(result.exception)


def test_assets_policy_baseline_is_packaged() -> None:
    assert (asset_root() / "policy/baseline.yaml").is_file()
