"""Discover the models of the inference endpoint. Runs on the host during ccx open."""

import json
import re
import sys
from dataclasses import replace
from http.client import HTTPException
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener

from ccx.config import Settings
from ccx.errors import CcxError
from ccx.policy import endpoint_parts

TIMEOUT_SECONDS = 10.0
MAX_BYTES = 4 * 1024 * 1024
MODEL_ID = re.compile(r"[^\s\x00-\x1f\x7f]+")
# Only the gateway container resolves this name; ccx itself runs on that host.
CONTAINER_HOST = "host.docker.internal"


class _NoRedirect(HTTPRedirectHandler):
    """urllib resends the Authorization header to the redirect target, on any host."""

    def redirect_request(self, *args: Any, **kwargs: Any) -> None:
        return None


def fetch_models(settings: Settings) -> list[str]:
    """Return the model IDs that the inference endpoint lists, without the embedding model."""
    scheme, host, port, path = endpoint_parts(settings.url("INFERENCE"))
    local = host == CONTAINER_HOST
    target = "127.0.0.1" if local else f"[{host}]" if ":" in host else host
    # Errors name only this origin: a configured path or query may hold a secret.
    origin = f"{scheme}://{target}:{port}"
    request = Request(f"{origin}{path}/models", headers={"Accept": "application/json"})
    key = settings.get("INFERENCE_API_KEY")
    if key:
        request.add_header("Authorization", f"Bearer {key}")
    opener = build_opener(_NoRedirect, *([ProxyHandler({})] if local else []))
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
        data = json.loads(body)
    except (ValueError, RecursionError):
        raise _error(origin, "the response is not JSON") from None
    entries = data.get("data") if isinstance(data, dict) else None
    if not isinstance(entries, list):
        raise _error(origin, "the response has no model list")
    ids = [entry.get("id") for entry in entries if isinstance(entry, dict)]
    return [
        model
        for model in dict.fromkeys(i for i in ids if isinstance(i, str))
        if MODEL_ID.fullmatch(model) and model != settings.get("EMBEDDING_MODEL")
    ]


def _error(origin: str, reason: str) -> CcxError:
    return CcxError(f"Cannot load the model list from {origin}: {reason}.")


def resolve_models(settings: Settings) -> tuple[Settings, list[str]]:
    """Return settings with the default model, if one is known, and all selectable models.

    INFERENCE_MODEL overrides the default model, not the list. With several listed models
    and no override, INFERENCE_MODEL stays empty: ccx does not guess.
    """
    override = settings.get("INFERENCE_MODEL")
    try:
        models = fetch_models(settings)
        if not models:
            raise CcxError("The inference endpoint lists no usable models.")
    except CcxError as exc:
        if not override:
            raise CcxError(f"{exc} Check INFERENCE_API_BASE_URL or set INFERENCE_MODEL.") from None
        print(f"Warning: {exc} Only INFERENCE_MODEL={override} is available.", file=sys.stderr)
        return settings, [override]
    if override:
        return settings, models if override in models else [override, *models]
    if len(models) == 1:
        return replace(settings, values={**settings.values, "INFERENCE_MODEL": models[0]}), models
    return settings, models
