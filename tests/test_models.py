import json
import ssl
from collections.abc import Iterator
from http.server import BaseHTTPRequestHandler, HTTPServer
from threading import Thread
from typing import Any
from urllib.parse import parse_qs, urlsplit

import pytest

from ccx.config import Settings
from ccx.errors import CcxError
from ccx.network import models

# Imported before the autouse fixture replaces ccx.network.models.fetch_models.
from ccx.network.models import Catalog, Model, fetch_models, resolve_models

KEY = "real-secret-key"


class Endpoint:
    def __init__(self) -> None:
        self.status = 200
        self.body: bytes = b""
        self.native: bytes = b""  # response of Bifrost's own list; empty means 404
        self.pages: dict[str, bytes] = {}  # by page token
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
            url = urlsplit(self.path)
            native = url.path == "/v1/models"
            token = parse_qs(url.query).get("page_token", [""])[0]
            own = state.pages.get(token, b"") if token else state.native
            self.send_response(state.status if not native or own else 404)
            if state.location:
                self.send_header("Location", state.location)
            self.end_headers()
            self.wfile.write(own if native else state.body)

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
    assert fetch_models(configured(settings, endpoint)) == Catalog((Model("b"), Model("org/a")))
    assert endpoint.requests == [(NATIVE, None), ("/openai/v1/models", None)]


@pytest.mark.parametrize("bifrost", [True, False])
def test_fetch_omits_the_embedding_model_of_any_provider(
    settings: Settings, endpoint: Endpoint, bifrost: bool
) -> None:
    ids = ["vectors", "dese/vectors", "dese/code", "dese/other-vectors"]
    body = {"data": [{"id": name} for name in ids], **({"extra_fields": {}} if bifrost else {})}
    endpoint.native = endpoint.body = json.dumps(body).encode()
    found = fetch_models(configured(settings, endpoint, EMBEDDING_MODEL="vectors"))
    assert found.bifrost is bifrost and found.ids == ("dese/code", "dese/other-vectors")
    assert len(fetch_models(configured(settings, endpoint, EMBEDDING_MODEL="")).ids) == len(ids)


@pytest.mark.parametrize(
    ("entry", "chat"),
    [
        ({"supported_methods": ["embedding"]}, False),
        ({"supported_methods": ["embedContent", "countTokens"]}, False),
        ({"supported_methods": ["chat_completion", "responses"]}, True),
        ({"supported_methods": ["generateContent", "countTokens"]}, True),
        ({"supported_methods": ["embed", "chat"]}, True),
        ({"supported_methods": []}, True),
        ({"supported_methods": "embedding"}, True),
        ({"supported_methods": [None, 3]}, True),
        ({"architecture": {"output_modalities": ["EMBEDDING"]}}, False),
        ({"architecture": {"output_modalities": ["image"]}}, False),
        ({"architecture": {"output_modalities": ["TEXT"]}}, True),
        ({"architecture": {"output_modalities": ["image", "text"]}}, True),
        ({"architecture": {"output_modalities": None}}, True),
        ({"architecture": ["EMBEDDING"]}, True),
        ({"id": "openai/text-embedding-3-small"}, False),
        ({"id": "dese/Qwen-Embed-4B"}, False),
        ({"id": "x/BAAI/bge-m3"}, False),
        ({"id": "voyage-code-3"}, False),
        ({"id": "sentence-transformers/all-mpnet-base-v2"}, False),
        ({"id": "x/qwen3-reranker-8b"}, False),
        ({"id": "openai/whisper-1"}, False),
        ({"id": "openai/tts-1"}, False),
        ({"id": "x/gte5-chat"}, True),
        ({"id": "x/bgebot"}, True),
    ],
)
def test_fetch_keeps_only_chat_models(
    settings: Settings, endpoint: Endpoint, entry: dict[str, Any], chat: bool
) -> None:
    entry = {"id": "x/model", **entry}
    for extra in ({}, {"extra_fields": {}}):  # any server, and Bifrost
        endpoint.native = endpoint.body = json.dumps({"data": [entry], **extra}).encode()
        assert fetch_models(configured(settings, endpoint)).ids == ((entry["id"],) * chat)


def test_fetch_keeps_the_chosen_default_model(settings: Settings, endpoint: Endpoint) -> None:
    entry = {"id": "x/embed-chat", "context_length": 9000, "supported_methods": ["other"]}
    endpoint.body = json.dumps({"data": [entry, {"id": "x/embed-2"}]}).encode()
    found = fetch_models(configured(settings, endpoint, INFERENCE_MODEL="x/embed-chat"))
    assert found.models == (Model("x/embed-chat", 9000),)


def test_the_only_chat_model_is_the_default(
    settings: Settings, endpoint: Endpoint, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(models, "fetch_models", fetch_models)
    endpoint.lists("dese/code", "dese/bge-m3")
    resolved, catalog = resolve_models(configured(settings, endpoint))
    assert resolved.get("INFERENCE_MODEL") == "dese/code" and catalog.ids == ("dese/code",)
    endpoint.lists("dese/bge-m3")
    with pytest.raises(CcxError, match="lists no chat models.*set INFERENCE_MODEL"):
        resolve_models(configured(settings, endpoint))


def test_fetch_sends_configured_key(settings: Settings, endpoint: Endpoint) -> None:
    endpoint.lists("a")
    fetch_models(configured(settings, endpoint, INFERENCE_API_KEY=KEY))
    assert {key for _, key in endpoint.requests} == {f"Bearer {KEY}"}


NATIVE = f"/v1/models?page_size={models.PAGE_SIZE}"
BIFROST = {"data": [{"id": "dese/code"}], "extra_fields": {}}


@pytest.mark.parametrize("path", ["/openai/v1", "/openai", "/v1", ""])
def test_fetch_detects_bifrost(settings: Settings, endpoint: Endpoint, path: str) -> None:
    endpoint.native = json.dumps(BIFROST).encode()
    url = f"http://127.0.0.1:{endpoint.port}{path}"
    found = fetch_models(configured(settings, endpoint, INFERENCE_API_BASE_URL=url))
    assert found.bifrost and found.ids == ("dese/code",)
    assert [path for path, _ in endpoint.requests] == [NATIVE]


@pytest.mark.parametrize("extra", [{}, {"extra_fields": None}, {"object": "list"}])
def test_fetch_openai_format_is_not_bifrost(
    settings: Settings, endpoint: Endpoint, extra: dict[str, Any]
) -> None:
    endpoint.native = json.dumps({"data": [{"id": "a"}], **extra}).encode()
    url = f"http://127.0.0.1:{endpoint.port}/v1"
    found = fetch_models(configured(settings, endpoint, INFERENCE_API_BASE_URL=url))
    assert found == Catalog((Model("a"),))
    assert len(endpoint.requests) == 1


def test_fetch_reads_bifrost_details(settings: Settings, endpoint: Endpoint) -> None:
    entries = [
        {
            "id": "openrouter/org/full",
            "max_input_tokens": 9000,
            "context_length": 10000,
            "max_output_tokens": 500,
            "supported_parameters": ["temperature"],
            "architecture": {"input_modalities": ["text", "image"]},
        },
        {"id": "x/length", "context_length": 7000, "supported_parameters": ["tools"]},
        {"id": "plain"},
        {
            "id": "x/invalid",
            "max_input_tokens": "9000",
            "context_length": -1,
            "max_output_tokens": True,
            "supported_parameters": "tools",
            "architecture": ["image"],
        },
    ]
    endpoint.native = json.dumps({"data": entries, "extra_fields": {}}).encode()
    assert fetch_models(configured(settings, endpoint)).models == (
        Model("openrouter/org/full", 9000, 500, tools=False, images=True),
        Model("x/length", 7000, tools=True, images=False),
        Model("plain", tools=True, images=False),
        Model("x/invalid", tools=True, images=False),
    )


def test_generic_endpoint_gets_limits_only(settings: Settings, endpoint: Endpoint) -> None:
    entries = [
        {"id": "x/a", "max_model_len": 9000, "max_output_tokens": 800, "supported_parameters": []},
        {"id": "x/b", "context_window": 7000},
    ]
    endpoint.body = json.dumps({"data": entries}).encode()
    expected = (Model("x/a", 9000, 800), Model("x/b", 7000))
    assert fetch_models(configured(settings, endpoint)) == Catalog(expected)


@pytest.mark.parametrize("second", [b"", b"{}"])
def test_failed_page_keeps_the_loaded_bifrost_models(
    settings: Settings, endpoint: Endpoint, capsys: pytest.CaptureFixture[str], second: bytes
) -> None:
    entry = {"id": "a", "context_length": 9000}
    body = {"data": [entry], "extra_fields": {}, "next_page_token": "p2"}
    endpoint.native = json.dumps(body).encode()
    endpoint.pages = {"p2": second}  # empty means 404
    endpoint.lists("generic")
    found = fetch_models(configured(settings, endpoint))
    assert found.bifrost and found.ids == ("a",)
    assert found.models[0].context == 9000
    assert "incomplete" in capsys.readouterr().err


def test_fetch_follows_bifrost_pages(settings: Settings, endpoint: Endpoint) -> None:
    def page(model: str, token: str) -> bytes:
        body = {"data": [{"id": model}], "extra_fields": {}, "next_page_token": token}
        return json.dumps(body).encode()

    endpoint.native = page("a", "t&2")
    endpoint.pages = {"t&2": page("b", "")}
    assert fetch_models(configured(settings, endpoint)).ids == ("a", "b")
    # A token that repeats must not load pages forever.
    endpoint.requests.clear()
    endpoint.pages = {"t&2": page("b", "t&2")}
    assert fetch_models(configured(settings, endpoint)).ids == ("a", "b")
    assert len(endpoint.requests) == models.MAX_PAGES


def test_bifrost_models_path_keeps_a_prefix() -> None:
    assert models.bifrost_models_path("/gateway/openai/v1") == "/gateway/v1/models"


def test_fetch_maps_container_host_name(
    settings: Settings, endpoint: Endpoint, monkeypatch: pytest.MonkeyPatch
) -> None:
    # A host proxy must not receive this loopback request.
    monkeypatch.setenv("http_proxy", "http://127.0.0.1:9")
    endpoint.lists("a")
    url = f"http://host.docker.internal:{endpoint.port}/openai/v1"
    assert fetch_models(configured(settings, endpoint, INFERENCE_API_BASE_URL=url)).ids == ("a",)


def test_fetch_refuses_redirects(settings: Settings, endpoint: Endpoint) -> None:
    endpoint.status, endpoint.location = 302, f"http://127.0.0.1:{endpoint.port}/elsewhere"
    with pytest.raises(CcxError, match="HTTP status 302"):
        fetch_models(configured(settings, endpoint, INFERENCE_API_KEY=KEY))
    assert [path for path, _ in endpoint.requests] == [NATIVE, "/openai/v1/models"]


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


@pytest.mark.parametrize("found", ["", "cafile", "capath"])
def test_ca_certificates_when_python_has_none(monkeypatch: pytest.MonkeyPatch, found: str) -> None:
    paths = ssl.get_default_verify_paths()._replace(cafile=None, capath=None)
    if found:
        paths = paths._replace(**{found: "/system"})
    empty = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    monkeypatch.setattr(ssl, "create_default_context", lambda: empty)
    monkeypatch.setattr(ssl, "get_default_verify_paths", lambda: paths)
    context = models._tls_context()
    assert (context.cert_store_stats()["x509_ca"] > 0) == (not found)
    assert context.verify_mode == ssl.CERT_REQUIRED and context.check_hostname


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
    assert (resolved.get("INFERENCE_MODEL"), list(available.ids)) == (default, expected)


@pytest.mark.parametrize("failure", ["error", "empty"])
def test_resolve_without_list(
    settings: Settings,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    failure: str,
) -> None:
    def fetch(settings: Settings) -> Catalog:
        if failure == "error":
            raise CcxError("unreachable.")
        return Catalog()

    monkeypatch.setattr(models, "fetch_models", fetch)
    with pytest.raises(CcxError, match="or set INFERENCE_MODEL"):
        resolve_models(settings)
    settings.values["INFERENCE_MODEL"] = "mine"
    assert resolve_models(settings) == (settings, Catalog((Model("mine"),), loaded=False))
    assert "ccx uses INFERENCE_MODEL=mine." in capsys.readouterr().err
