"""The installer's services and checks, without network, as the clean consumer runs them.

dettmore-golden-001: a check fetched its advisory database over the network when it ran. Every installer check passed,
and only the clean consumer, which has no network, found it, after the disk was sealed, where no repair could reach
it. The same holds for any tool in any stack that downloads at use time. So in a private runtime's installer, services
and checks run in a child process with its own user and network namespace: only loopback is up there, and nothing
leaves the carrier, exactly as in the consumer's carrier. The guest is cut off for the phase too (guest_offline).
Installs keep the network.

What the carrier listens on over loopback when the phase starts (the guest's control port and its forwarded endpoints)
stays reachable: each such port is relayed through a Unix socket in a private directory, the one path between the two
namespaces. Services the phase starts listen inside it, beside the checks that use them.

Where the kernel refuses the namespaces, the phase runs as before, with the carrier's network, and says so on stderr.
"""
from __future__ import annotations

import asyncio
import contextlib
import errno
import fcntl
import ipaddress
import json
import os
import shutil
import signal
import socket
import struct
import sys
import tempfile
import urllib.parse
from pathlib import Path
from typing import TYPE_CHECKING, Any

from .models import CheckResult, EnvironmentManifest, VerificationReport

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Awaitable, Callable, Iterable, Mapping, Sequence

_SIOCGIFFLAGS = 0x8913
_SIOCSIFFLAGS = 0x8914
_IFF_UP = 0x1
_LISTEN = "0A"
# Grace for the phase's own teardown (services stop within runner.TEARDOWN_STOP_SECONDS) after a cancellation.
STOP_GRACE_SECONDS = 120.0
UNAVAILABLE_NOTE = "coordinare: installer services and checks run with the carrier's network: "


def listening_ports(tables: Mapping[str, str] | None = None) -> list[tuple[str, int]]:
    """``(host, port)`` for every TCP socket listening on loopback or every address, from /proc/net/tcp and tcp6."""
    if tables is None:
        tables = {}
        for name in ("tcp", "tcp6"):
            with contextlib.suppress(OSError):
                tables[name] = Path(f"/proc/net/{name}").read_text()
    found: set[tuple[str, int]] = set()
    for name, text in tables.items():
        for line in text.splitlines()[1:]:
            fields = line.split()
            if len(fields) < 4 or fields[3] != _LISTEN:
                continue
            address, _, port = fields[1].partition(":")
            raw = bytes.fromhex(address)
            ip: ipaddress.IPv4Address | ipaddress.IPv6Address
            if name == "tcp":
                ip = ipaddress.IPv4Address(raw[::-1])
            else:
                ip = ipaddress.IPv6Address(b"".join(raw[i:i + 4][::-1] for i in range(0, 16, 4)))
                if ip.ipv4_mapped is not None:
                    ip = ip.ipv4_mapped
            if not (ip.is_loopback or ip.is_unspecified):
                continue
            # A port on every address is reached, in the phase, on loopback.
            host = ("127.0.0.1" if ip.version == 4 else "::1") if ip.is_unspecified else str(ip)
            found.add((host, int(port, 16)))
    return sorted(found)


def _socket_name(host: str, port: int) -> str:
    return f"{host.replace(':', '_')}-{port}.sock"


# A Unix socket address holds 108 bytes on Linux, its terminator included.
SOCKET_PATH_BYTES = 107


def _relay_directory(parent: str | None, ports: Iterable[tuple[str, int]]) -> Path:
    """A private directory for the relay sockets: under ``parent`` where their paths fit a socket address, and under
    /tmp where they do not. The sockets are reached only by this process and its child, so any directory serves; a
    long ``parent`` made bind fail with "AF_UNIX path too long" and took the whole phase down with it."""
    directory = Path(tempfile.mkdtemp(prefix="coordinare-offline-", dir=parent))
    fits = all(len(os.fsencode(directory / _socket_name(host, port))) <= SOCKET_PATH_BYTES for host, port in ports)
    if fits or parent is None or not os.path.isdir("/tmp"):
        return directory
    directory.rmdir()
    return Path(tempfile.mkdtemp(prefix="coordinare-offline-", dir="/tmp"))


async def _pump(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
    try:
        while data := await reader.read(65536):
            writer.write(data)
            await writer.drain()
    except (ConnectionError, OSError):
        pass
    finally:
        with contextlib.suppress(Exception):
            if writer.can_write_eof():
                writer.write_eof()


async def _splice(a: tuple[asyncio.StreamReader, asyncio.StreamWriter],
                  b: tuple[asyncio.StreamReader, asyncio.StreamWriter]) -> None:
    try:
        await asyncio.gather(_pump(a[0], b[1]), _pump(b[0], a[1]))
    finally:
        for writer in (a[1], b[1]):
            writer.close()
            with contextlib.suppress(Exception):
                await writer.wait_closed()


class _Relays:
    """Relay servers and their open connections. close() cancels and awaits every connection, so none is left for the
    event loop's teardown (dettmore-golden-004: a half-closed guest connection, left pending, made Python print
    "Task was destroyed but it is pending" into the output the host parses as the report, and the run held)."""

    def __init__(self) -> None:
        self.servers: list[asyncio.Server] = []
        self.connections: set[asyncio.Task[Any]] = set()

    def tracked(self, handler: Callable[[asyncio.StreamReader, asyncio.StreamWriter], Awaitable[None]],
                ) -> Callable[[asyncio.StreamReader, asyncio.StreamWriter], Awaitable[None]]:
        async def connection(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
            task = asyncio.current_task()
            assert task is not None
            self.connections.add(task)
            try:
                await handler(reader, writer)
            finally:
                self.connections.discard(task)
        return connection

    async def close(self) -> None:
        for server in self.servers:
            server.close()
        pending = list(self.connections)
        for task in pending:
            task.cancel()
        await asyncio.gather(*pending, return_exceptions=True)


async def _outer_relays(ports: Iterable[tuple[str, int]], directory: Path) -> _Relays:
    """In the carrier's namespace: a Unix socket per loopback port, each connection spliced to that port."""
    relays = _Relays()
    for host, port in ports:
        async def connect(reader: asyncio.StreamReader, writer: asyncio.StreamWriter, host: str = host,
                          port: int = port) -> None:
            try:
                upstream = await asyncio.open_connection(host, port)
            except OSError:
                writer.close()
                return
            await _splice((reader, writer), upstream)
        relays.servers.append(await asyncio.start_unix_server(
            relays.tracked(connect), path=str(directory / _socket_name(host, port))))
    return relays


async def _inner_relays(relays: Sequence[tuple[str, int, str]]) -> _Relays:
    """In the phase's namespace: the same loopback ports, each connection spliced to its Unix socket."""
    inner = _Relays()
    for host, port, path in relays:
        async def connect(reader: asyncio.StreamReader, writer: asyncio.StreamWriter, path: str = path) -> None:
            try:
                upstream = await asyncio.open_unix_connection(path)
            except OSError:
                writer.close()
                return
            await _splice((reader, writer), upstream)
        with contextlib.suppress(OSError):  # an address family the namespace lacks
            inner.servers.append(await asyncio.start_server(inner.tracked(connect), host, port))
    return inner


def isolate() -> None:
    """Enter a new user and network namespace with only loopback up. Must run before any thread starts."""
    if sys.platform != "linux":
        raise OSError(f"no Linux namespaces on {sys.platform}")
    uid, gid = os.getuid(), os.getgid()
    try:
        os.unshare(os.CLONE_NEWUSER | os.CLONE_NEWNET)
    except OSError as exc:
        if exc.errno == errno.ENOSPC:
            raise OSError(exc.errno, "namespace limit reached creating user and network namespaces") from exc
        raise
    for name, text in (("setgroups", "deny"), ("uid_map", f"{uid} {uid} 1"), ("gid_map", f"{gid} {gid} 1")):
        with open(f"/proc/self/{name}", "w") as stream:
            stream.write(text)
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as probe:
        request = struct.pack("16sH22x", b"lo", 0)
        flags = struct.unpack("16sH22x", fcntl.ioctl(probe, _SIOCGIFFLAGS, request))[1]
        fcntl.ioctl(probe, _SIOCSIFFLAGS, struct.pack("16sH22x", b"lo", flags | _IFF_UP))


# The guest's own network. The child's namespace cuts the carrier, but a check's container runs in the guest, whose
# QEMU user network still reaches out during installation (the consumer's has restrict=on). So for the same phase the
# guest refuses every new connection leaving through its network devices, in both address families and for its
# containers (Docker's DOCKER-USER chain, evaluated before Docker's own forwarding rules). Only replies to connections
# made into the guest (the control link, forwarded endpoints) still leave. Containers still reach each other over the
# guest's bridges. A connection is refused at once, so a check that downloads fails fast rather than at its timeout.
GUEST_NETWORK_SECONDS = 60.0
_GUEST_CHAIN = "COORDINARE-OFFLINE"
GUEST_RESTORE = f"""
for t in iptables ip6tables; do
  for chain in OUTPUT DOCKER-USER FORWARD; do
    while $t -D "$chain" -j {_GUEST_CHAIN} 2>/dev/null; do :; done
  done
  $t -F {_GUEST_CHAIN} 2>/dev/null || true
  $t -X {_GUEST_CHAIN} 2>/dev/null || true
done
"""
GUEST_CUT = GUEST_RESTORE + f"""
set -eu
uplinks=$(for i in /sys/class/net/*; do if [ -e "$i/device" ]; then basename "$i"; fi; done)
for t in iptables ip6tables; do
  $t -N {_GUEST_CHAIN}
  for dev in $uplinks; do
    $t -A {_GUEST_CHAIN} -o "$dev" -m conntrack --ctstate ESTABLISHED,RELATED --ctdir REPLY -j RETURN
    $t -A {_GUEST_CHAIN} -o "$dev" -p tcp -j REJECT --reject-with tcp-reset
    $t -A {_GUEST_CHAIN} -o "$dev" -j REJECT
  done
  $t -I OUTPUT 1 -j {_GUEST_CHAIN}
  if $t -n -L DOCKER-USER >/dev/null 2>&1; then $t -I DOCKER-USER 1 -j {_GUEST_CHAIN}
  else $t -I FORWARD 1 -j {_GUEST_CHAIN}; fi
done
"""


def _guest_shell(runtime_env: Mapping[str, str]) -> list[str] | None:
    """The command that runs a script in a private runtime's guest, over the lease's own ssh; None without a guest."""
    endpoint = urllib.parse.urlsplit(runtime_env.get("DOCKER_HOST", ""))
    wrapper = Path(runtime_env.get("COORDINARE_ENV_RUNTIME_BIN", "")) / "ssh"
    if endpoint.scheme != "ssh" or not endpoint.hostname or not runtime_env.get("COORDINARE_ENV_RUNTIME_BIN") or (
            not os.access(wrapper, os.X_OK)):
        return None
    port = ["-p", str(endpoint.port)] if endpoint.port else []
    return [str(wrapper), *port, f"{endpoint.username or 'root'}@{endpoint.hostname}", "sh -s"]


async def _in_guest(shell: list[str], script: str) -> tuple[int | None, str]:
    process = await asyncio.create_subprocess_exec(*shell, stdin=asyncio.subprocess.PIPE,
                                                   stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT)
    try:
        output, _ = await asyncio.wait_for(process.communicate(script.encode()), GUEST_NETWORK_SECONDS)
    except TimeoutError:
        with contextlib.suppress(ProcessLookupError):
            process.kill()
        await process.wait()
        return None, "timed out"
    return process.returncode, output.decode(errors="replace")


@contextlib.asynccontextmanager
async def guest_offline(runtime_env: Mapping[str, str] | None) -> AsyncIterator[None]:
    """The private runtime guest without network for the phase; nothing outside a guest. Fails closed: a guest that
    cannot be cut off raises, so no check runs with a network the clean consumer will not have."""
    shell = _guest_shell(runtime_env) if runtime_env is not None else None
    if shell is None:
        yield
        return
    code, output = await _in_guest(shell, GUEST_CUT)
    try:
        if code != 0:
            raise RuntimeError(f"the private runtime guest could not be cut off from the network for services and "
                               f"checks (exit {code}): {output.strip()[-2000:]}")
        yield
    finally:
        # Installs after a repair, and a trial, need the network back; a guest already gone has nothing to restore.
        await _in_guest(shell, GUEST_RESTORE)


async def run_offline(
    manifest: EnvironmentManifest, *, roots: dict[str, str], env: dict[str, str], digest: str,
    results: dict[str, CheckResult], redactions: frozenset[str], install: bool, scope: str,
    secret_names: Sequence[str], runtime_env: Mapping[str, str] | None, credentials: Mapping[str, str] | None,
    command_deadline: float | None, execution_source_digest: str | None, read_only: Sequence[str],
    temporary_parent: str | None = None,
) -> VerificationReport | None:
    """The consumer phase (runner._run_consumer_phase) in a child without network; None where it cannot be isolated.

    ``results`` receives each result as the child reports it, so a cancelled phase keeps what finished.
    """
    ports = listening_ports()
    directory = _relay_directory(temporary_parent, ports)
    relays: _Relays | None = None
    process = None
    try:
        directory.chmod(0o700)
        relays = await _outer_relays(ports, directory)
        request = {
            "manifest": manifest.canonical_json(), "roots": roots, "env": env, "digest": digest,
            "results": {key: value.model_dump(mode="json") for key, value in results.items()},
            "redactions": sorted(redactions), "install": install, "scope": scope, "secret_names": list(secret_names),
            "runtime_env": dict(runtime_env) if runtime_env is not None else None,
            "credentials": dict(credentials) if credentials is not None else None,
            "command_deadline": command_deadline, "execution_source_digest": execution_source_digest,
            "read_only": list(read_only),
            "relays": [[host, port, str(directory / _socket_name(host, port))] for host, port in ports],
        }
        process = await asyncio.create_subprocess_exec(
            sys.executable, "-I", "-m", __name__, stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
            limit=64 * 1024 * 1024,
        )
        assert process.stdin is not None and process.stdout is not None
        process.stdin.write(json.dumps(request).encode())
        process.stdin.close()
        report = None
        while line := await process.stdout.readline():
            message = json.loads(line)
            if "unavailable" in message:
                sys.stderr.write(UNAVAILABLE_NOTE + message["unavailable"] + "\n")
                await process.wait()
                return None
            if "result" in message:
                result = CheckResult.model_validate(message["result"])
                results[result.id] = result
            elif "report" in message:
                report = VerificationReport.model_validate(message["report"])
        code = await process.wait()
        if report is None:
            raise RuntimeError(f"the offline installer phase exited {code} without a report")
        results.update({result.id: result for result in report.results})
        return report
    except asyncio.CancelledError:
        if process is not None and process.returncode is None:
            with contextlib.suppress(ProcessLookupError):
                process.send_signal(signal.SIGTERM)
            try:
                await asyncio.wait_for(asyncio.shield(process.wait()), STOP_GRACE_SECONDS)
            except TimeoutError:
                with contextlib.suppress(ProcessLookupError):
                    process.kill()
        raise
    finally:
        if relays is not None:
            await relays.close()
        shutil.rmtree(directory, ignore_errors=True)


class _Reporting(dict[str, CheckResult]):
    """The phase's results, each also written to the parent as it lands."""

    def __init__(self, initial: dict[str, CheckResult], emit: Callable[[dict[str, Any]], None]) -> None:
        super().__init__(initial)
        self._emit = emit

    def __setitem__(self, key: str, value: CheckResult) -> None:
        super().__setitem__(key, value)
        self._emit({"result": value.model_dump(mode="json")})


async def _child(request: dict[str, Any], emit: Callable[[dict[str, Any]], None]) -> None:
    from . import runner

    manifest = EnvironmentManifest.model_validate(json.loads(request["manifest"]))
    if manifest.digest() != request["digest"]:
        raise RuntimeError("the offline installer phase received a different manifest")
    relays = await _inner_relays([(host, int(port), path) for host, port, path in request["relays"]])
    task = asyncio.current_task()
    assert task is not None
    asyncio.get_running_loop().add_signal_handler(signal.SIGTERM, task.cancel)
    token = runner._READ_ONLY_ROOTS.set(tuple(request["read_only"]))
    try:
        results = _Reporting({key: CheckResult.model_validate(value) for key, value in request["results"].items()},
                             emit)
        report = await runner._run_consumer_phase(
            manifest, roots=request["roots"], env=request["env"], digest=request["digest"], results=results,
            redactions=frozenset(request["redactions"]), install=request["install"], scope=request["scope"],
            secret_names=request["secret_names"], runtime_env=request["runtime_env"],
            credentials=request["credentials"], command_deadline=request["command_deadline"],
            execution_source_digest=request["execution_source_digest"])
        emit({"report": report.model_dump(mode="json", exclude={"passed"})})  # recomputed by the parent, never sent
    finally:
        runner._READ_ONLY_ROOTS.reset(token)
        await relays.close()


def main() -> None:
    # The protocol has this process's stdout to itself; anything else written there goes to stderr.
    channel = os.fdopen(os.dup(1), "w")
    os.dup2(2, 1)

    def emit(message: dict[str, Any]) -> None:
        channel.write(json.dumps(message) + "\n")
        channel.flush()

    request = json.loads(sys.stdin.read())
    try:
        isolate()
    except OSError as exc:
        emit({"unavailable": f"no network namespace ({exc})"})
        return
    asyncio.run(_child(request, emit))


if __name__ == "__main__":
    main()
