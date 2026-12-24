import json
from collections.abc import Iterator
from http.server import BaseHTTPRequestHandler, HTTPServer
from threading import Thread
from typing import Any

import pytest

from ccx import models
from ccx.config import Settings
from ccx.errors import CcxError

# Imported before the autouse fixture replaces ccx.models.fetch_models.
from ccx.models import fetch_models, resolve_models

KEY = "real-secret-key"


class Endpoint:
    def __init__(self) -> None:
        self.status = 200
        self.body: bytes = b""
        self.location = ""
        self.requests: list[tuple[str, str | None]] = []
        self.port = 0

    def lists(self, *ids: Any) -> None:
        self.body = json.dumps({"object": "list", "data": [{"id": i} for i in ids]}).encode()


@pytest.fixture
def endpoint(monkeypatch: pytest.MonkeyPatch) -> Iterator[Endpoint]:
    for name in ("http_proxy", "HTTP_PROXY", "all_proxy", "ALL_PROXY"):
        monkeypatch.delenv(name, raising=False)
    state = Endpoint()

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            state.requests.append((self.path, self.headers.get("Authorization")))
            self.send_response(state.status)
            if state.location:
                self.send_header("Location", state.location)
            self.end_headers()
            self.wfile.write(state.body)

        def log_message(self, *args: Any) -> None:
            pass

    server = HTTPServer(("127.0.0.1", 0), Handler)
    state.port = server.server_port
    thread = Thread(target=server.serve_forever, daemon=True)
    thread.start()
    yield state
    server.shutdown()
    server.server_close()
    thread.join()


def configured(settings: Settings, endpoint: Endpoint, **values: str) -> Settings:
    url = f"http://127.0.0.1:{endpoint.port}/openai/v1/"
    return Settings(settings.home, {**settings.values, "INFERENCE_API_BASE_URL": url, **values})


def test_fetch_filters_ids(settings: Settings, endpoint: Endpoint) -> None:
    embedding = settings.get("EMBEDDING_MODEL")
    endpoint.lists("b", "org/a", "b", embedding, "", "bad\nid", None, 3)
    assert fetch_models(configured(settings, endpoint)) == ["b", "org/a"]
    assert endpoint.requests == [("/openai/v1/models", None)]


def test_fetch_sends_configured_key(settings: Settings, endpoint: Endpoint) -> None:
    endpoint.lists("a")
    fetch_models(configured(settings, endpoint, INFERENCE_API_KEY=KEY))
    assert endpoint.requests == [("/openai/v1/models", f"Bearer {KEY}")]


def test_fetch_maps_container_host_name(
    settings: Settings, endpoint: Endpoint, monkeypatch: pytest.MonkeyPatch
) -> None:
    # A host proxy must not receive this loopback request.
    monkeypatch.setenv("http_proxy", "http://127.0.0.1:9")
    endpoint.lists("a")
    url = f"http://host.docker.internal:{endpoint.port}/v1"
    assert fetch_models(configured(settings, endpoint, INFERENCE_API_BASE_URL=url)) == ["a"]


def test_fetch_refuses_redirects(settings: Settings, endpoint: Endpoint) -> None:
    endpoint.status, endpoint.location = 302, f"http://127.0.0.1:{endpoint.port}/elsewhere"
    with pytest.raises(CcxError, match="HTTP status 302"):
        fetch_models(configured(settings, endpoint, INFERENCE_API_KEY=KEY))
    assert len(endpoint.requests) == 1


@pytest.mark.parametrize(
    ("status", "body", "message"),
    [
        (401, b"{}", "HTTP status 401"),
        (200, b"<html>", "not JSON"),
        (200, b"\xff", "not JSON"),
        (200, b"[]", "no model list"),
        (200, b'{"data": {}}', "no model list"),
        (200, b" " * 65, "too large"),
    ],
)
def test_fetch_errors_hide_the_key(
    settings: Settings,
    endpoint: Endpoint,
    monkeypatch: pytest.MonkeyPatch,
    status: int,
    body: bytes,
    message: str,
) -> None:
    monkeypatch.setattr(models, "MAX_BYTES", 64)
    endpoint.status, endpoint.body = status, body
    with pytest.raises(CcxError, match=message) as error:
        fetch_models(configured(settings, endpoint, INFERENCE_API_KEY=KEY))
    assert f"http://127.0.0.1:{endpoint.port}" in str(error.value)
    assert KEY not in str(error.value)


def test_fetch_unreachable(settings: Settings, endpoint: Endpoint) -> None:
    url = "http://127.0.0.1:1/v1?key=SENTINEL"
    with pytest.raises(CcxError, match="Cannot load the model list") as error:
        fetch_models(configured(settings, endpoint, INFERENCE_API_BASE_URL=url))
    assert "SENTINEL" not in str(error.value)


@pytest.mark.parametrize(
    ("override", "listed", "default", "expected"),
    [
        ("b", ["a", "b"], "b", ["a", "b"]),
        ("alias", ["a", "b"], "alias", ["alias", "a", "b"]),
        ("", ["a"], "a", ["a"]),
        ("", ["a", "b"], "", ["a", "b"]),
    ],
)
def test_resolve(
    settings: Settings,
    listed_models: list[str],
    override: str,
    listed: list[str],
    default: str,
    expected: list[str],
) -> None:
    listed_models[:] = listed
    settings.values["INFERENCE_MODEL"] = override
    resolved, available = resolve_models(settings)
    assert (resolved.get("INFERENCE_MODEL"), available) == (default, expected)


@pytest.mark.parametrize("failure", ["error", "empty"])
def test_resolve_without_list(
    settings: Settings,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    failure: str,
) -> None:
    def fetch(settings: Settings) -> list[str]:
        if failure == "error":
            raise CcxError("unreachable.")
        return []

    monkeypatch.setattr(models, "fetch_models", fetch)
    with pytest.raises(CcxError, match="or set INFERENCE_MODEL"):
        resolve_models(settings)
    settings.values["INFERENCE_MODEL"] = "mine"
    assert resolve_models(settings) == (settings, ["mine"])
    assert "Only INFERENCE_MODEL=mine is available" in capsys.readouterr().err
