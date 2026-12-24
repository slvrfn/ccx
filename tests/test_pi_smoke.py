"""Real pinned Pi, local inference and MCP fixtures. Put pi on PATH to enable."""

import json
import os
import shutil
import subprocess
import sys
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Thread
from typing import Any

import pytest

from ccx import policy
from ccx.agents import WEB_SEARCH_HOST, Pi
from ccx.config import Settings, asset_root
from ccx.generated import write_project_files
from ccx.io import write_json
from ccx.project import Project
from ccx.semantic import ClaudeContext


@pytest.mark.skipif(not shutil.which("pi"), reason="Pi CLI not installed")
def test_pi_parent_child_web_round_trip(
    tmp_path: Path, settings: Settings, project: Project
) -> None:
    calls: list[set[str]] = []

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self) -> None:  # noqa: N802
            request = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            names = {t["function"]["name"] for t in request["tools"]}
            calls.append(names)
            parent = "subagent" in names
            delta: dict[str, Any]
            if request["messages"][-1]["role"] == "tool":
                text = request["messages"][-1]["content"]
                delta = {"content": "observed: " + str(text)}
                reason = "stop"
            else:
                name, args = (
                    ("subagent", {"task": "look up fixture"})
                    if parent
                    else ("mcp__web__web_search_exa", {"query": "ccx-test"})
                )
                delta = {
                    "tool_calls": [
                        {
                            "index": 0,
                            "id": "call1",
                            "type": "function",
                            "function": {"name": name, "arguments": json.dumps(args)},
                        }
                    ]
                }
                reason = "tool_calls"
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.end_headers()
            for chunk, end in [({"role": "assistant", **delta}, None), ({}, reason)]:
                payload = {
                    "id": "response",
                    "object": "chat.completion.chunk",
                    "model": "fixture",
                    "choices": [{"index": 0, "delta": chunk, "finish_reason": end}],
                }
                self.wfile.write(f"data: {json.dumps(payload)}\n\n".encode())
            self.wfile.write(b"data: [DONE]\n\n")

    runtime = asset_root().parent / "runtime"
    project = Project(project.path, project.slug, False)
    # Enable registration only for this disposable project. Replace the URL
    # with the local stdio fixture before launching either Pi process.
    overlay = settings.home / "projects" / project.slug / "policy.yaml"
    overlay.parent.mkdir(parents=True)
    overlay.write_text(f"version: 1\nhttp_hosts:\n  - host: {WEB_SEARCH_HOST}\n")
    settings.values["INFERENCE_MODEL"] = "fixture"
    write_project_files(
        settings,
        project,
        tmp_path,
        ClaudeContext(settings).mcp_config(project),
        {},
        Pi(),
        policy.load(settings, project.slug),
    )
    config = tmp_path / "agent" / "pi-servers.json"
    assert not (tmp_path / "pi-servers.json").exists()
    servers = json.loads(config.read_text())
    servers["web"].pop("url")
    servers["web"].update(
        command=sys.executable, args=[str(Path(__file__).parent / "fixtures/pi_web_server.py")]
    )
    servers["claude-context"]["command"] = sys.executable
    write_json(config, servers)
    runtime_env = dict(
        line.split("=", 1) for line in (tmp_path / "runtime.env").read_text().splitlines()
    )
    http = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = Thread(target=http.serve_forever, daemon=True)
    thread.start()
    try:
        result = subprocess.run(
            [
                "pi",
                "--no-session",
                "--print",
                "-e",
                str(runtime / "pi-context.mjs"),
                "-e",
                str(runtime / "pi-subagent.mjs"),
                "--model",
                "ccx/fixture",
                "delegate research",
            ],
            cwd=tmp_path,
            env={
                **os.environ,
                **runtime_env,
                "HOME": str(tmp_path),
                "PYTHONPATH": str(runtime.parent.parent),
                "PI_CODING_AGENT_DIR": str(tmp_path / "pi"),
                "PI_OFFLINE": "1",
                "CCX_CONFIG_DIR": str(config.parent),
                "CCX_INFERENCE_MODEL": "fixture",
                "CCX_INFERENCE_BASE_URL": f"http://127.0.0.1:{http.server_port}/v1",
                "CCX_INFERENCE_API_KEY": "fixture",
            },
            capture_output=True,
            text=True,
            timeout=75,
        )
        assert result.returncode == 0, result.stderr
        assert "fixture result for ccx-test" in result.stdout, (result.stdout, result.stderr, calls)
        assert len(calls) == 4
        assert "subagent" in calls[0] and "mcp__web__web_search_exa" in calls[0]
        assert not ({"subagent", "bash", "edit", "write"} & calls[1])
        for tools in calls:
            assert "mcp__claude_context__search_code" in tools
            assert "mcp__claude_context__clear_index" not in tools
    finally:
        http.shutdown()
        http.server_close()
        thread.join()
