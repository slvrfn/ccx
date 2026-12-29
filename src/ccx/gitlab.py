"""Which GitLab projects a repository belongs to, and whether its agents can reach them.

The token stays in the service gateway (see render.py), which serves only the projects found here.
Agents use it with ``ccx-mr`` and ``glab``; see runtime/merge_request.py and docs/architecture.md.
"""

import re
import shutil
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlsplit

from ccx.config import Settings
from ccx.errors import CcxError
from ccx.process import Runner, SubprocessRunner
from ccx.runtime.merge_request import PROJECT

SCP = re.compile(r"(?:[^@/\s]+@)?(\[[^\]/\s]+\]|[^:/\s]+):(?!//)(.+)")


@dataclass(frozen=True)
class Access:
    """The projects that agents can reach, or the problem if there are none."""

    url: str = ""
    projects: tuple[str, ...] = ()
    problem: str = ""

    @property
    def host(self) -> str:
        """The name of the instance, with a port if it is not the usual one."""
        return urlsplit(self.url).netloc


def parse_remote(url: str) -> tuple[str, str] | None:
    """The host and the project of a Git remote, or None if it cannot be a GitLab project."""
    if "://" in url:
        try:
            parsed = urlsplit(url)
            host, path = parsed.hostname or "", parsed.path
        except ValueError:
            return None
    elif match := SCP.fullmatch(url):
        host, path = match.group(1).strip("[]").lower(), match.group(2)
    else:
        return None  # A local folder.
    project = path.strip("/").removesuffix(".git")
    if not host or not PROJECT.fullmatch(project) or {".", ".."} & set(project.split("/")):
        return None
    return host, project


def _remotes(root: Path, runner: Runner) -> Iterator[tuple[str, str]]:
    if not shutil.which("git"):
        return
    # The repository's own git config may name a program to run; do not run it on the host.
    args = ["git", "-c", "core.fsmonitor=false", "-C", str(root), "remote", "-v"]
    try:
        output = runner.run(args, timeout=30).stdout
    except CcxError:
        return  # Not a git repository.
    for line in output.splitlines():
        url = re.sub(r" \((?:fetch|push)\).*$", "", line.partition("\t")[2])
        if found := parse_remote(url):
            yield found


def find(settings: Settings, root: Path, runner: Runner | None = None) -> Access:
    """What agents in this repository can reach. Never contacts GitLab."""
    url, env = settings.gitlab_url(), settings.home / ".env"
    if missing := [key for key in ("GITLAB_URL", "GITLAB_TOKEN") if not settings.get(key)]:
        return Access(
            problem=f"No access to GitLab. On your computer, set {' and '.join(missing)} in {env}, "
            "then run ccx open again."
        )
    remotes = list(dict.fromkeys(_remotes(root, runner or SubprocessRunner())))
    host = urlsplit(url).hostname
    projects = tuple(project for name, project in remotes if name == host)
    if projects:
        return Access(url, projects)
    others = ", ".join(sorted({name for name, _ in remotes})) or "none"
    return Access(
        problem=f"No Git remote of this repository is on {host}, the host of GITLAB_URL (hosts of "
        f"its remotes: {others}). Add a remote with the project's URL, or correct GITLAB_URL in "
        f"{env}, then run ccx open again."
    )
