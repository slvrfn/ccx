"""Per-project lock shared by all container MCP processes and graph builds."""

import json
import math
import os
from pathlib import Path
from typing import Any
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from filelock import FileLock

from ccx.errors import CcxError
from ccx.io import read_json

PROBE_TEXT = "ccx embedding compatibility probe"
PROBE_TIMEOUT_SECONDS = 120  # A self-hosted model may still be loading.
# The same weights give nearly identical vectors on any server. The margin leaves room
# for rounding and quantization; unrelated models score far lower.
SAME_EMBEDDING_COSINE = 0.99


def root() -> Path:
    return Path(os.environ["CCX_PROJECT_PATH"]).resolve()


def state_dir() -> Path:
    path = Path.home() / ".ccx"
    path.mkdir(parents=True, exist_ok=True)
    return path


def lock() -> FileLock:
    return FileLock(
        state_dir() / "context.lock", timeout=float(os.environ.get("CCX_INDEX_TIMEOUT", "3600"))
    )


def validate_path(path: str) -> None:
    if Path(path).resolve() != root():
        raise CcxError("MCP access is restricted to this container's registered project.")


def embedding_identity() -> dict[str, str]:
    return {
        "model": os.environ["EMBEDDING_MODEL"],
        "base_url": os.environ["OPENAI_BASE_URL"],
        "provider": os.environ["EMBEDDING_PROVIDER"],
    }


def probe_vector() -> list[float]:
    """Embed a fixed phrase, to compare the live endpoint with the one that built an index."""
    request = Request(
        os.environ["OPENAI_BASE_URL"].rstrip("/") + "/embeddings",
        data=json.dumps({"model": os.environ["EMBEDDING_MODEL"], "input": [PROBE_TEXT]}).encode(),
        headers={
            "Content-Type": "application/json",
            "Authorization": "Bearer " + os.environ["OPENAI_API_KEY"],
        },
    )
    try:
        with urlopen(request, timeout=PROBE_TIMEOUT_SECONDS) as response:  # noqa: S310
            vector = [float(v) for v in json.load(response)["data"][0]["embedding"]]
    except HTTPError as exc:
        raise CcxError(
            f"The embedding endpoint returned HTTP {exc.code}. Check EMBEDDING_API_BASE_URL, "
            "EMBEDDING_API_KEY and EMBEDDING_MODEL."
        ) from exc
    except OSError as exc:
        raise CcxError(f"Cannot reach the embedding endpoint: {exc}") from exc
    except (ValueError, KeyError, IndexError, TypeError) as exc:
        raise CcxError("The embedding endpoint returned an unexpected response.") from exc
    if not vector:
        raise CcxError("The embedding endpoint returned an empty vector.")
    return vector


def same_embedding(first: list[float], second: list[float]) -> bool:
    if len(first) != len(second):
        return False
    norms = math.hypot(*first) * math.hypot(*second)
    if not norms or not math.isfinite(norms):
        return False
    return math.sumprod(first, second) / norms >= SAME_EMBEDDING_COSINE


def recorded_probe(record: dict[str, Any]) -> list[float] | None:
    """The probe vector stored with an index or bundle, or None if it predates probes."""
    probe = record.get("probe")
    if probe is None:
        return None
    if not isinstance(probe, list) or not all(type(v) in (int, float) for v in probe):
        raise CcxError("Invalid recorded embedding probe. Run ccx reindex --full.")
    return [float(v) for v in probe]


def embedding_record() -> dict[str, Any] | None:
    path = state_dir() / "embedding.json"
    return dict(read_json(path)) if path.exists() else None


def embedding_change(probe: list[float] | None = None) -> str | None:
    """Explain why the index does not match the live embedding endpoint, or return None.

    Vectors decide, not names or URLs: the container only sees the gateway alias, a moved
    server needs no rebuild, and a server can swap models without changing its address.
    """
    record = embedding_record()
    if record is None:
        return None
    current = embedding_identity()
    baseline = recorded_probe(record)
    if baseline is None:
        if {key: record.get(key) for key in current} == current:
            return None
        return f"The embedding model changed from {record.get('model')} to {current['model']}."
    live = probe if probe is not None else probe_vector()
    if same_embedding(baseline, live):
        return None
    if record.get("model") != current["model"]:
        return f"The embedding model changed from {record.get('model')} to {current['model']}."
    if len(baseline) != len(live):
        return (
            f"The embedding endpoint now returns {len(live)} dimensions for {current['model']}; "
            f"the index has {len(baseline)}."
        )
    return (
        f"The embedding endpoint now returns different vectors for {current['model']} than the "
        "ones in the index."
    )


def validate_embedding(probe: list[float] | None = None) -> None:
    reason = embedding_change(probe)
    if reason:
        raise CcxError(
            f"Embedding configuration changed. {reason} Semantic search is blocked. Ask the user "
            "to run ccx reindex --full on the host, or to restore the previous embedding settings."
        )


def snapshot_status() -> dict[str, Any]:
    path = Path.home() / ".context" / "mcp-codebase-snapshot.json"
    data = read_json(path) if path.exists() else {}
    item = data.get("codebases", {}).get(str(root()), {"status": "not_found"})
    return dict(item)
