"""Render the merged policy to egress proxy (Squid) and service gateway (nginx) configs.

Rendered files go to $CCX_HOME/projects/<slug>/proxy/ with mode 0600. The agent
container never mounts this directory. The gateway directory holds upstream credentials.
"""

import base64
import re
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path

from ccx.config import HEADER_SAFE, Settings, asset_root
from ccx.containers.openchamber import GUI_PORT
from ccx.errors import CcxError
from ccx.io import atomic_write
from ccx.network.gitlab import Access
from ccx.network.policy import (
    GATEWAY_PORTS,
    GITLAB_ALIAS,
    HARD_DENY,
    Endpoint,
    Policy,
    bifrost_models_path,
    endpoint_parts,
)
from ccx.project import Project
from ccx.runtime.merge_request import PROJECT

CA_BUNDLE = "/etc/ssl/certs/ca-certificates.crt"
# ccx verify looks for it, because GitLab itself can also answer 403.
GITLAB_REFUSAL = "Refused by the ccx gateway: not a request that merge request reviews need."
SAFE_NAME = re.compile(r"[a-zA-Z_][a-zA-Z0-9_]{0,254}")


@dataclass(frozen=True)
class MilvusRoute:
    """Gateway upstream for the alias milvus:19530 on the internal network."""

    address: str  # host:port
    tls: bool
    token: str  # user:password or a remote token; injected as gRPC metadata
    database: str


def proxy_directory(state: Path) -> Path:
    return state / "proxy"


def _template(name: str) -> str:
    return (asset_root() / name).read_text()


def squid_config(policy: Policy, logging: bool) -> str:
    acls: list[str] = []
    rules: list[str] = []
    groups: dict[tuple[str, str], list[int]] = {}
    for rule in policy.http:
        groups.setdefault((rule.host, rule.source), []).append(rule.port)
    for index, ((host, source), ports) in enumerate(groups.items(), start=1):
        domain = host[1:] if host.startswith("*.") else host
        acls.append(f"acl host_{index} dstdomain -n {domain}")
        acls.append(f"acl port_{index} port {' '.join(str(p) for p in sorted(set(ports)))}")
        rules.append(f"http_access allow CONNECT host_{index} port_{index} act_allow src_{source}")
    access_log = (
        "logfile_daemon /etc/ccx-proxy/logd.sh\n"
        "access_log daemon:/var/log/ccx/access.log logformat=ccx"
        if logging
        else "access_log none"
    )
    return (
        _template("proxy/squid.conf.in")
        .replace("@ACCESS_LOG@", access_log)
        .replace("@HARD_DENY@", " ".join(HARD_DENY))
        .replace("@HOST_ACLS@", "\n".join(acls) or "# No listed hosts.")
        .replace("@ALLOW_RULES@", "\n".join(rules) or "# No allow rules.")
    )


def log_daemon(settings: Settings) -> str:
    max_bytes = int(settings.get("CCX_PROXY_LOG_MAX_MB")) * 1024 * 1024
    return (
        _template("proxy/logd.sh.in")
        .replace("@MAX_BYTES@", str(max_bytes))
        .replace("@KEEP@", settings.get("CCX_PROXY_LOG_FILES"))
    )


def _verified_tls(scheme: str, host: str) -> str:
    if scheme != "https":
        return ""
    return (
        f"      proxy_ssl_server_name on;\n      proxy_ssl_name {host};\n"
        f"      proxy_ssl_verify on;\n      proxy_ssl_verify_depth 4;\n"
        f"      proxy_ssl_trusted_certificate {CA_BUNDLE};\n"
    )


def _endpoint_server(endpoint: Endpoint, key: str) -> str:
    scheme, host, port, path = endpoint_parts(endpoint.base_url)
    default = 443 if scheme == "https" else 80
    authority = host if port == default else f"{host}:{port}"
    bracketed = f"[{host}]" if ":" in host else host
    upstream = f"{scheme}://{bracketed}:{port}"
    if not HEADER_SAFE.fullmatch(key):
        raise CcxError(f"The {endpoint.alias} API key contains characters that are not allowed.")
    authorization = f'"Bearer {key}"' if key else '""'
    tls = _verified_tls(scheme, host)
    routes = [("/v1/", f"{upstream}{path}/")]
    if endpoint.alias == "inference":
        # For every server and agent: a route that came and went with detection would change the
        # stack hash, and recreating the containers ends running sessions.
        routes.append(("= /bifrost/v1/models", upstream + bifrost_models_path(path)))
    locations = "".join(
        f"    location {location} {{\n"
        f"      proxy_pass {target};\n"
        "      proxy_http_version 1.1;\n"
        f"      proxy_set_header Host {authority};\n"
        '      proxy_set_header Connection "";\n'
        f"      proxy_set_header Authorization {authorization};\n"
        "      proxy_buffering off;\n      proxy_request_buffering off;\n"
        "      proxy_read_timeout 3600s;\n      proxy_send_timeout 3600s;\n"
        f"{tls}    }}\n"
        for location, target in routes
    )
    return (
        f"  server {{\n    listen {endpoint.listen};\n"
        "    location / { return 404; }\n"
        f"{locations}  }}\n"
    )


def _milvus_server(route: MilvusRoute) -> str:
    if not SAFE_NAME.fullmatch(route.database):
        raise CcxError(f"Unsafe Milvus database name: {route.database!r}")
    if not HEADER_SAFE.fullmatch(route.token):
        raise CcxError("The Milvus project token contains characters that are not allowed.")
    metadata = base64.b64encode(route.token.encode()).decode()
    host = route.address.rsplit(":", 1)[0]
    tls = (
        f"      grpc_ssl_server_name on;\n      grpc_ssl_name {host};\n"
        f"      grpc_ssl_verify on;\n      grpc_ssl_verify_depth 4;\n"
        f"      grpc_ssl_trusted_certificate {CA_BUNDLE};\n"
        if route.tls
        else ""
    )
    scheme = "grpcs" if route.tls else "grpc"
    return (
        f"  server {{\n    listen {GATEWAY_PORTS['milvus']};\n    http2 on;\n"
        "    location / {\n"
        f"      grpc_pass {scheme}://{route.address};\n"
        # Replaces any client value. Milvus RBAC checks this user on every call.
        f'      grpc_set_header authorization "{metadata}";\n'
        # Milvus fills an empty request database from this header: one database per project.
        f'      grpc_set_header dbname "{route.database}";\n'
        "      grpc_read_timeout 3600s;\n      grpc_send_timeout 3600s;\n"
        "      grpc_socket_keepalive on;\n"
        f"{tls}    }}\n  }}\n"
    )


def gitlab_requests(projects: Sequence[str]) -> list[str]:
    """Patterns for METHOD:URI of every request that the gateway sends to GitLab.

    They see the URI as the client wrote it, which is also what the gateway forwards. So anything
    that could lead elsewhere, such as "..", must not match.
    """

    def either(separator: str) -> str:
        # glab encodes the project as one part of the path.
        names = [p.replace(".", "(?:[.]|%2[Ee])").replace("/", separator) for p in projects]
        return f"(?:{'|'.join(names)})"

    api, repository = f"/api/v4/projects/{either('%2[Ff]')}", f"/{either('/')}(?:[.]git)?"
    mr = f"{api}/merge_requests"
    return [
        f"^GET:{api}(?:/merge_requests(?:/[A-Za-z0-9_/-]*)?)?(?:[?].*)?$",
        f"^POST:{mr}/[0-9]+/(?:notes|discussions(?:/[0-9a-f]+/notes)?)$",
        f"^GET:{repository}/info/refs[?]service=git-upload-pack$",
        f"^POST:{repository}/git-upload-pack$",
    ]


def _gitlab_server(access: Access, token: str) -> str:
    """A route with the token to a few requests about the repository's own projects."""
    if not HEADER_SAFE.fullmatch(token) or not all(map(PROJECT.fullmatch, access.projects)):
        raise CcxError(
            "The GitLab token or a project path contains characters that are not allowed."
        )
    scheme, host, port, _ = endpoint_parts(access.url)
    upstream = f"{scheme}://{f'[{host}]' if ':' in host else host}:{port}"
    basic = base64.b64encode(f"oauth2:{token}".encode()).decode()
    # With a variable, nginx looks up the name for each request. Otherwise it would not start while
    # GitLab is unreachable, such as without a VPN. Docker's DNS does not know the name of the host.
    variable = host != "host.docker.internal"
    lookup = (
        f"    resolver 127.0.0.11 valid=30s;\n    set $gitlab {upstream};\n" if variable else ""
    )
    # The client's own headers are dropped, so none can add an identity or change the method.
    kept = "".join(
        f"      proxy_set_header {name} $http_{name.lower().replace('-', '_')};\n"
        for name in ("Accept", "Content-Type", "Content-Encoding", "Git-Protocol", "User-Agent")
    )
    locations = "".join(
        f"    location {path} {{\n"
        # Without a path here, nginx forwards the URI as it is.
        f"      proxy_pass {'$gitlab' if variable else upstream};\n"
        "      proxy_http_version 1.1;\n"
        "      proxy_pass_request_headers off;\n"
        f"      proxy_set_header Host {access.host};\n"
        '      proxy_set_header Connection "";\n'
        f'      proxy_set_header {header} "{value}";\n'
        f"{kept}"
        "      proxy_hide_header Set-Cookie;\n"
        "      proxy_buffering off;\n      proxy_read_timeout 600s;\n"
        f"{_verified_tls(scheme, host)}    }}\n"
        for path, header, value in (
            ("/api/", "PRIVATE-TOKEN", token),
            ("/", "Authorization", f"Basic {basic}"),
        )
    )
    patterns = "".join(f'    "~{p}" 1;\n' for p in gitlab_requests(access.projects))
    return (
        f'  map "$request_method:$request_uri" $gitlab_allowed {{\n    default 0;\n{patterns}  }}\n'
        f"  server {{\n    listen {GATEWAY_PORTS[GITLAB_ALIAS]};\n{lookup}"
        f'    if ($gitlab_allowed = 0) {{ return 403 "{GITLAB_REFUSAL}\\n"; }}\n'
        f"{locations}  }}\n"
    )


def nginx_config(policy: Policy, settings: Settings, route: MilvusRoute | None) -> str:
    servers = [
        _endpoint_server(e, settings.get(f"{e.alias.upper()}_API_KEY")) for e in policy.endpoints
    ]
    if route is not None:
        servers.append(_milvus_server(route))
    if policy.gitlab.projects:
        servers.append(_gitlab_server(policy.gitlab, settings.get("GITLAB_TOKEN")))
    streams: list[str] = []
    for service in policy.tcp:
        if service.protocol == "http":
            servers.append(
                f"  server {{\n    listen {service.listen};\n    location / {{\n"
                f"      proxy_pass http://{service.upstream};\n"
                "      proxy_http_version 1.1;\n"
                f"      proxy_set_header Host {service.upstream};\n"
                '      proxy_set_header Connection "";\n'
                "      proxy_buffering off;\n      proxy_read_timeout 3600s;\n"
                "    }\n  }\n"
            )
        else:
            streams.append(
                f"  server {{\n    listen {service.listen};\n"
                f"    proxy_pass {service.upstream};\n    proxy_connect_timeout 10s;\n  }}\n"
            )
    stream = "stream {\n" + "".join(streams) + "}\n" if streams else ""
    return (
        _template("gateway/nginx.conf.in")
        .replace("@HTTP_SERVERS@", "".join(servers).rstrip("\n"))
        .replace("@STREAM@", stream)
    )


def write_proxy_files(
    state: Path, policy: Policy, settings: Settings, route: MilvusRoute | None
) -> tuple[Path, Path]:
    """Write the proxy and gateway configs. Return (squid dir, gateway dir)."""
    root = proxy_directory(state)
    squid, gateway = root / "squid", root / "gateway"
    for directory in (root, squid, gateway):
        directory.mkdir(parents=True, exist_ok=True, mode=0o700)
        directory.chmod(0o700)
    logging = settings.get("CCX_PROXY_LOG") == "on"
    atomic_write(squid / "squid.conf", squid_config(policy, logging))
    atomic_write(squid / "ERR_CCX_DENIED", _template("proxy/ERR_CCX_DENIED"))
    daemon = squid / "logd.sh"
    if logging:
        # Squid runs this program, so it must be executable by the owner.
        atomic_write(daemon, log_daemon(settings), 0o700)
    else:
        daemon.unlink(missing_ok=True)
    atomic_write(gateway / "nginx.conf", nginx_config(policy, settings, route))
    return squid, gateway


def write_relay_files(state: Path, project: Project) -> Path:
    """Write the config of the container that publishes the GUI. Return its directory."""
    relay = proxy_directory(state) / "relay"
    relay.mkdir(parents=True, exist_ok=True, mode=0o700)
    relay.chmod(0o700)
    config = (
        _template("openchamber/nginx.conf.in")
        .replace("@PORT@", str(GUI_PORT))
        .replace("@UPSTREAM@", f"{project.container}:{GUI_PORT}")
    )
    atomic_write(relay / "nginx.conf", config)
    return relay


def remove_proxy_files(state: Path) -> None:
    """Delete the rendered files, which hold credentials.

    The directories stay: Docker Desktop does not find a mounted directory again if it was deleted
    and created anew, so the next open would fail.
    """
    for path in proxy_directory(state).rglob("*"):
        if not path.is_dir():
            path.unlink(missing_ok=True)
