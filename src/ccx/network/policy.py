"""Egress policy: load, validate and merge allowlist files. See docs/architecture.md.

Sources, in merge order: baseline (repository), user overlays ($CCX_HOME/policy.d),
project overlay ($CCX_HOME/projects/<slug>/policy.yaml), then CCX_POLICY_DIR, then the
host of INFERENCE_API_BASE_URL (source "settings").
Overlays only add entries. The hard deny list is applied by the egress proxy to the
resolved destination address, so it always wins.
"""

import ipaddress
import re
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import yaml

from ccx.config import Settings, asset_root
from ccx.errors import CcxError
from ccx.network.gitlab import Access

HARD_DENY = (
    "10.0.0.0/8",
    "172.16.0.0/12",
    "192.168.0.0/16",
    "127.0.0.0/8",
    "169.254.0.0/16",
    "100.64.0.0/10",
    "0.0.0.0/8",
    "::1/128",
    "fe80::/10",
    "fc00::/7",
)
GITLAB_ALIAS = "gitlab-api"
GATEWAY_PORTS = {"inference": 8080, "embedding": 8081, GITLAB_ALIAS: 8082, "milvus": 19530}
RESERVED_ALIASES = {*GATEWAY_PORTS, "egress-proxy", "localhost", "gateway", "proxy"}
PROXY_ALIAS = "egress-proxy"
PROXY_PORT = 3128
ALIAS = re.compile(r"[a-z0-9]+(?:-[a-z0-9]+)*")
LABEL = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?")


@dataclass(frozen=True)
class HttpRule:
    host: str  # lowercase; "*.example.com" for a wildcard
    port: int
    source: str
    origin: str  # file name and line, for diagnostics


@dataclass(frozen=True)
class TcpService:
    alias: str
    host: str
    port: int  # upstream port
    listen: int  # gateway listen port on the internal network
    protocol: str  # tcp or http
    source: str
    origin: str

    @property
    def upstream(self) -> str:
        host = f"[{self.host}]" if ":" in self.host else self.host
        return f"{host}:{self.port}"


@dataclass(frozen=True)
class Endpoint:
    """Automatic gateway alias for the inference or embedding API."""

    alias: str
    listen: int
    base_url: str


@dataclass
class Policy:
    http: list[HttpRule] = field(default_factory=list)
    tcp: list[TcpService] = field(default_factory=list)
    endpoints: list[Endpoint] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    files: list[str] = field(default_factory=list)
    semantic: bool = True  # Whether the gateway serves claude-context's embeddings and Milvus.
    gitlab: Access = field(default_factory=Access)  # The gateway has a route only with projects.

    def allows(self, host: str, port: int = 443) -> bool:
        host = host.lower()
        for rule in self.http:
            if rule.port != port:
                continue
            if rule.host == host:
                return True
            if rule.host.startswith("*.") and host.endswith(rule.host[1:]):
                return True
        return False

    def aliases(self) -> list[str]:
        milvus = ["milvus"] if self.semantic else []
        gitlab = [GITLAB_ALIAS] if self.gitlab.projects else []
        return [e.alias for e in self.endpoints] + milvus + gitlab + [s.alias for s in self.tcp]

    def as_dict(self) -> dict[str, Any]:
        return {
            "files": self.files,
            "http_hosts": [
                {"host": r.host, "port": r.port, "source": r.source, "origin": r.origin}
                for r in self.http
            ],
            "tcp_services": [
                {
                    "alias": s.alias,
                    "upstream": s.upstream,
                    "port": s.listen,
                    "protocol": s.protocol,
                    "source": s.source,
                    "origin": s.origin,
                }
                for s in self.tcp
            ],
            "gateway_endpoints": [
                {"alias": e.alias, "port": e.listen, "upstream": e.base_url} for e in self.endpoints
            ],
            **(
                {
                    "gitlab": {
                        "alias": GITLAB_ALIAS,
                        "port": GATEWAY_PORTS[GITLAB_ALIAS],
                        "upstream": self.gitlab.url,
                        "projects": list(self.gitlab.projects),
                    }
                }
                if self.gitlab.projects
                else {}
            ),
            "hard_deny": list(HARD_DENY),
            "warnings": self.warnings,
        }


class _LineLoader(yaml.SafeLoader):
    """Safe loader that records the line of each mapping for error messages."""


class _Mapping(dict[str, Any]):
    line = 0


def _construct_mapping(loader: _LineLoader, node: yaml.MappingNode) -> _Mapping:
    result = _Mapping({str(k): v for k, v in loader.construct_mapping(node, deep=True).items()})
    result.line = node.start_mark.line + 1
    return result


_LineLoader.add_constructor(yaml.resolver.BaseResolver.DEFAULT_MAPPING_TAG, _construct_mapping)


def _fail(origin: str, message: str) -> CcxError:
    return CcxError(f"Invalid policy {origin}: {message}")


def _is_ip(value: str) -> bool:
    try:
        ipaddress.ip_address(value.strip("[]"))
        return True
    except ValueError:
        return False


def validate_host(value: Any, origin: str) -> tuple[str, bool]:
    """Return (normalized host, is_wildcard). Reject IPs, schemes, paths and bare wildcards."""
    if not isinstance(value, str) or not value:
        raise _fail(origin, "host must be a non-empty string.")
    host = value.strip().lower().rstrip(".")
    if "://" in host or "/" in host or "?" in host or "#" in host:
        raise _fail(origin, f"host {value!r} must not have a scheme or path.")
    if _is_ip(host):
        raise _fail(origin, f"host {value!r} is an IP address. Use a DNS name.")
    if host in ("*", "*.") or host.count("*") > 1 or ("*" in host and not host.startswith("*.")):
        raise _fail(origin, f"host {value!r} is not a valid wildcard. Use *.example.com.")
    wildcard = host.startswith("*.")
    name = host[2:] if wildcard else host
    if ":" in name or "@" in name:
        raise _fail(origin, f"host {value!r} must not contain a port or credentials.")
    labels = name.split(".")
    if len(name) > 253 or not all(LABEL.fullmatch(label) for label in labels):
        raise _fail(origin, f"host {value!r} is not a valid DNS name.")
    if wildcard and len(labels) < 2:
        raise _fail(origin, f"wildcard {value!r} is too broad. Use at least *.example.com.")
    return host, wildcard


def validate_port(value: Any, origin: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or not 1 <= value <= 65535:
        raise _fail(origin, f"port {value!r} must be an integer in 1..65535.")
    return int(value)


def _upstream(value: Any, origin: str) -> tuple[str, int]:
    if not isinstance(value, str) or "://" in value or "/" in value:
        raise _fail(origin, f"upstream {value!r} must be host:port, without a scheme.")
    match = re.fullmatch(r"\[([0-9a-fA-F:.]+)\]:(\d+)|([^:\s\[\]]+):(\d+)", value.strip())
    if not match:
        raise _fail(origin, f"upstream {value!r} must be host:port.")
    host = (match.group(1) or match.group(3)).lower()
    port = validate_port(int(match.group(2) or match.group(4)), origin)
    if not _is_ip(host) and not all(LABEL.fullmatch(p) for p in host.rstrip(".").split(".")):
        raise _fail(origin, f"upstream host {host!r} is not a valid DNS name or IP address.")
    return host, port


def parse_file(path: Path, source: str) -> tuple[list[HttpRule], list[TcpService], list[str]]:
    """Parse one policy file. A missing file is not an error."""
    if not path.is_file():
        return [], [], []
    try:
        data = yaml.load(path.read_text(), Loader=_LineLoader)  # noqa: S506 (safe subclass)
    except yaml.MarkedYAMLError as exc:
        mark = exc.problem_mark
        line = mark.line + 1 if mark else 0
        raise _fail(f"{path}:{line}", str(exc.problem or exc)) from exc
    except (OSError, yaml.YAMLError) as exc:
        raise _fail(str(path), str(exc)) from exc
    if data is None:
        return [], [], []
    if not isinstance(data, _Mapping):
        raise _fail(f"{path}:1", "the file must be a mapping.")
    top = f"{path}:{data.line}"
    unknown = set(data) - {"version", "http_hosts", "tcp_services"}
    if unknown:
        raise _fail(top, f"unknown keys {sorted(unknown)}.")
    if data.get("version") != 1:
        raise _fail(top, "version must be 1.")
    http: list[HttpRule] = []
    tcp: list[TcpService] = []
    warnings: list[str] = []
    for kind in ("http_hosts", "tcp_services"):
        if not isinstance(data.get(kind, []), list):
            raise _fail(top, f"{kind} must be a list.")
    for entry in data.get("http_hosts", []):
        origin = f"{path}:{getattr(entry, 'line', data.line)}"
        if not isinstance(entry, dict) or set(entry) - {"host", "ports"}:
            raise _fail(origin, "each http_hosts entry has host and optional ports only.")
        host, wildcard = validate_host(entry.get("host"), origin)
        if wildcard:
            warnings.append(f"{origin}: wildcard {host} allows every subdomain.")
        ports = entry.get("ports", [443])
        if not isinstance(ports, list) or not ports:
            raise _fail(origin, "ports must be a non-empty list.")
        for port in ports:
            http.append(HttpRule(host, validate_port(port, origin), source, origin))
    for entry in data.get("tcp_services", []):
        origin = f"{path}:{getattr(entry, 'line', data.line)}"
        if not isinstance(entry, dict) or set(entry) - {"alias", "upstream", "protocol", "port"}:
            raise _fail(origin, "each tcp_services entry has alias, upstream, protocol and port.")
        alias = entry.get("alias")
        if not isinstance(alias, str) or not ALIAS.fullmatch(alias) or len(alias) > 63:
            raise _fail(origin, f"alias {alias!r} must be lowercase letters, digits and hyphens.")
        if alias in RESERVED_ALIASES:
            raise _fail(origin, f"alias {alias!r} is reserved by ccx.")
        host, port = _upstream(entry.get("upstream"), origin)
        protocol = entry.get("protocol", "tcp")
        if protocol not in ("tcp", "http"):
            raise _fail(origin, "protocol must be tcp or http.")
        listen = validate_port(entry.get("port", port), origin)
        tcp.append(TcpService(alias, host, port, listen, protocol, source, origin))
    return http, tcp, warnings


def sources(settings: Settings, slug: str | None) -> list[tuple[Path, str]]:
    result = [(asset_root() / "policy" / "baseline.yaml", "baseline")]
    result += [(p, "user") for p in sorted((settings.home / "policy.d").glob("*.yaml"))]
    if slug:
        result.append((settings.home / "projects" / slug / "policy.yaml", "project"))
    extra = settings.get("CCX_POLICY_DIR")
    if extra:
        result += [(p, "user") for p in sorted(Path(extra).expanduser().glob("*.yaml"))]
    return result


def endpoint_rule(settings: Settings) -> HttpRule | None:
    """Allow the inference host. IP addresses and non-DNS names have no valid proxy rule."""
    origin = "INFERENCE_API_BASE_URL"
    _, name, port, _ = endpoint_parts(settings.url("INFERENCE"))
    try:
        host, wildcard = validate_host(name, origin)
    except CcxError:
        return None  # Only the service gateway reaches this endpoint.
    return None if wildcard else HttpRule(host, port, "settings", origin)


def merge(files: list[tuple[Path, str]], settings: Settings, semantic: bool = True) -> Policy:
    """The merged policy. Without semantic, the gateway gets no route that claude-context needs."""
    policy = Policy(semantic=semantic)
    seen: dict[tuple[str, int], HttpRule] = {}
    services: dict[str, TcpService] = {}
    for path, source in files:
        http, tcp, warnings = parse_file(path, source)
        if path.is_file():
            policy.files.append(f"{path} ({source})")
        policy.warnings += warnings
        for rule in http:
            # First source wins the label. Overlays can add but never remove entries.
            seen.setdefault((rule.host, rule.port), rule)
        for service in tcp:
            previous = services.get(service.alias)
            if previous and (previous.upstream, previous.protocol, previous.listen) != (
                service.upstream,
                service.protocol,
                service.listen,
            ):
                raise _fail(
                    service.origin,
                    f"alias {service.alias!r} already maps to {previous.upstream} "
                    f"({previous.origin}).",
                )
            services.setdefault(service.alias, service)
    inference = endpoint_rule(settings)
    if inference is not None:
        seen.setdefault((inference.host, inference.port), inference)
    policy.http = list(seen.values())
    policy.tcp = list(services.values())
    policy.endpoints = [
        Endpoint(name, GATEWAY_PORTS[name], settings.url(name.upper()))
        for name in ("inference", "embedding")
        if semantic or name == "inference"
    ]
    # All of them stay reserved, so that adding a tool later cannot collide with an overlay.
    used = dict(GATEWAY_PORTS.items())
    for service in policy.tcp:
        for name, port in used.items():
            if port == service.listen:
                raise _fail(
                    service.origin,
                    f"gateway port {service.listen} of {service.alias!r} collides with {name!r}. "
                    "Set a different port.",
                )
        used[service.alias] = service.listen
    return policy


def load(
    settings: Settings,
    slug: str | None = None,
    semantic: bool = True,
    gitlab: Access = Access(),  # noqa: B008 (frozen)
) -> Policy:
    policy = merge(sources(settings, slug), settings, semantic)
    policy.gitlab = gitlab
    return policy


def print_warnings(policy: Policy) -> None:
    for warning in policy.warnings:
        print(f"Warning: {warning}", file=sys.stderr)


def bifrost_models_path(path: str) -> str:
    """Path of Bifrost's own model list, given the path of any of its OpenAI-format APIs."""
    return path.removesuffix("/v1").removesuffix("/openai") + "/v1/models"


def endpoint_parts(base_url: str) -> tuple[str, str, int, str]:
    """Return (scheme, host, port, path) for an inference or embedding base URL."""
    parsed = urlsplit(base_url)
    scheme = parsed.scheme
    port = parsed.port or (443 if scheme == "https" else 80)
    return scheme, parsed.hostname or "", port, parsed.path.rstrip("/")
