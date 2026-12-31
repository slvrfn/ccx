"""Discover the models of the inference endpoint. Runs on the host during ccx open."""

import json
import re
import ssl
import sys
from dataclasses import dataclass, replace
from http.client import HTTPException
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import (
    HTTPRedirectHandler,
    HTTPSHandler,
    ProxyHandler,
    Request,
    build_opener,
)

import certifi

from ccx.config import Settings
from ccx.errors import CcxError
from ccx.network.policy import bifrost_models_path, endpoint_parts

TIMEOUT_SECONDS = 10.0
MAX_BYTES = 4 * 1024 * 1024
PAGE_SIZE = 200
MAX_PAGES = 50
MAX_TOKENS = 1_000_000_000
# Same names and order as in runtime/context-sizes/sizes.mjs.
CONTEXT_FIELDS = ("max_input_tokens", "context_length", "context_window", "max_model_len")
MODEL_ID = re.compile(r"[^\s\x00-\x1f\x7f]+")
# Names in "supported_methods": Bifrost's own, Gemini's and Cohere's.
CHAT_METHODS = {
    "chat_completion",
    "chat_completion_stream",
    "responses",
    "responses_stream",
    "generatecontent",
    "chat",
}
# Most servers do not report what a model is for. These names are not used for chat models.
NOT_CHAT = re.compile(
    r"embed|rerank|sentence-transformers/"
    r"|(?:^|[/._-])(?:bge|gte|e5|minilm|voyage|whisper|tts|moderation)(?:$|[-_.])",
    re.IGNORECASE,
)
# Only the gateway container resolves this name; ccx itself runs on that host.
CONTAINER_HOST = "host.docker.internal"


class _NoRedirect(HTTPRedirectHandler):
    """urllib resends the Authorization header to the redirect target, on any host."""

    def redirect_request(self, *args: Any, **kwargs: Any) -> None:
        return None


@dataclass(frozen=True)
class Model:
    """A selectable model, with what the endpoint reports. Only Bifrost has tools and images."""

    id: str
    context: int | None = None
    output: int | None = None
    tools: bool | None = None
    images: bool | None = None


@dataclass(frozen=True)
class Catalog:
    """Models that the agent can select."""

    models: tuple[Model, ...] = ()
    bifrost: bool = False  # the endpoint is a Bifrost gateway
    loaded: bool = True  # False if the endpoint gave no list, so that others can be available

    @property
    def ids(self) -> tuple[str, ...]:
        return tuple(model.id for model in self.models)


def fetch_models(settings: Settings) -> Catalog:
    """Load the chat models of the endpoint, and detect a Bifrost gateway."""
    path = endpoint_parts(settings.url("INFERENCE"))[3]
    native, generic = bifrost_models_path(path), f"{path}/models"
    data: Any = None
    entries: Any = None
    try:
        data = _get(settings, f"{native}?page_size={PAGE_SIZE}")
    except CcxError:
        data = None  # Not Bifrost, or unreachable: the generic request reports the reason.
    bifrost = _is_bifrost(data)
    if bifrost:
        entries = _all_pages(settings, native, data)
    else:
        if data is None or native != generic:
            data = _get(settings, generic)
        entries = data.get("data") if isinstance(data, dict) else None
    if not isinstance(entries, list):
        raise _error(_origin(settings), "the response has no model list")
    found: dict[str, Model] = {}
    for entry in entries:
        name = entry.get("id") if isinstance(entry, dict) else None
        if isinstance(name, str) and MODEL_ID.fullmatch(name) and _is_chat(settings, name, entry):
            found.setdefault(name, _model(name, entry, bifrost))
    return Catalog(tuple(found.values()), bifrost)


def _is_chat(settings: Settings, name: str, entry: dict[str, Any]) -> bool:
    """False if the settings, the endpoint, or the name say that the model cannot chat."""
    embedding = settings.get("EMBEDDING_MODEL")
    # Bifrost lists "provider/model" but also accepts requests without the provider.
    if embedding and (name == embedding or name.endswith(f"/{embedding}")):
        return False
    if name == settings.get("INFERENCE_MODEL"):
        return True  # The user's choice counts, also if the checks below are wrong.
    methods = _words(entry.get("supported_methods"))
    if methods and not methods & CHAT_METHODS:
        return False
    architecture = entry.get("architecture")
    outputs = _words(
        architecture.get("output_modalities") if isinstance(architecture, dict) else None
    )
    if outputs and "text" not in outputs:
        return False
    return not NOT_CHAT.search(name)


def _words(value: Any) -> set[str]:
    items = value if isinstance(value, list) else []
    return {item.lower() for item in items if isinstance(item, str)}


def _all_pages(settings: Settings, path: str, first: Any) -> list[Any]:
    entries = list(first["data"])
    token = first.get("next_page_token")
    for _ in range(MAX_PAGES - 1):
        if not (isinstance(token, str) and token):
            break
        query = urlencode({"page_size": PAGE_SIZE, "page_token": token})
        try:
            page = _get(settings, f"{path}?{query}")
            if not _is_bifrost(page):
                raise _error(_origin(settings), "a page of the model list is invalid")
        except CcxError as exc:
            print(f"Warning: {exc} The Bifrost model list is incomplete.", file=sys.stderr)
            break
        entries += page["data"]
        token = page.get("next_page_token")
    return entries


def _model(model: str, entry: dict[str, Any], bifrost: bool) -> Model:
    def size(*fields: str) -> int | None:
        values = (entry.get(field) for field in fields)
        return next((v for v in values if type(v) is int and 0 < v <= MAX_TOKENS), None)

    details = Model(model, context=size(*CONTEXT_FIELDS), output=size("max_output_tokens"))
    if not bifrost:
        return details
    parameters = entry.get("supported_parameters")
    architecture = entry.get("architecture")
    inputs = architecture.get("input_modalities") if isinstance(architecture, dict) else None
    return replace(
        details,
        # Many providers report no parameters. OpenCode needs tools, so assume support.
        tools="tools" in parameters or "tool_choice" in parameters
        if isinstance(parameters, list)
        else True,
        # An image sent to a model without support fails the whole request.
        images=isinstance(inputs, list) and "image" in inputs,
    )


def _is_bifrost(data: Any) -> bool:
    # Bifrost's own list always has extra_fields. OpenAI-format lists do not.
    return (
        isinstance(data, dict)
        and isinstance(data.get("data"), list)
        and isinstance(data.get("extra_fields"), dict)
    )


def _origin(settings: Settings) -> str:
    """Address without the path: a configured path or query may hold a secret."""
    scheme, host, port, _ = endpoint_parts(settings.url("INFERENCE"))
    target = "127.0.0.1" if host == CONTAINER_HOST else f"[{host}]" if ":" in host else host
    return f"{scheme}://{target}:{port}"


def _tls_context() -> ssl.SSLContext:
    """Trust the system's CA certificates, or certifi's if Python has none.

    Python from python.org for macOS has none until its user runs Install Certificates.command.
    """
    context = ssl.create_default_context()
    paths = ssl.get_default_verify_paths()
    if paths.cafile is None and paths.capath is None:
        context.load_verify_locations(certifi.where())
    return context


def _get(settings: Settings, path: str) -> Any:
    origin = _origin(settings)
    request = Request(origin + path, headers={"Accept": "application/json"})
    key = settings.get("INFERENCE_API_KEY")
    if key:
        request.add_header("Authorization", f"Bearer {key}")
    local = endpoint_parts(settings.url("INFERENCE"))[1] == CONTAINER_HOST
    handlers = [ProxyHandler({})] if local else []
    opener = build_opener(_NoRedirect, HTTPSHandler(context=_tls_context()), *handlers)
    try:
        with opener.open(request, timeout=TIMEOUT_SECONDS) as response:
            body = response.read(MAX_BYTES + 1)
    except HTTPError as exc:
        raise _error(origin, f"HTTP status {exc.code}") from None
    except URLError as exc:
        raise _error(origin, str(exc.reason)) from None
    except (OSError, HTTPException, ValueError) as exc:
        raise _error(origin, type(exc).__name__) from None
    if len(body) > MAX_BYTES:
        raise _error(origin, "the response is too large")
    try:
        return json.loads(body)
    except (ValueError, RecursionError):
        raise _error(origin, "the response is not JSON") from None


def _error(origin: str, reason: str) -> CcxError:
    return CcxError(f"Cannot load the model list from {origin}: {reason}.")


def resolve_models(settings: Settings) -> tuple[Settings, Catalog]:
    """Return settings with the default model, if one is known, and all selectable models.

    INFERENCE_MODEL overrides the default model, not the list. With several listed models
    and no override, INFERENCE_MODEL stays empty: ccx does not guess.
    """
    override = settings.get("INFERENCE_MODEL")
    try:
        catalog = fetch_models(settings)
        if not catalog.models:
            raise CcxError("The inference endpoint lists no chat models.")
    except CcxError as exc:
        if not override:
            raise CcxError(f"{exc} Check INFERENCE_API_BASE_URL or set INFERENCE_MODEL.") from None
        print(f"Warning: {exc} ccx uses INFERENCE_MODEL={override}.", file=sys.stderr)
        return settings, Catalog((Model(override),), loaded=False)
    models = catalog.ids
    if override and override not in models:
        catalog = replace(catalog, models=(Model(override), *catalog.models))
    elif not override and len(models) == 1:
        settings = replace(settings, values={**settings.values, "INFERENCE_MODEL": models[0]})
    return settings, catalog
