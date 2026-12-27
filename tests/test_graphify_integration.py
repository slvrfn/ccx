import os
import subprocess
from pathlib import Path

import pytest

from ccx.runtime import graph_build


@pytest.mark.integration
@pytest.mark.skipif(
    os.environ.get("CCX_TEST_GRAPHIFY") != "1",
    reason="Set CCX_TEST_GRAPHIFY=1 and install pinned Graphify.",
)
def test_real_graph_extract_update_query(
    container_env: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("CCX_INDEX_TIMEOUT", "180")
    monkeypatch.setenv("GRAPHIFY_NO_TIPS", "1")
    source = container_env / "example.py"
    source.write_text("def helper():\n    return 42\n\ndef main():\n    return helper()\n")
    first = graph_build.build()
    graph = container_env / "artifacts/graph"
    assert first["nodes"] and (graph / "GRAPH_REPORT.md").exists()
    source.write_text(source.read_text() + "\ndef added():\n    return main()\n")
    updated = graph_build.build()
    assert updated["nodes"] > first["nodes"]
    assert graph_build.build(full=True)["nodes"] == updated["nodes"]
    query = subprocess.run(
        ["graphify", "query", "helper", "--graph", str(graph / "graph.json")],
        capture_output=True,
        text=True,
        timeout=30,
        check=True,
    )
    assert "helper" in query.stdout
