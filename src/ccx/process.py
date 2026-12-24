"""Only boundary allowed to launch shell commands; never uses shell=True."""

import os
import subprocess
import threading
import traceback
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Protocol, TextIO

from ccx.errors import CcxError


@dataclass(frozen=True)
class Result:
    stdout: str = ""
    stderr: str = ""
    returncode: int = 0


class Runner(Protocol):
    def run(
        self,
        args: Sequence[str],
        *,
        env: Mapping[str, str] | None = None,
        capture: bool = True,
        timeout: float | None = 120,
        stream: bool = False,
    ) -> Result: ...


class SubprocessRunner:
    def run(
        self,
        args: Sequence[str],
        *,
        env: Mapping[str, str] | None = None,
        capture: bool = True,
        timeout: float | None = 120,
        stream: bool = False,
    ) -> Result:
        merged_env = {**os.environ, **(env or {})}
        if stream:
            return self._run_streamed(list(args), merged_env, timeout)
        try:
            result = subprocess.run(
                list(args),
                env=merged_env,
                capture_output=capture,
                text=True,
                timeout=timeout,
                check=False,
            )
        except FileNotFoundError as exc:
            traceback.print_exc()
            raise CcxError(
                f"Executable not found: {args[0]}. Install Docker with Compose v2."
            ) from exc
        except subprocess.TimeoutExpired as exc:
            traceback.print_exc()
            raise CcxError(f"{args[0]} timed out after {timeout}s.") from exc
        if result.returncode:
            # Never print full argv/environment: these may contain secrets.
            raise CcxError(
                f"{args[0]} failed (exit {result.returncode}): {(result.stderr or '')[-2000:]}"
            )
        return Result(result.stdout or "", result.stderr or "", result.returncode)

    def _run_streamed(
        self, args: list[str], env: Mapping[str, str], timeout: float | None
    ) -> Result:
        """Stream merged stdout/stderr to the console live while capturing it.

        Used for long, user-visible steps (e.g. semantic graph extraction) so
        progress is not swallowed. A watchdog enforces the timeout by killing
        the child, matching the non-streaming path's failure semantics.
        """
        try:
            proc = subprocess.Popen(
                args, env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True
            )
        except FileNotFoundError as exc:
            traceback.print_exc()
            raise CcxError(
                f"Executable not found: {args[0]}. Install Docker with Compose v2."
            ) from exc
        assert proc.stdout is not None
        collected: list[str] = []
        reader = threading.Thread(target=_pump, args=(proc.stdout, collected), daemon=True)
        reader.start()
        try:
            proc.wait(timeout=timeout)
        except subprocess.TimeoutExpired as exc:
            proc.kill()
            reader.join(timeout=5)
            traceback.print_exc()
            raise CcxError(f"{args[0]} timed out after {timeout}s.") from exc
        reader.join(timeout=5)
        returncode = proc.returncode or 0
        output = "".join(collected)
        if returncode:
            raise CcxError(f"{args[0]} failed (exit {returncode}): {output[-2000:]}")
        return Result(output, "", returncode)


def _pump(stream: TextIO, collected: list[str]) -> None:
    with stream:
        for line in stream:
            print(line, end="", flush=True)
            collected.append(line)
