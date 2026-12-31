"""Merge requests: settings, remotes, the gateway's allowlist, and ccx-mr.

test_with_the_real_gateway needs CCX_RUN_DOCKER_TESTS=1, Docker, and network access to build the image.
"""

import json
import os
import re
import shutil
import subprocess
import sys
import threading
import time
import uuid
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import pytest

from ccx.app.service import Application
from ccx.config import Settings
from ccx.context.watch import relevant
from ccx.errors import CcxError
from ccx.network import gitlab, policy, render
from ccx.network.gitlab import Access
from ccx.opencode.generated import DUMMY_KEY, write_project_files
from ccx.process import SubprocessRunner
from ccx.project import Project
from ccx.runtime import merge_request, netcheck
from tests.conftest import configured
from tests.fixtures import fake_gitlab
from tests.test_service_network import GOOD, ScriptedRunner, app_for

URL, TOKEN = "https://gitlab.example.com", "glpat-Test_Token-1234"
NAME = "team/sub.group/my-app"
ENCODED = "team%2Fsub%2Egroup%2Fmy-app"


def git(path: Path, *args: str) -> str:
    identity = ("-c", "user.name=t", "-c", "user.email=t@example.com", "-c", "commit.gpgsign=false")
    command = ["git", *identity, "-C", str(path), *args]
    return subprocess.run(command, check=True, capture_output=True, text=True).stdout.strip()


def save(path: Path, message: str, **files: str | None) -> str:
    """Commit files, given as name="content", with __ for a slash. None deletes one."""
    for name, content in files.items():
        file = path / f"{name.replace('__', '/')}.py"
        file.parent.mkdir(parents=True, exist_ok=True)
        file.unlink() if content is None else file.write_text(content)
    git(path, "add", "-A")
    git(path, "commit", "-qm", message)
    return git(path, "rev-parse", "HEAD")


# --- Settings and remotes ---


@pytest.mark.parametrize(
    ("values", "message"),
    [
        ({"GITLAB_TOKEN": TOKEN}, "GITLAB_URL is required"),
        ({"GITLAB_URL": URL, "GITLAB_TOKEN": 'a"; proxy_pass'}, "GITLAB_TOKEN must not contain"),
        ({"GITLAB_URL": "gitlab.example.com"}, "Invalid GITLAB_URL"),
        ({"GITLAB_URL": "https://me:secret@gitlab.example.com"}, "Invalid GITLAB_URL"),
        ({"GITLAB_URL": "https://example.com/gitlab"}, "below a path is not supported"),
        ({"GITLAB_URL": "https://gitlab.example.com?a=1"}, "only the address"),
        ({"GITLAB_URL": "https://a;b/"}, "unusual characters"),
        ({"GITLAB_URL": "https://gitlab.example.com:99999"}, "port must be"),
    ],
)
def test_invalid_settings(
    settings: Settings, monkeypatch: pytest.MonkeyPatch, values: dict[str, str], message: str
) -> None:
    for key, value in values.items():
        monkeypatch.setenv(key, value)
    with pytest.raises(CcxError, match=re.escape(message)) as error:
        Settings.load(settings.home)
    assert "secret" not in str(error.value) and "proxy_pass" not in str(error.value)


def test_the_url_is_normalized(settings: Settings) -> None:
    assert settings.gitlab_url() == ""
    for text in (URL, f"{URL}/", "https://GitLab.Example.com"):
        assert configured(settings, GITLAB_URL=text).gitlab_url() == URL
    local = configured(settings, GITLAB_URL="http://[::1]:8080/")
    assert local.gitlab_url() == "http://[::1]:8080"


@pytest.mark.parametrize(
    ("remote", "expected"),
    [
        (f"git@gitlab.example.com:{NAME}.git", NAME),
        (f"gitlab.example.com:{NAME}", NAME),
        (f"ssh://git@GitLab.example.com:2222/{NAME}.git", NAME),
        (f"https://gitlab.example.com/{NAME}.git/", NAME),
        (f"https://oauth2:secret@gitlab.example.com/{NAME}", NAME),
        ("https://gitlab.example.com/only-one", None),
        ("https://gitlab.example.com/a/../b", None),
        ("https://gitlab.example.com/a/b$c", None),
        ('https://gitlab.example.com/a/b"{', None),
        ("/srv/git/team/app.git", None),
        ("../team/app", None),
    ],
)
def test_parse_remote(remote: str, expected: str | None) -> None:
    found = gitlab.parse_remote(remote)
    assert found == (("gitlab.example.com", expected) if expected else None)


def test_find(settings: Settings, project: Project) -> None:
    path = project.path
    access = gitlab.find(settings, path)
    assert not access.projects and "GITLAB_URL and GITLAB_TOKEN" in access.problem
    assert str(settings.home / ".env") in access.problem
    only_url = configured(settings, GITLAB_URL=URL)
    assert "set GITLAB_TOKEN in" in gitlab.find(only_url, path).problem
    ready = configured(settings, GITLAB_URL=URL, GITLAB_TOKEN=TOKEN)
    assert "its remotes: none" in gitlab.find(ready, path).problem  # Not a git repository.
    git(path, "init", "-q")
    git(path, "remote", "add", "origin", "https://user:secret@github.com/me/app.git")
    problem = gitlab.find(ready, path).problem
    assert "its remotes: github.com" in problem and "secret" not in problem and TOKEN not in problem
    git(path, "remote", "add", "fork", "git@gitlab.example.com:me/fork.git")
    git(path, "remote", "add", "upstream", f"{URL}/{NAME}.git")
    git(path, "remote", "set-url", "--push", "upstream", f"git@gitlab.example.com:{NAME}.git")
    assert gitlab.find(ready, path) == Access(URL, ("me/fork", NAME))


# --- The gateway ---


API = f"/api/v4/projects/{ENCODED}"


@pytest.mark.parametrize(
    ("request_line", "allowed"),
    [
        (f"GET:{API}", True),
        (f"GET:{API.replace('%2E', '.').replace('%2F', '%2f')}", True),
        (f"GET:{API}/merge_requests?state=opened&per_page=30", True),
        (f"GET:{API}/merge_requests/42", True),
        (f"GET:{API}/merge_requests/42/versions/7", True),
        (f"POST:{API}/merge_requests/42/discussions", True),
        (f"POST:{API}/merge_requests/42/notes", True),
        (f"POST:{API}/merge_requests/42/discussions/{'a1' * 20}/notes", True),
        (f"GET:/{NAME}.git/info/refs?service=git-upload-pack", True),
        (f"POST:/{NAME}.git/git-upload-pack", True),
        # Changes to the merge request, and everything else in the project.
        (f"PUT:{API}/merge_requests/42/merge", False),
        (f"POST:{API}/merge_requests/42/approve", False),
        (f"PUT:{API}/merge_requests/42", False),
        (f"DELETE:{API}/merge_requests/42/notes/1", False),
        (f"POST:{API}/merge_requests", False),
        (f"POST:{API}/merge_requests/42/notes?sudo=root", False),
        (f"GET:{API}/variables", False),
        (f"GET:{API}/repository/files/.env/raw", False),
        (f"POST:{API}/repository/commits", False),
        # Pushes.
        (f"GET:/{NAME}.git/info/refs?service=git-receive-pack", False),
        (f"GET:/{NAME}.git/info/refs?service=git-upload-pack&service=git-receive-pack", False),
        (f"POST:/{NAME}.git/git-receive-pack", False),
        # Other projects, and ways to them.
        ("GET:/api/v4/user", False),
        ("GET:/api/v4/projects", False),
        ("GET:/api/v4/projects/7/merge_requests/42", False),
        ("GET:/api/v4/projects/team%2Fsub%2Egroup%2Fmy-app2", False),
        ("GET:/api/v4/projects/team%2FsubXgroup%2Fmy-app", False),
        ("GET:/api/v4/projects/x%2Fteam%2Fsub%2Egroup%2Fmy-app", False),
        ("GET:/team/other.git/info/refs?service=git-upload-pack", False),
        (f"GET:{API}/merge_requests/../variables", False),
        (f"GET:{API}/merge_requests/%2e%2e/variables", False),
        (f"GET:{API}/merge_requests/..%2fvariables", False),
        (f"GET:{API}/merge_requests/42/../../variables?x=/merge_requests", False),
        ("POST:/api/graphql", False),
        (f"GET:/x?y=GET:{API}", False),
    ],
)
def test_allowlist(request_line: str, allowed: bool) -> None:
    patterns = render.gitlab_requests([NAME, "me/fork"])
    assert any(re.search(pattern, request_line) for pattern in patterns) is allowed


@pytest.fixture
def access(project: Project, monkeypatch: pytest.MonkeyPatch) -> None:
    """A repository on GitLab, and a token for it. Opening a project reads the settings again."""
    git(project.path, "init", "-q")
    git(project.path, "remote", "add", "origin", f"git@gitlab.example.com:{NAME}.git")
    monkeypatch.setenv("GITLAB_URL", URL)
    monkeypatch.setenv("GITLAB_TOKEN", TOKEN)


def test_open_keeps_the_token_in_the_gateway(
    settings: Settings, project: Project, access: None
) -> None:
    app = app_for(settings, ScriptedRunner(GOOD))
    app.open(project.path, prepare_only=True, tools="none")
    state = app.store.directory(project)
    holders = [
        str(path.relative_to(state))
        for path in state.rglob("*")
        if path.is_file() and TOKEN in path.read_text(errors="replace")
    ]
    assert holders == ["proxy/gateway/nginx.conf"]
    assert not any(TOKEN in part for call in app.docker.runner.calls for part in call)  # type: ignore[attr-defined]
    environment = dict(
        line.split("=", 1) for line in (state / "runtime.env").read_text().splitlines()
    )
    assert environment["GITLAB_TOKEN"] == DUMMY_KEY and environment["CCX_GITLAB_PROJECTS"] == NAME
    assert environment["GITLAB_HOST"] == "gitlab.example.com"
    assert "gitlab-api" in environment["NO_PROXY"].split(",")
    assert "CCX_GITLAB_PROBLEM" not in environment
    (gateway,) = [c for c in app.docker.runner.calls if "ccx.role=gateway" in c and "create" in c]  # type: ignore[attr-defined]
    assert "gitlab-api" in gateway
    config = (state / "proxy/gateway/nginx.conf").read_text()
    assert "set $gitlab https://gitlab.example.com:443;" in config
    assert config.count("proxy_ssl_verify on;") >= 2 and "return 403" in config
    assert "/.ccx-review/" in (project.path / ".gitignore").read_text().splitlines()
    assert not relevant(project, str(project.path / ".ccx-review/mr-1.md"))


def test_open_without_a_token(
    settings: Settings, project: Project, access: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("GITLAB_TOKEN")
    app = app_for(settings, ScriptedRunner(GOOD))
    app.open(project.path, prepare_only=True, tools="none")
    state = app.store.directory(project)
    text = (state / "runtime.env").read_text()
    assert "CCX_GITLAB_PROBLEM=No access to GitLab." in text and "GITLAB_TOKEN=" not in text
    assert "gitlab" not in (state / "proxy/gateway/nginx.conf").read_text()
    assert ".ccx-review" not in (project.path / ".gitignore").read_text()


def test_policy(settings: Settings) -> None:
    access = Access(URL, (NAME,))
    loaded = policy.load(settings, gitlab=access)
    assert "gitlab-api" in loaded.aliases()
    shown = loaded.as_dict()["gitlab"]
    assert shown == {"alias": "gitlab-api", "port": 8082, "upstream": URL, "projects": [NAME]}
    without = policy.load(settings)
    assert "gitlab-api" not in without.aliases() and "gitlab" not in without.as_dict()
    overlay = settings.home / "policy.d/a.yaml"
    overlay.parent.mkdir(parents=True)
    entry = "version: 1\ntcp_services:\n  - {alias: %s, upstream: 'db:5432', port: %d}\n"
    for alias, port, message in (("gitlab-api", 9000, "reserved"), ("db", 8082, "collides")):
        overlay.write_text(entry % (alias, port))
        with pytest.raises(CcxError, match=message):
            policy.load(settings)


def test_the_host_of_the_computer_needs_no_lookup(settings: Settings) -> None:
    local = configured(settings, GITLAB_TOKEN=TOKEN)
    loaded = policy.load(local, gitlab=Access("http://host.docker.internal:8929", (NAME,)))
    config = render.nginx_config(loaded, local, None)
    assert "proxy_pass http://host.docker.internal:8929;" in config and "resolver" not in config
    unsafe = policy.load(local, gitlab=Access(URL, ('a/b"; #',)))
    with pytest.raises(CcxError, match="not allowed"):
        render.nginx_config(unsafe, local, None)


@pytest.mark.parametrize(("answer", "ok"), [("refused", True), ("200", False), (None, True)])
def test_verify(
    settings: Settings, project: Project, access: None, answer: str | None, ok: bool
) -> None:
    checks = GOOD | ({"gitlab_unlisted": answer} if answer else {})
    app = app_for(settings, ScriptedRunner(checks))
    opened = app.open(project.path, prepare_only=True, tools="none")
    failures = app.verify(opened)["failures"]
    assert any("GitLab requests" in failure for failure in failures) is not ok
    app.docker.runner.environ = f"X={TOKEN}\n"  # type: ignore[attr-defined]
    assert any("holds GITLAB_TOKEN" in failure for failure in app.verify(opened)["failures"])


# --- ccx-mr ---


class Remote:
    """A GitLab project with a merge request, and a clone of it as the opened repository."""

    def __init__(self, folder: Path, clone: Path) -> None:
        self.folder, self.clone = folder, clone
        self.bare = folder / f"repositories/{NAME}.git"
        self.work = folder / "work"
        self.work.mkdir(parents=True)
        git(self.work, "init", "-q", "-b", "main")
        self.base = save(self.work, "Start", app="def total(a):\n    return a\n", old="x = 1\n" * 9)
        git(self.work, "checkout", "-qb", "feature")
        self.head = save(
            self.work, "Add tax", app="def total(a):\n    return a * 2\n", new="import app\n"
        )
        git(self.work, "checkout", "-q", "main")
        self.target = save(self.work, "Use total", user="from app import total\n")
        self.answers: dict[str, Any] = {
            f"projects/{NAME}": {"id": 7, "path_with_namespace": NAME},
            f"projects/{NAME}/merge_requests/42/discussions": [],
        }
        subprocess.run(["git", "clone", "-q", "--bare", str(self.work), str(self.bare)], check=True)
        subprocess.run(["git", "clone", "-q", "-b", "main", str(self.work), str(clone)], check=True)
        self.publish()

    def publish(self, **changes: Any) -> None:
        """Update the server from the working copy."""
        git(self.work, "push", "-qf", str(self.bare), "main", "feature:refs/merge-requests/42/head")
        refs = {"base_sha": self.base, "head_sha": self.head, "start_sha": self.target}
        version = {"id": 3, "base_commit_sha": self.base, "head_commit_sha": self.head}
        version |= {"start_commit_sha": self.target, "state": "collected"}
        # The version as GitLab shows it, for glab to find the line of a comment.
        diff = git(self.work, "diff", self.base, self.head, "--", "app.py")
        shown = {
            "old_path": "app.py",
            "new_path": "app.py",
            "diff": diff[diff.index("@@") :] + "\n",
        }
        path = f"projects/{NAME}/merge_requests"
        self.answers[f"{path}/42"] = {
            "iid": 42, "id": 4200, "project_id": 7, "title": "Add tax", "state": "opened", "draft": False,
            "description": "Doubles it", "source_branch": "feature", "target_branch": "main",
            "sha": self.head, "diff_refs": refs, "author": {"username": "ann"},
            "web_url": f"{URL}/{NAME}/-/merge_requests/42", **changes,
        }  # fmt: skip
        self.answers[path] = [self.answers[f"{path}/42"]]
        self.answers[f"{path}/42/versions"] = [version]
        self.answers[f"{path}/42/versions/3"] = version | {"diffs": [shown]}
        (self.folder / "api.json").write_text(json.dumps(self.answers))

    def requests(self) -> list[dict[str, Any]]:
        log = self.folder / "log"
        return [json.loads(line) for line in log.read_text().splitlines()] if log.exists() else []


@pytest.fixture
def remote(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Remote]:
    result = Remote(tmp_path / "gitlab", tmp_path / "clone")
    server = fake_gitlab.server(result.folder)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    address = f"127.0.0.1:{server.server_port}"
    environment = {
        "HOME": str(tmp_path),
        "CCX_PROJECT_PATH": str(result.clone),
        "CCX_GITLAB_URL": URL,
        "CCX_GITLAB_PROJECTS": NAME,
        "GITLAB_API_HOST": address,
        # Unit tests need no git-http-backend.
        "GIT_CONFIG_COUNT": "1",
        "GIT_CONFIG_KEY_0": f"url.{result.folder}/repositories/.insteadOf",
        "GIT_CONFIG_VALUE_0": f"http://{address}/",
    }
    for key, value in environment.items():
        monkeypatch.setenv(key, value)
    yield result
    server.shutdown()
    server.server_close()


Command = Callable[..., tuple[int, str, str]]


@pytest.fixture
def ccx_mr(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> Command:
    def command(*args: str) -> tuple[int, str, str]:
        monkeypatch.setattr(sys, "argv", ["ccx-mr", *args])
        code = 0
        try:
            merge_request.main()
        except SystemExit as exc:
            code = int(exc.code or 0)
        output = capsys.readouterr()
        return code, output.out, output.err

    return command


def fetched(ccx_mr: Command, reference: str = "42") -> dict[str, Any]:
    code, out, err = ccx_mr("fetch", reference)
    assert code == 0, err
    result: dict[str, Any] = json.loads(out)
    return result


def test_check(remote: Remote, ccx_mr: Command, monkeypatch: pytest.MonkeyPatch) -> None:
    code, out, _ = ccx_mr("check")
    assert code == 0 and json.loads(out)["projects"] == [NAME]
    monkeypatch.setenv("CCX_GITLAB_PROJECTS", f"gone/fork,{NAME}")  # One usable project is enough.
    code, out, _ = ccx_mr("check")
    assert code == 0 and "gone/fork" in json.loads(out)["problems"][0]
    monkeypatch.setenv("CCX_GITLAB_PROJECTS", "gone/fork")
    code, out, err = ccx_mr("check")
    assert code == 1 and not out and "404" in err


@pytest.mark.parametrize("command", [("check",), ("fetch", "42"), ("comment", "42", "--body", "x")])
def test_no_token_means_no_review(
    monkeypatch: pytest.MonkeyPatch, ccx_mr: Command, command: tuple[str, ...]
) -> None:
    monkeypatch.delenv("CCX_GITLAB_PROJECTS", raising=False)
    monkeypatch.setenv("CCX_GITLAB_PROBLEM", "No access to GitLab. Set GITLAB_TOKEN.")
    assert ccx_mr(*command) == (1, "", "ccx-mr: No access to GitLab. Set GITLAB_TOKEN.\n")
    monkeypatch.delenv("CCX_GITLAB_PROBLEM")  # Such as in a project that an older ccx opened.
    code, _, err = ccx_mr(*command)
    assert code == 1 and "ccx open" in err


def test_a_rejected_token(tmp_path: Path, remote: Remote, ccx_mr: Command) -> None:
    server = fake_gitlab.server(remote.folder, "another")
    threading.Thread(target=server.serve_forever, daemon=True).start()
    os.environ["GITLAB_API_HOST"] = f"127.0.0.1:{server.server_port}"  # The fixture restores it.
    code, _, err = ccx_mr("check")
    server.shutdown()
    server.server_close()
    assert code == 1 and "rejects the token" in err
    code, _, err = ccx_mr("check")
    assert code == 1 and "No usable answer" in err


def test_identify(remote: Remote, monkeypatch: pytest.MonkeyPatch) -> None:
    link = f"{URL}/{NAME}/-/merge_requests/42"
    for text in ("42", "!42", f"{NAME}!42", link, f"{link}/diffs?tab=x#note_1"):
        assert merge_request.identify(text, None) == (NAME, 42), text
    for text, message in (
        ("feature", "not a merge request"),
        ("--upload-pack=x", "not a merge request"),
        (link.replace("gitlab.", "evil."), "not a merge request on"),
        (link.replace("my-app", "other"), "belongs to team/sub.group/other"),
    ):
        with pytest.raises(CcxError, match=message):
            merge_request.identify(text, None)
    monkeypatch.setenv("CCX_GITLAB_PROJECTS", f"me/fork,{NAME}")
    with pytest.raises(CcxError, match="several GitLab projects"):
        merge_request.identify("42", None)
    assert merge_request.identify("42", "me/fork") == ("me/fork", 42)


def test_fetch(remote: Remote, ccx_mr: Command) -> None:
    clone = remote.clone
    (clone / "old.py").write_text("changed locally\n")
    before = git(clone, "for-each-ref"), git(clone, "status", "--porcelain")
    result = fetched(ccx_mr)
    assert (result["target"], result["head"], result["base"]) == (
        remote.target, remote.head, remote.base,
    )  # fmt: skip
    assert result["target_branch"] == "main" and result["author"] == "ann"
    assert result["files"] == [
        {"status": "M", "path": "app.py"},
        {"status": "A", "path": "new.py"},
    ]
    assert result["commits"] == [f"{remote.head} Add tax"]
    assert result["merge"]["conflicts"] == []
    # The trial merge has the changes of both sides.
    tree = result["merge"]["tree"]
    assert "a * 2" in git(clone, "show", f"{tree}:app.py")
    assert "import total" in git(clone, "show", f"{tree}:user.py")
    assert result["local_checkout"]["first_of_them"] == ["old.py"]
    after = git(clone, "for-each-ref"), git(clone, "status", "--porcelain")
    added = set(after[0].splitlines()) - set(before[0].splitlines())
    assert before[1] == after[1] and {line.split("\t")[1] for line in added} == {
        "refs/ccx/mr/42/head",
        "refs/ccx/mr/42/target",
    }
    assert not (clone / ".git/FETCH_HEAD").exists()


def test_fetch_reports_conflicts_and_renames(remote: Remote, ccx_mr: Command) -> None:
    remote.target = save(remote.work, "Other", app="def total(a):\n    return a + 1\n")
    git(remote.work, "checkout", "-q", "feature")
    git(remote.work, "mv", "old.py", "moved to.py")
    remote.head = save(remote.work, "Move")
    git(remote.work, "checkout", "-q", "main")
    remote.publish()
    result = fetched(ccx_mr)
    assert result["merge"]["conflicts"] == ["app.py"]
    assert {"status": "R", "old_path": "old.py", "path": "moved to.py"} in result["files"]
    assert "<<<<<<<" in git(remote.clone, "show", f"{result['merge']['tree']}:app.py")
    assert "user.py" not in [file["path"] for file in result["files"]]


def test_fetch_a_merged_request(remote: Remote, ccx_mr: Command) -> None:
    before = remote.target
    git(remote.work, "merge", "-q", "--no-edit", "feature")
    remote.publish(state="merged")
    result = fetched(ccx_mr)
    assert result["target"] == before and result["base"] == remote.base
    assert [file["path"] for file in result["files"]] == ["app.py", "new.py"]
    git(remote.bare, "update-ref", "-d", "refs/heads/main")  # The destination can be gone, too.
    assert fetched(ccx_mr)["target"] == before


def test_fetch_runs_nothing_from_the_repository(remote: Remote, ccx_mr: Command) -> None:
    marker = remote.folder / "ran"
    hook = remote.clone / ".git/hooks/reference-transaction"
    hook.parent.mkdir(exist_ok=True)
    hook.write_text(f"#!/bin/sh\ntouch '{marker}'\n")
    hook.chmod(0o755)
    git(remote.clone, "config", "core.fsmonitor", str(hook))
    git(remote.clone, "config", "diff.external", str(hook))
    marker.unlink(missing_ok=True)
    fetched(ccx_mr)
    assert not marker.exists()


@pytest.mark.parametrize("status", [401, 403])
def test_fetch_with_a_token_only_for_the_api(
    remote: Remote, ccx_mr: Command, monkeypatch: pytest.MonkeyPatch, status: int
) -> None:
    def refuse(handler: fake_gitlab.Handler, body: bytes) -> None:
        handler.answer(status, b"HTTP Basic: Access denied", {"WWW-Authenticate": "Basic"})

    monkeypatch.setattr(fake_gitlab.Handler, "git", refuse)
    monkeypatch.setenv("GIT_CONFIG_COUNT", "0")  # Git talks to the server, not to the folder.
    code, _, err = ccx_mr("fetch", "42")
    assert code == 1 and "needs the scope read_repository" in err
    assert not git(remote.clone, "for-each-ref", "refs/ccx")


def test_fetch_needs_the_history(remote: Remote, ccx_mr: Command, tmp_path: Path) -> None:
    shallow = tmp_path / "shallow"
    source = remote.work.as_uri()
    subprocess.run(["git", "clone", "-q", "--depth", "1", source, str(shallow)], check=True)
    os.environ["CCX_PROJECT_PATH"] = str(shallow)  # The fixture restores it.
    assert "shallow clone" in ccx_mr("fetch", "42")[2]
    (tmp_path / "worktree").mkdir()
    (tmp_path / "worktree/.git").write_text("gitdir: /not/mounted\n")
    os.environ["CCX_PROJECT_PATH"] = str(tmp_path / "worktree")
    assert "git worktree" in ccx_mr("fetch", "42")[2]


@pytest.fixture
def glab(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A glab that records its arguments and input. Returns the record."""
    folder, record = tmp_path / "bin", tmp_path / "glab.txt"
    folder.mkdir()
    script = f"#!/bin/sh\nprintf \"%s\\n\" \"$@\" >'{record}'\ncat >>'{record}'\necho posted\n"
    (folder / "glab").write_text(script)
    (folder / "glab").chmod(0o755)
    monkeypatch.setenv("PATH", f"{folder}{os.pathsep}{os.environ['PATH']}")
    return record


def draft(remote: Remote, text: str, name: str = "a.md") -> str:
    file = remote.clone / ".ccx-review" / name
    file.parent.mkdir(exist_ok=True)
    file.write_text(text)
    return f".ccx-review/{name}"


def test_comment(remote: Remote, ccx_mr: Command, glab: Path) -> None:
    body = draft(remote, "`a > b` breaks $HOME.\n\n/usr/bin is fine, and so is `/merge`.\n")
    code, _, err = ccx_mr("comment", "42", "--body", body)
    assert code == 1 and "ccx-mr fetch 42 first" in err
    fetched(ccx_mr)
    line = ("--file", "app.py", "--line", "2")
    assert ccx_mr("comment", "42", *line, "--body", body) == (0, "posted\n", "")
    arguments, text = glab.read_text().split("--line=2\n")
    expected = ["mr", "note", "create", "42", "--repo", NAME, "--file=app.py"]
    assert arguments.splitlines() == expected
    assert text == (remote.clone / body).read_text().strip()
    ccx_mr("comment", "42", "--file=-x", "--old-line", "1:2", "--body", body)
    assert "--file=-x\n--old-line=1:2\n" in glab.read_text()
    ccx_mr("comment", "42", "--body", body)
    assert "--file" not in glab.read_text()


@pytest.mark.parametrize(
    "text", ["/merge", "Fine.\n/approve\n", "Hi\r\n  /assign @x", "/label ~bug", "```\n/close\n```"]
)
def test_comment_refuses_quick_actions(
    remote: Remote, ccx_mr: Command, glab: Path, text: str
) -> None:
    fetched(ccx_mr)
    code, _, err = ccx_mr("comment", "42", "--body", draft(remote, text))
    assert code == 1 and "quick action" in err and not glab.exists()


def test_comment_refuses(remote: Remote, ccx_mr: Command, glab: Path) -> None:
    fetched(ccx_mr)
    outside = remote.folder / "secret.md"
    outside.write_text("secret")
    draft(remote, "x")
    (remote.clone / ".ccx-review/link.md").symlink_to(outside)
    for body in (
        str(outside),
        "app.py",
        ".ccx-review/../app.py",
        ".ccx-review/link.md",
        ".ccx-review",
    ):
        assert "Write the comment to a file" in ccx_mr("comment", "42", "--body", body)[2], body
    assert "is empty" in ccx_mr("comment", "42", "--body", draft(remote, " \n"))[2]
    body = draft(remote, "x")
    assert ccx_mr("comment", "42", "--line", "2", "--body", body)[0] == 2
    assert ccx_mr("comment", "42", "--file", "a", "--line", "x", "--body", body)[0] == 2
    git(remote.work, "checkout", "-q", "feature")
    remote.head = save(remote.work, "More", new="x = 2\n")
    remote.publish()
    assert "other commits than the reviewed ones" in ccx_mr("comment", "42", "--body", body)[2]
    assert not glab.exists()


def test_comment_without_glab(
    remote: Remote, ccx_mr: Command, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    fetched(ccx_mr)
    (tmp_path / "only-git").mkdir()
    (tmp_path / "only-git/git").symlink_to(shutil.which("git") or "")
    monkeypatch.setenv("PATH", str(tmp_path / "only-git"))
    code, _, err = ccx_mr("comment", "42", "--body", draft(remote, "x"))
    assert code == 1 and "glab is not in the container's image" in err


def test_netcheck(remote: Remote, monkeypatch: pytest.MonkeyPatch) -> None:
    assert netcheck.gitlab_unlisted() == "404"  # An answer from GitLab itself.
    monkeypatch.setenv("GITLAB_API_HOST", "127.0.0.1:1")
    assert netcheck.gitlab_unlisted().startswith("no answer")


# --- Everything together ---


@pytest.mark.skipif(
    os.environ.get("CCX_RUN_DOCKER_TESTS") != "1", reason="Opt in with CCX_RUN_DOCKER_TESTS=1"
)
def test_with_the_real_gateway(
    settings: Settings, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The real image, gateway, glab and git against a fake GitLab that knows only the real token."""
    owner = tmp_path.stat()
    monkeypatch.setattr(os, "getuid", lambda: owner.st_uid)
    monkeypatch.setattr(os, "getgid", lambda: owner.st_gid or 1000)
    remote = Remote(tmp_path / "gitlab", tmp_path / "clone")
    server = f"ccx-test-gitlab-{uuid.uuid4().hex[:8]}"
    git(remote.clone, "remote", "set-url", "origin", f"http://{server}:8000/{NAME}.git")
    # nginx does not start if it cannot find the inference endpoint. Nothing uses it here.
    monkeypatch.setenv("INFERENCE_API_BASE_URL", "http://host.docker.internal:9/v1")
    monkeypatch.setenv("GITLAB_URL", f"http://{server}:8000")
    monkeypatch.setenv("GITLAB_TOKEN", TOKEN)
    app = Application(settings, SubprocessRunner())
    project = Project.from_path(remote.clone, "none")

    def docker(*args: str, ok: bool = True) -> str:
        result = subprocess.run(["docker", *args], capture_output=True, text=True)
        assert (result.returncode == 0) is ok, result.stdout + result.stderr
        return result.stdout + result.stderr

    def agent(*args: str, ok: bool = True) -> str:
        return docker("exec", "-w", project.mount, project.container, *args, ok=ok)

    try:
        app.open(project.path, prepare_only=True, tools="none")  # Works while GitLab is down.
        assert "does not answer" in agent("ccx-mr", "check", ok=False)
        docker(
            *("run", "-d", "--name", server, "--network", "ccx-egress"),
            *("-v", f"{Path(fake_gitlab.__file__)}:/fake_gitlab.py:ro"),
            *("-v", f"{remote.folder}:/gitlab", app.docker.image_tag("none")),
            *("python", "/fake_gitlab.py", "/gitlab", TOKEN, "8000"),
        )
        for _ in range(20):
            time.sleep(1)
            if (
                subprocess.run(
                    ["docker", "exec", project.container, "ccx-mr", "check"], capture_output=True
                ).returncode
                == 0
            ):
                break
        assert NAME in agent("ccx-mr", "check")
        # glab by itself, as the agent uses it.
        assert "Add tax" in agent("glab", "mr", "list", "-R", NAME)
        assert "Doubles it" in agent(
            "glab", "mr", "view", "42", "-R", NAME, "--comments", "-F", "json"
        )
        agent("glab", "mr", "diff", "42", "-R", NAME)
        assert "Add tax" in agent("glab", "mr", "view", "42")  # It finds the project by itself.

        result = json.loads(agent("ccx-mr", "fetch", "42"))
        assert result["head"] == remote.head and result["merge"]["conflicts"] == []
        body = draft(remote, "This `>` breaks callers.")
        print(agent("ccx-mr", "comment", "42", "--file", "app.py", "--line", "2", "--body", body))
        print(agent("ccx-mr", "comment", "42", "--body", body))
        posts = [e for e in remote.requests() if e["request"].startswith("POST /api")]
        inline, general = (json.loads(entry["body"]) for entry in posts)
        assert inline["body"] == general["body"] == "This `>` breaks callers."
        position = inline["position"]
        assert (position["new_path"], position["new_line"]) == ("app.py", 2)
        assert position["head_sha"] == remote.head and "position" not in general

        # The gateway stops what the agent must not do, whichever way it asks.
        count = len(remote.requests())
        for args in (
            ("glab", "mr", "merge", "42", "-R", NAME, "--yes"),
            ("glab", "mr", "approve", "42", "-R", NAME),
            ("glab", "api", "user"),
            ("glab", "api", f"projects/{ENCODED}/variables"),
            ("git", "push", f"http://gitlab-api:8082/{NAME}.git", "HEAD:refs/heads/x"),
        ):
            agent(*args, ok=False)
        later = [entry["request"] for entry in remote.requests()[count:]]
        assert all(
            request.startswith("GET ") and "/merge_requests/42" in request for request in later
        )
        checks = json.loads(agent("python", "-m", "ccx.runtime.netcheck", "--skip-milvus"))
        assert checks["gitlab_unlisted"] == "refused"
        assert TOKEN not in agent(
            "sh", "-c", "env; cat /ccx-config/opencode.json; glab config get token || true"
        )
        for entry in remote.requests():
            assert DUMMY_KEY not in json.dumps(entry)
    finally:
        subprocess.run(["docker", "rm", "-f", server], capture_output=True)
        app.close(project)
        subprocess.run(["docker", "volume", "rm", project.volume], capture_output=True)


def test_runtime_env_without_a_policy(settings: Settings, project: Project) -> None:
    write_project_files(settings, project, settings.home / "state", {}, {})
    assert "GITLAB" not in (settings.home / "state/runtime.env").read_text()
