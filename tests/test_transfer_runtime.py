"""Import success/rollback logic without a Milvus service; live RPC tested separately."""

import json
import sys
from pathlib import Path
from types import ModuleType
from typing import Any
from unittest.mock import MagicMock, Mock

import pytest

from ccx.config import Settings
from ccx.containers.docker import Docker
from ccx.context.graph.output import claim_output
from ccx.context.transfer import Transfers, create_bundle, extract_bundle
from ccx.errors import CcxError
from ccx.io import write_json
from ccx.process import Result
from ccx.project import Project
from ccx.runtime import transfer
from tests.conftest import FakeRunner, write_bundle


@pytest.fixture
def import_case(
    container_env: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> dict[str, Any]:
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
        "embedding": {"model": "embedder", "probe": [0.1] * 8},
        "claude_context_version": "0.1.15",
    }
    create_bundle(staging, bundle, metadata)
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
        "root": container_env,
        "fake": fake,
        "collection": collection,
        "staging": staging,
        "metadata": metadata,
    }


# The default folder is directly in the repository, so its parent exists already.
@pytest.mark.parametrize("folder", ["graphify-out", "artifacts/graph"])
def test_import_promotes_verified_collection_and_remaps_paths(
    import_case: dict[str, Any], monkeypatch: pytest.MonkeyPatch, folder: str
) -> None:
    monkeypatch.setenv("CCX_GRAPH_OUT", folder)
    transfer.restore(import_case["bundle"])
    fake = import_case["fake"]
    # Direct import into the target: RenameCollection needs a cluster-level privilege.
    fake.utility.rename_collection.assert_not_called()
    assert fake.Collection.call_args.args[0] == transfer.collection_name(str(import_case["root"]))
    schema = fake.CollectionSchema.construct_from_dict.call_args.args[0]
    assert schema["description"] == f"codebasePath:{import_case['root']}"
    # Graph artifacts are remapped, but code chunks are not.
    graph = import_case["root"] / folder
    assert str(import_case["root"]) in (graph / "graph.json").read_text()
    row = import_case["collection"].insert.call_args.args[0][0]
    assert row["content"] == "literal /old/path must stay"
    assert str(import_case["root"]) in row["metadata"]
    assert (graph / ".ccx-generated.json").exists()


def test_a_bundled_graph_is_skipped_without_graphify(
    import_case: dict[str, Any], monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    kept = import_case["root"] / "artifacts/graph"  # From before graphify was removed.
    kept.mkdir(parents=True)
    for name in ("CCX_GRAPH_ENABLED", "CCX_GRAPH_VERSION"):
        monkeypatch.delenv(name)
    transfer.restore(import_case["bundle"])
    import_case["collection"].insert.assert_called_once()
    assert list(kept.iterdir()) == [] and "Skipped the bundle's graph" in capsys.readouterr().out


def test_import_dimension_mismatch_has_no_writes(import_case: dict[str, Any]) -> None:
    fields = [{"name": "vector", "params": {"dim": 32}}]
    write_json(import_case["staging"] / "vectors/schema.json", {"fields": fields})
    with pytest.raises(CcxError, match="dimension mismatch"):
        transfer.restore(bundle_with(import_case, model="embedder", probe=[0.1] * 8))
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
    assert not (import_case["root"] / "artifacts/graph").exists()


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


def test_import_accepts_matching_probe_and_keeps_it(import_case: dict[str, Any]) -> None:
    # The vectors decide, so another name for the same model is fine.
    transfer.restore(bundle_with(import_case, model="other-name", probe=[0.2] * 8))
    saved = json.loads((transfer.state_dir() / "embedding.json").read_text())
    assert saved["probe"] == [0.2] * 8
    assert saved["model"] == "embedder"


@pytest.mark.parametrize(
    "probe,message",
    [([1.0] + [0.0] * 7, "mismatch"), (["x"], "no valid"), (None, "no valid"), ([], "mismatch")],
)
def test_import_refuses_bad_probe_before_writing(
    import_case: dict[str, Any], probe: list[Any] | None, message: str
) -> None:
    with pytest.raises(CcxError, match=message):
        transfer.restore(bundle_with(import_case, model="embedder", probe=probe))
    import_case["fake"].Collection.assert_not_called()
    assert not (import_case["root"] / "artifacts/graph").exists()


def test_export_includes_the_recorded_probe(
    import_case: dict[str, Any], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("CCX_INDEX_TIMEOUT")  # The lock has its own default.
    write_json(transfer.state_dir() / "embedding.json", {"model": "embedder", "probe": [0.5, 0.5]})
    import_case["fake"].utility.has_collection.return_value = True
    source = MagicMock()
    source.schema.to_dict.return_value = {"fields": []}
    source.query_iterator.return_value.next.return_value = []
    import_case["fake"].Collection.return_value = source
    # A bundle without a probe could never be imported, so no export creates one.
    record = transfer.state_dir() / "embedding.json"
    for content in (None, {"model": "embedder"}):
        record.unlink() if content is None else write_json(record, content)
        with pytest.raises(CcxError, match="no valid embedding probe.*reindex --full"):
            transfer.export(tmp_path / "out.zip")
        assert not (tmp_path / "out.zip").exists()
    write_json(record, {"model": "embedder", "probe": [0.5, 0.5]})
    transfer.export(tmp_path / "out.zip")
    manifest = extract_bundle(tmp_path / "out.zip", tmp_path / "extracted")
    assert manifest["embedding"]["probe"] == [0.5, 0.5]
    root = str(import_case["root"])
    # What import reads, and what tells a user where a bundle came from.
    assert manifest["source_mount"] == root and manifest["row_count"] == 0
    assert manifest["collection"] == transfer.collection_name(root)
    assert manifest["claude_context_version"] == "0.1.15"
    assert manifest["graphify_version"] == "0.9.83" and manifest["created_at"]

    graph = import_case["root"] / "artifacts/graph"
    claim_output(graph)
    (graph / "graph.json").write_text("{}")
    transfer.export(tmp_path / "with.zip")
    monkeypatch.delenv("CCX_GRAPH_ENABLED")
    transfer.export(tmp_path / "without.zip")
    for name, included in (("with", True), ("without", False)):
        extract_bundle(tmp_path / f"{name}.zip", tmp_path / name)
        assert (tmp_path / name / "graph/graph.json").exists() is included


class TransferRunner(FakeRunner):
    """Fails on commands that contain a given word."""

    def __init__(self, fail: str = "") -> None:
        super().__init__()
        self.fail = fail

    def run(self, args: Any, **kwargs: Any) -> Result:
        result = super().run(args, **kwargs)
        if self.fail and self.fail in args:
            raise CcxError("container failed")
        return result


@pytest.mark.parametrize("fail", ["", "ccx.runtime.transfer", "cp"])
def test_host_export(settings: Settings, project: Project, tmp_path: Path, fail: str) -> None:
    runner = TransferRunner(fail)
    transfers = Transfers(Docker(settings, runner))
    destination = tmp_path / "new/out.zip"
    if fail:
        with pytest.raises(CcxError, match="container failed"):
            transfers.export(project, destination)
        assert not destination.exists()
    else:
        transfers.export(project, destination)
        assert destination.read_text() == "bundle"
        assert destination.stat().st_mode & 0o777 == 0o600
    assert [p for p in destination.parent.iterdir() if p != destination] == []
    remote = runner.calls[0][-1]
    assert runner.calls[0][-3:] == ["ccx.runtime.transfer", "export", remote]
    assert runner.calls[-1][-3:] == ["rm", "-f", remote]


def test_host_export_never_overwrites(settings: Settings, project: Project, tmp_path: Path) -> None:
    runner = TransferRunner()
    destination = tmp_path / "out.zip"
    destination.write_text("older export")
    with pytest.raises(CcxError, match="exists"):
        Transfers(Docker(settings, runner)).export(project, destination)
    assert destination.read_text() == "older export" and runner.calls == []


@pytest.mark.parametrize("fail", ["ccx.runtime.transfer", "cp"])
def test_host_import_cleans_up_after_a_failure(
    settings: Settings, project: Project, tmp_path: Path, fail: str
) -> None:
    runner = TransferRunner(fail)
    with pytest.raises(CcxError, match="container failed"):
        Transfers(Docker(settings, runner)).restore(project, write_bundle(tmp_path))
    remote = runner.calls[0][-1].partition(":")[2]
    assert runner.calls[-1][-3:] == ["rm", "-f", remote]


def test_host_import_checks_the_bundle_first(
    settings: Settings, project: Project, tmp_path: Path
) -> None:
    runner = TransferRunner()
    (tmp_path / "bad.zip").write_text("not a bundle")
    with pytest.raises(CcxError, match="Invalid bundle"):
        Transfers(Docker(settings, runner)).restore(project, tmp_path / "bad.zip")
    assert runner.calls == []
