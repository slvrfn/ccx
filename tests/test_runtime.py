import asyncio
import io
import json
import math
import runpy
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any
from unittest.mock import Mock
from urllib.error import HTTPError, URLError

import pytest
from mcp.types import CallToolResult, TextContent

from ccx.context.graph.output import claim_output
from ccx.context.mcp_client import result_text
from ccx.errors import CcxError
from ccx.io import write_json
from ccx.process import Result, SubprocessRunner
from ccx.runtime import graph_build, mcp_server, state


@pytest.fixture
def runtime(container_env: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    use_vector(monkeypatch, [1.0, 0.0])
    return container_env


def use_vector(monkeypatch: pytest.MonkeyPatch, vector: list[float]) -> None:
    """Make the fake embedding endpoint return this vector for the probe."""
    monkeypatch.setattr(state, "probe_vector", lambda: vector)
    monkeypatch.setattr(mcp_server, "probe_vector", lambda: vector)


def record_index(vector: list[float] | None) -> Path:
    """Write embedding.json as an index build does. None omits the probe."""
    path = state.state_dir() / "embedding.json"
    extra = {} if vector is None else {"probe": vector}
    write_json(path, {**state.embedding_identity(), **extra})
    return path


def test_mcp_error_propagation() -> None:
    result = CallToolResult(content=[TextContent(type="text", text="bad")], isError=True)
    with pytest.raises(CcxError, match="bad"):
        result_text(result)


def test_runtime_path_fence(runtime: Path) -> None:
    state.validate_path(str(runtime))
    with pytest.raises(CcxError):
        state.validate_path("/etc")


def test_embedding_change_blocks_search(runtime: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    record_index([1.0, 0.0])
    monkeypatch.setenv("EMBEDDING_MODEL", "different")
    use_vector(monkeypatch, [0.0, 1.0])
    with pytest.raises(CcxError, match="changed from embedder to different.*reindex --full"):
        mcp_server.search_code(str(runtime), "question")


def test_graph_initial_code_only(runtime: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    mock = Mock(return_value=Result())
    monkeypatch.setattr(SubprocessRunner, "run", mock)
    graph_build.build()
    args = mock.call_args_list[0].args[0]
    assert "extract" in args and "--code-only" in args
    assert "--force" not in args  # A build is a full one only on request.
    assert str(runtime / "artifacts/graph") in args
    assert mock.call_args.kwargs["env"]["OPENAI_API_KEY"] == "inference-key"


# What graphify update adds for a Markdown file, and what semantic extraction adds.
PAGE = {"file_type": "document", "node_kind": "page"}
IDEA = {"file_type": "document"}


@pytest.mark.parametrize(
    ("full", "semantic", "node", "options"),
    [
        (False, False, PAGE, None),
        (True, False, PAGE, ["--force", "--code-only"]),
        (True, True, IDEA, ["--force", "--backend", "openai"]),
        # --force skips Graphify's cache, so every unchanged file would cost a model call.
        (False, True, IDEA, ["--backend", "openai"]),
        # The first semantic build after code-only ones must drop their document nodes.
        (False, True, PAGE, ["--force", "--backend", "openai"]),
    ],
)
def test_existing_graph_is_rebuilt_only_when_needed(
    runtime: Path,
    monkeypatch: pytest.MonkeyPatch,
    full: bool,
    semantic: bool,
    node: dict[str, str],
    options: list[str] | None,
) -> None:
    graph = runtime / "artifacts/graph"
    claim_output(graph)
    write_json(graph / "graph.json", {"nodes": [{"file_type": "code"}, node]})
    monkeypatch.setenv("CCX_GRAPH_SEMANTIC", str(semantic).lower())
    mock = Mock(return_value=Result())
    monkeypatch.setattr(SubprocessRunner, "run", mock)
    graph_build.build(full=full)
    commands = [call.args[0] for call in mock.call_args_list]
    if options is None:
        # update accepts no --out, and writes the report itself.
        assert commands == [["graphify", "update", str(runtime)]]
        return
    extract = ["graphify", "extract", str(runtime), "--out", str(graph), "--allow-dedup-shrink"]
    assert commands[0] == [*extract, *options]
    report = ["graphify", "cluster-only", str(runtime), "--graph", str(graph / "graph.json")]
    assert commands[1:] == [[*report, "--no-label"]]


def test_graph_commands_refuse_a_folder_of_the_user(
    runtime: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = runtime / "artifacts/graph/module.py"
    source.parent.mkdir(parents=True)
    source.write_text("important")
    run = Mock()
    monkeypatch.setattr(SubprocessRunner, "run", run)
    with pytest.raises(CcxError, match="unmanaged"):
        graph_build.build(full=True)
    with pytest.raises(CcxError, match="unmanaged"):
        runpy.run_module("ccx.runtime.clear_graph", run_name="__main__")
    run.assert_not_called()
    assert source.read_text() == "important"


def test_clear_graph_deletes_only_the_graph(runtime: Path) -> None:
    claim_output(runtime / "artifacts/graph")
    (runtime / "artifacts/other.py").write_text("important")
    for _ in range(2):  # Nothing is left the second time.
        runpy.run_module("ccx.runtime.clear_graph", run_name="__main__")
        assert [p.name for p in (runtime / "artifacts").iterdir()] == ["other.py"]


def test_graph_semantic_uses_inference(runtime: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CCX_GRAPH_SEMANTIC", "true")
    mock = Mock(return_value=Result())
    monkeypatch.setattr(SubprocessRunner, "run", mock)
    graph_build.build()
    assert mock.call_args_list[0].args[0][-2:] == ["--backend", "openai"]
    assert "--code-only" not in mock.call_args_list[0].args[0]
    assert mock.call_args.kwargs["env"]["OPENAI_BASE_URL"] == "http://inference/v1"
    # Streaming: graphify output is forwarded to the host console while captured.
    assert mock.call_args.kwargs["stream"] is True


def test_index_first_build_and_identity(runtime: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    mock = Mock(return_value="done")
    monkeypatch.setattr(mcp_server, "run_upstream", mock)
    assert mcp_server.index_codebase(str(runtime)) == "done"
    assert mock.call_args.kwargs["wait"]
    # Secrets and ccx's own output must never reach the embedding endpoint.
    assert set(mock.call_args.args[1]["ignorePatterns"]) >= {
        ".env",
        ".env.*",
        "*.pem",
        "*.key",
        ".opencode/**",
        "artifacts/graph/**",
    }
    assert json.loads((state.state_dir() / "embedding.json").read_text())["probe"] == [1.0, 0.0]


def test_index_without_a_graph_directory(runtime: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    mock = Mock(return_value="done")
    monkeypatch.setattr(mcp_server, "run_upstream", mock)
    monkeypatch.delenv("CCX_GRAPH_OUT")
    mcp_server.index_codebase(str(runtime))
    patterns = mock.call_args.args[1]["ignorePatterns"]
    assert ".env" in patterns and not any("graph" in pattern for pattern in patterns)


def test_incremental_uses_one_shot_node(runtime: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(mcp_server, "snapshot_status", lambda: {"status": "indexed"})
    mock = Mock(return_value=Result('{"added":1}'))
    monkeypatch.setattr(SubprocessRunner, "run", mock)
    assert "added" in mcp_server.index_codebase(str(runtime))
    assert "incremental.mjs" in mock.call_args.args[0][-1]


def test_import_forces_first_refresh(runtime: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    write_json(state.state_dir() / "imported.json", {})
    monkeypatch.setattr(mcp_server, "snapshot_status", lambda: {"status": "indexed"})
    mock = Mock(return_value="rebuilt")
    monkeypatch.setattr(mcp_server, "run_upstream", mock)
    assert mcp_server.index_codebase(str(runtime)) == "rebuilt"
    assert mock.call_args.args[1]["force"]
    assert not (state.state_dir() / "imported.json").exists()


@pytest.mark.parametrize("status", ["failed", "indexfailed", "sync_failed"])
def test_failed_increment_requires_explicit_full(
    runtime: Path, monkeypatch: pytest.MonkeyPatch, status: str
) -> None:
    monkeypatch.setattr(mcp_server, "snapshot_status", lambda: {"status": status})
    with pytest.raises(CcxError, match="--full"):
        mcp_server.index_codebase(str(runtime))


def test_search_limit_clamped(runtime: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    mock = Mock(return_value="found")
    monkeypatch.setattr(mcp_server, "run_upstream", mock)
    mcp_server.search_code(str(runtime), "question", limit=1000)
    assert mock.call_args.args[1]["limit"] == 50


def test_clear_index_forgets_the_embedding(runtime: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    path = record_index([1.0, 0.0])
    monkeypatch.setattr(mcp_server, "run_upstream", Mock(side_effect=CcxError("failed")))
    with pytest.raises(CcxError, match="failed"):
        mcp_server.clear_index(str(runtime))
    assert path.exists()
    upstream = Mock(return_value="cleared")
    monkeypatch.setattr(mcp_server, "run_upstream", upstream)
    assert mcp_server.clear_index(str(runtime)) == "cleared"
    upstream.assert_called_once_with("clear_index", {"path": str(runtime)})
    assert not path.exists()


def test_status_reports_snapshot(runtime: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(mcp_server, "run_upstream", lambda *args, **kwargs: "upstream text")
    assert json.loads(mcp_server.get_indexing_status(str(runtime)))["status"] == "not_found"


def test_mcp_waits_for_actual_background_task(
    runtime: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[str] = []

    class Client:
        async def call_tool(self, *args: Any, **kwargs: Any) -> CallToolResult:
            calls.append(args[0])
            text = (
                json.dumps({"status": "indexed", "totalChunks": 4})
                if (args[0] == "ccx_wait_index")
                else "started"
            )
            return CallToolResult(content=[TextContent(type="text", text=text)])

    @asynccontextmanager
    async def fake_session(*args: Any, **kwargs: Any) -> Any:
        yield Client()

    monkeypatch.setattr(mcp_server, "session", fake_session)
    # Even a permanently nonterminal disk snapshot cannot keep the client waiting.
    monkeypatch.setattr(mcp_server, "snapshot_status", lambda: {"status": "indexing"})
    result = asyncio.run(mcp_server.upstream("index_codebase", {"path": str(runtime)}, wait=True))
    assert json.loads(result)["totalChunks"] == 4
    assert calls == ["index_codebase", "ccx_wait_index", "ccx_verify_index"]


@pytest.mark.parametrize(
    "status",
    [
        {"status": "indexed", "totalChunks": 0},
        {"status": "indexing", "indexingPercentage": 100},
    ],
)
def test_completed_task_cannot_leave_nonterminal_client_wait(
    runtime: Path,
    monkeypatch: pytest.MonkeyPatch,
    status: dict[str, Any],
) -> None:
    class Client:
        async def call_tool(self, name: str, *args: Any, **kwargs: Any) -> CallToolResult:
            value = json.dumps(status) if name == "ccx_wait_index" else "started"
            return CallToolResult(content=[TextContent(type="text", text=value)])

    @asynccontextmanager
    async def fake_session(*args: Any, **kwargs: Any) -> Any:
        yield Client()

    monkeypatch.setattr(mcp_server, "session", fake_session)
    with pytest.raises(CcxError, match="nonempty"):
        asyncio.run(mcp_server.upstream("index_codebase", {"path": str(runtime)}, wait=True))


def test_background_task_failure_is_propagated(
    runtime: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    class Client:
        async def call_tool(self, name: str, *args: Any, **kwargs: Any) -> CallToolResult:
            failed = name == "ccx_wait_index"
            return CallToolResult(
                content=[TextContent(type="text", text="zero chunks" if failed else "started")],
                isError=failed,
            )

    @asynccontextmanager
    async def fake_session(*args: Any, **kwargs: Any) -> Any:
        yield Client()

    monkeypatch.setattr(mcp_server, "session", fake_session)
    with pytest.raises(CcxError, match="zero chunks"):
        asyncio.run(mcp_server.upstream("index_codebase", {"path": str(runtime)}, wait=True))


def test_subprocess_runner_captures_and_reports_failure() -> None:
    runner = SubprocessRunner()
    assert runner.run(["printf", "hello"]).stdout == "hello"
    with pytest.raises(CcxError, match="Executable not found"):
        runner.run(["ccx-impossible-executable-name"])
    with pytest.raises(CcxError, match="exit 1"):
        runner.run(["false"])


def test_subprocess_runner_stream_success() -> None:
    result = SubprocessRunner().run(
        ["python", "-c", "print('line1'); print('line2')"], stream=True, timeout=30
    )
    assert result.returncode == 0
    assert "line1" in result.stdout and "line2" in result.stdout


def test_subprocess_runner_stream_failure_records_output() -> None:
    with pytest.raises(CcxError, match="boom-error"):
        SubprocessRunner().run(
            ["python", "-c", "import sys; sys.stderr.write('boom-error'); sys.exit(3)"],
            stream=True,
            timeout=30,
        )


def test_subprocess_runner_stream_timeout_kills_child() -> None:
    with pytest.raises(CcxError, match="timed out after 1s"):
        SubprocessRunner().run(
            ["python", "-c", "import time; time.sleep(30)"], stream=True, timeout=1
        )


def test_same_model_under_a_new_name_is_compatible(
    runtime: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    record_index([1.0, 0.0])
    monkeypatch.setenv("EMBEDDING_MODEL", "renamed")
    assert state.embedding_change() is None


def test_different_vectors_under_the_same_name_block_search_and_refresh(
    runtime: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    record_index([1.0, 0.0])
    use_vector(monkeypatch, [0.0, 1.0])
    upstream = Mock()
    monkeypatch.setattr(mcp_server, "run_upstream", upstream)
    monkeypatch.setattr(SubprocessRunner, "run", upstream)
    monkeypatch.setattr(mcp_server, "snapshot_status", lambda: {"status": "indexed"})
    with pytest.raises(CcxError, match="different vectors"):
        mcp_server.search_code(str(runtime), "question")
    with pytest.raises(CcxError, match="different vectors"):
        mcp_server.index_codebase(str(runtime))
    upstream.assert_not_called()


def test_dimension_change_is_reported(runtime: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    record_index([1.0, 0.0])
    use_vector(monkeypatch, [1.0, 0.0, 0.0])
    assert "3 dimensions" in str(state.embedding_change())


@pytest.mark.parametrize(
    "cosine,same", [(1.0, True), (0.995, True), (0.985, False), (0.0, False), (-1.0, False)]
)
def test_similarity_threshold(runtime: Path, cosine: float, same: bool) -> None:
    # Different lengths of the second vector must not matter, only its direction.
    other = [5 * cosine, 5 * math.sqrt(1 - cosine**2)]
    assert state.same_embedding([1.0, 0.0], other) is same


@pytest.mark.parametrize("vector", [[0.0, 0.0], [math.nan, 1.0], [math.inf, 1.0]])
def test_unusable_vectors_never_match(runtime: Path, vector: list[float]) -> None:
    assert not state.same_embedding(vector, vector)


def test_similarity_threshold_is_configurable(
    runtime: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    record_index([1.0, 0.0])
    use_vector(monkeypatch, [0.98, math.sqrt(1 - 0.98**2)])
    # The message has the measured value, so the user can choose a setting.
    assert "similarity 0.980000, SAME_EMBEDDING_COSINE is 0.99" in str(state.embedding_change())
    monkeypatch.setenv("SAME_EMBEDDING_COSINE", "0.97")
    assert state.embedding_change() is None


def test_index_without_a_probe_needs_a_full_rebuild(
    runtime: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = record_index(None)
    upstream = Mock(return_value="done")
    monkeypatch.setattr(mcp_server, "run_upstream", upstream)
    monkeypatch.setattr(SubprocessRunner, "run", upstream)
    monkeypatch.setattr(mcp_server, "snapshot_status", lambda: {"status": "indexed"})
    with pytest.raises(CcxError, match="no valid embedding probe.*reindex --full"):
        mcp_server.search_code(str(runtime), "question")
    with pytest.raises(CcxError, match="no valid embedding probe.*reindex --full"):
        mcp_server.index_codebase(str(runtime))
    upstream.assert_not_called()
    mcp_server.index_codebase(str(runtime), force=True)
    assert json.loads(path.read_text())["probe"] == [1.0, 0.0]
    assert mcp_server.search_code(str(runtime), "question") == "done"


def test_incremental_refresh_keeps_the_first_probe(
    runtime: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = record_index([1.0, 0.0])
    use_vector(monkeypatch, [1.0, 0.05])
    monkeypatch.setattr(mcp_server, "snapshot_status", lambda: {"status": "indexed"})
    monkeypatch.setattr(SubprocessRunner, "run", Mock(return_value=Result("{}")))
    mcp_server.index_codebase(str(runtime))
    assert json.loads(path.read_text())["probe"] == [1.0, 0.0]


def test_full_rebuild_replaces_the_probe_only_on_success(
    runtime: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = record_index([1.0, 0.0])
    use_vector(monkeypatch, [0.0, 1.0])
    monkeypatch.setattr(mcp_server, "run_upstream", Mock(side_effect=CcxError("failed")))
    with pytest.raises(CcxError, match="failed"):
        mcp_server.index_codebase(str(runtime), force=True)
    assert json.loads(path.read_text())["probe"] == [1.0, 0.0]
    monkeypatch.setattr(mcp_server, "run_upstream", Mock(return_value="done"))
    mcp_server.index_codebase(str(runtime), force=True)
    assert json.loads(path.read_text())["probe"] == [0.0, 1.0]
    assert state.embedding_change() is None


def test_status_makes_no_probe_and_omits_the_vector(
    runtime: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    record_index([1.0, 0.0])
    probe = Mock()
    monkeypatch.setattr(state, "probe_vector", probe)
    monkeypatch.setattr(mcp_server, "probe_vector", probe)
    monkeypatch.setattr(mcp_server, "run_upstream", lambda *args, **kwargs: "upstream text")
    assert "probe" not in json.loads(mcp_server.get_indexing_status(str(runtime)))["embedding"]
    probe.assert_not_called()


REAL_PROBE = state.probe_vector


def test_probe_reads_the_endpoint(runtime: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    body = io.BytesIO(b'{"data": [{"embedding": [1, 0.5]}]}')
    urlopen = Mock(return_value=body)
    monkeypatch.setattr(state, "urlopen", urlopen)
    assert REAL_PROBE() == [1.0, 0.5]
    request = urlopen.call_args.args[0]
    assert request.full_url == "http://embedding/v1/embeddings"
    assert json.loads(request.data)["model"] == "embedder"


@pytest.mark.parametrize(
    "outcome,message",
    [
        (URLError("refused"), "Cannot reach"),
        (TimeoutError("timed out"), "Cannot reach"),
        (HTTPError("http://x", 404, "missing", None, None), "HTTP 404"),  # type: ignore[arg-type]
        (b"not json", "unexpected response"),
        (b'{"data": []}', "unexpected response"),
        (b'{"data": [{"embedding": []}]}', "empty vector"),
    ],
)
def test_endpoint_failure_is_not_reported_as_a_change(
    runtime: Path, monkeypatch: pytest.MonkeyPatch, outcome: Exception | bytes, message: str
) -> None:
    record_index([1.0, 0.0])
    if isinstance(outcome, bytes):
        monkeypatch.setattr(state, "urlopen", Mock(return_value=io.BytesIO(outcome)))
    else:
        monkeypatch.setattr(state, "urlopen", Mock(side_effect=outcome))
    monkeypatch.setattr(state, "probe_vector", REAL_PROBE)
    with pytest.raises(CcxError, match=message) as caught:
        state.validate_embedding()
    assert "changed" not in str(caught.value)


@pytest.mark.parametrize("vector,changed", [([1.0, 0.0], False), ([0.0, 1.0], True)])
def test_embedding_check_prints_json(
    runtime: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    vector: list[float],
    changed: bool,
) -> None:
    record_index([1.0, 0.0])
    use_vector(monkeypatch, vector)
    runpy.run_module("ccx.runtime.embedding_check", run_name="__main__")
    assert (json.loads(capsys.readouterr().out)["change"] is not None) is changed
