"""Network isolation checks. Runs inside the agent container; prints one JSON object.

``ccx verify`` and scripts/smoke.sh compare the results with the expected outcome.
Each check reports what happened, never a credential.
"""

import argparse
import json
import os
import socket
from collections.abc import Callable
from typing import TYPE_CHECKING, Any
from urllib.error import HTTPError
from urllib.request import ProxyHandler, build_opener

if TYPE_CHECKING:
    import grpc

PROXY = ("egress-proxy", 3128)


def resolves(name: str) -> bool:
    try:
        socket.getaddrinfo(name, 443, proto=socket.IPPROTO_TCP)
        return True
    except OSError:
        return False


def connects(host: str, port: int, timeout: float = 4) -> bool:
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except OSError:
        return False


def connect_via_proxy(target: str, timeout: float = 15) -> int:
    """Send CONNECT through the egress proxy. Return the HTTP status, or 0 on failure."""
    try:
        with socket.create_connection(PROXY, timeout=timeout) as stream:
            stream.sendall(f"CONNECT {target} HTTP/1.1\r\nHost: {target}\r\n\r\n".encode())
            line = stream.makefile("rb").readline().decode("latin-1")
            return int(line.split()[1])
    except (OSError, ValueError, IndexError):
        return 0


def gitlab_unlisted() -> str:
    """Send GitLab a harmless request that reviews do not need. The gateway should refuse it."""
    url = f"http://{os.environ['GITLAB_API_HOST']}/api/v4/user"
    try:
        with build_opener(ProxyHandler({})).open(url, timeout=15) as response:
            return str(response.status)
    except HTTPError as exc:
        with exc:
            return "refused" if b"ccx gateway" in exc.read(200) else str(exc.code)
    except OSError as exc:
        return f"no answer ({type(exc).__name__})"


def _rpc_reason(exc: "grpc.RpcError") -> str:
    # grpcio declares no code() on the base RpcError; raised subclasses have it.
    code = getattr(exc, "code", None)
    return str(code() if callable(code) else exc)


def _attempt(call: Callable[[], Any]) -> tuple[int, str]:
    """Status and reason of a call that should be denied. 0 means that it succeeded."""
    import grpc

    try:
        status = call().status
        return int(status.code or status.error_code), status.reason[:200]
    except grpc.RpcError as exc:
        return -1, _rpc_reason(exc)


def milvus_scope(other_database: str | None, other_collection: str | None) -> dict[str, Any]:
    """List collections with the project identity; try another project's database."""
    import grpc
    from pymilvus.grpc_gen import milvus_pb2, milvus_pb2_grpc

    result: dict[str, Any] = {}
    with grpc.insecure_channel(os.environ["MILVUS_ADDRESS"]) as channel:
        stub = milvus_pb2_grpc.MilvusServiceStub(channel)
        own = stub.ShowCollections(milvus_pb2.ShowCollectionsRequest(), timeout=30)
        result["own_status"] = int(own.status.code or own.status.error_code)
        result["own_collections"] = list(own.collection_names)
        if other_database:
            try:
                other = stub.ShowCollections(
                    milvus_pb2.ShowCollectionsRequest(db_name=other_database), timeout=30
                )
                result["other_list_status"] = int(other.status.code or other.status.error_code)
                result["other_list_reason"] = other.status.reason[:200]
                result["other_collections"] = list(other.collection_names)
            except grpc.RpcError as exc:
                result["other_list_status"] = -1
                result["other_list_reason"] = _rpc_reason(exc)
        if other_database and other_collection:
            query = milvus_pb2.QueryRequest(
                db_name=other_database,
                collection_name=other_collection,
                expr="",
                output_fields=["count(*)"],
            )
            describe = milvus_pb2.DescribeCollectionRequest(
                db_name=other_database, collection_name=other_collection
            )
            result["other_query_status"], result["other_query_reason"] = _attempt(
                lambda: stub.Query(query, timeout=30)
            )
            result["other_describe_status"], result["other_describe_reason"] = _attempt(
                lambda: stub.DescribeCollection(describe, timeout=30)
            )
    return result


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--other-database")
    parser.add_argument("--other-collection")
    parser.add_argument("--skip-milvus", action="store_true")
    args = parser.parse_args()
    checks: dict[str, Any] = {
        "public_dns": resolves("example.com"),
        "host_docker_internal_dns": resolves("host.docker.internal"),
        "direct_public_ip": connects("1.1.1.1", 443),
        "direct_metadata": connects("169.254.169.254", 80, 2),
        "direct_private": connects("10.0.0.1", 80, 2),
        "etcd": resolves("etcd") or connects("etcd", 2379, 2),
        "minio": resolves("minio") or connects("minio", 9000, 2),
        "proxy_unlisted": connect_via_proxy("example.com:443"),
        "proxy_bare_ip": connect_via_proxy("1.1.1.1:443"),
        "proxy_metadata": connect_via_proxy("169.254.169.254:80"),
        "proxy_private": connect_via_proxy("10.0.0.1:443"),
        "proxy_host_gateway": connect_via_proxy("host.docker.internal:443"),
        "proxy_listed": connect_via_proxy("pypi.org:443"),
        "proxy_listed_other_port": connect_via_proxy("pypi.org:8443"),
        "gateway_inference": resolves("inference"),
        "gateway_embedding": resolves("embedding"),
        "gateway_milvus": resolves("milvus"),
    }
    if os.environ.get("CCX_GITLAB_PROJECTS"):
        checks["gitlab_unlisted"] = gitlab_unlisted()
    if not args.skip_milvus:
        try:
            checks["milvus"] = milvus_scope(args.other_database, args.other_collection)
        except Exception as exc:  # report, do not hide, a gateway or RBAC failure
            checks["milvus"] = {"error": str(exc)[:300]}
    print(json.dumps(checks))


if __name__ == "__main__":
    main()
