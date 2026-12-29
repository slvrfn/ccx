"""Merge requests of the repository's GitLab projects, for the agent mr-reviewer.

    ccx-mr check                       whether GitLab can be reached, or why not
    ccx-mr fetch 42                    get the merge request and its destination branch
    ccx-mr comment 42 --body DRAFT     post one comment, with --file and --line on a changed line

The container has no GitLab token. Every request goes to the service gateway, which adds it and
refuses what reviews do not need. fetch writes objects and refs/ccx/mr/* only, never a branch or file.
The image may have no packages but filelock, so this module must not import ccx.config.
"""

import argparse
import json
import os
import re
import subprocess
import sys
from collections.abc import Sequence
from pathlib import Path
from typing import Any
from urllib.error import HTTPError
from urllib.parse import quote, urlsplit
from urllib.request import ProxyHandler, build_opener

from ccx.errors import CcxError
from ccx.runtime.state import root

SCRATCH = ".ccx-review"  # Drafts of comments, in the repository because agents write them.
# A project with its groups. The gateway builds its allowlist from it.
PROJECT = re.compile(r"[a-z0-9_.][\w.-]*(?:/[a-z0-9_.][\w.-]*)+", re.ASCII | re.IGNORECASE)
TIMEOUT_SECONDS = 600  # The first fetch of a large repository can take long.
LISTED = 100  # Longest list of commits or differing files in the output.
# A line that GitLab would run instead of showing it, such as "/merge" or "/assign @someone".
QUICK_ACTION = re.compile(r"\s*/[A-Za-z]\w*(?:\s|$)")
REFERENCE = re.compile(rf"(?:({PROJECT.pattern})?!)?([1-9][0-9]*)", re.ASCII | re.IGNORECASE)
LINK = re.compile(r"/(.+?)/(?:-/)?merge_requests/([1-9][0-9]*)(?:/.*)?")
REOPEN = "then run ccx open again on your computer."


def run(args: Sequence[str], *, text: str | None = None, ok: Sequence[int] = (0,)) -> str:
    """Run a program in the repository and return its output."""
    environment = {**os.environ, "GIT_TERMINAL_PROMPT": "0", "LC_ALL": "C", "NO_COLOR": "1"}
    try:
        result = subprocess.run(
            list(args),
            cwd=root(),
            env=environment,
            input=text or "",
            capture_output=True,
            encoding="utf-8",
            errors="replace",
            timeout=TIMEOUT_SECONDS,
            check=False,
        )
    except FileNotFoundError:
        raise CcxError(
            f"{args[0]} is not in the container's image. If you edited the Dockerfile in the ccx "
            f"home, merge the lines about {args[0]} from ccx's own copy, {REOPEN}"
        ) from None
    except subprocess.TimeoutExpired:
        raise CcxError(f"{args[0]} did not finish within {TIMEOUT_SECONDS} seconds.") from None
    if result.returncode not in ok:
        raise CcxError(f"{args[0]} failed: {(result.stderr or result.stdout).strip()[-2000:]}")
    return result.stdout


def git(*args: str, ok: Sequence[int] = (0,)) -> str:
    # Nothing that the repository's git config names may run, and no maintenance may start.
    options = (
        "core.hooksPath=/dev/null",
        "core.fsmonitor=false",
        "gc.auto=0",
        "maintenance.auto=0",
    )
    return run(["git", *(part for option in options for part in ("-c", option)), *args], ok=ok)


def names(output: str) -> list[str]:
    return [name for name in output.split("\0") if name]


def projects() -> list[str]:
    """The repository's GitLab projects. Fails with the reason if agents have no access."""
    found = [name for name in os.environ.get("CCX_GITLAB_PROJECTS", "").split(",") if name]
    if not found:
        problem = os.environ.get("CCX_GITLAB_PROBLEM")
        raise CcxError(
            problem or f"This project has no access to GitLab. Set GITLAB_TOKEN, {REOPEN}"
        )
    return found


def get(project: str, path: str = "") -> Any:
    """Read from GitLab's API through the gateway."""
    address = os.environ["GITLAB_API_HOST"]
    url = f"http://{address}/api/v4/projects/{quote(project, safe='')}{path}"
    gitlab = os.environ["CCX_GITLAB_URL"]
    try:
        with build_opener(ProxyHandler({})).open(url, timeout=60) as response:
            return json.load(response)
    except HTTPError as exc:
        with exc:
            detail = exc.read(300).decode(errors="replace").strip()
        if exc.code == 401:
            reason = (
                f"{gitlab} rejects the token. It may have expired. Set a new GITLAB_TOKEN, {REOPEN}"
            )
        elif exc.code in (403, 404):
            reason = (
                f"{gitlab} does not show {project}{path} to this token ({exc.code}). Either it does "
                "not exist, or the token lacks access to the project or the scope read_api."
            )
        elif exc.code in (502, 504):
            reason = f"{gitlab} does not answer. Check the network, a VPN, and its TLS certificate."
        else:
            reason = f"{gitlab} answered {exc.code}: {detail}"
        raise CcxError(reason) from None
    except (OSError, ValueError) as exc:
        raise CcxError(f"No usable answer about {project} from {gitlab}: {exc}") from None


def identify(reference: str, project: str | None) -> tuple[str, int]:
    """The project and number for 42, !42, group/project!42 or a merge request's URL."""
    known = projects()
    if "://" in reference:
        link, home = urlsplit(reference), urlsplit(os.environ["CCX_GITLAB_URL"])
        match = LINK.fullmatch(link.path)
        if not match or link.hostname != home.hostname:
            raise CcxError(f"{reference} is not a merge request on {home.geturl()}.")
    else:
        match = REFERENCE.fullmatch(reference)
        if not match:
            raise CcxError(f"{reference!r} is not a merge request. Use its number or its URL.")
    named, number = match.group(1) or project, int(match.group(2))
    if named is None:
        if len(known) > 1:
            raise CcxError(
                f"This repository has several GitLab projects: {', '.join(known)}. Add "
                "--project with one of them, or use the URL."
            )
        named = known[0]
    if named not in known:
        raise CcxError(
            f"Merge request {number} belongs to {named}, but this repository's GitLab projects are "
            f"{', '.join(known)}. Open the repository that it belongs to, or add a remote for it."
        )
    return named, number


def check() -> dict[str, Any]:
    """Which projects the token can read. Fails if there is none."""
    readable, problems = [], []
    for project in projects():
        try:
            get(project)
            readable.append(project)
        except CcxError as exc:
            problems.append(str(exc))
    if not readable:
        raise CcxError("\n".join(dict.fromkeys(problems)))
    return {"gitlab": os.environ["CCX_GITLAB_URL"], "projects": readable, "problems": problems}


def require_history() -> None:
    try:
        shallow = git("rev-parse", "--is-shallow-repository").strip()
    except CcxError:
        raise CcxError(
            "The container cannot read this repository's Git data. In a git worktree or a "
            "submodule it is outside the opened folder. Open the main checkout with ccx instead."
        ) from None
    if shallow == "true":
        raise CcxError(
            "This is a shallow clone, so the common history with the destination branch may be "
            "missing. Run git fetch --unshallow on your computer, then try again."
        )


def commit(name: str) -> str | None:
    """The commit that a name leads to, if it is in the repository."""
    output = git(
        "rev-parse", "--verify", "--quiet", "--end-of-options", f"{name}^{{commit}}", ok=(0, 1, 128)
    )
    return output.strip() or None


def refs(number: int) -> tuple[str, str]:
    return f"refs/ccx/mr/{number}/target", f"refs/ccx/mr/{number}/head"


def download(project: str, number: int, mr: dict[str, Any]) -> None:
    """Point the two refs at the destination and at the merge request's last commit."""
    target, head = refs(number)
    source = f"http://{os.environ['GITLAB_API_HOST']}/{project}.git"
    options = ("--quiet", "--no-tags", "--no-write-fetch-head", "--no-recurse-submodules")
    try:
        git("fetch", *options, source, f"+refs/merge-requests/{number}/head:{head}")
    except CcxError as exc:
        # GitLab asks for other credentials. The API accepted the token just before.
        if "could not read Username" in str(exc) or " 403" in str(exc):
            raise CcxError(
                "GitLab does not let this token fetch code. It needs the scope read_repository and "
                f"at least the role Reporter. Set a new GITLAB_TOKEN, {REOPEN}"
            ) from None
        raise
    merged = mr["state"] == "merged"
    try:
        git("fetch", *options, source, f"+refs/heads/{mr['target_branch']}:{target}")
    except CcxError:
        if not merged:
            raise
    if merged:
        # The branch contains the changes by now. Use the destination as it was before the merge.
        recorded = mr.get("diff_refs") or {}
        before = [recorded[key] for key in ("start_sha", "base_sha") if recorded.get(key)]
        found = next(filter(None, map(commit, before)), None)
        if found is None:
            raise CcxError("The destination from before the merge is no longer available.")
        git("update-ref", target, found)


def changed_files(base: str, head: str) -> list[dict[str, str]]:
    parts = iter(names(git("diff", "--no-ext-diff", "--name-status", "-M", "-z", base, head, "--")))
    files = []
    for status in parts:
        entry = {"status": status[0], "path": next(parts)}
        if status[0] in "RC":
            entry = {"status": status[0], "old_path": entry["path"], "path": next(parts)}
        files.append(entry)
    return files


def trial_merge(target: str, head: str) -> dict[str, Any]:
    """What a merge would give, as a tree in the object database. Changes no branch or file."""
    output = git(
        "merge-tree", "--write-tree", "--name-only", "--no-messages", "-z", target, head, ok=(0, 1)
    )
    tree, *conflicts = names(output)
    return {"tree": tree, "conflicts": conflicts}


def local_state(target: str) -> dict[str, Any]:
    """How the files that search tools see differ from the destination."""
    files = names(git("diff", "--no-ext-diff", "--no-textconv", "--name-only", "-z", target, "--"))
    return {
        "branch": git("branch", "--show-current").strip() or None,
        "commit": commit("HEAD"),
        "files_that_differ_from_target": len(files),
        "first_of_them": files[:LISTED],
    }


def fetch(project: str, number: int) -> dict[str, Any]:
    require_history()
    mr = get(project, f"/merge_requests/{number}")
    download(project, number, mr)
    target, head = (commit(name) or "" for name in refs(number))
    base = git("merge-base", target, head, ok=(0, 1)).strip()
    if not base:
        raise CcxError("The merge request and its destination branch have no common history.")
    log = git("log", f"--max-count={LISTED}", "--format=%H %s", f"{base}..{head}", "--")
    return {
        "project": project,
        "number": number,
        **{key: mr.get(key) for key in ("web_url", "title", "state", "draft", "description")},
        "author": (mr.get("author") or {}).get("username"),
        "source_branch": mr.get("source_branch"),
        "target_branch": mr["target_branch"],
        "refs": dict(zip(("target", "head"), refs(number), strict=True)),
        "target": target,
        "head": head,
        "base": base,
        "commits": log.splitlines(),
        "files": changed_files(base, head),
        "merge": trial_merge(target, head),
        "local_checkout": local_state(target),
    }


def draft(path: Path) -> str:
    """The text of a comment, if it is safe to post."""
    folder = (root() / SCRATCH).resolve()
    file = (root() / path).resolve()
    if folder.parent != root() or not file.is_relative_to(folder) or not file.is_file():
        raise CcxError(f"Write the comment to a file in {SCRATCH}/ and pass its path with --body.")
    try:
        text = file.read_text(encoding="utf-8").strip()
    except UnicodeDecodeError:
        raise CcxError(f"{path} is not UTF-8 text.") from None
    if not text:
        raise CcxError(f"{path} is empty.")
    for line in text.splitlines():
        if QUICK_ACTION.match(line):
            raise CcxError(
                f"GitLab would run this line as a quick action: {line.strip()!r}. Put it in "
                "backticks within a sentence, or reword it."
            )
    return text


def comment(project: str, number: int, options: argparse.Namespace) -> str:
    text = draft(options.body)
    reviewed = commit(refs(number)[1])
    if reviewed is None:
        raise CcxError(f"Run ccx-mr fetch {number} first.")
    current = get(project, f"/merge_requests/{number}").get("sha")
    if current != reviewed:
        raise CcxError(
            f"Merge request {number} has other commits than the reviewed ones ({current} instead "
            f"of {reviewed}). Run ccx-mr fetch {number} again and check the finding."
        )
    args = ["glab", "mr", "note", "create", str(number), "--repo", project]
    if options.file:
        args.append(f"--file={options.file}")
    if options.line:
        args.append(f"--line={options.line}")
    if options.old_line:
        args.append(f"--old-line={options.old_line}")
    return run(args, text=text).strip()


def lines(value: str) -> str:
    if not re.fullmatch(r"[1-9][0-9]*(?::[1-9][0-9]*)?", value):
        raise argparse.ArgumentTypeError("use a line such as 12, or a range such as 12:15")
    return value


def parser() -> argparse.ArgumentParser:
    result = argparse.ArgumentParser(prog="ccx-mr", description="Review GitLab merge requests.")
    commands = result.add_subparsers(dest="command", required=True)
    commands.add_parser("check", help="check the access to GitLab")
    for name, text in (
        ("fetch", "get a merge request and its destination branch, and describe them as JSON"),
        ("comment", "post one comment"),
    ):
        command = commands.add_parser(name, help=text)
        command.add_argument("merge_request", help="its number or URL")
        command.add_argument("--project", help="group/project, if the repository has several")
    command.add_argument("--body", type=Path, required=True, help=f"file in {SCRATCH}/")
    command.add_argument("--file", help="path of a changed file; without it, a general comment")
    side = command.add_mutually_exclusive_group()
    side.add_argument("--line", type=lines, help="line or range in the new version")
    side.add_argument("--old-line", type=lines, help="removed line in the old version")
    return result


def main() -> None:
    arguments = parser()
    options = arguments.parse_args()
    if options.command == "comment" and not options.file and (options.line or options.old_line):
        arguments.error("--line and --old-line need --file")
    try:
        if options.command == "check":
            print(json.dumps(check(), indent=2))
            return
        project, number = identify(options.merge_request, options.project)
        if options.command == "fetch":
            print(json.dumps(fetch(project, number), indent=2, ensure_ascii=False))
        else:
            print(comment(project, number, options))
    except CcxError as exc:
        print(f"ccx-mr: {exc}", file=sys.stderr)
        raise SystemExit(1) from None


if __name__ == "__main__":
    main()
