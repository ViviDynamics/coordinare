"""Fetch and unpack this carrier's own release packages without privileges, ready to build against.

    /usr/local/bin/python3 -m coordinare_service_inference.environment.system_packages --into {cache}/deps PACKAGE...

The carrier has no Linux capabilities, so packages cannot be installed. apt can still download them without privileges,
and their contents are unpacked under ``--into``. Each step is one the build needs, in one command so none is dropped:
Dettmore e2e-57's authors were given the steps as a recipe and left out the relink, so OpenSSL's build linked the static
``libcrypto.a`` and failed on missing compression symbols, and the repair chased those symptoms for a generation.

1. ``apt-get update`` and ``apt-get install --download-only`` with the unprivileged settings, resolving dependencies
   against the carrier's installed packages, so only what the carrier lacks is fetched, at its own release.
2. ``dpkg-deb -x`` of each fetched package into ``--into``.
3. A ``-dev`` package's ``lib<name>.so`` link that dangles because the runtime library was not fetched (the carrier
   already has it) gets a copy of the carrier's own library beside it, linked relatively, so the cache stays
   self-contained (Dettmore e2e-92: a link to the carrier's /usr/lib copy was refused at the provenance freeze).
4. Unpacked pkg-config files point under ``--into``. The glibc linker script finds its static
   archive through the same library search path, while the loader and shared libc stay on the carrier.
5. Each unpacked command-line program gets a launcher in ``--into``/bin that finds its unpacked libraries for that
   process only (an unpacked executable has no rpath to them, and a relocated wrapper script such as Debian's
   pg_wrapper cannot find its own modules, so the launcher runs the package's ELF binary of the same name).
6. ``--into``/system-packages.env sets the compiler, linker (with an rpath, never LD_LIBRARY_PATH) and pkg-config paths,
   and appends ``--into``/bin to PATH. Source it in each command that builds against the packages; put ``--into``/bin
   on activation's PATH to use the programs.
7. A link a package makes by absolute path to its own file is pointed, relatively, at the copy unpacked under
   ``--into`` (nare-native-037: groff-base's usr/share/groff/site-tmac -> /etc/groff left the cache and was refused).
   A link to a regular carrier file outside those directories gets a copy of the file under ``--into`` at the same
   path, linked relatively (libssl's cert.pem -> /etc/ssl/certs/ca-certificates.crt). Any link still leaving
   ``--into`` other than into the base image's system directories is reported, since the cache check refuses it.

The launchers fix libraries only. An unpacked program still looks for its own data files (fonts, templates,
configuration) at the paths it was built with, under /usr or /etc, not under ``--into``: one that needs them fails
relocated (nare-native-037: groff could not load its device description) unless its documented search-path variables
point at the unpacked copies. Prefer a program that needs no data files.
"""
from __future__ import annotations

import argparse
import os
import platform
import re
import shlex
import shutil
import subprocess
import sys
from pathlib import Path
from typing import TYPE_CHECKING, Any

from .cache_links import shared_target

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator, Mapping, Sequence

ENV_FILE = "system-packages.env"
# The carrier's own interpreter, where this package is installed (agent/performer/Dockerfile.base is python:3.12-slim).
# Never a bare python3: an install runs with the manifest's activation PATH first, so nare-native-013's python3 was
# the project's own virtualenv, which lacks this package; Debian's /usr/bin/python3 lacks it too.
CARRIER_PYTHON = "/usr/local/bin/python3"
# The command the installation guidance and the static-rule correction give, with its placeholders.
COMMAND = f"{CARRIER_PYTHON} -m coordinare_service_inference.environment.system_packages --into {{cache}}/deps <packages>"
# A Debian package name, optionally with an architecture or an exact version.
_PACKAGE = re.compile(r"[a-z0-9][a-z0-9+.-]+(:[a-z0-9-]+)?(=[A-Za-z0-9.+~:-]+)?")
_PKG_CONFIG_PATH_VARIABLE = re.compile(r"(?P<name>prefix|exec_prefix|libdir|includedir|sharedlibdir)=(?P<value>/usr(/.*)?)$")
_MACHINE_TRIPLETS = {"aarch64": "aarch64-linux-gnu", "arm64": "aarch64-linux-gnu", "x86_64": "x86_64-linux-gnu",
                     "amd64": "x86_64-linux-gnu"}


class SystemPackageError(RuntimeError):
    """A step failed; the message says which."""


def apt_options(apt_dir: Path) -> list[str]:
    """No drop to the _apt sandbox user (so no setgroups), no system locks, lists and downloads under ``apt_dir``."""
    return ["-o", "APT::Sandbox::User=root", "-o", "Debug::NoLocking=1", "-o", f"Dir::State={apt_dir}/state",
            "-o", "Dir::State::status=/var/lib/dpkg/status", "-o", f"Dir::Cache={apt_dir}/cache"]


# Debian container images clean /var/cache/apt after each update; without privileges that hook fails harmlessly
# ("rm: cannot remove ... Permission denied"), and the line is dropped so it is never mistaken for this fetch failing.
_IMAGE_CLEAN_HOOK = re.compile(r"rm: cannot remove '/var/cache/apt/.*': Permission denied")


def _run(argv: Sequence[str]) -> int:
    """Run one step; its output goes to stderr, so stdout carries only this command's summary."""
    done = subprocess.run(list(argv), stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, check=False,
                          errors="replace")
    sys.stderr.writelines(line for line in done.stdout.splitlines(keepends=True)
                          if not _IMAGE_CLEAN_HOOK.fullmatch(line.rstrip("\n")))
    return done.returncode


def triplet() -> str:
    """The carrier's multiarch triplet, for example aarch64-linux-gnu."""
    for argv in (["dpkg-architecture", "-qDEB_HOST_MULTIARCH"], ["gcc", "-print-multiarch"]):
        try:
            found = subprocess.run(argv, capture_output=True, text=True, check=False, timeout=30).stdout.strip()
        except (OSError, subprocess.SubprocessError):
            continue
        if found:
            return found
    machine = platform.machine().lower()
    if machine not in _MACHINE_TRIPLETS:
        raise SystemPackageError(f"cannot determine the multiarch triplet for machine {machine!r}")
    return _MACHINE_TRIPLETS[machine]


DATA_PATH_NOTE = ("unpacked programs still look for their own data files (fonts, templates, configuration) at the "
                  "/usr or /etc paths they were built with, not here: one that needs them fails relocated unless its "
                  "documented search-path variables point at the unpacked copies; prefer a program that needs none")


def _links(root: Path) -> Iterator[Path]:
    """Every symbolic link under ``root``, files and directories alike, without following any, in path order."""
    for directory, dirs, files in os.walk(root):
        # Directories are walked in name order too: the order a filesystem lists them in differs by host, and the
        # reports built from these links did with it.
        dirs.sort()
        for name in sorted([*dirs, *files]):
            if (path := Path(directory) / name).is_symlink():
                yield path


def relink_unpacked(into: Path) -> list[str]:
    """Point each absolute link whose target was unpacked under ``into`` at that copy, relatively; the links changed.

    A package can link to its own file by absolute path, as groff-base's usr/share/groff/site-tmac -> /etc/groff does.
    Unpacked, that link leaves the cache (nare-native-037 was refused for it) while its target sits under ``into``.
    """
    changed: list[str] = []
    for path in list(_links(into)):
        target = os.readlink(path)
        if not target.startswith("/") or ".." in Path(target).parts:
            continue
        # An installer can also name ``into`` itself by absolute path; the cache check refuses that too.
        local = Path(target) if Path(target).is_relative_to(into) else into / target.lstrip("/")
        if not (local.exists() or local.is_symlink()):
            continue
        path.unlink()
        path.symlink_to(os.path.relpath(local, path.parent))
        changed.append(str(path.relative_to(into)))
    return changed


LOCALIZE_MAX_BYTES = 8 * 1024 * 1024


def localize_carrier_files(into: Path, root: Path = Path("/")) -> list[str]:
    """Copy each regular carrier file an unpacked link names outside the base image's system directories into
    ``into`` at the same path, and point the link at the copy relatively; the links changed, relative to ``into``.

    libssl's usr/lib/ssl/cert.pem -> /etc/ssl/certs/ca-certificates.crt left the cache, and Dettmore scope-009 and
    scope-012 each spent a generation's repair on copying the certificate bundle in by hand, which is what the escaping
    link warning says to do. A directory, a missing target or one over LOCALIZE_MAX_BYTES stays reported instead.
    """
    changed: list[str] = []
    for path in list(_links(into)):
        target = os.readlink(path)
        if not target.startswith("/") or ".." in Path(target).parts or shared_target(target):
            continue
        if Path(target).is_relative_to(into):
            continue
        source = root / target.lstrip("/")
        if not source.is_file() or source.stat().st_size > LOCALIZE_MAX_BYTES:
            continue
        local = into / target.lstrip("/")
        if not local.exists():
            local.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(source.resolve(), local)  # the real file, following the carrier's own link chain
        path.unlink()
        path.symlink_to(os.path.relpath(local, path.parent))
        changed.append(str(path.relative_to(into)))
    return changed


def escaping_links(into: Path) -> list[str]:
    """Each link under ``into`` naming an absolute target the cache check refuses, as ``link -> target``: any but the
    base image's system directories and the null device, including one inside ``into``."""
    found: list[str] = []
    for path in _links(into):
        target = os.readlink(path)
        if target.startswith("/") and not shared_target(target):
            found.append(f"{path.relative_to(into)} -> {target}")
    return found


def relink_dangling(into: Path, library_dirs: Sequence[Path]) -> tuple[list[str], list[str]]:
    """Give each dangling link under ``into`` a copy of the carrier's library of the same name beside it, linked
    relatively; the relinked and the still-dangling shared-library links, relative to ``into``.

    Never a link out of ``into``: the cache's provenance freeze refuses any link that leaves the cache.
    """
    relinked: list[str] = []
    dangling: list[str] = []
    for path in sorted(into.rglob("*")):
        if not path.is_symlink() or path.exists():
            continue
        name = Path(os.readlink(path)).name
        target = next((directory / name for directory in library_dirs if (directory / name).exists()), None)
        if target is None:
            if ".so" in path.name:
                dangling.append(str(path.relative_to(into)))
            continue
        local = path.parent / name
        if not local.exists():
            shutil.copy2(target.resolve(), local)  # the real file, following the carrier's own link chain
        path.unlink()
        path.symlink_to(name)
        relinked.append(str(path.relative_to(into)))
    return relinked, dangling


def relocate_pkg_config(into: Path) -> list[str]:
    """Move each unpacked pkg-config file's absolute /usr paths under ``into``; the files changed."""
    changed: list[str] = []
    for path in sorted(into.glob("usr/**/pkgconfig/*.pc")):
        if path.is_symlink() or not path.is_file():
            continue
        lines = path.read_text(errors="surrogateescape").splitlines(keepends=True)
        updated = []
        for line in lines:
            match = _PKG_CONFIG_PATH_VARIABLE.match(line.rstrip("\r\n"))
            updated.append(f"{match['name']}={into}{match['value']}\n" if match else line)
        if updated != lines:
            path.write_text("".join(updated), errors="surrogateescape")
            changed.append(str(path.relative_to(into)))
    return changed


def relocate_libc_script(into: Path, triplet_name: str) -> list[str]:
    """Make Debian's glibc GROUP find the unpacked archive on a carrier without libc6-dev.

    A bare absolute archive name bypasses the compiler's -L paths. GNU ld's -l: form looks up that exact
    file there, even if the cache is mounted elsewhere. Leave the runtime libraries and loader alone.
    """
    if not re.fullmatch(r"[\w-]+", triplet_name):
        return []
    directory = into / "usr" / "lib" / triplet_name
    script, archive = directory / "libc.so", directory / "libc_nonshared.a"
    if (not directory.is_dir() or directory.resolve() != into.resolve() / "usr" / "lib" / triplet_name
            or any(f.is_symlink() or not f.is_file() for f in (script, archive))
            or script.stat().st_nlink != 1 or script.stat().st_size > 4096):
        return []
    data = script.read_bytes()
    if not data.startswith(b"/* GNU ld script") or b"\x00" in data:
        return []
    reference = re.escape(f"/usr/lib/{triplet_name}/libc_nonshared.a".encode())
    updated = re.sub(rb"(?m)^([ \t]*GROUP\s*\(\s*/\S+/libc\.so\.6\s+)" + reference + rb"(?=\s|\))",
                     rb"\g<1>-l:libc_nonshared.a", data)
    if updated == data:
        return []
    script.write_bytes(updated)
    return [str(script.relative_to(into))]


def _is_elf(path: Path) -> bool:
    try:
        with path.open("rb") as handle:
            return handle.read(4) == b"\x7fELF"
    except OSError:
        return False


_PROGRAM_DIRS = frozenset({"bin", "sbin"})
# Where a package ships the commands it means to be run by name. {into}/bin is left out: the launchers are written there.
_COMMAND_DIRS = ("usr/bin", "usr/sbin", "sbin")


def _runs(path: Path) -> bool:
    return path.is_file() and os.access(path, os.X_OK)


def _wrapper_names(into: Path) -> set[str]:
    """Commands a package ships as a script (or a link to one) in one of its command directories."""
    return {path.name for part in _COMMAND_DIRS for path in (into / part).glob("*") if _runs(path) and not _is_elf(path)}


def _wrapped(candidates: Mapping[str, Sequence[Path]]) -> dict[str, Path]:
    """The one compiled program each wrapper command stands for: the one in a directory of the command's own name when
    several share it, and none when that still leaves a choice."""
    chosen: dict[str, Path] = {}
    for name, programs in candidates.items():
        own = [program for program in programs if program.parent.name == name]
        picked = own if len(own) == 1 else programs
        if len(picked) == 1:
            chosen[name] = picked[0]
    return chosen


def write_launchers(into: Path, library_dirs: Sequence[Path]) -> list[str]:
    """A launcher in ``into``/bin for each unpacked ELF program, by name; the names written.

    Dettmore e2e-68: postgresql-client's usr/bin/psql is pg_wrapper, a Perl script that cannot find its own module once
    relocated, and the real usr/lib/postgresql/17/bin/psql could not load the unpacked libpq.so.5. A launcher sets
    LD_LIBRARY_PATH for its own process only and runs the ELF program; nothing global ever sets it. A program in a
    usr/bin or usr/sbin directory wins over one of the same name elsewhere.

    Dettmore resume-056j: chromium's usr/bin/chromium is a shell script that runs /usr/lib/chromium/chromium by its
    installed path, so the cache had no chromium command. A command shipped as a script whose name no bin or sbin
    directory holds a compiled program for gets a launcher for the one compiled program of that name elsewhere, with
    the program's own directory first among its libraries, as such a wrapper provides.
    """
    found: dict[str, Path] = {}
    elsewhere: dict[str, list[Path]] = {}
    wrappers = _wrapper_names(into)
    for path in sorted(into.rglob("*"), key=lambda item: (item.parent.name not in _PROGRAM_DIRS,
                                                          item.parent.parent.name != "usr", str(item))):
        listed = path.parent.name in _PROGRAM_DIRS
        if (path.name in found or into / "bin" in path.parents or not (listed or path.name in wrappers)
                or not _runs(path) or not _is_elf(path)):
            continue
        if listed:
            found[path.name] = path.resolve()
        elif not path.is_symlink():
            elsewhere.setdefault(path.name, []).append(path.resolve())
    wrapped = _wrapped(elsewhere)
    target = into / "bin"
    target.mkdir(exist_ok=True)
    for name, program in sorted({**wrapped, **found}.items()):
        own = [program.parent] if name not in found else []
        libraries = ":".join(shlex.quote(str(directory)) for directory in (*own, *library_dirs))
        launcher = target / name
        launcher.write_text("#!/bin/sh\n# Written by coordinare_service_inference.environment.system_packages: runs the "
                            "unpacked program with its unpacked libraries.\n"
                            f'LD_LIBRARY_PATH="{libraries}${{LD_LIBRARY_PATH:+:$LD_LIBRARY_PATH}}" '
                            f"exec {shlex.quote(str(program))} \"$@\"\n")
        launcher.chmod(0o755)
    return sorted({*found, *wrapped})


def environment_file(into: Path, triplet_name: str) -> str:
    """Shell exports pointing compilers, linkers and pkg-config at the unpacked packages, multiarch first."""
    usr = shlex.quote(str(into / "usr"))
    lib = f"{usr}/lib/{triplet_name}"
    include = f"{usr}/include"
    # libstdc++'s cmath and cstdlib use #include_next. With libc6-dev in the cache,
    # -I and CPATH would put their only C headers before the C++ wrappers.
    # GCC treats -idirafter paths as system directories even when repeated in CPATH.
    libc = all((into / "usr/include" / name).is_file() for name in ("math.h", "stdlib.h"))
    search = "-idirafter " if libc else "-I"
    return "\n".join([
        "# Written by coordinare_service_inference.environment.system_packages. Source it in each command that",
        "# builds against these packages. Libraries load through the rpath, so nothing is needed at run time.",
        f'export CPATH="{include}/{triplet_name}:{include}${{CPATH:+:$CPATH}}"',
        f'export LIBRARY_PATH="{lib}:{usr}/lib${{LIBRARY_PATH:+:$LIBRARY_PATH}}"',
        f'export CPPFLAGS="{search}{include}/{triplet_name} {search}{include}${{CPPFLAGS:+ $CPPFLAGS}}"',
        f'export LDFLAGS="-L{lib} -L{usr}/lib -Wl,-rpath,{lib} -Wl,-rpath,{usr}/lib${{LDFLAGS:+ $LDFLAGS}}"',
        f'export PKG_CONFIG_PATH="{lib}/pkgconfig:{usr}/lib/pkgconfig:{usr}/share/pkgconfig'
        '${PKG_CONFIG_PATH:+:$PKG_CONFIG_PATH}"',
        # Last, so a tool the packages add (pg_config, for example) never shadows one the carrier has; the launchers
        # come before the raw unpacked programs, which may not run relocated.
        f'export PATH="$PATH:{shlex.quote(str(into / "bin"))}:{usr}/bin"',
        "",
    ])


def fetch(packages: Sequence[str], into: Path, *, run: Callable[[Sequence[str]], int] = _run,
          triplet_name: str | None = None, library_root: Path = Path("/")) -> dict[str, Any]:
    """Fetch, unpack, relink and describe ``packages`` under ``into``; a summary of what was done."""
    if not packages:
        raise SystemPackageError("name at least one package")
    if bad := [name for name in packages if not _PACKAGE.fullmatch(name)]:
        raise SystemPackageError("not a Debian package name: " + ", ".join(bad))
    into = into.absolute()
    if ".." in into.parts or into.parts[1:2] == ("usr",):
        raise SystemPackageError("--into must be a plain directory outside /usr, normally {cache}/deps")
    apt_dir = into / ".apt"
    archives = apt_dir / "cache" / "archives"
    for directory in (apt_dir / "state" / "lists" / "partial", archives / "partial"):
        directory.mkdir(parents=True, exist_ok=True)
    options = apt_options(apt_dir)
    if run(["apt-get", *options, "update"]):
        raise SystemPackageError("apt-get update failed (output above)")
    # Archives a failed earlier call left are not this call's packages.
    for stale in archives.glob("*.deb"):
        stale.unlink()
    if run(["apt-get", *options, "install", "--download-only", "-y", "--no-install-recommends", *packages]):
        raise SystemPackageError("apt-get could not fetch the packages (output above): check each name exists in "
                                 "this carrier's release")
    debs = sorted(archives.glob("*.deb"))
    for deb in debs:
        if run(["dpkg-deb", "-x", str(deb), str(into)]):
            raise SystemPackageError(f"dpkg-deb could not unpack {deb.name}")
    for deb in debs:
        deb.unlink()
    name = triplet_name or triplet()
    library_dirs = [library_root / part for part in (f"usr/lib/{name}", f"lib/{name}", "usr/lib", "lib")]
    unpacked = relink_unpacked(into)
    localized = localize_carrier_files(into, library_root)
    relinked, dangling = relink_dangling(into, library_dirs)
    relocated = relocate_pkg_config(into)
    linker_scripts = relocate_libc_script(into, name)
    launchers = write_launchers(into, [into / part for part in (f"usr/lib/{name}", f"lib/{name}", "usr/lib", "lib")])
    env_path = into / ENV_FILE
    env_path.write_text(environment_file(into, name))
    return {"fetched": [deb.name for deb in debs], "relinked": relinked, "dangling": dangling,
            "relinked_unpacked": unpacked, "localized": localized, "escaping": escaping_links(into),
            "pkg_config_relocated": relocated, "linker_scripts_relocated": linker_scripts,
            "launchers": launchers, "environment_file": str(env_path)}


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog=f"{CARRIER_PYTHON} -m coordinare_service_inference.environment.system_packages",
                                     description=__doc__.split("\n\n", 1)[0])
    parser.add_argument("--into", type=Path, required=True, help="directory to unpack into, normally {cache}/deps")
    parser.add_argument("packages", nargs="+", help="Debian package names, for example libssl-dev zlib1g-dev")
    args = parser.parse_args(argv)
    if shutil.which("apt-get") is None or shutil.which("dpkg-deb") is None:
        sys.stderr.write("system_packages: this carrier has no apt-get or dpkg-deb\n")
        return 1
    try:
        summary = fetch(args.packages, args.into)
    except (SystemPackageError, OSError) as exc:
        sys.stderr.write(f"system_packages: {exc}\n")
        return 1
    sys.stdout.write(f"unpacked {len(summary['fetched'])} packages into {args.into}\n")
    for item in summary["dangling"]:
        sys.stderr.write(f"warning: {item} points at a library neither fetched nor on the carrier\n")
    for item in summary["escaping"]:
        sys.stderr.write(f"warning: {item} leaves the cache, which the cache check refuses: remove the link if nothing "
                         "needs it, or copy what it names into the cache and link to that relatively\n")
    if summary["launchers"]:
        sys.stdout.write(f"programs ({', '.join(summary['launchers'][:20])}) run from {args.into / 'bin'}\n")
        sys.stdout.write(f"note: {DATA_PATH_NOTE}\n")
    sys.stdout.write(f"build with: . {shlex.quote(str(summary['environment_file']))}\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
