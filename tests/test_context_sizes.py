"""Rules shared by ccx open and the OpenCode plugin, run with the real Node module."""

import json
import os
import shutil
import subprocess
from collections.abc import Iterator
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from threading import Thread
from typing import Any

import pytest

from ccx.config import asset_root

SCRIPT = asset_root().parent / "runtime/context-sizes/sizes.mjs"


class Sizes:
    def __init__(self, store: Path) -> None:
        self.store = store
        self.entry: dict[str, Any] | None = {}
        self.port = 0
        self.bifrost = False
        self.native_status = 404  # of the Bifrost route, for any other server

    def run(self, *args: object, ok: bool = True) -> str:
        node = shutil.which("node")
        if not node:
            pytest.skip("node is not installed")
        env = {k: v for k, v in os.environ.items() if "proxy" not in k.lower()} | {
            "CCX_CONTEXT_SIZES": str(self.store),
            "CCX_INFERENCE_BASE_URL": f"http://127.0.0.1:{self.port}/v1",
            "CCX_INFERENCE_API_KEY": "placeholder",
        }
        result = subprocess.run(
            [node, SCRIPT, *map(str, args)], env=env, capture_output=True, text=True, timeout=20
        )
        assert (result.returncode == 0) == ok, result.stderr
        return result.stdout

    def result(self) -> dict[str, Any]:
        result = json.loads(self.run("check", "org/m"))
        assert result["model"] == "org/m"
        return result

    def check(self) -> tuple[str, int | None, int | None]:
        result = self.result()
        return result["state"], result["stored"], result["server"]


@pytest.fixture
def sizes(tmp_path: Path) -> Iterator[Sizes]:
    state = Sizes(tmp_path / "state/context-sizes.json")

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            native = self.path.startswith("/bifrost/v1/models?")
            status = state.native_status if native and not state.bifrost else 200
            self.send_response(500 if state.entry is None else status)
            self.end_headers()
            body: dict[str, Any] = {"data": [{"id": "other", "context_length": 1}]}
            entry = {"id": "org/m", **(state.entry or {})}
            if not native:
                # The generic list of a Bifrost gateway can differ; it must not be used.
                body["data"].append(
                    {"id": "org/m", "context_window": 7} if state.bifrost else entry
                )
            elif "page_token=t%262" in self.path:
                body |= {"extra_fields": {}, "data": [entry]}
            elif state.bifrost:
                body |= {"extra_fields": {}, "next_page_token": "t&2"}
            self.wfile.write(json.dumps(body).encode())

        def log_message(self, *args: Any) -> None:
            pass

    server = HTTPServer(("127.0.0.1", 0), Handler)
    state.port = server.server_port
    Thread(target=server.serve_forever, daemon=True).start()
    yield state
    server.shutdown()
    server.server_close()


@pytest.mark.parametrize(
    "field", ["max_input_tokens", "context_length", "context_window", "max_model_len"]
)
def test_first_server_size_is_stored(sizes: Sizes, field: str) -> None:
    sizes.entry = {field: 65536}
    assert sizes.check() == ("ok", 65536, 65536)
    assert json.loads(sizes.store.read_text()) == {"org/m": {"size": 65536, "server": 65536}}
    assert sizes.check() == ("ok", 65536, 65536)


def test_bifrost_size_on_a_later_page(sizes: Sizes) -> None:
    sizes.bifrost = True
    sizes.entry = {"context_length": 65536}
    assert sizes.check() == ("ok", 65536, 65536)


@pytest.mark.parametrize("status", [200, 400, 404])
def test_generic_server_answers_the_bifrost_route(sizes: Sizes, status: int) -> None:
    sizes.native_status = status
    sizes.entry = {"context_length": 65536}
    assert sizes.check() == ("ok", 65536, 65536)


def test_bifrost_outage_asks_nothing(sizes: Sizes) -> None:
    sizes.run("set", "org/m", 40_000)
    sizes.native_status = 503
    sizes.entry = {"context_length": 7}
    assert sizes.check() == ("ok", 40_000, None)


RELOAD = """
import plugin from "./server.mjs";
import { setOutput, setSize } from "./sizes.mjs";
setSize("org/m", 40000);
const reloads = [];
let transform;
let handlers;
const limits = () => {
  const model = { id: "org/m", limit: {} };
  transform({ list: () => [model], update: (provider, id, change) => change(model) });
  return model.limit;
};
await plugin.setup({
  options: { ask: true },
  model: { transform: async (f) => (transform = f), reload: async () => reloads.push(limits()) },
  rpc: { register: async (rpc, value) => (handlers = value) },
});
await handlers.check({ model: "org/m" });
setOutput("org/m", 30000); // As ccx open does from another process.
await handlers.check({ model: "org/m" });
await handlers.check({ model: "org/m" });
console.log(JSON.stringify(reloads));
"""


def test_running_plugin_notices_a_new_output_limit(tmp_path: Path) -> None:
    node = shutil.which("node")
    if not node:
        pytest.skip("node is not installed")
    plugin = tmp_path / "plugin"
    shutil.copytree(SCRIPT.parent, plugin)
    # OpenCode provides this package at run time.
    stub = plugin / "node_modules/@opencode/plugin"
    stub.mkdir(parents=True)
    exports = {".": "./index.js", "./rpc": "./index.js"}
    (stub / "package.json").write_text(json.dumps({"type": "module", "exports": exports}))
    define = "{ define: (value) => value }"
    (stub / "index.js").write_text(f"export const Plugin = {define}, Rpc = {define};\n")
    (plugin / "test.mjs").write_text(RELOAD)
    env = {k: v for k, v in os.environ.items() if "proxy" not in k.lower()} | {
        "CCX_CONTEXT_SIZES": str(tmp_path / "sizes.json"),
        "CCX_INFERENCE_BASE_URL": "http://127.0.0.1:9/v1",  # Unreachable: only the file counts.
    }
    result = subprocess.run(
        [node, plugin / "test.mjs"], env=env, capture_output=True, text=True, timeout=20
    )
    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout) == [{"context": 40_000, "output": 30_000}]


def test_changed_server_size_needs_confirmation(sizes: Sizes) -> None:
    sizes.entry = {"context_length": 65536}
    sizes.check()
    sizes.entry = {"context_length": 32768}
    assert sizes.check() == ("mismatch", 65536, 32768)
    assert sizes.check() == ("mismatch", 65536, 32768)  # A dismissed question is asked again.
    sizes.run("set", "org/m", 65536, 32768)
    assert sizes.check() == ("kept", 65536, 32768)
    sizes.entry = {"context_length": 16384}
    assert sizes.check() == ("mismatch", 65536, 16384)
    sizes.run("set", "org/m", 16384, 16384)
    assert sizes.check() == ("ok", 16384, 16384)


def test_size_from_the_user(sizes: Sizes) -> None:
    assert sizes.check() == ("missing", None, None)
    sizes.run("set", "org/m", 40000)
    assert sizes.check() == ("ok", 40000, None)
    sizes.entry = {"context_length": 65536}  # The server starts to report a size.
    assert sizes.check() == ("mismatch", 40000, 65536)


def test_unreachable_server_asks_nothing(sizes: Sizes) -> None:
    sizes.entry = None
    assert sizes.check() == ("ok", None, None)
    sizes.run("set", "org/m", 40000)
    assert sizes.check() == ("ok", 40000, None)


@pytest.mark.parametrize("content", ["{", "null", '{"org/m": 5}', '{"org/m": {"size": -1}}'])
def test_damaged_store_is_ignored(sizes: Sizes, content: str) -> None:
    sizes.store.parent.mkdir()
    sizes.store.write_text(content)
    assert sizes.check() == ("missing", None, None)


@pytest.mark.parametrize("size", ["0", "-1", "1.5", "12k"])
def test_invalid_size_is_rejected(sizes: Sizes, size: str) -> None:
    sizes.run("set", "org/m", size, ok=False)
    assert not sizes.store.exists()


@pytest.mark.parametrize(
    "stored,server,expected",
    [
        (None, {"context": 200_000, "output": 8192}, {"context": 200_000, "output": 8192}),
        (None, {"context": 200_000, "output": None}, {"context": 200_000, "output": 32_000}),
        (None, {"context": 32_768, "output": 32_768}, {"context": 32_768, "output": 16_384}),
        (
            {"size": 12_000},
            {"context": 65_536, "output": 8192},
            {"context": 12_000, "output": 6000},
        ),
        ({"size": 12_000}, None, {"context": 12_000, "output": 6000}),
        # The user's limit wins, also above half the context, but not if it leaves no input.
        ({"size": 12_000, "output": 9000}, {"output": 800}, {"context": 12_000, "output": 9000}),
        ({"size": 9000, "output": 9000}, None, {"context": 9000, "output": 4500}),
        (None, {"context": None, "output": 500}, None),
        (None, None, None),
    ],
)
def test_limit_prefers_the_stored_values(
    stored: dict[str, int] | None, server: dict[str, Any] | None, expected: dict[str, int] | None
) -> None:
    node = shutil.which("node")
    if not node:
        pytest.skip("node is not installed")
    code = (
        f"import {{ modelLimit }} from {json.dumps(SCRIPT.as_uri())};"
        f"console.log(JSON.stringify(modelLimit({json.dumps(stored)}, {json.dumps(server)}) ?? null))"
    )
    command = [node, "--input-type=module", "-e", code]
    result = subprocess.run(command, capture_output=True, text=True, timeout=20, check=True)
    assert json.loads(result.stdout) == expected


def test_output_limit_is_asked_once(sizes: Sizes) -> None:
    assert sizes.result()["askOutput"] is False  # The context size comes first.
    sizes.run("set-output", "org/m", 5, ok=False)
    sizes.run("set", "org/m", 40_000)
    result = sizes.result()
    assert (result["askOutput"], result["outputDefault"], result["output"]) == (True, 20_000, None)
    sizes.run("set-output", "org/m", 30_000)
    result = sizes.result()
    assert (result["askOutput"], result["output"]) == (False, 30_000)
    sizes.run("set", "org/m", 50_000)  # Changing the size keeps the output limit.
    assert sizes.result()["output"] == 30_000


def test_reported_output_limit_is_not_asked(sizes: Sizes) -> None:
    sizes.entry = {"context_length": 65536, "max_output_tokens": 8192}
    result = sizes.result()
    assert (result["askOutput"], result["serverOutput"], result["output"]) == (False, 8192, None)


def test_output_limit_waits_for_the_context_decision(sizes: Sizes) -> None:
    sizes.run("set", "org/m", 40_000)
    sizes.entry = {"context_length": 65536}
    assert sizes.result()["askOutput"] is False
    sizes.run("set", "org/m", 40_000, 65536)
    assert sizes.result()["askOutput"] is True
    sizes.entry = None  # An unreachable server asks nothing.
    assert sizes.result()["askOutput"] is False


@pytest.mark.parametrize("output", ["0", "-1", "1.5", "x", "40000", "40001"])
def test_invalid_output_limit_is_rejected(sizes: Sizes, output: str) -> None:
    sizes.run("set", "org/m", 40_000)
    before = sizes.store.read_text()
    sizes.run("set-output", "org/m", output, ok=False)
    assert sizes.store.read_text() == before


def test_size_without_server_value_keeps_the_confirmed_one(sizes: Sizes) -> None:
    # As with /limits while the server is unreachable.
    sizes.run("set", "org/m", 40_000, 65536)
    sizes.run("set", "org/m", 50_000)
    sizes.entry = {"context_length": 65536}
    assert sizes.check() == ("kept", 50_000, 65536)
