import json
from unittest.mock import patch

import pytest
from click.testing import CliRunner

from ccx.app.dependencies import check_build
from ccx.cli.commands import cli
from ccx.config import Settings
from ccx.errors import CcxError


def test_local(settings: Settings) -> None:
    home = settings.home
    run = CliRunner()
    args = ["--home", str(home), "deps", "status", "--json"]
    with patch("ccx.cli.commands.Application", side_effect=AssertionError):
        assert run.invoke(cli, args).exit_code == 0
        assert run.invoke(cli, args + ["--check"]).exit_code == 1
    assert not home.exists()
    settings.initialize()
    before = {p: p.stat().st_mtime_ns for p in home.rglob("*")}
    result = run.invoke(cli, args + ["--check"])
    assert result.exit_code == 0
    assert {r["component"] for r in json.loads(result.stdout)["components"]} >= {
        ".env",
        "Dockerfile",
        "compose.yaml",
        ".dockerignore",
        "milvus-user.yaml",
        ".env.example",
    }
    assert before == {p: p.stat().st_mtime_ns for p in home.rglob("*")}
    for key in ("GRAPHIFY_VERSION", "CLAUDE_CONTEXT_VERSION"):
        env = {key: "99.99.99"}
        result = run.invoke(cli, args + ["--check"], env=env)
        assert result.exit_code == 1
        assert any(
            r["component"] == key and r["home_state"] == "incompatible"
            for r in json.loads(result.stdout)["components"]
        )
        assert run.invoke(cli, args, env=env).exit_code == 0
        with patch.dict("os.environ", env), pytest.raises(CcxError, match=key):
            check_build(Settings.load(home), "both")
    (home / "Dockerfile").write_text("# custom")
    (home / "src/ccx/cli/commands.py").write_text("# old")
    result = run.invoke(cli, args + ["--check"], env={"GRAPHIFY_VERSION": "99.99.99"})
    assert result.exit_code == 0 and result.stdout.count("different/review") >= 3
    result = run.invoke(
        cli, args, env={"GRAPHIFY_VERSION": "SENTINEL", "INFERENCE_API_KEY": "SENTINEL"}
    )
    assert result.exit_code == 1 and "SENTINEL" not in result.output
