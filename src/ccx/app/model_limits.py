"""Compare the context and output limits of models with the inference server."""

import json
import sys
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from typing import Any

from ccx.config import Settings
from ccx.containers.docker import Docker
from ccx.errors import CcxError
from ccx.project import (
    Project,
)

CONTEXT_SIZES = "/opt/ccx/ccx/runtime/context-sizes/sizes.mjs"


@dataclass(frozen=True)
class ContextSize:
    """Comparison of a model's stored context size with the inference server."""

    model: str
    stored: int | None
    server: int | None


@dataclass(frozen=True)
class OutputLimit:
    """A model whose output limit is unknown. The limit must be below the context size."""

    model: str
    context: int
    default: int


def check_context_size(
    docker: Docker,
    settings: Settings,
    project: Project,
    decide: Callable[[ContextSize], int | None] | None,
    decide_output: Callable[[OutputLimit], int | None] | None = None,
    *,
    ask: bool,
    was_running: bool = False,
    others: Iterable[str] = (),
) -> None:
    """Compare the stored context sizes of the default model and others with the server.

    With ask, also ask for limits that neither side knows. OpenCode runs the same check at
    startup and for every other selected model, but not for the models of agents. others are
    those.
    """
    default = settings.get("INFERENCE_MODEL")
    for model in dict.fromkeys([*([default] if default else []), *others]):
        _check_model_size(docker, settings, project, model, decide, decide_output, ask, was_running)


def _check_model_size(
    docker: Docker,
    settings: Settings,
    project: Project,
    model: str,
    decide: Callable[[ContextSize], int | None] | None,
    decide_output: Callable[[OutputLimit], int | None] | None,
    ask: bool,
    was_running: bool,
) -> None:
    result = _limits(docker, project, model)
    if result is None:
        return
    state, size = result["state"], ContextSize(model, result["stored"], result["server"])
    if state == "kept":
        print(
            f"Note: {model} uses the stored context size of {size.stored} tokens; "
            f"the server reports {size.server}.",
            file=sys.stderr,
        )
    if state == "mismatch" or (state == "missing" and ask):
        if decide is None:
            detail = (
                f"the stored context size is {size.stored} tokens, but the server reports "
                f"{size.server}"
                if state == "mismatch"
                else "the server reports no context size, and none is stored"
            )
            default = model == settings.get("INFERENCE_MODEL")
            later = "OpenCode asks at startup" if default else "ccx open asks in a terminal"
            print(f"Warning: {model}: {detail}. {later}.", file=sys.stderr)
            return
        chosen = _decided(docker, project, decide(size), was_running)
        args = [str(chosen)] + ([str(size.server)] if size.server else [])
        if not _save_limit(docker, project, ["set", model, *args]):
            return
        if ask and decide_output:  # The default output limit depends on the new size.
            result = _limits(docker, project, model) or {}
    if ask and decide_output and result.get("askOutput"):
        limit = OutputLimit(model, result["stored"], result["outputDefault"])
        chosen = _decided(docker, project, decide_output(limit), was_running)
        _save_limit(docker, project, ["set-output", model, str(chosen)])


def _save_limit(docker: Docker, project: Project, args: list[str]) -> bool:
    try:
        docker.exec(project, ["node", CONTEXT_SIZES, *args])
    except CcxError as exc:
        print(f"Warning: the limit of {args[1]} was not saved: {exc}", file=sys.stderr)
        return False  # Never block opening; OpenCode asks again.
    return True


def _limits(docker: Docker, project: Project, model: str) -> dict[str, Any] | None:
    """Result of the check in context-sizes/sizes.mjs, or None if it failed."""
    try:
        output = docker.exec(project, ["node", CONTEXT_SIZES, "check", model]).stdout
        result = json.loads(output)
        return result if {"state", "stored", "server"} <= result.keys() else None
    except (CcxError, ValueError, AttributeError):
        return None  # Never block opening; OpenCode checks again.


def _decided(docker: Docker, project: Project, chosen: int | None, was_running: bool) -> int:
    if chosen is None:
        if not was_running:  # Otherwise another session may be using the containers.
            docker.remove(project)
        raise CcxError("Cancelled; no further model limits were changed.")
    return chosen
