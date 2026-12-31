"""Single graph writer, honors configurable output and code-only operation."""

import argparse
import os
from pathlib import Path

from ccx.context.graph.output import claim_output
from ccx.context.graph.status import graph_status
from ccx.io import read_json, safe_child
from ccx.process import SubprocessRunner
from ccx.runtime.state import lock, root


def has_code_only_documents(graph: Path) -> bool:
    """Whether graphify update added a node per Markdown page. extract never removes these."""
    nodes = read_json(graph).get("nodes", [])
    return any(node.get("node_kind") == "page" for node in nodes)


def build(full: bool = False) -> dict[str, object]:
    directory = safe_child(root(), os.environ["CCX_GRAPH_OUT"])
    semantic = os.environ.get("CCX_GRAPH_SEMANTIC", "false") == "true"
    with lock():
        claim_output(directory)
        # extract's cache gate provides incremental semantic extraction. update is
        # code-only in Graphify 0.9.83 and does not accept --out; GRAPHIFY_OUT does.
        graph = directory / "graph.json"
        if full or semantic or not graph.exists():
            args = [
                "graphify",
                "extract",
                str(root()),
                "--out",
                str(directory),
                "--allow-dedup-shrink",
            ]
            # --force ignores Graphify's cache and existing graph, so it costs model calls.
            if full or (semantic and graph.exists() and has_code_only_documents(graph)):
                args.append("--force")
            args += ["--backend", "openai"] if semantic else ["--code-only"]
        else:
            args = ["graphify", "update", str(root())]
        env = dict(os.environ)
        env["GRAPHIFY_OUT"] = str(directory)
        env["OPENAI_BASE_URL"] = os.environ["CCX_INFERENCE_BASE_URL"]
        env["OPENAI_API_KEY"] = os.environ["CCX_INFERENCE_API_KEY"]
        env["GRAPHIFY_OPENAI_MODEL"] = os.environ["CCX_INFERENCE_MODEL"]
        # Semantic mode explicitly opts into a configured endpoint; code-only uses no LLM.
        # stream=True forwards graphify's progress to the host console live while
        # capturing it, so a failure still records a reason.
        SubprocessRunner().run(
            args, env=env, stream=True, timeout=float(os.environ["CCX_INDEX_TIMEOUT"])
        )
        if "extract" in args:
            # extract writes graph/manifest/cache only; generate report and HTML explicitly.
            SubprocessRunner().run(
                [
                    "graphify",
                    "cluster-only",
                    str(root()),
                    "--graph",
                    str(graph),
                    "--no-label",
                ],
                env=env,
                stream=True,
                timeout=float(os.environ["CCX_INDEX_TIMEOUT"]),
            )
        return graph_status(directory)


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--full", action="store_true")
    build(parser.parse_args().full)
