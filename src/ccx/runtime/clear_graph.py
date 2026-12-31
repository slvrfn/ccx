"""Explicitly confirmed graph deletion; never reached through auto-allowed MCP tools."""

import os

from ccx.context.graph.output import delete_output
from ccx.io import safe_child
from ccx.runtime.state import lock, root

if __name__ == "__main__":
    with lock():
        delete_output(safe_child(root(), os.environ["CCX_GRAPH_OUT"]))
