"""Import success/rollback logic without a Milvus service; live RPC tested separately."""

import json
import sys
from pathlib import Path
from types import ModuleType
from typing import Any
from unittest.mock import MagicMock, Mock

import pytest

from ccx.errors import CcxError
from ccx.io import write_json
from ccx.process import Result
from ccx.runtime import transfer
from ccx.transfer import Transfers, create_bundle, extract_bundle


@pytest.fixture
def import_case(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    staging = tmp_path / "source"
    write_json(
        staging / "vectors/schema.json",
        {
            "description": "codebasePath:/old/path",
            "fields": [{"name": "vector", "params": {"dim": 8}}],
        },
    )
    (staging / "vectors/rows.jsonl").write_text(
        json.dumps(
            {
                "id": "one",
                "content": "literal /old/path must stay",
                "metadata": '{"path":"/old/path/code.py"}',
                "vector": [0.1] * 8,
            }
        )
        + "\n"
    )
    write_json(staging / "graph/graph.json", {"nodes": [{"file": "/old/path/code.py"}]})
    bundle = tmp_path / "bundle.zip"
    metadata = {
        "source_mount": "/old/path",
        "row_count": 1,
        "embedding": {"model": "embedder"},
        "claude_context_version": "0.1.15",
    }
    create_bundle(staging, bundle, metadata)
    root = tmp_path / "repo"
    root.mkdir()
    for key, value in {
        "HOME": str(tmp_path / "home"),
        "CCX_PROJECT_PATH": str(root),
        "CCX_GRAPH_OUT": "graph",
        "CCX_CONTEXT_VERSION": "0.1.15",
        "OPENAI_BASE_URL": "http://embedding/v1",
        "OPENAI_API_KEY": "test",
        "EMBEDDING_MODEL": "embedder",
        "SAME_EMBEDDING_COSINE": "0.99",
        "EMBEDDING_PROVIDER": "OpenAI",
    }.items():
        monkeypatch.setenv(key, value)
    collection = Mock()
    collection.num_entities = 1
    fake = ModuleType("pymilvus")
    fake.Collection = Mock(return_value=collection)
    fake.CollectionSchema = Mock()
    fake.CollectionSchema.construct_from_dict.side_effect = lambda value: value
    fake.utility = Mock()
    fake.utility.has_collection.return_value = False
    monkeypatch.setitem(sys.modules, "pymilvus", fake)
    monkeypatch.setattr(transfer, "connect", lambda: None)
    monkeypatch.setattr(transfer, "probe_vector", lambda: [0.1] * 8)
    return {
        "bundle": bundle,
        "root": root,
        "fake": fake,
        "collection": collection,
        "staging": staging,
        "metadata": metadata,
    }


def test_import_promotes_verified_collection_and_remaps_paths(import_case: dict[str, Any]) -> None:
    transfer.restore(import_case["bundle"])
    fake = import_case["fake"]
    # Direct import into the target: RenameCollection needs a cluster-level privilege.
    fake.utility.rename_collection.assert_not_called()
    assert fake.Collection.call_args.args[0] == transfer.collection_name(str(import_case["root"]))
    schema = fake.CollectionSchema.construct_from_dict.call_args.args[0]
    assert schema["description"] == f"codebasePath:{import_case['root']}"
    # Graph artifacts are remapped, but code chunks are not.
    assert str(import_case["root"]) in (import_case["root"] / "graph/graph.json").read_text()
    row = import_case["collection"].insert.call_args.args[0][0]
    assert row["content"] == "literal /old/path must stay"
    assert str(import_case["root"]) in row["metadata"]
    assert (import_case["root"] / "graph/.ccx-generated.json").exists()


def test_import_dimension_mismatch_has_no_writes(
    import_case: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(transfer, "probe_vector", lambda: [0.1] * 32)
    with pytest.raises(CcxError, match="dimension"):
        transfer.restore(import_case["bundle"])
    import_case["fake"].Collection.assert_not_called()


def test_import_refuses_existing_collection(import_case: dict[str, Any]) -> None:
    import_case["fake"].utility.has_collection.return_value = True
    with pytest.raises(CcxError, match="exists"):
        transfer.restore(import_case["bundle"])
    import_case["fake"].Collection.assert_not_called()


def test_import_rolls_back_graph_and_collection(
    import_case: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    fake = import_case["fake"]
    fake.utility.has_collection.side_effect = [False, True]

    def fail() -> None:
        raise RuntimeError("state write failed")

    monkeypatch.setattr(transfer, "embedding_identity", fail)
    with pytest.raises(RuntimeError, match="state write failed"):
        transfer.restore(import_case["bundle"])
    fake.utility.drop_collection.assert_called_once()
    assert not (import_case["root"] / "graph").exists()


def test_import_count_mismatch_drops_target(import_case: dict[str, Any]) -> None:
    import_case["collection"].num_entities = 0
    import_case["fake"].utility.has_collection.side_effect = [False, True]
    with pytest.raises(CcxError, match="row count mismatch"):
        transfer.restore(import_case["bundle"])
    import_case["fake"].utility.drop_collection.assert_called_once()


def bundle_with(case: dict[str, Any], **embedding: Any) -> Path:
    path = case["bundle"].with_name("probe.zip")
    create_bundle(case["staging"], path, {**case["metadata"], "embedding": embedding})
    return path


def test_import_accepts_matching_probe_and_keeps_it(
    import_case: dict[str, Any], capsys: pytest.CaptureFixture[str]
) -> None:
    # The vectors decide, so another name for the same model is fine.
    transfer.restore(bundle_with(import_case, model="other-name", probe=[0.2] * 8))
    saved = json.loads((transfer.state_dir() / "embedding.json").read_text())
    assert saved["probe"] == [0.2] * 8
    assert saved["model"] == "embedder"
    assert capsys.readouterr().out == ""


@pytest.mark.parametrize("probe,message", [([1.0] + [0.0] * 7, "mismatch"), (["x"], "Invalid")])
def test_import_refuses_bad_probe_before_writing(
    import_case: dict[str, Any], probe: list[Any], message: str
) -> None:
    with pytest.raises(CcxError, match=message):
        transfer.restore(bundle_with(import_case, model="embedder", probe=probe))
    import_case["fake"].Collection.assert_not_called()
    assert not (import_case["root"] / "graph").exists()


def test_import_without_probe_warns_and_checks_the_name(
    import_case: dict[str, Any], capsys: pytest.CaptureFixture[str]
) -> None:
    with pytest.raises(CcxError, match="model mismatch"):
        transfer.restore(bundle_with(import_case, model="other-name"))
    transfer.restore(import_case["bundle"])
    assert "Warning" in capsys.readouterr().out
    saved = json.loads((transfer.state_dir() / "embedding.json").read_text())
    assert saved["probe"] == [0.1] * 8


def test_export_includes_the_recorded_probe(
    import_case: dict[str, Any], monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("CCX_GRAPH_VERSION", "0.9.83")
    write_json(transfer.state_dir() / "embedding.json", {"model": "embedder", "probe": [0.5, 0.5]})
    import_case["fake"].utility.has_collection.return_value = True
    source = MagicMock()
    source.schema.to_dict.return_value = {"fields": []}
    source.query_iterator.return_value.next.return_value = []
    import_case["fake"].Collection.return_value = source
    transfer.export(tmp_path / "out.zip")
    manifest = extract_bundle(tmp_path / "out.zip", tmp_path / "extracted")
    assert manifest["embedding"]["probe"] == [0.5, 0.5]


def test_host_import_returns_container_warnings(import_case: dict[str, Any]) -> None:
    docker = Mock()
    docker.exec.return_value = Result(stdout="Warning: no probe\n")
    assert Transfers(docker).restore(Mock(container="c"), import_case["bundle"]) == (
        "Warning: no probe"
    )
