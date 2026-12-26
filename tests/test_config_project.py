import json
import stat
from pathlib import Path

import pytest
from dotenv import dotenv_values

from ccx.config import PROJECT_PINS, Settings
from ccx.errors import CcxError
from ccx.io import atomic_write, read_json, safe_child, write_json
from ccx.project import Project, ProjectStore


def test_configuration_defaults(settings: Settings) -> None:
    assert settings.boolean("GRAPHIFY_ENABLED")
    assert not settings.boolean("GRAPHIFY_SEMANTIC_EXTRACTION")
    assert settings.number("WATCH_DEBOUNCE_SECONDS") == 5
    assert settings.number("SAME_EMBEDDING_COSINE") == 0.99


def test_environment_precedence(settings: Settings, monkeypatch: pytest.MonkeyPatch) -> None:
    settings.home.mkdir()
    (settings.home / ".env").write_text("INFERENCE_MODEL=file\n")
    monkeypatch.setenv("INFERENCE_MODEL", "environment")
    assert Settings.load(settings.home).get("INFERENCE_MODEL") == "environment"


@pytest.mark.parametrize(
    "key,value",
    [
        ("GRAPHIFY_ENABLED", "maybe"),
        ("MILVUS_PORT", "0"),
        ("ATTU_PORT", "not-a-port"),
        ("GRAPHIFY_OUT_DIR", "../escape"),
        ("GRAPHIFY_OUT_DIR", "."),
        ("WATCH_DEBOUNCE_SECONDS", "zero"),
        ("WATCH_DEBOUNCE_SECONDS", "-1"),
        ("SAME_EMBEDDING_COSINE", "high"),
        ("SAME_EMBEDDING_COSINE", "0"),
        ("SAME_EMBEDDING_COSINE", "1"),
        ("SAME_EMBEDDING_COSINE", "nan"),
        ("GRAPHIFY_VERSION", "latest"),
        ("INFERENCE_API_BASE_URL", ""),
        ("INFERENCE_API_BASE_URL", "ftp://server"),
        ("INFERENCE_API_BASE_URL", "http://key@host"),
        ("UV_HTTP_TIMEOUT", "0"),
        ("UV_HTTP_TIMEOUT", "nan"),
        ("UV_CONCURRENT_DOWNLOADS", "-1"),
        ("UV_PROJECT_ENVIRONMENT", "/opt/venv"),
        ("UV_PROJECT_ENVIRONMENT", "/workspace/project/.venv"),
        ("UV_PROJECT_ENVIRONMENT", "/home/ccx/../outside"),
        ("UV_CACHE_DIR", "/tmp/uv"),
        ("UV_LINK_MODE", "symlink"),
        ("SIDECAR_MODE", "hybrid"),
        ("SIDECAR_MODE", "remote"),
        ("MILVUS_REMOTE_ADDRESS", "https://milvus.corp:443"),
        ("MILVUS_REMOTE_ADDRESS", "milvus.corp:99999"),
        ("CCX_PROXY_LOG", "yes"),
        ("CCX_PROXY_LOG_DIR", "relative/logs"),
        ("CCX_POLICY_DIR", "policies"),
        ("CCX_PROXY_LOG_MAX_MB", "0"),
        ("CCX_PROXY_LOG_FILES", "many"),
        ("CCX_PIDS_LIMIT", "-5"),
        ("CCX_MEMORY", "lots"),
        ("CCX_CPUS", "0"),
        ("CCX_PROTECT_GIT_HOOKS", "sometimes"),
        ("CCX_AGENT_PERMISSIONS", "bogus"),
        ("CCX_REPO_PERMISSIONS", "bogus"),
        ("CCX_AGENT_DELEGATION", "bogus"),
        ("CCX_PROXY_IMAGE", "ubuntu/squid:latest"),
        ("CCX_GATEWAY_IMAGE", "nginx:alpine"),
        ("INFERENCE_API_KEY", 'key"; include /etc/passwd'),
        ("EMBEDDING_API_KEY", "two words"),
    ],
)
def test_bad_settings(
    key: str, value: str, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv(key, value)
    with pytest.raises(CcxError):
        Settings.load(tmp_path)


def test_rotate_on_open_must_be_on_or_off(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # The shipped default is off: credentials are created once and reused.
    assert Settings.load(tmp_path).get("CCX_ROTATE_ON_OPEN") == "off"
    for value in ("yes", "true", ""):
        monkeypatch.setenv("CCX_ROTATE_ON_OPEN", value)
        with pytest.raises(CcxError, match="CCX_ROTATE_ON_OPEN must be on or off"):
            Settings.load(tmp_path)
    for value in ("on", "off"):
        monkeypatch.setenv("CCX_ROTATE_ON_OPEN", value)
        assert Settings.load(tmp_path).get("CCX_ROTATE_ON_OPEN") == value


def test_agent_permissions_must_be_a_level(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    assert Settings.load(tmp_path).get("CCX_AGENT_PERMISSIONS") == "standard"
    monkeypatch.setenv("CCX_AGENT_PERMISSIONS", "bogus")
    with pytest.raises(CcxError, match="must be strict, standard or open"):
        Settings.load(tmp_path)
    for value in ("strict", "standard", "open"):
        monkeypatch.setenv("CCX_AGENT_PERMISSIONS", value)
        assert Settings.load(tmp_path).get("CCX_AGENT_PERMISSIONS") == value
    monkeypatch.delenv("CCX_AGENT_PERMISSIONS")
    # The name of standard in an older .env file.
    (tmp_path / ".env").write_text("CCX_AGENT_PERMISSIONS=permissive\n")
    assert Settings.load(tmp_path).get("CCX_AGENT_PERMISSIONS") == "standard"


def test_start_agent_must_be_a_name(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    assert Settings.load(tmp_path).get("CCX_START_AGENT") == "orchestrator"
    monkeypatch.setenv("CCX_START_AGENT", "team/lead")
    assert Settings.load(tmp_path).get("CCX_START_AGENT") == "team/lead"
    monkeypatch.setenv("CCX_START_AGENT", "{env:HOME}")
    with pytest.raises(CcxError, match="CCX_START_AGENT"):
        Settings.load(tmp_path)


def test_env_file_from_before_opencode_2_6_loads(tmp_path: Path) -> None:
    (tmp_path / ".env").write_text("OPENCODE_EXPERIMENTAL_BASH_DEFAULT_TIMEOUT_MS=1800000\n")
    settings = Settings.load(tmp_path)
    assert settings.get("CCX_AGENT_DELEGATION") == "limited"
    assert "OPENCODE_EXPERIMENTAL_BASH_DEFAULT_TIMEOUT_MS" in settings.check()["unknown_or_stale"]


def test_base_url_override(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("INFERENCE_API_BASE_URL", "https://gateway.example/v1/")
    assert Settings.load(tmp_path).url("INFERENCE") == "https://gateway.example/v1"


def test_url_rejects_password_only_credentials(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("INFERENCE_API_BASE_URL", "http://:pw@host")
    with pytest.raises(CcxError):
        Settings.load(tmp_path)


def test_url_rejects_invalid_port(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("INFERENCE_API_BASE_URL", "http://host:notanumber")
    with pytest.raises(CcxError):
        Settings.load(tmp_path)


def test_url_rejects_out_of_range_port(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("INFERENCE_API_BASE_URL", "http://host:99999")
    with pytest.raises(CcxError):
        Settings.load(tmp_path)


def test_url_accepts_explicit_port(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("INFERENCE_API_BASE_URL", "https://host:8443/v1/")
    assert Settings.load(tmp_path).url("INFERENCE") == "https://host:8443/v1"


@pytest.mark.parametrize(
    "layout",
    ["environment-in-cache", "cache-in-environment", "identical-paths"],
)
def test_uv_directories_must_not_overlap(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, layout: str
) -> None:
    # Pin the safe-home root and both uv directories: the host may leave
    # UV_CACHE_DIR unset or point it outside CCX_SAFE_HOME (CI relocates
    # these, e.g. GitLab sets CCX_SAFE_HOME=/home/runner).
    monkeypatch.setenv("CCX_SAFE_HOME", str(tmp_path))
    if layout == "environment-in-cache":
        cache = tmp_path / "uv-cache"
        environment = cache / ".venv"
    elif layout == "cache-in-environment":
        environment = tmp_path / "uv-project"
        cache = environment / ".cache"
    else:
        shared = tmp_path / "uv-shared"
        cache = environment = shared
    monkeypatch.setenv("UV_CACHE_DIR", str(cache))
    monkeypatch.setenv("UV_PROJECT_ENVIRONMENT", str(environment))
    with pytest.raises(CcxError, match="overlap"):
        Settings.load(tmp_path)


def test_init_idempotent_preserves_secret(settings: Settings) -> None:
    settings.initialize()
    content = (settings.home / ".env").read_text()
    assert "CHANGE_ME_GENERATED_ON_INIT" not in content
    assert stat.S_IMODE((settings.home / ".env").stat().st_mode) == 0o600
    settings.initialize(force=True)
    assert (settings.home / ".env").read_text() == content
    assert settings.check() == {"missing": [], "unknown_or_stale": []}
    assert (settings.home / "src/ccx/runtime/upstream.mjs").exists()


def test_init_leaves_project_pins_to_the_release(settings: Settings) -> None:
    settings.initialize()
    env = settings.home / ".env"
    active = dotenv_values(env)
    assert not set(PROJECT_PINS) & set(active)
    assert "MILVUS_IMAGE" in active  # Shared services are upgraded separately.
    for key in PROJECT_PINS:
        assert f"\n# {key}={settings.get(key)}\n" in env.read_text()
    assert Settings.load(settings.home).get("OPENCODE_IMAGE") == settings.get("OPENCODE_IMAGE")
    env.write_text(env.read_text().replace("# OPENCODE_IMAGE=", "OPENCODE_IMAGE=my-"))
    assert Settings.load(settings.home).get("OPENCODE_IMAGE").startswith("my-")


def test_init_generates_distinct_secrets(settings: Settings) -> None:
    settings.initialize()
    values = dict(
        line.split("=", 1)
        for line in (settings.home / ".env").read_text().splitlines()
        if "=" in line and not line.startswith("#")
    )
    assert values["MILVUS_ROOT_PASSWORD"] != values["MINIO_ROOT_PASSWORD"]
    assert len(values["MILVUS_ROOT_PASSWORD"]) >= 32
    assert (settings.home / "milvus-user.yaml").exists()


def test_init_appends_new_generated_keys(settings: Settings) -> None:
    settings.initialize()
    env = settings.home / ".env"
    lines = [
        ln for ln in env.read_text().splitlines() if not ln.startswith("MILVUS_ROOT_PASSWORD=")
    ]
    env.write_text("\n".join(lines) + "\nINFERENCE_API_KEY=kept-value\n")
    settings.initialize()
    text = env.read_text()
    assert text.count("MILVUS_ROOT_PASSWORD=") == 1
    assert "MILVUS_ROOT_PASSWORD=CHANGE_ME" not in text
    assert "INFERENCE_API_KEY=kept-value" in text


def test_log_directory(settings: Settings, tmp_path: Path) -> None:
    assert settings.log_directory("a-1") == settings.home / "projects/a-1/logs"
    custom = Settings(settings.home, {**settings.values, "CCX_PROXY_LOG_DIR": str(tmp_path)})
    assert custom.log_directory("a-1") == tmp_path / "a-1"


def test_env_check_reports_drift(settings: Settings) -> None:
    settings.home.mkdir()
    (settings.home / ".env").write_text("OLD_SETTING=true\n")
    result = settings.check()
    assert result["unknown_or_stale"] == ["OLD_SETTING"]
    assert "GRAPHIFY_ENABLED" in result["missing"]


def test_project_identity_and_alias(project: Project, tmp_path: Path) -> None:
    alias = tmp_path / "alias"
    alias.symlink_to(project.path, target_is_directory=True)
    assert Project.from_path(alias) == project
    assert Project.from_path(project.path).slug == project.slug
    other = tmp_path / "other" / project.path.name
    other.mkdir(parents=True)
    assert Project.from_path(other).slug != project.slug
    assert project.mount == f"/workspace/{project.slug}"
    assert project.container == f"ccx-{project.slug}"


def test_store_roundtrip(settings: Settings, project: Project) -> None:
    store = ProjectStore(settings.home)
    store.save(project)
    assert store.resolve(project.slug) == project
    assert store.resolve(str(project.path)) == project
    with pytest.raises(CcxError, match="not registered"):
        store.resolve("missing-12345678")


@pytest.mark.parametrize("relative", ["/tmp", "../x", ".", ".git", ".opencode/x", "a/../../x"])
def test_safe_child_rejects_escape(tmp_path: Path, relative: str) -> None:
    with pytest.raises(CcxError):
        safe_child(tmp_path, relative)


def test_safe_child_rejects_symlink(tmp_path: Path) -> None:
    (tmp_path / "graph").symlink_to(tmp_path / "real", target_is_directory=True)
    with pytest.raises(CcxError, match="symlink"):
        safe_child(tmp_path, "graph/output")


def test_atomic_io(tmp_path: Path) -> None:
    path = tmp_path / "nested/state.json"
    write_json(path, {"ok": True})
    assert read_json(path) == {"ok": True}
    atomic_write(path, '{"other": 2}')
    assert json.loads(path.read_text()) == {"other": 2}
    assert not list(path.parent.glob(".state.json.*"))
    path.write_text("broken")
    with pytest.raises(CcxError):
        read_json(path)
