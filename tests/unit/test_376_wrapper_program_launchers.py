"""Dettmore resume-056j: the browser package's usr/bin/chromium is a shell script that runs /usr/lib/chromium/chromium
by its installed path, and the compiled program sits in a directory named after it, not in a bin directory. The
unpacker wrote launchers only for compiled programs in bin and sbin directories, so the cache had no chromium command
and install-browser failed with 'deps/bin/chromium: No such file or directory'."""
from __future__ import annotations

from pathlib import Path

from coordinare_service_inference.environment import system_packages as packages

TRIPLET = 'aarch64-linux-gnu'
ELF = b'\x7fELF' + b'\0' * 60


def _program(path: Path, content: bytes | str = ELF) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    if isinstance(content, str):
        path.write_text(content)
    else:
        path.write_bytes(content)
    path.chmod(0o755)
    return path


def _wrapper(into: Path, name: str, directory: str = 'usr/bin') -> Path:
    return _program(into / directory / name, f'#!/bin/sh\nexec /usr/lib/{name}/{name} "$@"\n')


def test_a_command_shipped_as_a_wrapper_script_runs_the_compiled_program_of_its_name(tmp_path: Path) -> None:
    into = tmp_path / 'deps'
    _wrapper(into, 'chromium')
    real = _program(into / 'usr' / 'lib' / 'chromium' / 'chromium')
    _program(into / 'usr' / 'bin' / 'chromedriver')
    libraries = [into / 'usr' / 'lib' / TRIPLET]
    assert packages.write_launchers(into, libraries) == ['chromedriver', 'chromium']
    launcher = (into / 'bin' / 'chromium').read_text()
    assert f'exec {real.resolve()} "$@"' in launcher
    # The program's own directory holds the libraries it ships beside itself, as the package's wrapper provides.
    assert f'LD_LIBRARY_PATH="{real.resolve().parent}:{libraries[0]}' in launcher


def test_a_compiled_program_in_a_bin_directory_still_wins_over_one_elsewhere(tmp_path: Path) -> None:
    into = tmp_path / 'deps'
    wanted = _program(into / 'usr' / 'bin' / 'tool')
    _program(into / 'usr' / 'lib' / 'tool' / 'tool')
    assert packages.write_launchers(into, []) == ['tool']
    assert f'exec {wanted.resolve()} "$@"' in (into / 'bin' / 'tool').read_text()


def test_a_wrapper_with_several_compiled_programs_of_its_name_prefers_the_directory_named_after_it(tmp_path: Path) -> None:
    into = tmp_path / 'deps'
    _wrapper(into, 'browser', 'usr/sbin')
    _program(into / 'usr' / 'lib' / 'other' / 'browser')
    real = _program(into / 'usr' / 'lib' / 'browser' / 'browser')
    assert packages.write_launchers(into, []) == ['browser']
    assert f'exec {real.resolve()} "$@"' in (into / 'bin' / 'browser').read_text()


def test_a_wrapper_gets_no_launcher_when_its_program_is_ambiguous_or_absent(tmp_path: Path) -> None:
    into = tmp_path / 'deps'
    _wrapper(into, 'twice')
    _program(into / 'usr' / 'lib' / 'a' / 'twice')
    _program(into / 'usr' / 'lib' / 'b' / 'twice')
    _wrapper(into, 'alone')
    # A script elsewhere, and a compiled file no command names, are not commands.
    _program(into / 'usr' / 'share' / 'doc' / 'helper', '#!/bin/sh\n')
    _program(into / 'usr' / 'lib' / 'helper' / 'helper')
    unreadable = into / 'usr' / 'lib' / 'plain' / 'plain'
    unreadable.parent.mkdir(parents=True)
    unreadable.write_bytes(ELF)  # not executable
    _wrapper(into, 'plain')
    assert packages.write_launchers(into, []) == []
    assert not list((into / 'bin').iterdir())


def test_a_wrapper_reached_through_a_link_is_still_a_wrapper(tmp_path: Path) -> None:
    into = tmp_path / 'deps'
    script = _program(into / 'usr' / 'share' / 'common' / 'wrapper', '#!/usr/bin/perl\n')
    (into / 'usr' / 'bin').mkdir(parents=True)
    (into / 'usr' / 'bin' / 'viewer').symlink_to(script)
    real = _program(into / 'usr' / 'lib' / 'viewer' / 'viewer')
    assert packages.write_launchers(into, []) == ['viewer']
    assert f'exec {real.resolve()} "$@"' in (into / 'bin' / 'viewer').read_text()
