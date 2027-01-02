"""Execute accepted argv declarations; child output never controls trusted outcomes."""

from __future__ import annotations

import argparse
import asyncio
import base64
import binascii
import contextlib
import contextvars
import functools
import json
import os
import re
import secrets
import shutil
import signal
import stat
import sys
import tempfile
import time
from graphlib import TopologicalSorter
from pathlib import Path
from typing import TYPE_CHECKING, Any

from .cache_links import (
    CHECKOUT_GUIDANCE,
    LINK_GUIDANCE,
    EscapingLink,
    cache_links,
    checkout_references,
    escaping_links,
)
from .cache_links import describe as describe_links
from .models import CheckResult, Command, EnvironmentManifest, VerificationReport, environment_order
from .runtime_cli import run_cli

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Callable, Collection, Iterator, Mapping, Sequence

    from .install_reuse import InstallReuse
    from .runtime import RuntimeArtifactReceipt, TrialReceipt
    from .runtime_supervisor import RuntimeLease

OUTPUT_LIMIT = 4096
# Error lines earlier than the kept tail (Dettmore e2e-45: "OpenSSL is not available" scrolled out behind a long
# rubygems backtrace, so the repair saw only stack frames). A bounded excerpt keeps them in the reported output.
ERROR_EXCERPT_LINES = 8
ERROR_EXCERPT_LINE_BYTES = 240
ERROR_EXCERPT_LIMIT = 1024
# A cut output keeps its first lines too, within the same OUTPUT_LIMIT, and says where its middle was cut.
OUTPUT_HEAD_LIMIT = 1024
OUTPUT_CUT = b"\n[... middle of the output cut]"
EARLIER_ERRORS = b"\n[error lines from earlier output]\n"
OUTPUT_TAIL = b"\n[... output tail]\n"
_ERROR_LINE = re.compile(rb"(?i)\b(error|fatal|failed|failure|exception|not available|not found|cannot|could not|denied)\b")
_STACK_FRAME = re.compile(rb"^\s*(from\s+)?\S+:\d+:in\b|^\s+at\s")
# A traceback's exception line. Ruby prints it in a frame's shape ("erb.rb:9:in '<module:Handlers>': uninitialized
# constant ENCODING_FLAG (NameError)"), so the stack frame filter dropped it: Dettmore scope-012's repairs saw only the
# frames under it for four generations. Python ends a traceback with "ModuleNotFoundError: No module named 'x'".
# A system error is Errno::EACCES, Errno::ENOENT and so on (Dettmore resume-012x: "...: Permission denied @ rb_sysopen -
# .../logo.png (Errno::EACCES)" was read as a stack frame and cut from the excerpt, so no repair saw its cause).
RUBY_EXCEPTION = r"\((?:[A-Z][A-Za-z0-9_]*::)*(?:[A-Z][A-Za-z0-9_]*(?:Error|Exception|NotFound)|E[A-Z0-9]+)\)\s*$"
PYTHON_EXCEPTION = r"^(?:[A-Za-z_][A-Za-z0-9_]*\.)*[A-Z][A-Za-z0-9_]*(?:Error|Exception|Exit|Interrupt)(?::\s.*)?$"
_EXCEPTION_LINE = re.compile(f"{RUBY_EXCEPTION}|{PYTHON_EXCEPTION}".encode())
_RUBY_EXCEPTION_TEXT = re.compile(RUBY_EXCEPTION)
_PYTHON_EXCEPTION_TEXT = re.compile(PYTHON_EXCEPTION)
# A leading frame location's directories, which only repeat the generation's cache path.
_FRAME_DIRECTORIES = re.compile(r"^(?:from\s+)?/(?:[^\s:/]+/)+")
EXCEPTION_LINE_CHARS = 256
ATTEMPT_OUTPUT_LIMIT = 256 * 1024
GENERATED_NAMES_ENV = "COORDINARE_ENV_GENERATED_NAMES"
# Every manifest and probe command's temporary directory, on the container's own filesystem. The carrier's /tmp may be
# a host bind mount (the private runtime keeps its work there), and Docker Desktop's file sharing cannot truncate an
# unlinked file, which pytest's output capture does: nare-native-015's sampled pytest checks all crashed that way.
# Carrier images create it world-writable and sticky; probes mount a tmpfs there. Where it is absent, as on a
# developer host, the inherited TMPDIR stays.
COMMAND_TMPDIR = "/var/tmp/coordinare"
# The directories the daemon puts in front of PATH, for the carrier's /etc/profile.d hook
# (environment_carrier.LOGIN_PATH_HOOK): nare-native-044 ran every command as bash -lc, whose /etc/profile reset PATH,
# so docker lost the runtime's ssh helper ("Host key verification failed") and checks lost activation.path.
LOGIN_PATH_ENV = "COORDINARE_ENV_PATH"
# The activation result a failed required install leaves: not_run, its output led by this and naming the installs.
ACTIVATION_CONSEQUENCE = "declared activation path not created; "


def command_tmpdir(env: dict[str, str]) -> None:
    if os.path.isdir(COMMAND_TMPDIR):
        env["TMPDIR"] = COMMAND_TMPDIR


def ensure_home(env: Mapping[str, str]) -> None:
    """dettmore-golden-001: the carrier account's HOME has no directory until a tool creates it. Installs did, so the
    installer's RuboCop resolved Dir.home; the clean consumer runs no install, and it failed. Commands find their HOME,
    as on any developer machine or CI runner."""
    home = env.get("HOME")
    if home and os.path.isabs(home):
        os.makedirs(home, mode=0o700, exist_ok=True)
_VALUE_REFERENCE = re.compile(r"\$\{(?P<environment>[A-Za-z_][A-Za-z0-9_]*)\}|\{(?P<root>cache|repo|scratch)\}")


# This isolated helper owns only one command's descendant tree. Its environment is
# delivered after trusted Python starts, so loader variables cannot preempt supervision.
_LINUX_SUPERVISOR = r"""
from __future__ import annotations
import contextlib
import functools
import ctypes
import errno
import json
import os
import signal
import tempfile
import sys
import time

libc = ctypes.CDLL(None, use_errno=True)
if libc.prctl(36, 1, 0, 0, 0) != 0:  # PR_SET_CHILD_SUBREAPER
    raise SystemExit(125)
stopping = False
def terminate(signum, frame):
    global stopping
    stopping = True
for signum in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
    signal.signal(signum, terminate)
parent = os.getppid()
if libc.prctl(1, signal.SIGTERM, 0, 0, 0) != 0:  # PR_SET_PDEATHSIG
    raise SystemExit(125)
if os.getppid() != parent:
    stopping = True
with os.fdopen(int(sys.argv[1]), 'r') as stream:
    environment = json.load(stream)
read_only = environment.pop('=read_only', None)
# Mount flags a remount must keep (the kernel locks them in a new user namespace): nosuid, nodev, noexec and the
# atime flags. statvfs reports them with the same bit values the mount call takes.
KEPT_FLAGS = 2 | 4 | 8 | 1024 | 2048 | 4096
def read_only_view(paths):
    uid, gid = os.getuid(), os.getgid()
    try:
        os.unshare(os.CLONE_NEWUSER | os.CLONE_NEWNS)
    except OSError as exc:
        # ENOSPC from unshare refers to namespaces. Preserve disk errors from later writes.
        if exc.errno == errno.ENOSPC:
            raise OSError(exc.errno, 'namespace limit reached creating user and mount namespaces') from exc
        raise
    for name, text in (('setgroups', 'deny'), ('uid_map', f'{uid} {uid} 1'), ('gid_map', f'{gid} {gid} 1')):
        with open(f'/proc/self/{name}', 'w') as stream:
            stream.write(text)
    def mount(source, target, flags):
        if libc.mount(source, target, None, flags, None) != 0:
            error = ctypes.get_errno()
            raise OSError(error, os.strerror(error), target)
    mount(None, b'/', (1 << 14) | (1 << 18))  # MS_REC | MS_PRIVATE
    for path in paths:
        target = os.fsencode(path)
        mount(target, target, 4096 | (1 << 14))  # MS_BIND | MS_REC
        mount(None, target, 4096 | 32 | 1 | (os.statvfs(path).f_flag & KEPT_FLAGS))  # MS_BIND | MS_REMOUNT | MS_RDONLY
service = sys.argv[2] == 'service'
ack_fd = int(sys.argv[3])
control_fd = int(sys.argv[4])
if control_fd >= 0:
    os.set_blocking(control_fd, False)
stop_requested = False
STOPPED_EXITS = {-signal.SIGTERM, -signal.SIGKILL, -signal.SIGINT,
                 128 + signal.SIGTERM, 128 + signal.SIGKILL, 128 + signal.SIGINT}
def poll_control():
    global stop_requested, status
    if control_fd < 0 or stop_requested:
        return
    try:
        requested = os.read(control_fd, 1)
    except BlockingIOError:
        return
    if requested == b'1':
        # Capture a pre-existing failure before authorizing signal termination.
        if status is None:
            found, value = os.waitpid(child, os.WNOHANG)
            if found:
                status = value
        stop_requested = status is None or os.waitstatus_to_exitcode(status) == 0
        os.write(ack_fd, b'1')
argv = sys.argv[5:]
child = os.fork()
if child == 0:
    if ack_fd >= 0:
        os.close(ack_fd)
        os.close(control_fd)
    for signum in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
        signal.signal(signum, signal.SIG_DFL)
    if read_only:
        try:
            read_only_view(read_only)
        except OSError as exc:
            sys.stderr.write(f'coordinare: the read-only view of {read_only} is unavailable ({exc}); '
                             'it stays writable for this command, unlike in the clean consumer\n')
    try:
        os.execvpe(argv[0], argv, environment)
    except OSError:
        os._exit(127)
status = None
# Reap every descendant that has exited, as init would, keeping the command's own status. As the subreaper, this
# process inherits orphans; left unreaped they stay zombies that kill(pid, 0) and ps still report (nare-native-047:
# ten of nare's process-group tests saw a killed group as still running).
def reap_exited():
    global status
    while True:
        try:
            found, value = os.waitpid(-1, os.WNOHANG)
        except ChildProcessError:
            return
        if not found:
            return
        if found == child:
            status = value
while status is None and not stopping:
    poll_control()
    if status is not None:
        break
    reap_exited()
    if status is None:
        time.sleep(0.01)
if status is None:
    # Preserve a service failure that occurred before teardown was requested.
    reap_exited()
exit_code = os.waitstatus_to_exitcode(status) if status is not None else (
    0 if service and stopping and stop_requested else 143
)
# Once teardown authorized the stop, the service ending the way its stop command ends it is a clean stop: by
# signal, or as a client reporting its server's signal (Dettmore e2e-77: a foreground docker run exits 137 when
# its stop removes the container). A failure before the request was captured first and is kept.
if service and stop_requested and exit_code in STOPPED_EXITS:
    exit_code = 0
if exit_code < 0:
    exit_code = 128 - exit_code
children_path = '/proc/self/task/' + str(os.getpid()) + '/children'
def children():
    with open(children_path) as stream:
        return [int(value) for value in stream.read().split()]
def reap():
    while True:
        try:
            found, _ = os.waitpid(-1, os.WNOHANG)
        except ChildProcessError:
            return
        if not found:
            return
if service and exit_code == 0:
    while not stopping:
        poll_control()
        reap()
        if not children():
            break
        time.sleep(0.01)
deadline = time.monotonic() + 5
while True:
    for descendant in children():
        with contextlib.suppress(ProcessLookupError):
            os.kill(descendant, signal.SIGKILL)
    reap()
    if not children():
        break
    if time.monotonic() >= deadline:
        exit_code = 125  # Never report success without confirmed descendant cleanup.
        break
    time.sleep(0.01)
# All results and descendant cleanup are final. Avoid CPython finalization resetting
# signal handlers while the parent can still deliver its teardown signal.
os._exit(exit_code)
"""


# Where a secret a test needs comes from when no operator supplies it (Dettmore e2e-05 to e2e-09 referenced an
# undeclared ${SECRET_KEY_BASE} and lost an install, then a repair, each time).
SECRET_GUIDANCE = ("A secret that no started service owns (for example a framework secret key) is generated inside the "
                   "command that needs it, for example NAME=$(openssl rand -hex 64) before the test command; declare "
                   "local_credentials only for services this manifest starts.")
_UNRESOLVED = re.compile(r"unresolved environment reference: ([A-Za-z_][A-Za-z0-9_]*)")


def _unresolved_name(exc: ValueError) -> str:
    """The unresolved variable's name, never a value: only _expand's own message is read."""
    match = _UNRESOLVED.fullmatch(str(exc))
    return f" ${{{match[1]}}}" if match else ""


def _expand(value: str, roots: dict[str, str], env: dict[str, str]) -> str:
    def reference(match: re.Match[str]) -> str:
        name = match.group("environment")
        if name is None:
            return roots[match.group("root")]
        if name not in env:
            raise ValueError(f"unresolved environment reference: {name}")
        return env[name]

    return _VALUE_REFERENCE.sub(reference, value)


def _command_values(command: Command, roots: dict[str, str], env: dict[str, str]) -> tuple[dict[str, str], list[str], str]:
    child_env = dict(env)
    for key in environment_order(command.env):
        child_env[key] = _expand(command.env[key], roots, child_env)
    return child_env, [_expand(arg, roots, child_env) for arg in command.argv], _expand(command.cwd, roots, child_env)


def _bound_outputs(results: dict[str, CheckResult]) -> None:
    budget = ATTEMPT_OUTPUT_LIMIT
    for result in results.values():
        output = result.output.encode()
        if len(output) > budget:
            result.output = output[:budget].decode(errors="ignore")
            result.output_truncated = True
        budget -= len(result.output.encode())


def exception_line(output: str) -> str:
    """The exception line of a Ruby or Python traceback in an output, or "" when it has none.

    Ruby states its exception first, so the first such line is taken; Python states the one it raised last, so the last.
    A Ruby line's leading directories are dropped and a long line keeps its end, where the exception class is.
    """
    lines = [line.strip() for line in output.splitlines()]
    ruby = next((line for line in lines if _RUBY_EXCEPTION_TEXT.search(line)), None)
    found = ruby if ruby is not None else next(
        (line for line in reversed(lines) if _PYTHON_EXCEPTION_TEXT.search(line)), "")
    found = _FRAME_DIRECTORIES.sub("", found)
    return found if len(found) <= EXCEPTION_LINE_CHARS else "..." + found[-(EXCEPTION_LINE_CHARS - 3):]


class _ErrorLines:
    """Streaming record of the latest error lines, each with the line after it (the message often follows)."""

    def __init__(self) -> None:
        self.lines: list[tuple[int, int, bytes]] = []
        self._partial = bytearray()
        self._offset = 0
        self._follow = False

    def feed(self, chunk: bytes) -> None:
        self._partial.extend(chunk)
        *complete, rest = bytes(self._partial).split(b"\n")
        kept = rest[-ERROR_EXCERPT_LINE_BYTES * 4:]
        self._partial = bytearray(kept)
        for line in complete:
            start, end = self._offset, self._offset + len(line) + 1
            stripped = line.strip()
            exception = _EXCEPTION_LINE.search(stripped) is not None
            error = exception or (_ERROR_LINE.search(line) is not None and not _STACK_FRAME.search(line))
            if exception:
                # It keeps its end, where the class is; the frame location's directories before it are dropped.
                trimmed = _FRAME_DIRECTORIES.sub("", stripped.decode(errors="replace")).encode()
                self.lines.append((start, end, trimmed[-ERROR_EXCERPT_LINE_BYTES:]))
            elif error or (self._follow and stripped and not _STACK_FRAME.search(line)):
                self.lines.append((start, end, line[:ERROR_EXCERPT_LINE_BYTES]))
            self._follow = error
            self._offset = end
            del self.lines[:-ERROR_EXCERPT_LINES]
        # A runaway partial line is trimmed; its dropped bytes still count toward later offsets.
        self._offset += len(rest) - len(kept)

    def between(self, start: int, end: int) -> bytes:
        """Recorded lines that began after the kept head and ended before the kept tail began."""
        return b"\n".join(line for begun, ended, line in self.lines if begun >= start and ended <= end)[-ERROR_EXCERPT_LIMIT:]


def _head_lines(head: bytes, values: frozenset[str]) -> tuple[bytes, int]:
    """An output's first lines within OUTPUT_HEAD_LIMIT, redacted, and how many raw bytes they took.

    The cut falls at a line end where one is near, so it never splits a URL's credentials, and text that ends with the
    start of a secret value is cut before it.
    """
    cut = head[:OUTPUT_HEAD_LIMIT]
    if (end := cut.rfind(b"\n")) >= OUTPUT_HEAD_LIMIT // 2:
        cut = cut[:end + 1]
    text = cut.decode(errors="ignore")
    for value in values:
        size = next((size for size in range(min(len(value) - 1, len(text)), 0, -1) if text.endswith(value[:size])), 0)
        text = text[:len(text) - size]
    return _redact(text, {}, extra_values=values).encode()[:OUTPUT_HEAD_LIMIT], len(cut)


def _excerpt(head: bytes, tail: bytes, total: int, errors: _ErrorLines, values: frozenset[str]) -> tuple[bytes, bool]:
    """The output a result keeps within OUTPUT_LIMIT, and whether any of it was cut.

    A longer output keeps its first lines and its last, with a marker where the middle was cut and, between them, the
    error lines recorded from that middle. Dettmore scope-012: only the tail was kept, and it held the frames of a Ruby
    traceback whose exception line came before it, so four repairs never saw what failed. ``values`` are the secret
    values to redact.
    """
    cleaned = _redact(tail.decode(errors="replace"), {}, extra_values=values).encode()
    if len(tail) >= total and len(cleaned) <= OUTPUT_LIMIT:
        return cleaned, False
    lead, consumed = _head_lines(head, values)
    prefix = lead.rstrip(b"\n") + OUTPUT_CUT
    # The tail's least room, once an excerpt is added: a line near its start may be shown twice, never lost.
    room = OUTPUT_LIMIT - len(prefix) - len(EARLIER_ERRORS) - ERROR_EXCERPT_LIMIT - len(OUTPUT_TAIL)
    middle = errors.between(consumed, total - room)
    if middle:
        excerpt = _redact(middle.decode(errors="replace"), {}, extra_values=values).encode()[-ERROR_EXCERPT_LIMIT:]
        prefix += EARLIER_ERRORS + excerpt
    prefix += OUTPUT_TAIL
    return prefix + cleaned[-(OUTPUT_LIMIT - len(prefix)):], True


def _template_preflight(manifest: EnvironmentManifest, roots: dict[str, str], *, install: bool,
                        scope: str, secret_names: Sequence[str], runtime_env: Mapping[str, str] | None = None,
                        credentials: Mapping[str, str] | None = None) -> VerificationReport | None:
    """Validate against the target environment before any project command has effects."""
    commands = [*(manifest.install if install else []), *manifest.checks]
    service_required: dict[str, bool] = {}
    for service in manifest.services:
        if scope and service.start.scope and scope not in service.start.scope:
            continue
        lifecycle = [*([service.init] if service.init else []), service.start, service.health, service.stop]
        commands.extend(lifecycle)
        service_required.update((command.id, service.required) for command in lifecycle)
    digest = manifest.digest()
    results = {command.id: CheckResult(id=command.id, required=service_required.get(command.id, command.required),
        status="not_run", output="template preflight did not pass", manifest_digest=digest, context=scope)
        for command in commands if not scope or not command.scope or scope in command.scope}
    try:
        env = manifest_environment(manifest, **roots, secret_names=secret_names, runtime_env=runtime_env, credentials=credentials)
    except ValueError as exc:
        # Avoid including environment values in diagnostics from failed activation; only a variable name is named.
        results["activation"] = CheckResult(id="activation", required=True, status="fail",
            output="activation template expansion failed" + _unresolved_name(exc) + "; use {cache}, {repo}, {scratch} for "
                   "roots. Activation may reference only operator-supplied runtime variables, never a generated "
                   "credential. " + SECRET_GUIDANCE, manifest_digest=digest, context=scope)
    else:
        for command in commands:
            if command.id not in results:
                continue
            try:
                _command_values(command, roots, env)
            except ValueError as exc:
                if not results[command.id].required:
                    continue
                results[command.id].status = "fail"
                results[command.id].output = (
                    "unresolved environment reference" + _unresolved_name(exc) + " in command template; use {cache}, "
                    "{repo}, {scratch} for execution roots. ${NAME} requires a runtime environment variable; use $name for "
                    "shell-local variables assigned inside the command. " + SECRET_GUIDANCE
                )
    if any(result.required and result.status == "fail" for result in results.values()):
        _bound_outputs(results)
        return VerificationReport(manifest_digest=digest, scope=scope, results=list(results.values()))
    return None


def manifest_environment(
    manifest: EnvironmentManifest,
    *,
    cache: str | Path,
    repo: str | Path,
    scratch: str | Path,
    secret_names: Sequence[str] = (),
    runtime_env: Mapping[str, str] | None = None,
    credentials: Mapping[str, str] | None = None,
) -> dict[str, str]:
    """Apply only declared activation, without executing cache scripts or starting services."""
    roots = {"cache": str(cache), "repo": str(repo), "scratch": str(scratch)}
    env = dict(os.environ)
    try:
        existing_names = json.loads(env.get('COORDINARE_ENV_SECRET_NAMES', '[]'))
    except ValueError:
        existing_names = []
    inherited = {name for name in existing_names if isinstance(name, str)} if isinstance(existing_names, list) else set()
    generated = dict(credentials or {})
    env['COORDINARE_ENV_SECRET_NAMES'] = json.dumps(sorted(inherited | set(secret_names) | set(generated)))
    # Bash startup hooks must never run before an explicit declared command.
    env.pop("BASH_ENV", None)
    env.pop("ENV", None)
    command_tmpdir(env)
    if runtime_env is not None:
        env.update({key: value for key, value in runtime_env.items() if key != "PATH"})
    if set(generated) & set(runtime_env or {}):
        raise ValueError("local_credential_conflict")
    env.update(generated)
    if generated:
        env[GENERATED_NAMES_ENV] = json.dumps(sorted(generated))
    for key in environment_order(manifest.activation.env):
        env[key] = _expand(manifest.activation.env[key], roots, env)
    paths = [_expand(path, roots, env) for path in manifest.activation.path]
    env["PATH"] = os.pathsep.join(dict.fromkeys(
        path for path in [*paths, *env.get("PATH", "").split(os.pathsep)] if path
    ))
    prefix = runtime_env.get("PATH", "").split(os.pathsep)[0] if runtime_env is not None else ""
    if prefix:
        env["PATH"] = os.pathsep.join(dict.fromkeys(part for part in [prefix, *env["PATH"].split(os.pathsep)] if part))
    if leading := [part for part in dict.fromkeys([prefix, *paths]) if part]:
        env[LOGIN_PATH_ENV] = os.pathsep.join(leading)
    else:
        env.pop(LOGIN_PATH_ENV, None)
    return env


def _secret_values(env: dict[str, str]) -> set[str]:
    try:
        declared = json.loads(env.get("COORDINARE_ENV_SECRET_NAMES", "[]"))
    except ValueError:
        declared = []
    names = set(declared) if isinstance(declared, list) and all(isinstance(n, str) for n in declared) else set()
    return {value for key, value in env.items() if key != "COORDINARE_ENV_SECRET_NAMES" and value and (
        key in names or re.search(r"token|secret|password|credential|api.?key", key, re.IGNORECASE)
        or ("://" in value and re.search(r"[A-Za-z][A-Za-z0-9+.-]*://[^\s/@]+:[^\s/@]+@", value))
    )}


def _runtime_secret_values(secret_names: Sequence[str]) -> frozenset[str]:
    original = dict(os.environ)
    return frozenset(_secret_values(original) | {
        original[name] for name in secret_names if original.get(name)
    })


def _redact(
    text: str, env: dict[str, str], *, extra_values: frozenset[str] = frozenset(),
) -> str:
    for value in sorted(_secret_values(env) | extra_values, key=len, reverse=True):
        text = text.replace(value, "[REDACTED]")
    if "://" not in text:
        return text
    return re.sub(r"([A-Za-z][A-Za-z0-9+.-]*://)[^\s/@]+:[^\s/@]+@", r"\1[REDACTED]@", text)


async def _terminate(process: asyncio.subprocess.Process) -> None:
    if sys.platform == 'linux' and process.returncode is None:
        # Give the command-local subreaper a chance to reap detached descendants.
        with contextlib.suppress(ProcessLookupError):
            # Python 3.12's Process.send_signal() calls Popen.poll(), which can
            # reap an exited supervisor before asyncio's child watcher and lose
            # its status (reported as 255). Leave reaping to the watcher.
            os.kill(process.pid, signal.SIGTERM)
        try:
            await asyncio.wait_for(process.wait(), timeout=6)
            return
        except TimeoutError:
            pass
    # A successful parent can still leave descendants behind in its process group. EPERM means none of ours remain:
    # macOS answers it for a group whose exited leader is all that is left (preflight 27's fast `true` check), and
    # anywhere it can only name a group that is no longer this command's.
    with contextlib.suppress(ProcessLookupError, PermissionError):
        os.killpg(process.pid, signal.SIGKILL)
    if process.returncode is None:
        # Process.wait() can also wait for inherited stdout to reach EOF. Keep
        # that wait bounded; the caller drains or closes the pipe separately.
        with contextlib.suppress(ProcessLookupError, TimeoutError):
            await asyncio.wait_for(process.wait(), timeout=0.25)


async def _notify_service_stop(controls: tuple[int, int]) -> bool:
    try:
        control_write, ack_read = controls
        os.write(control_write, b'1')
        deadline = time.monotonic() + 1
        while True:
            try:
                return os.read(ack_read, 1) == b'1'
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    return False
                await asyncio.sleep(0.01)
    except OSError:
        return False


# Commands stop before a private runtime's teardown allowance (see runtime_execution). Service stops still run after
# that point, for residual-state cleanup, each within this window past the command deadline.
SESSION_DEADLINE_NOT_RUN = 'session deadline reached before this command ran'
# The runner's own last line on a command it stopped: at the command's timeout, or at the session deadline.
COMMAND_TIMED_OUT = 'command timed out'
COMMAND_CUT_SHORT = 'command cut short: session deadline reached'


def stopped_at_limit(result: CheckResult) -> bool:
    """A command this runner stopped at its timeout or at the session deadline.

    Dettmore e2e-69: rspec-full timed out at 2,700 s and a mock was cut short by the session deadline, and the attempt
    held without a repair. The author can lengthen, split or reorder such a command, so it is repair feedback. Any
    other indeterminate result (unconfirmed cleanup, a pipe left open) is not.
    """
    # Dettmore e2e-79: a timed-out service step carries its service's logs after the runner's own line, so the
    # line is judged before them; the logs are appended only after the marker.
    output = result.output or ''
    if (logs := _SERVICE_LOG_MARKER.search(output)) is not None:
        output = output[:logs.start()]
    return (result.status == 'indeterminate' and result.exit_code is None
            and output.rstrip().endswith((COMMAND_TIMED_OUT, COMMAND_CUT_SHORT)))
TEARDOWN_STOP_SECONDS = 60.0


async def _execute(
    command: Command,
    *,
    roots: dict[str, str],
    env: dict[str, str],
    digest: str,
    scope: str,
    results: dict[str, CheckResult],
    background: bool = False,
    processes: list[asyncio.subprocess.Process] | None = None,
    drains: list[asyncio.Task[None]] | None = None,
    service_controls: dict[int, tuple[int, int]] | None = None,
    ignore_dependencies: bool = False,
    redactions: frozenset[str] = frozenset(),
    finalizers: dict[int, Callable[[], str]] | None = None,
    budget: float | None = None,
    teardown: bool = False,
) -> CheckResult:
    """``budget`` is a monotonic deadline for the command: once it has passed a non-teardown command does not run, and a
    command still running at it is cut short. A teardown command runs regardless, with at least a second."""
    result = CheckResult(
        id=command.id,
        status="not_run",
        required=command.required,
        manifest_digest=digest,
        context=scope,
    )
    if budget is not None and not teardown and time.monotonic() >= budget:
        result.output = SESSION_DEADLINE_NOT_RUN
        return result
    if not ignore_dependencies and any(
        key not in results or results[key].status != "pass" for key in command.depends_on
    ):
        result.output = "prerequisite did not pass"
        return result
    timeout, cut_short = command.timeout_seconds, False
    if budget is not None:
        left = budget - time.monotonic()
        timeout = min(timeout, max(left, 1.0) if teardown else left)
        cut_short = timeout < command.timeout_seconds
    started = time.monotonic()
    process = None
    ack_read = ack_write = None
    control_read = control_write = None
    drain = None
    # The runner's stop line, appended only once the drain has ended: dettmore-resume-012g's rspec sample timed out
    # mid-run, output already in the pipe landed after the line, and stopped_at_limit no longer saw it last.
    stop_line = b''
    tail = bytearray()
    head = bytearray()
    total = 0
    errors = _ErrorLines()
    child_env = dict(env)
    known_secrets = frozenset(_secret_values(env)) | redactions
    retained_limit = OUTPUT_LIMIT * 2 + max((len(value.encode()) for value in known_secrets), default=0)
    try:
        child_env, argv, cwd = _command_values(command, roots, child_env)
        retained_limit = max(retained_limit, OUTPUT_LIMIT * 2 + max(
            (len(value.encode()) for value in _secret_values(child_env)), default=0,
        ))
        arguments = argv
        child_policy = child_env
        inherited_fds: tuple[int, ...] = ()
        read_fd = write_fd = None
        if sys.platform == 'linux':
            read_fd, write_fd = os.pipe()
            inherited_fds = (read_fd,)
            if background:
                ack_read, ack_write = os.pipe()
                os.set_blocking(ack_read, False)
                control_read, control_write = os.pipe()
                inherited_fds += (ack_write, control_read)
            arguments = [sys.executable, '-I', '-c', _LINUX_SUPERVISOR, str(read_fd),
                         'service' if background else 'command', str(ack_write if ack_write is not None else -1),
                         str(control_read if control_read is not None else -1), *argv]
            child_policy = {'PATH': '/usr/local/bin:/usr/bin:/bin', 'LANG': 'C.UTF-8'}
        try:
            process = await asyncio.create_subprocess_exec(
                *arguments, cwd=cwd, env=child_policy,
                stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.STDOUT, start_new_session=True,
                pass_fds=inherited_fds,
            )
            if ack_write is not None:
                os.close(ack_write)
                ack_write = None
            if control_read is not None:
                os.close(control_read)
                control_read = None
            if read_fd is not None:
                os.close(read_fd)
                read_fd = None
            if write_fd is not None:
                read_only = _READ_ONLY_ROOTS.get()
                # '=' cannot begin an environment variable's name, so this key never meets a real one.
                payload = json.dumps({**child_env, '=read_only': list(read_only)} if read_only else child_env).encode()
                target_fd = write_fd
                write_fd = None

                def supply_environment() -> None:
                    with os.fdopen(target_fd, 'wb') as stream:
                        stream.write(payload)

                await asyncio.to_thread(supply_environment)
        finally:
            for descriptor in (read_fd, write_fd):
                if descriptor is not None:
                    os.close(descriptor)


        async def capture() -> None:
            nonlocal total
            assert process is not None and process.stdout is not None
            while chunk := await process.stdout.read(8192):
                total += len(chunk)
                head.extend(chunk[:OUTPUT_HEAD_LIMIT - len(head)])
                tail.extend(chunk)
                errors.feed(chunk)
                if len(tail) > retained_limit:
                    del tail[:-retained_limit]

        drain = asyncio.create_task(capture())
        if background:
            await asyncio.sleep(min(0.1, command.timeout_seconds))
            if process.returncode is None:
                assert processes is not None and drains is not None
                processes.append(process)
                drains.append(drain)
                if ack_read is not None:
                    assert service_controls is not None
                    assert control_write is not None
                    service_controls[process.pid] = (control_write, ack_read)
                    ack_read = None
                    control_write = None
                if finalizers is not None:
                    # Dettmore e2e-54: start-maxio exited 1 after this first moment, and its result kept only the
                    # output of the first 0.1 s (none). The drain keeps reading; teardown takes its final output.
                    def final_output() -> str:
                        values = frozenset(_secret_values(child_env)) | known_secrets
                        return _excerpt(bytes(head), bytes(tail), total, errors, values)[0].decode(errors="ignore")
                    finalizers[process.pid] = final_output
                if sys.platform == 'linux':
                    result.status = "pass"
                else:
                    # Process-group cleanup cannot prove a running service's
                    # successful completion; only the Linux supervisor can.
                    result.status = "indeterminate"
                    tail.extend(b"\nbackground service completion requires Linux supervision")
                return result
        try:
            await asyncio.wait_for(process.wait(), timeout)
            result.exit_code = process.returncode
            result.status = "pass" if process.returncode == 0 else "fail"
        except TimeoutError:
            result.status = "indeterminate"
            stop_line = ("\n" + (COMMAND_CUT_SHORT if cut_short else COMMAND_TIMED_OUT)).encode()
    except (OSError, ValueError) as exc:
        result.status = "fail"
        tail.extend(str(exc).encode())
    finally:
        for descriptor in (ack_read, ack_write, control_read, control_write):
            if descriptor is not None:
                os.close(descriptor)
        if process is not None and (processes is None or process not in processes):
            await _terminate(process)
            if drain is not None:
                try:
                    await asyncio.wait_for(drain, timeout=0.25)
                except TimeoutError:
                    result.status = 'indeterminate'
                    tail.extend(stop_line + b'\noutput pipe remained open after process-group cleanup')
                    stop_line = b''
                    # asyncio exposes no public Process.close(); close its transport to
                    # release pipes held by detached descendants before container teardown.
                    transport = getattr(process, '_transport', None)
                    if transport is not None:
                        transport.close()
        tail.extend(stop_line)
        if sys.platform == 'linux' and process is not None and (
            process.returncode is not None and (process.returncode < 0 or process.returncode == 125)
        ):
            cleanup_id = '__infrastructure__/cleanup/' + command.id
            results[cleanup_id] = CheckResult(
                id=cleanup_id, status='indeterminate', required=True,
                manifest_digest=digest, context=scope,
                output='command supervisor did not confirm descendant cleanup',
            )
        result.duration_seconds = time.monotonic() - started
        values = frozenset(_secret_values(child_env)) | known_secrets
        output, result.output_truncated = _excerpt(bytes(head), bytes(tail), total, errors, values)
        if result.status == "fail" and (logs := _referenced_logs(output.decode(errors="ignore"), roots)) is not None:
            excerpt = _redact(logs.decode(errors="replace"), child_env, extra_values=known_secrets).encode()
            output = (excerpt + b"\n[... output]\n")[:FAILED_OUTPUT_LIMIT - len(output)] + output
        result.output = output.decode(errors="ignore")
    return result


# Dettmore e2e-45..51: ruby-build prints only "BUILD FAILED ... See the full build log at /tmp/ruby-build.N.log"; the
# cause stayed in that file, and two repair generations were spent without it. Dettmore e2e-54: that log in turn named
# ext/openssl/mkmf.log and three more, absolute or relative to the source tree, which hold why each extension was not
# configured. A failed command's output gets the error lines of every log it (or the first log) names under /tmp or
# the cache or scratch roots, then the raw tail of the first, redacted, before its own bounded output.
REFERENCED_LOG_LIMIT = 2048
REFERENCED_ERROR_LIMIT = 1536
REFERENCED_LOG_READ = 64 * 1024
MAX_REFERENCED_LOGS = 8
REFERENCED_ERROR_LINES = 6
FAILED_OUTPUT_LIMIT = OUTPUT_LIMIT * 2
_REFERENCED_LOG = re.compile(r"build log (?:at|in) (/[A-Za-z0-9._/+-]{1,240}\.log)\b")
_ABSOLUTE_LOG = re.compile(r"(?<![A-Za-z0-9._/+-])(/[A-Za-z0-9._/+-]{1,240}\.log)\b")
_RELATIVE_LOG = re.compile(r"(?<![A-Za-z0-9._/+-])((?:[A-Za-z0-9._+-]+/){1,6}[A-Za-z0-9._+-]+\.log)\b")
_ABSOLUTE_PATH = re.compile(r"(?<![A-Za-z0-9._/+-])(/[A-Za-z0-9._/+-]{1,240})")
_LOG_ERROR_LINE = re.compile(rb"(?i)could not be found|not found|no such file|loaderror|cannot (?:find|load|open)|"
                             rb"undefined reference|not available|could not|\berror\b|\bfatal\b|\bmissing\b")


def _allowed_log(path: str, roots: Mapping[str, str]) -> Path | None:
    if ".." in path.split("/"):
        return None
    # The commands' own TMPDIR too: Dettmore native-010's ruby-build wrote its log to /var/tmp/coordinare, so two
    # repairs saw only "BUILD FAILED", never the "make -j8: command not found" that log ended with.
    bases = ["/tmp", COMMAND_TMPDIR, *(roots[key] for key in ("cache", "scratch") if roots.get(key))]
    if not any(path == base or path.startswith(base.rstrip("/") + "/") for base in bases):
        return None
    candidate = Path(path)
    try:
        # Resolved, so a symlinked parent (ln -s / /tmp/r) cannot reach outside the allowed roots.
        resolved = candidate.resolve(strict=True)
        if candidate.is_symlink() or not resolved.is_file() or not any(
                resolved.is_relative_to(Path(base).resolve()) for base in bases):
            return None
    except (OSError, RuntimeError):
        return None
    return resolved


def _named_logs(text: str, roots: Mapping[str, str]) -> list[Path]:
    """Logs a text names: absolute paths, then relative ones resolved under a directory another path there names."""
    found: list[Path] = []
    for match in [*_REFERENCED_LOG.finditer(text), *_ABSOLUTE_LOG.finditer(text)]:
        if (path := _allowed_log(match.group(1), roots)) is not None and path not in found:
            found.append(path)
    bases = list(dict.fromkeys(str(parent) for match in _ABSOLUTE_PATH.finditer(text)
                               for parent in list(Path(match.group(1)).parents)[:6] if str(parent) != "/"))[:64]
    for match in _RELATIVE_LOG.finditer(text):
        relative = match.group(1)
        for base in bases:
            if (path := _allowed_log(f"{base}/{relative}", roots)) is not None:
                if path not in found:
                    found.append(path)
                break
    return found


def _read_tail(path: Path, limit: int) -> bytes:
    try:
        with path.open("rb") as handle:
            handle.seek(max(0, handle.seek(0, os.SEEK_END) - limit))
            return handle.read()
    except OSError:
        return b""


def _referenced_logs(output: str, roots: Mapping[str, str]) -> bytes | None:
    logs = _named_logs(output, roots)
    if not logs:
        return None
    first = _read_tail(logs[0], REFERENCED_LOG_READ)
    for path in _named_logs(first.decode(errors="ignore"), roots):
        if path not in logs:
            logs.append(path)
    errors: list[bytes] = []
    for path in logs[:MAX_REFERENCED_LOGS]:
        content = first if path == logs[0] else _read_tail(path, REFERENCED_LOG_READ)
        lines = [line.strip()[:ERROR_EXCERPT_LINE_BYTES] for line in content.split(b"\n")
                 if _LOG_ERROR_LINE.search(line) and not _STACK_FRAME.search(line)]
        lines = list(dict.fromkeys(lines))[-REFERENCED_ERROR_LINES:]
        if lines:
            errors.append(f"{path}:".encode() + b"".join(b"\n  " + line for line in lines))
    excerpt = b""
    if errors:
        excerpt = (b"[error lines from the logs this output names]\n"
                   + b"\n".join(errors)[:REFERENCED_ERROR_LIMIT] + b"\n")
    return excerpt + b"[tail of the build log this output names]\n" + first[-REFERENCED_LOG_LIMIT:]


# A trivial command run with the activated environment after each install step. Maintainer ruling 2026-10-31: one
# general health check, not a rule per setting. Dettmore e2e-39: an install step copied an old libc into a directory
# activation put on LD_LIBRARY_PATH, and every later command, the shell included, failed; nothing named the step.
# sh, not bash: every image has a POSIX shell, and anything that breaks it (a replaced libc or PATH) breaks bash too.
ENVIRONMENT_HEALTH = Command(id="environment-health", argv=["sh", "-c", "true"], cwd="{repo}", timeout_seconds=30)
UNHEALTHY = ("environment health check failed after this step: a trivial command (sh -c true) could not run with "
             "the activated environment, so later commands will fail too. Keep this step from breaking the shell "
             "(for example a library or PATH entry that replaces a system one): ")


COMMAND_RESIDUAL_GUIDANCE = ('A command that creates Docker state must remove it before it exits, when it fails too '
                             '(docker run --rm, or remove it in a trap): the guest cannot shut down cleanly while any '
                             'remains.')
_DOCKER_LISTINGS = (('containers', ('docker', 'ps', '-a', '--format', '{{.Names}}')),
                    ('volumes', ('docker', 'volume', 'ls', '-q')),
                    ('networks', ('docker', 'network', 'ls', '--filter', 'type=custom', '--format', '{{.Name}}')))
_DOCKER_REMOVE = {'containers': ('docker', 'rm', '-f', '-v'), 'volumes': ('docker', 'volume', 'rm', '-f'),
                  'networks': ('docker', 'network', 'rm')}
DOCKER_LISTING_SECONDS = 30.0


async def _docker_run(argv: Sequence[str], env: dict[str, str]) -> bytes | None:
    process = await asyncio.create_subprocess_exec(*argv, env=env, stdin=asyncio.subprocess.DEVNULL,
                                                   stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL)
    try:
        output, _ = await asyncio.wait_for(process.communicate(), DOCKER_LISTING_SECONDS)
    except TimeoutError:
        await _terminate(process)
        return None
    return output if process.returncode == 0 else None


async def _guest_docker_state(env: dict[str, str]) -> frozenset[tuple[str, str]] | None:
    """The private runtime guest's Docker state by kind and name; None outside a guest or when it cannot be listed.

    Only a runtime lease's DOCKER_HOST (an ssh:// endpoint into the guest) is ever listed, never a host daemon."""
    if not env.get('DOCKER_HOST', '').startswith('ssh://') or shutil.which('docker', path=env.get('PATH')) is None:
        return None
    state: set[tuple[str, str]] = set()
    for kind, argv in _DOCKER_LISTINGS:
        output = await _docker_run(argv, env)
        if output is None:
            return None
        state.update((kind, name) for name in output.decode(errors='replace').split())
    return frozenset(state)


# nare-native-039: a test sample ran `docker run --rm` and `docker kill`ed it at its timeout; the daemon removes such a
# container asynchronously, and a listing taken as the command exited caught it mid-removal (the same check had passed
# a generation earlier). What a command appears to leave is listed again until it is gone or this grace runs out.
RESIDUE_SETTLE_SECONDS = 15.0
RESIDUE_POLL_SECONDS = 1.0


async def _settled_residue(before: frozenset[tuple[str, str]], after: frozenset[tuple[str, str]],
                           env: dict[str, str]) -> frozenset[tuple[str, str]]:
    """The Docker state a command left once removals already under way have had a bounded grace to finish."""
    left = after - before
    deadline = time.monotonic() + RESIDUE_SETTLE_SECONDS
    while left and time.monotonic() < deadline:
        await asyncio.sleep(RESIDUE_POLL_SECONDS)
        if (now := await _guest_docker_state(env)) is None:
            break
        # Only what was left and is still there counts: state created meanwhile is not this command's.
        left &= now - before
    return left


async def _remove_guest_docker_state(left: Collection[tuple[str, str]], env: dict[str, str]) -> None:
    for kind in ('containers', 'volumes', 'networks'):
        if names := sorted(name for item_kind, name in left if item_kind == kind):
            await _docker_run([*_DOCKER_REMOVE[kind], *names], env)


def _left_behind(result: CheckResult, left: Collection[tuple[str, str]], env: dict[str, str],
                 redactions: frozenset[str]) -> None:
    """nare-native-031: a container a test sample created was found only at teardown and blamed on every command whose
    argv mentioned docker, failing seven that exited 0. Found after the command that left it, it fails that command."""
    found = '; '.join(f'{kind} {" ".join(sorted(name for item_kind, name in left if item_kind == kind)[:16])}'
                      for kind in ('containers', 'volumes', 'networks') if any(k == kind for k, _ in left))
    detail = _redact(f'this command left Docker state behind: {found}. {COMMAND_RESIDUAL_GUIDANCE}', env,
                     extra_values=redactions)
    result.status = 'fail'
    result.output = f'{result.output}\n{detail}' if result.output else detail


def _escaping(cache: Path | None) -> list[EscapingLink] | None:
    if cache is None:
        return None
    try:
        return escaping_links(cache_links(cache))
    except OSError:
        return None


def _checkout_references(cache: Path, checkout: str, since: float) -> list[str]:
    try:
        return checkout_references(cache, checkout, since)
    except OSError:
        return []


def _linked_out(result: CheckResult, made: list[EscapingLink], env: dict[str, str], redactions: frozenset[str]) -> None:
    """nare-native-032: links to an interpreter outside the cache passed every installer and clean-consumer check and
    were found only at the provenance freeze, one per repair. The install that made one fails as it finishes."""
    detail = _redact(f'this command left links pointing outside the cache: {describe_links(made)}. {LINK_GUIDANCE}',
                     env, extra_values=redactions)
    result.status = 'fail'
    result.output = f'{result.output}\n{detail}' if result.output else detail


def _checkout_bound(result: CheckResult, named: list[str], env: dict[str, str], redactions: frozenset[str]) -> None:
    """nare-scope-003: an install bound the project to the install-time checkout; every check in its own copy of the
    repository then failed to import it. The install that wrote the reference fails as it finishes."""
    shown = ', '.join(named[:16]) + (f' and {len(named) - 16} more' if len(named) > 16 else '')
    detail = _redact(f'this command left cache files whose line is a path into the install-time checkout: {shown}. '
                     f'{CHECKOUT_GUIDANCE}', env, extra_values=redactions)
    result.status = 'fail'
    result.output = f'{result.output}\n{detail}' if result.output else detail


async def _environment_health(*, roots: dict[str, str], env: dict[str, str], digest: str, scope: str,
                              redactions: frozenset[str]) -> str | None:
    """None when a trivial command still runs with the activated environment; otherwise its first output line."""
    probe = await _execute(ENVIRONMENT_HEALTH, roots=roots, env=env, digest=digest, scope=scope, results={},
                           ignore_dependencies=True, redactions=redactions)
    if probe.status == "pass":
        return None
    first = next((line.strip() for line in probe.output.splitlines() if line.strip()), "")
    return (first or f"exit {probe.exit_code}")[:400]


def remove_tree(root: Path) -> None:
    """Remove a tree a command may have left read-only: the carrier runs without Linux capabilities, so even its root
    user needs write permission on a directory to delete what is in it. Best effort, like the cleanup it replaces."""
    def writable(function: Callable[..., Any], path: str, _error: BaseException) -> None:
        with contextlib.suppress(OSError):
            os.chmod(os.path.dirname(path), stat.S_IRWXU)
            if os.path.isdir(path) and not os.path.islink(path):
                os.chmod(path, stat.S_IRWXU)
            function(path)

    with contextlib.suppress(OSError):
        shutil.rmtree(root, onexc=writable)


class CheckCopies:
    """Each check's own copy of {repo}, taken from one snapshot made when the checks begin (after services start).

    Dettmore resume-012v: retired rubycritic checks ran first and wrote tmp/rubycritic into the one source copy every
    check shared, with assets copied from the read-only cache; the required rubycritic check then failed with
    Permission denied on logo.png, and three repairs worked around a directory no check had made on purpose. A check
    that depends_on another check runs in that check's copy, so what it produced is there; any other starts clean. A
    copy is removed once no remaining check depends on a check that ran in it. Environment values naming the shared
    copy are pointed at the check's own.
    """

    def __init__(self, repo: Path) -> None:
        self.repo = repo
        self.base: Path | None = None
        self.by_id: dict[str, Path] = {}
        self.made = 0

    def _base(self) -> Path:
        if self.base is None:
            self.base = Path(tempfile.mkdtemp(
                prefix="coordinare-check-copies-",
                dir=COMMAND_TMPDIR if os.path.isdir(COMMAND_TMPDIR) else None)).resolve()
            shutil.copytree(self.repo, self.base / "snapshot", symlinks=True)
        return self.base

    def for_command(self, command: Command, roots: dict[str, str],
                    env: dict[str, str]) -> tuple[dict[str, str], dict[str, str]]:
        copy = next((self.by_id[dependency] for dependency in command.depends_on if dependency in self.by_id), None)
        if copy is None or not copy.is_dir():
            base = self._base()
            self.made += 1
            copy = base / str(self.made) / self.repo.name
            shutil.copytree(base / "snapshot", copy, symlinks=True)
        self.by_id[command.id] = copy
        shared, own = roots["repo"], str(copy)
        return {**roots, "repo": own}, {key: value.replace(shared, own) for key, value in env.items()}

    def release(self, command_id: str, needed: Collection[str]) -> None:
        copy = self.by_id.get(command_id)
        if copy is not None and not any(self.by_id.get(other) == copy for other in needed):
            remove_tree(copy.parent)

    def close(self) -> None:
        if self.base is not None:
            remove_tree(self.base)


async def _commands(
    commands: list[Command],
    *,
    roots: dict[str, str],
    env: dict[str, str],
    digest: str,
    scope: str,
    results: dict[str, CheckResult],
    redactions: frozenset[str] = frozenset(),
    health: bool = False,
    budget: float | None = None,
    residual: bool = False,
    cache: Path | None = None,
    checkout: str | None = None,
    reused: Mapping[str, CheckResult] | None = None,
    copies: CheckCopies | None = None,
) -> None:
    """``copies``: each command runs in its own copy of {repo} (checks only; see CheckCopies).
    ``residual``: in a private runtime guest, Docker state a command leaves fails that command and is removed.
    ``cache``: links a command leaves pointing outside the cache fail that command (installs only).
    ``checkout``: cache files a command writes that point back at this install-time checkout fail it (installs only).
    ``reused``: installs not run, whose given result stands; their output comes with the carried cache and guest disk
    (issue 376 install reuse). Each passed every check above when it ran in the previous generation."""
    pending = {command.id: command for command in commands}
    while pending:
        ready = [
            command
            for command in pending.values()
            if not any(dep in pending for dep in command.depends_on)
        ]
        if not ready:
            raise ValueError("unresolvable command ordering")
        # One at a time, the first in list order whose prerequisites are done: the author's list order is the order.
        # Dettmore e2e-70: install-npm, listed after install-gems with no depends_on, ran in a first wave of commands
        # without prerequisites, before Ruby existed, and its asset build failed with "bundle: not found".
        for command in ready[:1]:
            if scope and command.scope and scope not in command.scope:
                results[command.id] = CheckResult(
                    id=command.id,
                    status="not_run",
                    required=False,
                    output="outside requested scope",
                    manifest_digest=digest,
                    context=scope,
                )
            elif reused is not None and command.id in reused:
                results[command.id] = reused[command.id].model_copy(update={'context': scope})
            else:
                command_roots, command_env = copies.for_command(command, roots, env) if copies else (roots, env)
                before = await _guest_docker_state(env) if residual else None
                links_before = _escaping(cache) if cache is not None else None
                started = time.time()
                results[command.id] = await _execute(
                    command,
                    roots=command_roots,
                    env=command_env,
                    digest=digest,
                    scope=scope,
                    results=results,
                    redactions=redactions,
                    budget=budget,
                )
                if health and results[command.id].status in {"pass", "fail"} and (broken := await _environment_health(
                        roots=roots, env=env, digest=digest, scope=scope, redactions=redactions)) is not None:
                    result = results[command.id]
                    result.status = "fail"
                    result.output = UNHEALTHY + broken + ("\n" + result.output if result.output else "")
                if (before is not None and (after := await _guest_docker_state(env)) is not None
                        and (left := await _settled_residue(before, after, env))):
                    _left_behind(results[command.id], left, env, redactions)
                    await _remove_guest_docker_state(left, env)
                if links_before is not None and (made := [item for item in _escaping(cache) or []
                                                          if item not in links_before]):
                    _linked_out(results[command.id], made, env, redactions)
                if (cache is not None and checkout and results[command.id].status == 'pass'
                        and (named := _checkout_references(cache, checkout, started - 1.0))):
                    _checkout_bound(results[command.id], named, env, redactions)
            del pending[command.id]
            if copies is not None:
                copies.release(command.id, {dependency for waiting in pending.values() for dependency in waiting.depends_on})


# dettmore-golden-002: the database image started a temporary server to initialise itself, stopped it and started the
# real one. The health command passed against the temporary server and its next query met the shutdown ("the database
# system is shutting down"), so the service failed in the clean consumer though nothing was wrong with it. Many service
# images initialise this way, and an author cannot be expected to know which. Health is therefore judged by the runtime,
# not by one run: it is re-run until it passes HEALTH_STABLE_PASSES times in a row, HEALTH_RETRY_SECONDS apart. A
# failing run is retried for up to HEALTH_RETRY_WINDOW_SECONDS (or its own timeout, if shorter), so a health command
# without a wait loop of its own still sees a slow service come up, while a broken one fails within a minute rather
# than at its timeout. Once it has passed, the confirming runs are bounded only by the session deadline.
HEALTH_STABLE_PASSES = 3
HEALTH_RETRY_SECONDS = 2.0
HEALTH_RETRY_WINDOW_SECONDS = 60.0


async def _stable_health(command: Command, *, budget: float | None = None, **execute: Any) -> CheckResult:
    """``command`` run until it passes HEALTH_STABLE_PASSES times in a row; the last run's result, with a note."""
    started = time.monotonic()
    retry_until = started + min(command.timeout_seconds, HEALTH_RETRY_WINDOW_SECONDS)
    runs = passes = 0
    while True:
        result = await _execute(command, budget=budget, **execute)
        runs += 1
        passes = passes + 1 if result.status == "pass" else 0
        # Only a completed run says anything about the service: a timeout, a deadline or an unmet prerequisite ends it.
        if passes >= HEALTH_STABLE_PASSES or result.status not in {"pass", "fail"}:
            break
        now = time.monotonic()
        if (not passes and now + HEALTH_RETRY_SECONDS >= retry_until) or (
                budget is not None and now + HEALTH_RETRY_SECONDS >= budget):
            break
        await asyncio.sleep(HEALTH_RETRY_SECONDS)
    elapsed = time.monotonic() - started
    # The note follows the last run's own output, which stays first (a service's logs are appended after both).
    note = ""
    if result.status == "pass" and passes < HEALTH_STABLE_PASSES:
        result.status = "indeterminate"
        note = (f"health passed {passes} of the {HEALTH_STABLE_PASSES} runs in a row it needs before the session "
                "deadline")
    elif result.status == "fail" and runs > 1:
        note = (f"health still failing after {runs} runs over {elapsed:.0f} s (the output above is the last run's); a "
                f"health command must pass {HEALTH_STABLE_PASSES} runs in a row, {HEALTH_RETRY_SECONDS:.0f} s apart")
    if note:
        result.output = result.output + ("\n" if result.output and not result.output.endswith("\n") else "") + note + "\n"
    result.duration_seconds = elapsed
    return result


@contextlib.asynccontextmanager
async def manifest_services(
    manifest: EnvironmentManifest,
    *,
    cache: str | Path,
    repo: str | Path,
    scratch: str | Path,
    _results: dict[str, CheckResult] | None = None,
    scope: str = "",
    secret_names: Sequence[str] = (),
    runtime_env: Mapping[str, str] | None = None,
    credentials: Mapping[str, str] | None = None,
    command_deadline: float | None = None,
) -> AsyncIterator[list[CheckResult]]:
    """Hold explicitly declared services until exit; expose lifecycle failures to callers.

    ``command_deadline`` bounds init, start and health like the checks; stops run after it, within TEARDOWN_STOP_SECONDS.
    """
    stop_budget = None if command_deadline is None else command_deadline + TEARDOWN_STOP_SECONDS
    roots = {"cache": str(cache), "repo": str(repo), "scratch": str(scratch)}
    redactions = _runtime_secret_values(secret_names) | frozenset((credentials or {}).values())
    env = manifest_environment(manifest, **roots, secret_names=secret_names, runtime_env=runtime_env, credentials=credentials)
    results = _results if _results is not None else {}
    lifecycle: list[CheckResult] = []
    started = []
    processes: list[asyncio.subprocess.Process] = []
    drains: list[asyncio.Task[None]] = []
    supervisors: dict[int, str] = {}
    service_controls: dict[int, tuple[int, int]] = {}
    finalizers: dict[int, Callable[[], str]] = {}
    try:
        command_service = {command.id: service.id for service in manifest.services
                           for command in [service.init, service.start, service.health] if command}
        by_id = {service.id: service for service in manifest.services}
        graph = {service.id: {command_service[dependency]
                             for command in [service.init, service.start, service.health] if command
                             for dependency in command.depends_on
                             if dependency in command_service and command_service[dependency] != service.id}
                 for service in manifest.services}
        for service_id in TopologicalSorter(graph).static_order():
            service = by_id[service_id]
            if scope and service.start.scope and scope not in service.start.scope:
                continue
            started.append(service)
            healthy = True
            for command in [service.init, service.start, service.health]:
                if command is None:
                    continue
                if healthy:
                    previous_processes = len(processes)
                    result = await (_stable_health if command is service.health else _execute)(
                        command,
                        roots=roots,
                        env=env,
                        digest=manifest.digest(),
                        scope=scope,
                        results=results,
                        background=command is service.start,
                        processes=processes,
                        drains=drains,
                        service_controls=service_controls,
                        redactions=redactions,
                        finalizers=finalizers,
                        budget=command_deadline,
                    )
                else:
                    result = CheckResult(
                        id=command.id,
                        status="not_run",
                        required=service.required,
                        manifest_digest=manifest.digest(),
                        context=scope,
                        output="service prerequisite did not pass",
                    )
                if healthy and len(processes) > previous_processes:
                    supervisors[processes[-1].pid] = command.id
                result.required = service.required
                results[result.id] = result
                lifecycle.append(result)
                if healthy and result.status in {"fail", "indeterminate"} and (
                        logs := await _service_logs(service, roots=roots, env=env, redactions=redactions)):
                    result.output = result.output + ("\n" if result.output and not result.output.endswith("\n") else "") + logs
                healthy = healthy and result.status == "pass"
        yield lifecycle
    finally:
        try:
            async with asyncio.timeout(30):
                for service in reversed(started):
                    for process in processes:
                        if supervisors[process.pid] != service.start.id or process.returncode is not None:
                            continue
                        controls = service_controls.get(process.pid)
                        if controls is None:
                            continue

                        if not await _notify_service_stop(controls):
                            cleanup_id = '__infrastructure__/stop/' + service.start.id
                            result = CheckResult(
                                id=cleanup_id, status='indeterminate', required=True,
                                manifest_digest=manifest.digest(), context=scope,
                                output='service supervisor did not acknowledge teardown',
                            )
                            results[cleanup_id] = result
                            lifecycle.append(result)
                    result = await _execute(
                        service.stop,
                        roots=roots,
                        env=env,
                        digest=manifest.digest(),
                        scope=scope,
                        results=results,
                        ignore_dependencies=True,
                        redactions=redactions,
                        budget=stop_budget,
                        teardown=True,
                    )
                    result.required = service.required
                    results[result.id] = result
                    lifecycle.append(result)
        finally:
            for process in processes:
                await _terminate(process)
                for descriptor in service_controls.pop(process.pid, ()):
                    os.close(descriptor)
                if sys.platform == 'linux':
                    start_result = results[supervisors[process.pid]]
                    start_result.exit_code = process.returncode
                    start_result.status = (
                        'pass' if process.returncode == 0 else
                        'indeterminate' if process.returncode is None or process.returncode < 0
                        or process.returncode == 125 else 'fail'
                    )
                if sys.platform == 'linux' and (
                    process.returncode is None or process.returncode < 0 or process.returncode == 125
                ):
                    cleanup_id = '__infrastructure__/cleanup/' + supervisors[process.pid]
                    result = CheckResult(
                        id=cleanup_id, status='indeterminate', required=True,
                        manifest_digest=manifest.digest(), context=scope,
                        output='service supervisor did not confirm descendant cleanup',
                    )
                    results[cleanup_id] = result
                    lifecycle.append(result)
            if drains:
                try:
                    await asyncio.wait_for(asyncio.gather(*drains), timeout=0.25)
                except TimeoutError:
                    for process in processes:
                        transport = getattr(process, '_transport', None)
                        if transport is not None:
                            transport.close()
                    result = CheckResult(
                        id='service_cleanup', status='indeterminate', required=True,
                        manifest_digest=manifest.digest(), context=scope,
                        output='service output pipes remained open after process-group cleanup',
                    )
                    results[result.id] = result
                    lifecycle.append(result)
            for pid, final_output in finalizers.items():
                start_result = results.get(supervisors.get(pid, ""))
                if start_result is not None and start_result.status != "pass" and (late := final_output()):
                    # The late output replaces the early capture it extends; service logs appended after it stay.
                    marker = _SERVICE_LOG_MARKER.search(start_result.output)
                    start_result.output = late + (start_result.output[marker.start():] if marker else "")


# Dettmore e2e-54: a service step failed with "maxio-mock not ready" or nothing at all, while the reason was in the
# service's own log: a container's (docker logs) or a file its start command writes. Both reach the failed step.
SERVICE_LOG_LINES = 40
_SERVICE_LOG_MARKER = re.compile(r"\n\[(?:docker logs --tail \d+ |tail of /)")
SERVICE_LOG_LIMIT = 2048
MAX_SERVICE_LOGS = 3


async def _service_logs(service: Any, *, roots: dict[str, str], env: dict[str, str], redactions: frozenset[str]) -> str:
    from .runtime_execution import docker_created

    parts: list[str] = []
    commands = [command for command in (service.init, service.start) if command is not None]
    expanded: list[list[str]] = []
    for command in commands:
        try:
            child_env, argv, _ = _command_values(command, roots, dict(env))
        except ValueError:
            continue
        expanded.append(argv)
        # Secret values expanded into a service command's own env are redacted too.
        redactions = redactions | frozenset(_secret_values(child_env))
    names = sorted({name for command in commands for name in docker_created(command.argv)["containers"]})
    docker = shutil.which("docker", path=env.get("PATH")) if names else None
    for name in names[:MAX_SERVICE_LOGS] if docker else ():
        try:
            process = await asyncio.create_subprocess_exec(
                docker, "logs", "--tail", str(SERVICE_LOG_LINES), name, env=env, stdin=asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT, start_new_session=True)
        except OSError:
            continue
        try:
            output, _ = await asyncio.wait_for(process.communicate(), 10)
        except TimeoutError:
            await _terminate(process)
            continue
        if process.returncode == 0 and output.strip():
            parts.append(f"[docker logs --tail {SERVICE_LOG_LINES} {name}]\n"
                         + output.decode(errors="replace")[-SERVICE_LOG_LIMIT:])
    for argv in expanded:
        for path in _named_logs(" ".join(argv), roots)[:MAX_SERVICE_LOGS]:
            if tail := _read_tail(path, SERVICE_LOG_LIMIT).decode(errors="replace"):
                parts.append(f"[tail of {path}]\n{tail}")
    return _redact("\n".join(parts[:MAX_SERVICE_LOGS * 2]), env, extra_values=redactions)


async def _run_manifest_commands(
    manifest: EnvironmentManifest,
    *,
    cache: str | Path,
    repo: str | Path,
    scratch: str | Path,
    install: bool = False,
    scope: str = "",
    secret_names: Sequence[str] = (),
    execution_source_digest: str | None = None,
    runtime_env: Mapping[str, str] | None = None,
    credentials: Mapping[str, str] | None = None,
    progress: dict[str, CheckResult] | None = None,
    command_deadline: float | None = None,
    reuse: InstallReuse | None = None,
) -> VerificationReport:
    """``progress``, when given, receives each result as it lands, so an owner keeps finished results if cancelled.
    ``command_deadline`` (monotonic) bounds the install, lifecycle and check commands; see ``_execute``.
    ``reuse`` (installer only): installs taken from the previous repair generation instead of run."""
    roots = {"cache": str(cache), "repo": str(repo), "scratch": str(scratch)}
    redactions = _runtime_secret_values(secret_names) | frozenset((credentials or {}).values())
    preflight = _template_preflight(manifest, roots, install=install, scope=scope, secret_names=secret_names,
                                    runtime_env=runtime_env, credentials=credentials)
    if preflight is not None:
        preflight.execution_source_digest = execution_source_digest
        return preflight
    env = manifest_environment(manifest, **roots, secret_names=secret_names, runtime_env=runtime_env, credentials=credentials)
    ensure_home(env)
    results: dict[str, CheckResult] = progress if progress is not None else {}
    digest = manifest.digest()
    consumer_repo = None
    if install:
        # Dettmore e2e-83 and e2e-86: npm ci wrote node_modules into {repo}, every installer check passed, and the
        # clean consumer, which gets a fresh {repo} and keeps only {cache}, failed with "tailwindcss: not found".
        # Services and checks run in a copy of {repo} taken before any install, as the clean consumer sees it, so a
        # {repo}-only install fails here, where a repair can still correct it.
        # nare-review-005: the copy sits under the commands' TMPDIR, which a private runtime shares into its guest at
        # the same path. In the carrier's own /tmp the guest daemon could not see it, so a check's docker -v of a path
        # in it bound an empty directory: nare's benchmark verify applied no reference patch and failed every case.
        consumer_repo = Path(tempfile.mkdtemp(
            prefix="coordinare-consumer-repo-",
            dir=COMMAND_TMPDIR if os.path.isdir(COMMAND_TMPDIR) else None)).resolve() / "repo"
        shutil.copytree(repo, consumer_repo, symlinks=True)
        await _commands(
            manifest.install, roots=roots, env=env, digest=digest, scope=scope, results=results, redactions=redactions,
            health=True, budget=command_deadline, residual=runtime_env is not None, cache=Path(cache),
            # A private runtime's installer only: a performer's {repo} is its workspace and never moves.
            checkout=roots["repo"] if runtime_env is not None else None,
            reused=reuse.reused_results(digest) if reuse is not None else None,
        )
        roots = {**roots, "repo": str(consumer_repo)}
        env = manifest_environment(manifest, **roots, secret_names=secret_names, runtime_env=runtime_env,
                                   credentials=credentials)
        # dettmore-golden-001: what installs leave in HOME is not carried to the clean consumer, whose HOME starts
        # empty. Services and checks get a fresh one here too, so a check relying on install state in HOME fails
        # where a repair can still correct it. It goes with the repo copy. A performer's HOME is its own (git and
        # gh state its checks may use), so it is kept, as its {repo} is.
        if runtime_env is not None:
            consumer_home = consumer_repo.parent / "home"
            consumer_home.mkdir(mode=0o700)
            env["HOME"] = str(consumer_home)
    # Dettmore e2e-83, e2e-92 and e2e-94: bundler wrote Gemfile.lock into {cache}, which the clean consumer mounts
    # read-only, after every installer check had passed. Services and checks see {cache} read-only here too.
    read_only = _read_only_tree(Path(cache)) if install and Path(cache).is_dir() else contextlib.nullcontext()
    # nare-native-032: an editable project install linked back to the install-time {repo}; it resolved for every installer
    # check, which still had that checkout beside the copy they ran in, and failed only in the clean consumer. In a
    # private runtime, whose {repo} is a disposable source checkout, it is out of reach while services and checks run.
    # A performer's {repo} is its own workspace (and may hold the cache), so it is never moved.
    hidden = (_hidden_checkout(Path(repo))
              if install and runtime_env is not None and not _holds(Path(repo), Path(cache), Path(scratch))
              else contextlib.nullcontext())
    from .offline_phase import guest_offline, run_offline

    # dettmore-golden-001: a check that downloads when it runs passed here and failed only in the offline clean
    # consumer. A private runtime's installer runs its services and checks without network too, in the carrier and
    # in the guest (offline_phase).
    guest = guest_offline(runtime_env) if install and runtime_env is not None else contextlib.nullcontext()
    try:
        with read_only, hidden:
            async with guest:
                if install and runtime_env is not None and sys.platform == "linux":
                    report = await run_offline(
                        manifest, roots=roots, env=env, digest=digest, results=results, redactions=redactions,
                        install=install, scope=scope, secret_names=secret_names, runtime_env=runtime_env,
                        credentials=credentials, command_deadline=command_deadline,
                        execution_source_digest=execution_source_digest, read_only=_READ_ONLY_ROOTS.get(),
                        temporary_parent=COMMAND_TMPDIR if os.path.isdir(COMMAND_TMPDIR) else None)
                    if report is not None:
                        return report
                return await _run_consumer_phase(
                    manifest, roots=roots, env=env, digest=digest, results=results, redactions=redactions,
                    install=install, scope=scope, secret_names=secret_names, runtime_env=runtime_env,
                    credentials=credentials, command_deadline=command_deadline,
                    execution_source_digest=execution_source_digest,
                )
    finally:
        if consumer_repo is not None:
            remove_tree(consumer_repo.parent)


_WRITE_BITS = stat.S_IWUSR | stat.S_IWGRP | stat.S_IWOTH


def _holds(repo: Path, *paths: Path) -> bool:
    """Whether any of ``paths`` lies inside ``repo`` (or is it)."""
    root = repo.resolve()
    return any(path.resolve() == root or root in path.resolve().parents for path in paths)


@contextlib.contextmanager
def _hidden_checkout(repo: Path) -> Iterator[None]:
    """The install-time checkout moved aside, and put back afterwards. Where it cannot move (a mount point), it stays."""
    aside = repo.with_name(f".{repo.name}.install-time-{secrets.token_hex(4)}")
    try:
        repo.rename(aside)
    except OSError as exc:
        # nare-native-033: this fell back silently on a bind-mounted checkout, and the gap went unseen for a whole run.
        sys.stderr.write(f"coordinare: install-time checkout {repo} stays reachable during installer checks: {exc}\n")
        yield
        return
    try:
        yield
    finally:
        with contextlib.suppress(OSError):
            aside.rename(repo)


# The roots each command launched in the block sees read-only (_read_only_tree).
_READ_ONLY_ROOTS: contextvars.ContextVar[tuple[str, ...]] = contextvars.ContextVar("read_only_roots", default=())


@contextlib.contextmanager
def _read_only_tree(root: Path) -> Iterator[None]:
    """``root`` read-only for each command launched in the block, as the clean consumer's read-only mount is.

    On Linux each command runs in its own mount namespace where ``root`` is a read-only bind (read_only_view), and file
    modes are left exactly as they are, as on the consumer's mount. Elsewhere (a development host, where the view is
    not available) every write bit is removed for the block and each original mode restored after; links are left
    alone.

    Dettmore resume-012x: stripping write bits on Linux as well made every file under {cache} read-only, so rubycritic's
    FileUtils.cp_r of its gem's assets made read-only copies in tmp/rubycritic, and its next write into them failed
    with Permission denied. The consumer's read-only mount keeps file modes, so it never fails that way: the installer
    invented a failure, and three repairs (resume-012v) narrowed and replaced a check that was right.
    nare-native-043: a macOS host bind under Docker Desktop ignores the bits, which the mount view does not.
    """
    linux = sys.platform == 'linux'
    modes = {} if linux else {path: stat.S_IMODE(path.lstat().st_mode) for path in (root, *root.rglob("*"))
                              if not path.is_symlink()}
    token = _READ_ONLY_ROOTS.set((*_READ_ONLY_ROOTS.get(), str(root)))
    try:
        for path, mode in modes.items():
            with contextlib.suppress(OSError):
                path.chmod(mode & ~_WRITE_BITS)
        yield
    finally:
        _READ_ONLY_ROOTS.reset(token)
        for path, mode in modes.items():
            with contextlib.suppress(OSError):
                path.chmod(mode)


async def _run_consumer_phase(
    manifest: EnvironmentManifest,
    *,
    roots: dict[str, str],
    env: dict[str, str],
    digest: str,
    results: dict[str, CheckResult],
    redactions: frozenset[str],
    install: bool,
    scope: str,
    secret_names: Sequence[str],
    runtime_env: Mapping[str, str] | None,
    credentials: Mapping[str, str] | None,
    command_deadline: float | None,
    execution_source_digest: str | None,
) -> VerificationReport:
    """Activation, services and checks, in the source copy a clean consumer would see."""
    # Dettmore e2e-54: with install-ruby failed, every generation still started the services, whose ruby-based mock
    # failed with "env: 'ruby': No such file or directory" and read as a fault of its own. A service starts only when
    # every required install passed; otherwise its steps are not_run and name the installs.
    def in_scope(command: Command) -> bool:
        return not (scope and command.scope and scope not in command.scope)

    blocked = [command.id for command in manifest.install
               if install and command.required and in_scope(command)
               and (command.id not in results or results[command.id].status != "pass")]
    note = "required install did not pass: " + ", ".join(blocked[:8])
    # Activation paths are execution prerequisites, even when a command uses absolute argv. One a failed install was
    # to create is that install's consequence, not a fault of its own: nare-native-013's and -018's repair authors
    # read it as one, pre-created the virtualenv's bin directory, and uv then refused the existing directory.
    missing = [
        path for path in manifest.activation.path if not Path(_expand(path, roots, env)).is_dir()
    ]
    if missing:
        # Expose only manifest templates, never expanded paths or generated credentials.
        detail = _redact(", ".join(missing), env, extra_values=redactions)
        message = ((ACTIVATION_CONSEQUENCE + note) if blocked else "declared activation path missing") + ": " + detail
        encoded = message.encode()
        results["activation"] = CheckResult(
            id="activation",
            status="not_run" if blocked else "fail",
            required=True,
            output=encoded[:OUTPUT_LIMIT].decode(errors="ignore"),
            output_truncated=len(encoded) > OUTPUT_LIMIT,
            manifest_digest=digest,
            context=scope,
        )
    if blocked:
        for service in manifest.services:
            if scope and service.start.scope and scope not in service.start.scope:
                continue
            for command in (service.init, service.start, service.health, service.stop):
                if command is not None:
                    results[command.id] = CheckResult(id=command.id, status="not_run", required=service.required,
                                                      output=note, manifest_digest=digest, context=scope)
        for check in manifest.checks:
            results[check.id] = CheckResult(
                id=check.id, status="not_run", required=check.required and in_scope(check),
                output="environment prerequisite failed" if in_scope(check) else "outside requested scope",
                manifest_digest=digest, context=scope)
    else:
        async with manifest_services(manifest, **roots, _results=results, scope=scope, secret_names=secret_names,
                                     runtime_env=runtime_env, credentials=credentials,
                                     command_deadline=command_deadline) as services:
            if missing or any(
                r.required and r.status != "pass" for r in [*results.values(), *services]
            ):
                for check in manifest.checks:
                    results[check.id] = CheckResult(
                        id=check.id,
                        status="not_run",
                        required=check.required,
                        output="environment prerequisite failed",
                        manifest_digest=digest,
                        context=scope,
                    )
            else:
                copies = CheckCopies(Path(roots["repo"]))
                try:
                    await _commands(
                        manifest.checks, roots=roots, env=env, digest=digest, scope=scope, results=results,
                        redactions=redactions, budget=command_deadline, residual=runtime_env is not None,
                        copies=copies,
                    )
                finally:
                    copies.close()
    if not any(
        check.required and (not scope or not check.scope or scope in check.scope) for check in manifest.checks
    ):
        results["applicable_checks"] = CheckResult(
            id="applicable_checks",
            status="not_run",
            required=True,
            output="no required baseline check applies to requested scope",
            manifest_digest=digest,
            context=scope,
        )
    _bound_outputs(results)
    order = {
        command.id: index for index, command in enumerate([*manifest.install, *manifest.checks])
    }
    return VerificationReport(
        execution_source_digest=execution_source_digest,
        manifest_digest=digest,
        scope=scope,
        results=sorted(results.values(), key=lambda r: order.get(r.id, -1)),
    )


async def run_manifest(
    manifest: EnvironmentManifest, *, cache: str | Path, repo: str | Path, scratch: str | Path,
    install: bool = False, scope: str = "", secret_names: Sequence[str] = (),
    execution_source_digest: str | None = None,
    runtime_artifacts: RuntimeArtifactReceipt | None = None,
    runtime_deadline: float | None = None, runtime_lease: RuntimeLease | None = None,
    credentials: Mapping[str, str] | None = None,
    reuse: InstallReuse | None = None, keep_carry: bool = False,
) -> VerificationReport:
    """``reuse`` and ``keep_carry`` are for a repair generation's installer only (issue 376 install reuse): the
    installs taken from the previous generation, and whether a failed run keeps its guest disk for the next one."""
    if reuse is not None:
        if not install or runtime_lease is not None:
            raise ValueError("install reuse applies to an owned installer run only")
        reuse.validate_for(manifest)
    try:
        if credentials is None:
            credentials = local_credential_values(manifest, supplied=secret_names)
        elif set(credentials) != {credential.name for credential in manifest.local_credentials}:
            raise ValueError("local_credential_conflict")
    except ValueError:
        return VerificationReport(execution_source_digest=execution_source_digest, manifest_digest=manifest.digest(),
            scope=scope, results=[CheckResult(id="local_credentials", required=True, status="fail",
                output="a declared local credential name is also supplied as a runtime secret",
                manifest_digest=manifest.digest(), context=scope)])
    commands = functools.partial(_run_manifest_commands, credentials=credentials, reuse=reuse)
    if manifest.runtime is not None:
        from .runtime_execution import execute_with_runtime

        report = await execute_with_runtime(manifest, cache=cache, repo=repo, scratch=scratch,
            install=install, scope=scope, secret_names=secret_names, execution_source_digest=execution_source_digest,
            runtime_artifacts=runtime_artifacts, runtime_deadline=runtime_deadline, runtime_lease=runtime_lease,
            commands=commands, redact_values=frozenset(credentials.values()),
            carry=reuse.carry if reuse is not None else None, reusing=reuse is not None, keep_carry=keep_carry)
    else:
        if runtime_lease is not None or runtime_artifacts is not None:
            raise ValueError("native manifest cannot use private runtime evidence")
        report = await commands(manifest, cache=cache, repo=repo, scratch=scratch,
            install=install, scope=scope, secret_names=secret_names, execution_source_digest=execution_source_digest)
    return mark_reused(report, reuse)


def mark_reused(report: VerificationReport, reuse: InstallReuse | None) -> VerificationReport:
    """Name the installs a run reused, so its report can never be read as acceptance evidence."""
    if reuse is not None:
        report.reused_installs = sorted(reuse.records)
    return report


async def run_trial(
    base: EnvironmentManifest, manifest: EnvironmentManifest, *, trial: TrialReceipt, cache: str | Path,
    repo: str | Path, scratch: str | Path, execution_source_digest: str, runtime_deadline: float,
    secret_names: Sequence[str] = (),
) -> VerificationReport:
    """A repair's diagnostic run on its failed generation's trial disk, with fresh local credentials."""
    from .runtime_execution import execute_trial

    credentials = local_credential_values(manifest, supplied=secret_names)
    commands = functools.partial(_run_manifest_commands, credentials=credentials)
    return await execute_trial(base, manifest, trial=trial, cache=cache, repo=repo, scratch=scratch,
        secret_names=secret_names, execution_source_digest=execution_source_digest,
        runtime_deadline=runtime_deadline, commands=commands)


def local_credential_values(manifest: EnvironmentManifest, *, supplied: Collection[str]) -> dict[str, str]:
    """Fresh values for credentials of services the manifest starts; never persisted, never operator secrets."""
    names = [credential.name for credential in manifest.local_credentials]
    # A generated value must never stand in for an operator secret or shadow an inherited variable.
    # Names an enclosing runner generated (a job's verify subprocess) are regenerated, not conflicts.
    try:
        enclosing = set(json.loads(os.environ.get(GENERATED_NAMES_ENV, "[]")))
    except (TypeError, ValueError):
        enclosing = set()
    if set(names) & (set(supplied) | (set(os.environ) - enclosing)):
        raise ValueError("local_credential_conflict")
    return {name: secrets.token_urlsafe(32) for name in names}


def _secret_payload() -> str:
    """Remove all transport controls before restoring values or launching children."""
    prefix = "COORDINARE_ENV_SECRET_VALUES"
    fields = {key: os.environ.pop(key) for key in tuple(os.environ)
              if key == prefix or key.startswith(prefix + "_")}
    count = fields.pop(prefix + "_COUNT", None)
    encoded = fields.pop(prefix, "")
    if count is not None:
        if not count.isascii() or not count.isdecimal() or not 1 <= int(count) <= 6 or encoded:
            raise ValueError("invalid credential fragment count")
        fragments = [fields.pop(prefix + "_" + str(index)) for index in range(int(count))]
        if any(len(fragment) > 64 * 1024 for fragment in fragments):
            raise ValueError("credential fragment exceeds transfer bound")
        encoded = "".join(fragments)
    if fields or len(encoded) > 384 * 1024:
        raise ValueError("credential payload exceeds transfer bound")
    return encoded


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--manifest")
    parser.add_argument("--manifest-stdin", action="store_true")
    parser.add_argument("--cache", required=True)
    parser.add_argument("--repo", required=True)
    parser.add_argument("--scratch", required=True)
    parser.add_argument("--scope", default="")
    parser.add_argument("--install", action="store_true")
    args = parser.parse_args()
    execution_source_digest = os.environ.pop("COORDINARE_ENV_EXECUTION_SOURCE_DIGEST", None)
    secret_names: list[str] = []
    try:
        encoded_secrets = _secret_payload()
    except (ValueError, KeyError):
        parser.error('invalid transient secret environment payload')
    if encoded_secrets:
        try:
            if len(encoded_secrets) > 384 * 1024:
                raise ValueError('secret environment exceeds bounded transfer')
            supplied = json.loads(base64.b64decode(encoded_secrets, validate=True))
            if not isinstance(supplied, dict) or any(
                not isinstance(key, str) or not re.fullmatch(r'[A-Za-z_][A-Za-z0-9_]*', key)
                or key.startswith('COORDINARE_ENV_')
                or key in {'BASH_ENV', 'ENV', 'COORDINARE_REPO_DIR'}
                or not isinstance(value, str) or '\0' in value
                for key, value in supplied.items()
            ):
                raise ValueError('invalid secret environment shape')
            os.environ.update(supplied)
            secret_names = list(supplied)
        except (ValueError, UnicodeError, binascii.Error):
            parser.error('invalid transient secret environment payload')
    manifest = EnvironmentManifest.model_validate(
        json.loads(sys.stdin.read() if args.manifest_stdin else args.manifest),
    )
    from .runtime_transport import consume_runtime_controls

    runtime_deadline, runtime_artifacts = consume_runtime_controls(required=manifest.runtime is not None, install=args.install)
    from .runtime_execution import PrivateRuntimeIncompleteError

    try:
        report = run_cli(
            run_manifest(
                manifest,
                cache=args.cache,
                repo=args.repo,
                scratch=args.scratch,
                scope=args.scope, execution_source_digest=execution_source_digest,
                install=args.install,
                secret_names=secret_names,
                runtime_deadline=runtime_deadline, runtime_artifacts=runtime_artifacts,
            ),
        )
    except PrivateRuntimeIncompleteError as exc:
        # The run holds either way; emit the evidence instead of only a traceback.
        if exc.report is None:
            raise
        report = exc.report
    sys.stdout.write(report.model_dump_json() + "\n")
    raise SystemExit(0 if report.passed and not report.runtime_incomplete else 1)


if __name__ == "__main__":
    main()
