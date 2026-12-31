"""Configuration with explicit precedence: environment > .env > shipped defaults."""

import hashlib
import math
import os
import re
import secrets
import shutil
from collections.abc import Generator
from contextlib import contextmanager
from dataclasses import dataclass
from importlib.resources import files
from pathlib import Path
from urllib.parse import SplitResult, urlsplit

from dotenv import dotenv_values
from dotenv.parser import parse_stream

from ccx.errors import CcxError
from ccx.io import atomic_write, read_json, safe_child, write_json
from ccx.project import UI_CHOICES

HEADER_SAFE = re.compile(r'[^\s"\\$;{}]*')
GENERATED = "CHANGE_ME_GENERATED_ON_INIT"
# Commented out in a new .env, so that projects follow the installed ccx release. The shared
# service images stay active there: they hold data and are upgraded separately.
PROJECT_PINS = (
    "CLAUDE_CONTEXT_VERSION",
    "GRAPHIFY_VERSION",
    "OPENCHAMBER_VERSION",
    "OPENCODE_IMAGE",
    "CCX_PROXY_IMAGE",
    "CCX_GATEWAY_IMAGE",
)
TEMPLATE_RECORD = "templates.json"
NOT_SHIPPED = ("__pycache__", "CLAUDE.md")  # In a checkout only; no part of a ccx build.
LEVELS = ("strict", "standard", "open")  # Values of CCX_AGENT_PERMISSIONS, strictest first.


def asset_root() -> Path:
    return Path(str(files("ccx").joinpath("assets")))


def templates() -> dict[str, Path]:
    """Files that users may edit in the ccx home, with the shipped copy of each."""
    root = asset_root()
    names = ["compose.yaml", "Dockerfile", ".dockerignore", "milvus-user.yaml"]
    names += [f"agents/{path.name}" for path in sorted((root / "agents").glob("*.md"))]
    return {name: root / name for name in names}


def _digest(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _template_record(home: Path) -> dict[str, str]:
    """Digest of the shipped version that each home template is based on."""
    try:
        record = read_json(home / TEMPLATE_RECORD)
    except CcxError:
        return {}
    return record if isinstance(record, dict) else {}


def template_changes(home: Path) -> tuple[list[str], list[str]]:
    """Templates whose shipped version changed: unedited copies, and copies the user edited."""
    record = _template_record(home)
    replaceable: list[str] = []
    edited: list[str] = []
    for name, source in templates().items():
        path = home / name
        if not path.is_file():
            continue
        current, shipped = _digest(path), _digest(source)
        if shipped in (current, record.get(name)):
            continue
        (replaceable if current == record.get(name) else edited).append(name)
    return replaceable, edited


def safe_home_root() -> Path:
    """Anchor under which cache/project paths must live.

    Defaults to the ccx container image's home (the user is literally ``ccx``),
    but can be overridden via ``CCX_SAFE_HOME`` for environments where the home
    is a different user (e.g. a CI runner), keeping the guard strict while the
    path is writable.
    """
    return Path(os.environ.get("CCX_SAFE_HOME", "/home/ccx")).expanduser().absolute()


def default_home() -> Path:
    return Path(os.environ.get("CCX_HOME", "~/.code-context-cli")).expanduser().resolve()


def resolve_home(home: Path | None) -> Path:
    return home.expanduser().resolve() if home else default_home()


def shipped_defaults() -> dict[str, str]:
    values = dotenv_values(asset_root() / ".env.example", interpolate=False)
    return {key: value or "" for key, value in values.items()}


def inputs(home: Path) -> tuple[dict[str, str], dict[str, str], str]:
    values = shipped_defaults()
    sources = dict.fromkeys(values, "default")
    path = home / ".env"
    error = ""
    if path.exists():
        try:
            with path.open() as stream:
                for item in parse_stream(stream):
                    if item.error:
                        error = f"Invalid syntax at line {item.original.line} in {path}; repair and run ccx env check."
                    elif item.key:
                        values[item.key] = item.value or ""
                        sources[item.key] = str(path)
        except (UnicodeError, OSError):
            error = f"Cannot read {path}; restore a readable UTF-8 file and run ccx env check."
    for key in values:
        if key in os.environ:
            values[key] = os.environ[key]
            sources[key] = "environment"
    return values, sources, error


def generate_secret() -> str:
    # Milvus requires three character classes; the suffix guarantees them.
    return secrets.token_urlsafe(32) + "aA1_"


@dataclass(frozen=True)
class Settings:
    home: Path
    values: dict[str, str]

    @classmethod
    def load(cls, home: Path | None = None) -> "Settings":
        home = resolve_home(home)
        values, sources, error = inputs(home)
        if error:
            raise CcxError(error)
        result = cls(home, values)
        with result._located(sources):
            result.validate()
        return result

    @contextmanager
    def _located(self, sources: dict[str, str]) -> Generator[None]:
        """Say where to repair a setting that is not valid."""
        try:
            yield
        except CcxError as exc:
            key = next((k for k in sources if k in str(exc) and k.isupper() and "_" in k), "")
            origin = "environment; " if sources.get(key) == "environment" else ""
            raise CcxError(
                f"{exc} Check {origin}{self.home / '.env'}; repair and run ccx env check."
            ) from None

    def validate(result: "Settings") -> None:
        for key in (
            "GRAPHIFY_SEMANTIC_EXTRACTION",
            "GRAPHIFY_COMMIT_OUTPUT",
            "CCX_AGENT_SCRIPTS",
        ):
            result.boolean(key)
        for key in ("WATCH_DEBOUNCE_SECONDS", "INDEX_TIMEOUT_SECONDS", "COMMAND_TIMEOUT_SECONDS"):
            if result.number(key) <= 0:
                raise CcxError(f"{key} must be positive.")
        # 1 is excluded: rounding can put even identical vectors slightly below it.
        if not 0 < result.number("SAME_EMBEDDING_COSINE") < 1:
            raise CcxError("SAME_EMBEDDING_COSINE must be above 0 and below 1.")
        for key in ("MILVUS_PORT", "MINIO_CONSOLE_PORT", "ATTU_PORT", "CCX_UI_PORT"):
            if not valid_integer(result.get(key), 65535):
                raise CcxError(f"{key} must be a port in 1..65535.")
        for key in ("UV_HTTP_TIMEOUT", "UV_CONCURRENT_DOWNLOADS"):
            if not valid_integer(result.get(key)):
                raise CcxError(f"{key} must be a positive integer.")
        if result.get("UV_LINK_MODE") not in ("copy", "hardlink", "clone"):
            raise CcxError(
                "UV_LINK_MODE must be copy, hardlink or clone (symlinks are not supported)."
            )
        if result.get("CCX_AGENT_PERMISSIONS") not in LEVELS:
            raise CcxError("CCX_AGENT_PERMISSIONS must be strict, standard or open.")
        if not re.fullmatch(r"[\w./-]*", result.get("CCX_START_AGENT"), re.ASCII):
            raise CcxError("CCX_START_AGENT must be the name of an OpenCode agent, or empty.")
        if result.get("CCX_UI") not in UI_CHOICES:
            raise CcxError(f"CCX_UI must be {' or '.join(UI_CHOICES)}.")
        if result.get("CCX_AGENT_DELEGATION") not in ("limited", "full"):
            raise CcxError("CCX_AGENT_DELEGATION must be limited or full.")
        if result.get("CCX_REPO_PERMISSIONS") not in ("ask", "enforce", "allow"):
            raise CcxError("CCX_REPO_PERMISSIONS must be ask, enforce or allow.")
        root = safe_home_root()
        for key in ("UV_CACHE_DIR", "UV_PROJECT_ENVIRONMENT"):
            path = Path(result.get(key))
            if (
                not path.is_absolute()
                or ".." in path.parts
                or not path.is_relative_to(root)
                or path == root
            ):
                raise CcxError(
                    f"{key}={path} must be an absolute child path of /home/ccx "
                    "so it persists and cannot overwrite the ccx runtime."
                )
        cache = Path(result.get("UV_CACHE_DIR"))
        environment = Path(result.get("UV_PROJECT_ENVIRONMENT"))
        if cache.is_relative_to(environment) or environment.is_relative_to(cache):
            raise CcxError("UV_CACHE_DIR and UV_PROJECT_ENVIRONMENT must not overlap.")
        try:
            safe_child(Path("/workspace/repository"), result.get("GRAPHIFY_OUT_DIR"))
        except (CcxError, ValueError, OSError):
            raise CcxError("GRAPHIFY_OUT_DIR must be a safe relative directory.") from None
        for key in ("GRAPHIFY_VERSION", "CLAUDE_CONTEXT_VERSION", "OPENCHAMBER_VERSION"):
            if not re.fullmatch(r"\d+\.\d+\.\d+(?:[a-zA-Z0-9.+-]*)?", result.get(key)):
                raise CcxError(f"{key} must be an exact package version.")
        result._validate_endpoint("INFERENCE")
        result._validate_gitlab()
        result.validate_isolation()

    def _validate_endpoint(self, prefix: str) -> None:
        self.url(prefix)
        self._validate_secret(f"{prefix}_API_KEY")

    def _validate_secret(self, key: str) -> None:
        # The gateway writes it into an nginx header directive.
        if not HEADER_SAFE.fullmatch(self.get(key)):
            raise CcxError(
                f"{key} must not contain quotes, backslashes, $, ;, braces or whitespace."
            )

    def _validate_gitlab(self) -> None:
        self._validate_secret("GITLAB_TOKEN")
        url = self.gitlab_url()
        if self.get("GITLAB_TOKEN") and not url:
            raise CcxError("GITLAB_URL is required with a token; set your GitLab's HTTP(S) URL.")

    def validate_semantic(self) -> None:
        """Check what only projects with claude-context need: embeddings and Milvus."""
        with self._located(inputs(self.home)[1]):
            self._validate_endpoint("EMBEDDING")
            remote = self.get("MILVUS_REMOTE_ADDRESS")
            if remote and not re.fullmatch(r"[a-zA-Z0-9.-]+:\d{1,5}", remote):
                raise CcxError("MILVUS_REMOTE_ADDRESS must be host:port, without a scheme.")
            if remote and not 1 <= int(remote.rsplit(":", 1)[1]) <= 65535:
                raise CcxError("MILVUS_REMOTE_ADDRESS port must be in 1..65535.")
            if self.get("SIDECAR_MODE") == "remote" and not remote:
                raise CcxError("SIDECAR_MODE=remote requires MILVUS_REMOTE_ADDRESS.")

    def semantic_problem(self) -> str:
        """Why no project could include claude-context, or an empty text."""
        try:
            self.validate_semantic()
        except CcxError as exc:
            return str(exc)
        return ""

    def validate_isolation(self) -> None:
        if self.get("SIDECAR_MODE") not in ("local", "remote"):
            raise CcxError("SIDECAR_MODE must be local or remote.")
        if self.get("CCX_PROXY_LOG") not in ("off", "on"):
            raise CcxError("CCX_PROXY_LOG must be off or on.")
        if self.get("CCX_ROTATE_ON_OPEN") not in ("on", "off"):
            raise CcxError("CCX_ROTATE_ON_OPEN must be on or off.")
        for key in ("CCX_PROXY_LOG_DIR", "CCX_POLICY_DIR"):
            value = self.get(key)
            if value and (not valid_directory(value)):
                raise CcxError(f"{key} must be an absolute path without commas.")
        for key in ("CCX_PROXY_LOG_MAX_MB", "CCX_PROXY_LOG_FILES", "CCX_PIDS_LIMIT"):
            if not valid_integer(self.get(key)):
                raise CcxError(f"{key} must be a positive integer.")
        if not re.fullmatch(r"[1-9]\d*[bkmg]?", self.get("CCX_MEMORY").lower()):
            raise CcxError("CCX_MEMORY must be a Docker memory size, for example 8g.")
        if not re.fullmatch(r"\d+(\.\d+)?", self.get("CCX_CPUS")) or self.number("CCX_CPUS") <= 0:
            raise CcxError("CCX_CPUS must be a positive number.")
        self.boolean("CCX_PROTECT_GIT_HOOKS")
        for key in ("CCX_PROXY_IMAGE", "CCX_GATEWAY_IMAGE"):
            if not re.fullmatch(r"[a-z0-9./_:-]+@sha256:[0-9a-f]{64}", self.get(key)):
                raise CcxError(f"{key} must be pinned by digest (name@sha256:...).")

    def log_directory(self, slug: str) -> Path:
        configured = self.get("CCX_PROXY_LOG_DIR")
        if configured:
            return Path(configured).expanduser() / slug
        return self.home / "projects" / slug / "logs"

    def get(self, key: str) -> str:
        return self.values[key]

    def boolean(self, key: str) -> bool:
        value = self.get(key).lower()
        if value not in ("true", "false"):
            raise CcxError(f"{key} must be true or false.")
        return value == "true"

    def number(self, key: str) -> float:
        try:
            value = float(self.get(key))
            if not math.isfinite(value):
                raise ValueError("not finite")
            return value
        except ValueError as exc:
            raise CcxError(f"{key} must be numeric.") from exc

    def url(self, prefix: str) -> str:
        key = f"{prefix}_API_BASE_URL"
        if not self.get(key):
            raise CcxError(f"{key} is required; set an HTTP(S) base URL.")
        self._http_url(key)
        return self.get(key).rstrip("/")

    def gitlab_url(self) -> str:
        """The GitLab instance as scheme://host[:port], or an empty text."""
        if not self.get("GITLAB_URL"):
            return ""
        parsed = self._http_url("GITLAB_URL")
        # The host goes into the gateway's config, and this pattern keeps it plain there.
        if not re.fullmatch(r"[A-Za-z0-9.-]+(:\d+)?|\[[0-9A-Fa-f:.]+\](:\d+)?", parsed.netloc):
            raise CcxError("Invalid GITLAB_URL; the host name contains unusual characters.")
        if parsed.path.strip("/") or parsed.query or parsed.fragment:
            raise CcxError(
                "Invalid GITLAB_URL; use only the address of the instance, such as "
                "https://gitlab.example.com. GitLab below a path is not supported."
            )
        return f"{parsed.scheme}://{parsed.netloc.lower()}"

    def _http_url(self, key: str) -> SplitResult:
        try:
            parsed = urlsplit(self.get(key))
        except ValueError:
            raise CcxError(f"Invalid {key}; use HTTP(S).") from None
        if (
            parsed.scheme not in ("http", "https")
            or not parsed.hostname
            or parsed.username
            or parsed.password
        ):
            raise CcxError(f"Invalid {key} (HTTP(S), no embedded credentials).")
        try:
            port = parsed.port
        except ValueError:
            raise CcxError(f"Invalid {key}; port must be in 1..65535.") from None
        if port is not None and not 1 <= port <= 65535:
            raise CcxError(f"Invalid {key}; port must be in 1..65535.")
        return parsed

    def install_templates(self, force: bool, update: bool) -> None:
        """Create missing templates. update also replaces unedited old copies; force, all."""
        record = _template_record(self.home)
        replaceable, edited = template_changes(self.home)
        for name, source in templates().items():
            dest = self.home / name
            if force or not dest.exists() or (update and name in replaceable):
                dest.parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(source, dest)
                print(f"Copied {source} -> {dest}")
            elif update and name in edited:
                print(f"Kept your edited {dest}; merge changes from {source} by hand.")
            # Once reported, an edited copy counts as based on the shipped version.
            if update or _digest(dest) == _digest(source):
                record[name] = _digest(source)
        write_json(self.home / TEMPLATE_RECORD, record)

    def initialize(self, force: bool = False, update: bool = False) -> None:
        self.home.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.install_templates(force, update)
        shutil.copyfile(asset_root() / ".env.example", self.home / ".env.example")
        template = (asset_root() / ".env.example").read_text()
        if not (self.home / ".env").exists():
            # One independent secret per generated key.
            text = re.sub(GENERATED, lambda _: generate_secret(), template)
            text = re.sub(rf"^(?=(?:{'|'.join(PROJECT_PINS)})=)", "# ", text, flags=re.M)
            atomic_write(self.home / ".env", text)
        else:
            # Upgrades: add newly introduced generated secrets; never rewrite existing ones.
            active = dotenv_values(self.home / ".env", interpolate=False)
            missing = [
                line.split("=", 1)[0]
                for line in template.splitlines()
                if line.endswith("=" + GENERATED) and line.split("=", 1)[0] not in active
            ]
            if missing:
                text = (self.home / ".env").read_text().rstrip("\n") + "\n"
                text += "".join(f"{key}={generate_secret()}\n" for key in missing)
                atomic_write(self.home / ".env", text)
        # Build context contains only the installed distribution, never target repositories.
        package = Path(__file__).parent
        shutil.copytree(
            package,
            self.home / "src" / "ccx",
            dirs_exist_ok=True,
            ignore=shutil.ignore_patterns(*NOT_SHIPPED),
        )
        print(f"Copied {package} -> {self.home / 'src' / 'ccx'}")

    def check(self) -> dict[str, list[str]]:
        defaults = set(shipped_defaults())
        active = set(dotenv_values(self.home / ".env"))
        missing = defaults - active - set(PROJECT_PINS)
        return {"missing": sorted(missing), "unknown_or_stale": sorted(active - defaults)}


def valid_integer(value: str, maximum: int | None = None) -> bool:
    try:
        return value.isdecimal() and int(value) > 0 and (maximum is None or int(value) <= maximum)
    except ValueError:
        return False


def valid_directory(value: str) -> bool:
    try:
        return Path(value).expanduser().is_absolute() and not any(c in value for c in ",\n\r\x00")
    except RuntimeError:
        return False
