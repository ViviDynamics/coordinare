"""Bounded supervisor; the host removes the whole container after each command."""
from __future__ import annotations

import contextlib
import json
import os
import selectors
import signal
import subprocess
import sys
import time
from typing import Any

from coordinare_service_inference.environment.models import (
    UNRESOLVED_PROBE_REFERENCE,
    environment_order,
)
from coordinare_service_inference.environment.runner import (
    _expand,
    _unresolved_name,
    command_tmpdir,
)

from .runtime_cli import run_cli
from .runtime_observation import PrivateTeardownError, observe_private


def command_environment(command: dict[str, Any], *, runtime_env: dict[str, str] | None = None,
                        roots: dict[str, str] | None = None) -> dict[str, str]:
    roots = roots or {"repo":"/repo", "cache":"/cache", "scratch":"/scratch"}
    env = {"PATH":os.environ.get("PATH", os.defpath), "HOME":roots['scratch'], "TMPDIR":roots['scratch'], "LANG":"C.UTF-8"}
    # The same temporary directory a manifest command gets, so a probe observes what an install will.
    command_tmpdir(env)
    declared = command.get("env", {})
    for key in environment_order(declared):
        if key in {"BASH_ENV", "ENV"}:
            message = "probe shell startup hooks are forbidden"
            raise ValueError(message)
        env[key] = _expand(declared[key], roots, env)
    if runtime_env is not None:
        env.update({key: value for key, value in runtime_env.items() if key != "PATH"})
        env["PATH"] = runtime_env["COORDINARE_ENV_RUNTIME_BIN"]+os.pathsep+env["PATH"]
    return env


def capture(process: subprocess.Popen[bytes], deadline: float) -> tuple[bytes, bool, bool]:
    output = bytearray()
    truncated = False
    if process.stdout is None:
        return bytes(output), False, False
    with selectors.DefaultSelector() as selector:
        selector.register(process.stdout, selectors.EVENT_READ)
        while selector.get_map():
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return bytes(output), truncated, True
            for key, _ in selector.select(remaining):
                chunk = os.read(key.fd, 8192)
                if not chunk:
                    selector.unregister(key.fileobj)
                    continue
                room = max(0, 16384 - len(output))
                output.extend(chunk[:room])
                truncated |= len(chunk) > room
    return bytes(output), truncated, False


def execute(command: dict[str, Any], seconds: float, *, runtime_env: dict[str, str] | None = None,
            roots: dict[str, str] | None = None) -> dict[str, Any]:
    result = {"id":command["id"], "status":"execution_error", "exit_code":None, "output":"", "truncated":False}
    roots = roots or {"repo":"/repo", "cache":"/cache", "scratch":"/scratch"}
    process = None
    try:
        env = command_environment(command, runtime_env=runtime_env, roots=roots)
        # When the batch's remaining time, not the command's own timeout, is the deadline that expires, the command
        # was cut short by the batch: that is no observation of its timeout.
        batch_bound = seconds < command["timeout_seconds"]
        deadline = time.monotonic() + min(seconds, command["timeout_seconds"])
        process = subprocess.Popen(  # noqa: S603, RUF100 - isolated argv; S603 is enforced by the separate ratchet
            [_expand(value, roots, env) for value in command["argv"]],
            cwd=_expand(command.get("cwd", "{repo}"), roots, env), env=env,
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, start_new_session=True)
        output, truncated, expired = capture(process, deadline)
        result.update(output=output.decode("utf-8", errors="ignore"), truncated=truncated)
        try:
            code = process.wait(timeout=max(0, deadline-time.monotonic()))
            result.update(status="completed", exit_code=code)
        except subprocess.TimeoutExpired:
            expired = True
        if expired and batch_bound:
            result.update(status="execution_error", exit_code=None,
                          output="probe batch time ran out while this probe ran")
        elif expired:
            result.update(status="timed_out", exit_code=None)
    except FileNotFoundError:
        result.update(status="completed", exit_code=127, output="executable or working directory unavailable")
    except PermissionError:
        # An observation, as a shell reports it: a PATH entry this user cannot search (the base image's
        # /root/.local/bin for the unprivileged carrier) makes the lookup of an absent tool fail with EACCES rather
        # than ENOENT. nare-native-012 lost its probe batch to reading that as a probe machinery failure.
        result.update(status="completed", exit_code=127,
                      output="executable or working directory unavailable or not accessible to this user")
    except (OSError, ValueError) as exc:
        if isinstance(exc, ValueError) and (name := _unresolved_name(exc)):
            # The command as written cannot start, which is what an install carrying it would meet: the author's to
            # correct, with the other probes' observations kept. Dettmore resume-056d lost its batch, and the attempt,
            # to dpkg-query's own ${Package} format text read as a probe machinery failure.
            result.update(status="completed", exit_code=127, output=UNRESOLVED_PROBE_REFERENCE.format(name=name.strip()))
        else:
            result["output"] = "probe process or environment could not be resolved"
    finally:
        if process is not None:
            with contextlib.suppress(ProcessLookupError):
                os.killpg(process.pid, signal.SIGKILL)
            if process.stdout is not None:
                process.stdout.close()
            with contextlib.suppress(subprocess.TimeoutExpired):
                process.wait(timeout=1)
    return result


def _private_results(data: dict[str, Any]) -> list[dict[str, Any]]:
    """One command's private observation. A guest that cannot start or runs out of time is that command's result,
    reported by exception class only; an unconfirmed teardown still fails the whole probe."""
    command_id = data["commands"][0]["id"] if data.get("commands") else "unknown"
    try:
        return run_cli(observe_private(data))
    except PrivateTeardownError:
        raise
    except TimeoutError:
        # The guest, not the command, ran out of time: nothing was observed. A command that outlives its own timeout
        # inside the guest is reported timed_out by execute(); this one must not read as that observation.
        return [{"id": command_id, "status": "execution_error", "exit_code": None,
                 "output": "private probe guest unavailable: TimeoutError", "truncated": False}]
    except (OSError, RuntimeError, ValueError) as exc:
        return [{"id": command_id, "status": "execution_error", "exit_code": None,
                 "output": f"private probe guest unavailable: {type(exc).__name__}", "truncated": False}]


def main() -> None:
    data = json.load(sys.stdin)
    if data.get("runtime") is not None:
        sys.stdout.write(json.dumps(_private_results(data))+"\n")
        return
    deadline = time.monotonic() + min(120, data["seconds"])
    results = []
    for command in data["commands"]:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            # Never started: the batch's time ran out first, so there is no observation of this command.
            results.append({"id":command["id"], "status":"execution_error", "exit_code":None,
                            "output":"probe batch time ran out before this probe started", "truncated":False})
        else:
            results.append(execute(command, remaining, runtime_env=data.get("runtime_environment"), roots=data.get('roots')))
    sys.stdout.write(json.dumps(results) + "\n")


if __name__ == "__main__":
    main()
