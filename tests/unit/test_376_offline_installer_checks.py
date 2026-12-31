"""dettmore-golden-001: a check fetched its advisory database when it ran. Every installer check passed, and only the
clean consumer, which has no network, found it, after the disk was sealed.

A private runtime's installer runs its services and checks without network, as the clean consumer does
(offline_phase): only loopback is up, the carrier's loopback listeners (the guest's control port and endpoints) are
relayed in, and services the phase starts sit beside the checks that use them. Installs keep the network. Nothing
here knows what the check or service is.

The namespace tests need Linux and unprivileged user namespaces; they run in the carrier (see the module docstring
of offline_phase) and skip where the kernel refuses them.
"""
from __future__ import annotations

import asyncio
import os
import socket
import subprocess
import sys
import textwrap

import pytest
from coordinare_service_inference.environment import offline_phase, runner
from coordinare_service_inference.environment.models import EnvironmentManifest
from coordinare_service_inference.environment.runner import _run_manifest_commands


def _manifest(checks, **changes):
    data = {"schema_version": 1, "symphony_name": "fixture", "source_commit": "a" * 40, "inputs": {},
            "requirements": [], "install": [], "checks": checks, "activation": {}, "services": [],
            "empty_reason": "uses base image", "policy_version": "351-v1"}
    data.update(changes)
    return EnvironmentManifest.model_validate(data)


def _namespaces_available() -> bool:
    if sys.platform != "linux":
        return False
    probe = "from coordinare_service_inference.environment.offline_phase import isolate; isolate()"
    return subprocess.run([sys.executable, "-I", "-c", probe], capture_output=True).returncode == 0


needs_namespaces = pytest.mark.skipif(not _namespaces_available(),
                                      reason="needs Linux with unprivileged user and network namespaces")


def test_listening_ports_are_the_loopback_and_wildcard_listeners():
    tables = {
        "tcp": textwrap.dedent("""\
              sl  local_address rem_address   st
               0: 0100007F:DFAF 00000000:0000 0A 0
               1: 00000000:0016 00000000:0000 0A 0
               2: 0B00007F:A1B2 00000000:0000 0A 0
               3: 0A00020F:0050 00000000:0000 0A 0
               4: 0100007F:1F90 0100007F:9999 01 0
            """),
        "tcp6": textwrap.dedent("""\
              sl  local_address rem_address st
               0: 00000000000000000000000001000000:1F91 00000000000000000000000000000000:0000 0A 0
               1: 0000000000000000FFFF00000100007F:1F92 00000000000000000000000000000000:0000 0A 0
            """),
    }
    # The guest's forward (127.0.0.1), a wildcard listener, Docker's DNS (127.0.0.11), IPv6 and IPv4-mapped loopback;
    # never another address, and never a connected socket.
    assert offline_phase.listening_ports(tables) == [
        ("127.0.0.1", 22), ("127.0.0.1", 8082), ("127.0.0.1", 57263), ("127.0.0.11", 41394), ("::1", 8081)]


@pytest.mark.asyncio
async def test_a_child_that_cannot_isolate_leaves_the_phase_to_run_as_before(tmp_path, monkeypatch, capsys):
    fake = tmp_path / "python"
    fake.write_text('#!/bin/sh\ncat >/dev/null\necho \'{"unavailable": "no network namespace (EPERM)"}\'\n')
    fake.chmod(0o755)
    monkeypatch.setattr(offline_phase.sys, "executable", str(fake))
    report = await offline_phase.run_offline(
        _manifest([{"id": "c", "argv": ["true"]}]), roots={}, env={}, digest="d", results={},
        redactions=frozenset(), install=True, scope="", secret_names=(), runtime_env={}, credentials=None,
        command_deadline=None, execution_source_digest=None, read_only=(), temporary_parent=str(tmp_path))
    assert report is None
    assert offline_phase.UNAVAILABLE_NOTE + "no network namespace (EPERM)" in capsys.readouterr().err
    assert [path.name for path in tmp_path.iterdir()] == ["python"]


def test_relay_sockets_move_to_a_short_directory_when_the_shared_one_is_too_long(tmp_path):
    # A bind under a long temporary parent failed with "AF_UNIX path too long" and ended the phase.
    ports = [("127.0.0.1", 65535)]
    long_parent = tmp_path / ("p" * 90)
    long_parent.mkdir()
    directory = offline_phase._relay_directory(str(long_parent), ports)
    try:
        assert long_parent not in directory.parents and list(long_parent.iterdir()) == []
        path = str(directory / offline_phase._socket_name(*ports[0]))
        assert len(os.fsencode(path)) <= offline_phase.SOCKET_PATH_BYTES
        with socket.socket(socket.AF_UNIX) as server:
            server.bind(path)
    finally:
        __import__("shutil").rmtree(directory)
    short = offline_phase._relay_directory(None, ports)
    kept = offline_phase._relay_directory(str(tmp_path), [])
    try:
        assert kept.parent == tmp_path
    finally:
        short.rmdir()
        kept.rmdir()


def test_the_guidance_says_checks_run_without_network():
    from coordinare.services import environment_capabilities

    source = __import__("inspect").getsource(environment_capabilities)
    assert "They also run without network, as the clean consumer does" in source
    assert "a check must never download" in source


def _dirs(tmp_path):
    roots = {name: tmp_path / name for name in ("cache", "repo", "scratch")}
    for path in roots.values():
        path.mkdir()
    return roots


@pytest.fixture
def outer_server():
    """A carrier loopback listener, standing in for the guest's forwarded control port."""
    server = socket.create_server(("127.0.0.1", 0))
    port = server.getsockname()[1]

    async def serve():
        loop = asyncio.get_running_loop()
        server.setblocking(False)
        while True:
            connection, _ = await loop.sock_accept(server)
            await loop.sock_sendall(connection, b"guest\n")
            connection.close()

    yield port, serve
    server.close()


@needs_namespaces
@pytest.mark.asyncio
async def test_installer_checks_have_no_network_but_reach_the_carriers_loopback(tmp_path, monkeypatch, outer_server):
    monkeypatch.setattr(runner, "COMMAND_TMPDIR", str(tmp_path / "absent"))
    port, serve = outer_server
    outer_net = os.readlink("/proc/self/ns/net")
    unreachable = ('import socket\ntry:\n    socket.create_connection(("192.0.2.1", 80), timeout=5)\n'
                   'except OSError as e:\n    print(e); raise SystemExit(0 if e.errno == 101 else 1)\nraise SystemExit(1)')
    guest = f'import socket; assert socket.create_connection(("127.0.0.1", {port})).recv(10) == b"guest\\n"'
    manifest = _manifest(
        [{"id": "no-network", "argv": [sys.executable, "-c", unreachable]},
         {"id": "own-namespace", "argv": ["bash", "-c", f'test "$(readlink /proc/self/ns/net)" != "{outer_net}"']},
         {"id": "guest-reachable", "argv": [sys.executable, "-c", guest]}],
        install=[{"id": "install-has-network",
                  "argv": ["bash", "-c", f'test "$(readlink /proc/self/ns/net)" = "{outer_net}"']}])
    serving = asyncio.create_task(serve())
    try:
        report = await _run_manifest_commands(manifest, **_dirs(tmp_path), install=True, runtime_env={})
    finally:
        serving.cancel()
    assert report.passed, [(r.id, r.status, r.output) for r in report.results]


@needs_namespaces
@pytest.mark.asyncio
async def test_a_service_the_phase_starts_is_reachable_by_its_checks(tmp_path, monkeypatch):
    monkeypatch.setattr(runner, "COMMAND_TMPDIR", str(tmp_path / "absent"))
    server = ('import socket,pathlib\ns=socket.create_server(("127.0.0.1",0))\n'
              'pathlib.Path("{scratch}/port").write_text(str(s.getsockname()[1]))\n'
              'while True:\n    c,_=s.accept(); c.sendall(b"up"); c.close()')
    probe = 'import socket,pathlib; assert socket.create_connection(("127.0.0.1", int(pathlib.Path("{scratch}/port").read_text()))).recv(2) == b"up"'
    manifest = _manifest(
        [{"id": "uses-service", "argv": [sys.executable, "-c", probe]}],
        services=[{"id": "svc", "required": True, "start": {"id": "start", "argv": [sys.executable, "-c", server]},
                   "health": {"id": "health", "argv": [sys.executable, "-c", probe]},
                   "stop": {"id": "stop", "argv": ["true"]}}])
    report = await _run_manifest_commands(manifest, **_dirs(tmp_path), install=True, runtime_env={})
    assert report.passed, [(r.id, r.status, r.output) for r in report.results]


@needs_namespaces
@pytest.mark.asyncio
async def test_a_check_that_downloads_fails_in_the_installer(tmp_path, monkeypatch):
    monkeypatch.setattr(runner, "COMMAND_TMPDIR", str(tmp_path / "absent"))
    fetch = ('import urllib.request\n'
             'urllib.request.urlopen("https://github.com/rubysec/ruby-advisory-db/archive/master.zip", timeout=10)')
    manifest = _manifest([{"id": "fetches-at-check-time", "argv": [sys.executable, "-c", fetch]}],
                         install=[{"id": "noop", "argv": ["true"]}])
    report = await _run_manifest_commands(manifest, **_dirs(tmp_path), install=True, runtime_env={})
    result = next(r for r in report.results if r.id == "fetches-at-check-time")
    assert result.status == "fail"


@needs_namespaces
@pytest.mark.asyncio
async def test_a_performer_install_keeps_the_network_for_its_checks(tmp_path, monkeypatch):
    monkeypatch.setattr(runner, "COMMAND_TMPDIR", str(tmp_path / "absent"))
    outer_net = os.readlink("/proc/self/ns/net")
    manifest = _manifest([{"id": "same-namespace",
                           "argv": ["bash", "-c", f'test "$(readlink /proc/self/ns/net)" = "{outer_net}"']}],
                         install=[{"id": "noop", "argv": ["true"]}])
    report = await _run_manifest_commands(manifest, **_dirs(tmp_path), install=True)
    assert report.passed, [(r.id, r.status, r.output) for r in report.results]


@needs_namespaces
@pytest.mark.asyncio
async def test_a_connection_still_open_when_the_phase_ends_leaves_no_noise(tmp_path, monkeypatch, capfd):
    """dettmore-golden-004: a half-closed guest connection was still pending when the phase ended; Python printed
    "Task was destroyed but it is pending" into the output the host parses as the report, and the run held."""
    monkeypatch.setattr(runner, "COMMAND_TMPDIR", str(tmp_path / "absent"))
    held: list[socket.socket] = []
    server = socket.create_server(("127.0.0.1", 0))
    port = server.getsockname()[1]

    async def hold_open():
        loop = asyncio.get_running_loop()
        server.setblocking(False)
        while True:
            connection, _ = await loop.sock_accept(server)
            held.append(connection)  # never answered, never closed

    # Each client sends and half-closes; the far end never closes, so the relay's return direction stays open. Enough
    # of them that the phase's garbage collector runs while they are pending, as over a real run's guest connections.
    client = ('import socket\nfor _ in range(400):\n'
              f'    s = socket.create_connection(("127.0.0.1", {port})); s.sendall(b"x"); s.shutdown(socket.SHUT_WR)\n'
              '    s.close()')
    manifest = _manifest([{"id": "half-close", "argv": [sys.executable, "-c", client]}],
                         install=[{"id": "noop", "argv": ["true"]}])
    serving = asyncio.create_task(hold_open())
    try:
        report = await _run_manifest_commands(manifest, **_dirs(tmp_path), install=True, runtime_env={})
    finally:
        serving.cancel()
        for connection in held:
            connection.close()
        server.close()
    assert report.passed, [(r.id, r.status, r.output) for r in report.results]
    err = capfd.readouterr().err
    assert "Task was destroyed" not in err and "Exception ignored" not in err, err


# The guest: a check's container runs in the private runtime guest, whose own network the carrier's namespace does
# not cover. The installer cuts it off for services and checks over the lease's ssh, and restores it afterwards.

def _fake_guest(tmp_path, *, cut_exit=0):
    """A lease's runtime bin whose ssh records each script it is given, in order, beside what the checks log."""
    runtime_bin = tmp_path / "runtime-bin"
    runtime_bin.mkdir()
    log = tmp_path / "events"
    ssh = runtime_bin / "ssh"
    ssh.write_text(textwrap.dedent(f"""\
        #!/bin/sh
        script=$(cat)
        case "$script" in
          *"-N COORDINARE-OFFLINE"*) echo "cut $*" >> {log}; exit {cut_exit} ;;
          *) echo "restore $*" >> {log} ;;
        esac
        """))
    ssh.chmod(0o755)
    runtime_env = {"DOCKER_HOST": "ssh://root@127.0.0.1:2299", "COORDINARE_ENV_RUNTIME_BIN": str(runtime_bin)}
    return runtime_env, log


@pytest.mark.asyncio
async def test_the_guest_is_cut_off_for_services_and_checks_and_restored_after(tmp_path, monkeypatch):
    monkeypatch.setattr(runner, "COMMAND_TMPDIR", str(tmp_path / "absent"))
    runtime_env, log = _fake_guest(tmp_path)
    manifest = _manifest([{"id": "check", "argv": ["bash", "-c", f"echo check >> {log}"]},
                          {"id": "failing", "argv": ["false"]}],
                         install=[{"id": "install", "argv": ["bash", "-c", f"echo install >> {log}"]}])
    report = await _run_manifest_commands(manifest, **_dirs(tmp_path), install=True, runtime_env=runtime_env)
    assert [r.status for r in report.results if r.id in {"check", "failing"}] == ["pass", "fail"]
    assert log.read_text().splitlines() == [
        "install", "cut -p 2299 root@127.0.0.1 sh -s", "check", "restore -p 2299 root@127.0.0.1 sh -s"]


@pytest.mark.asyncio
async def test_a_guest_that_cannot_be_cut_off_runs_no_check(tmp_path, monkeypatch):
    monkeypatch.setattr(runner, "COMMAND_TMPDIR", str(tmp_path / "absent"))
    runtime_env, log = _fake_guest(tmp_path, cut_exit=3)
    manifest = _manifest([{"id": "check", "argv": ["bash", "-c", f"echo check >> {log}"]}],
                         install=[{"id": "install", "argv": ["true"]}])
    with pytest.raises(RuntimeError, match="could not be cut off from the network"):
        await _run_manifest_commands(manifest, **_dirs(tmp_path), install=True, runtime_env=runtime_env)
    assert [line.split()[0] for line in log.read_text().splitlines()] == ["cut", "restore"]


@pytest.mark.asyncio
async def test_a_consumer_or_performer_never_touches_a_guest(tmp_path, monkeypatch):
    monkeypatch.setattr(runner, "COMMAND_TMPDIR", str(tmp_path / "absent"))
    runtime_env, log = _fake_guest(tmp_path)
    manifest = _manifest([{"id": "check", "argv": ["true"]}], install=[{"id": "install", "argv": ["true"]}])
    consumer, performer = tmp_path / "consumer", tmp_path / "performer"
    consumer.mkdir()
    performer.mkdir()
    await _run_manifest_commands(manifest, **_dirs(consumer), install=False, runtime_env=runtime_env)
    await _run_manifest_commands(manifest, **_dirs(performer), install=True)
    assert not log.exists()


def _stub_firewall(tmp_path, *, docker_user=True, fail_new_chain=False):
    """iptables and ip6tables that log their arguments; the guest's own tools are proven on the real guest image."""
    stubs = tmp_path / "stubs"
    stubs.mkdir()
    calls = tmp_path / "calls"
    for name in ("iptables", "ip6tables"):
        (stubs / name).write_text(textwrap.dedent(f"""\
            #!/bin/sh
            echo "{name} $*" >> {calls}
            case "$*" in
              "-D "*) exit 1 ;;
              "-n -L DOCKER-USER") exit {0 if docker_user else 1} ;;
              "-N "*) exit {1 if fail_new_chain else 0} ;;
            esac
            """))
        (stubs / name).chmod(0o755)
    return {"PATH": f"{stubs}:/usr/bin:/bin"}, calls


@pytest.mark.parametrize("docker_user", [True, False])
def test_the_guest_cut_inserts_its_chain_for_the_guest_and_its_containers(tmp_path, docker_user):
    env, calls = _stub_firewall(tmp_path, docker_user=docker_user)
    result = subprocess.run(["sh", "-s"], input=offline_phase.GUEST_CUT, text=True, env=env, capture_output=True)
    assert result.returncode == 0, result.stderr
    inserted = [line for line in calls.read_text().splitlines() if " -I " in line]
    forward = "DOCKER-USER" if docker_user else "FORWARD"
    assert inserted == [f"{tool} -I {chain} 1 -j COORDINARE-OFFLINE"
                        for tool in ("iptables", "ip6tables") for chain in ("OUTPUT", forward)]


def test_the_guest_cut_fails_when_a_rule_cannot_be_added(tmp_path):
    env, _ = _stub_firewall(tmp_path, fail_new_chain=True)
    result = subprocess.run(["sh", "-s"], input=offline_phase.GUEST_CUT, text=True, env=env, capture_output=True)
    assert result.returncode != 0


def test_the_guidance_says_check_containers_have_no_network():
    from coordinare.services import environment_capabilities

    source = __import__("inspect").getsource(environment_capabilities)
    assert "a check must never download or pull an image" in source


def test_the_guidance_says_repository_built_images_are_built_at_install():
    # nare-scope-002 and dettmore-scope-001: both manifests left an image the repository builds itself to be built
    # by a check without network, and both reviewers spent a revision round on it.
    from coordinare.services import environment_capabilities

    guidance = " ".join(__import__("inspect").getsource(environment_capabilities).split())
    assert "images the repository builds" in guidance
    assert "when a service or check runs such an image," in guidance and "build it during install" in guidance


def test_authors_are_told_a_cwd_must_exist_before_the_command_starts() -> None:
    """Dettmore native-023: install-npm-deps ran in {cache}/npm, a directory only its own mkdir created."""
    from coordinare.services.environment_discovery_prompts import EXECUTION_RULES

    assert "A command's cwd must exist before the command starts" in EXECUTION_RULES
