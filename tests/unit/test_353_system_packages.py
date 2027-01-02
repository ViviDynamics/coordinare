"""The daemon's own command fetches, unpacks and relinks native packages in one step, so none can be left out.

Dettmore e2e-57: install-ruby followed the apt recipe but skipped its relink step, so OpenSSL's build linked the static
libcrypto.a and failed on ZSTD and zlib symbols; the repair then chased those symptoms for a whole generation.
"""
from __future__ import annotations

import os
import shutil
import subprocess
import sys

import pytest
from coordinare_service_inference.environment import system_packages as packages
from coordinare_service_inference.environment.models import Command
from coordinare_service_inference.environment.static_rules import validate_static_rules

from tests.unit.test_353_carrier_static_rules import NO_ACTIVATION, _rejected

TRIPLET = 'aarch64-linux-gnu'


def _fake_apt(into, carrier):
    """apt fetches libssl-dev (its runtime library is on the carrier) and libyaml-0-2 (it is not)."""
    commands: list[list[str]] = []

    def run(argv):
        commands.append(list(argv))
        archives = into / '.apt' / 'cache' / 'archives'
        if argv[0] == 'apt-get' and 'install' in argv:
            for name in ('libssl-dev_3.5_arm64.deb', 'libyaml-0-2_0.2_arm64.deb'):
                (archives / name).write_bytes(b'deb')
        elif argv[0] == 'dpkg-deb':
            lib = into / 'usr' / 'lib' / TRIPLET
            (lib / 'pkgconfig').mkdir(parents=True, exist_ok=True)
            (into / 'usr' / 'include' / 'openssl').mkdir(parents=True, exist_ok=True)
            if 'libssl' in argv[2]:
                (lib / 'libssl.so').unlink(missing_ok=True)
                (lib / 'libssl.so').symlink_to('libssl.so.3')
                (lib / 'pkgconfig' / 'openssl.pc').write_text(
                    'prefix=/usr\nexec_prefix=${prefix}\nlibdir=${prefix}/lib/aarch64-linux-gnu\n'
                    'includedir=${prefix}/include\n\nName: OpenSSL\nLibs: -L${libdir} -lssl\n')
            else:
                (lib / 'libyaml-0.so.2.0.9').write_bytes(b'elf')
                (lib / 'libyaml.so').unlink(missing_ok=True)
                (lib / 'libyaml.so').symlink_to('libyaml-0.so.2.0.9')
        return 0

    (carrier / 'usr' / 'lib' / TRIPLET).mkdir(parents=True)
    (carrier / 'usr' / 'lib' / TRIPLET / 'libssl.so.3').write_bytes(b'elf')
    return run, commands


def test_one_command_fetches_unpacks_relinks_and_writes_the_build_environment(tmp_path):
    into, carrier = tmp_path / 'cache' / 'deps', tmp_path / 'carrier'
    run, commands = _fake_apt(into, carrier)
    summary = packages.fetch(['libssl-dev', 'libyaml-dev'], into, run=run, triplet_name=TRIPLET, library_root=carrier)
    options = packages.apt_options(into / '.apt')
    assert commands[0] == ['apt-get', *options, 'update']
    assert commands[1] == ['apt-get', *options, 'install', '--download-only', '-y', '--no-install-recommends',
                           'libssl-dev', 'libyaml-dev']
    assert [argv[:2] for argv in commands[2:]] == [['dpkg-deb', '-x']] * 2
    assert 'APT::Sandbox::User=root' in options and f'Dir::Cache={into}/.apt/cache' in options
    lib = into / 'usr' / 'lib' / TRIPLET
    # The -dev link to a runtime library the carrier already has gets a copy of it beside it, never a link out of the
    # cache (Dettmore e2e-92's provenance freeze refused libcrypto.so -> /usr/lib/.../libcrypto.so.3).
    assert os.readlink(lib / 'libssl.so') == 'libssl.so.3'
    assert (lib / 'libssl.so').resolve() == (lib / 'libssl.so.3').resolve()
    assert (lib / 'libssl.so.3').read_bytes() == (carrier / 'usr' / 'lib' / TRIPLET / 'libssl.so.3').read_bytes()
    assert not (lib / 'libssl.so.3').is_symlink()
    assert (lib / 'libyaml.so').resolve() == (lib / 'libyaml-0.so.2.0.9').resolve()
    assert summary['relinked'] == [f'usr/lib/{TRIPLET}/libssl.so'] and summary['dangling'] == []
    assert f'prefix={into}/usr\n' in (lib / 'pkgconfig' / 'openssl.pc').read_text()
    assert not list((into / '.apt' / 'cache' / 'archives').glob('*.deb'))
    env = (into / packages.ENV_FILE).read_text()
    assert f'-Wl,-rpath,{lib}' in env and 'LD_LIBRARY_PATH' not in env


def test_the_environment_file_sets_build_paths_and_keeps_what_was_set(tmp_path):
    path = tmp_path / packages.ENV_FILE
    path.write_text(packages.environment_file(tmp_path / 'deps', TRIPLET))
    shown = subprocess.run(['sh', '-c', f'CPPFLAGS=-DKEEP LDFLAGS=-lkeep; . {path}; '
                            'printf "%s\\n" "$CPATH" "$CPPFLAGS" "$LDFLAGS" "$PKG_CONFIG_PATH" "$PATH"'],
                           capture_output=True, text=True, check=True).stdout.splitlines()
    usr = tmp_path / 'deps' / 'usr'
    assert shown[0] == f'{usr}/include/{TRIPLET}:{usr}/include'
    assert shown[1] == f'-I{usr}/include/{TRIPLET} -I{usr}/include -DKEEP'
    assert shown[2].startswith(f'-L{usr}/lib/{TRIPLET} ') and shown[2].endswith(' -lkeep')
    assert shown[3].startswith(f'{usr}/lib/{TRIPLET}/pkgconfig:')
    # Added tools come after the carrier's, so none shadows one the carrier has.
    assert shown[4].endswith(f':{usr}/bin')


@pytest.mark.parametrize('triplet', [TRIPLET, 'x86_64-linux-gnu'])
def test_unpacked_libc_headers_follow_cxx_wrappers_in_preprocessor_search(tmp_path, triplet):
    include = tmp_path / 'usr/include'
    (include / triplet).mkdir(parents=True)
    (include / 'math.h').touch()
    # A partial include tree must not change normal -I precedence.
    assert '-idirafter' not in packages.environment_file(tmp_path, triplet)
    (include / 'stdlib.h').touch()
    script = packages.environment_file(tmp_path, triplet) + 'printf "%s" "$CPPFLAGS"'
    flags = subprocess.check_output(['sh', '-c', script], env={'CPPFLAGS': '-DKEEP'}, text=True)
    assert flags.split() == ['-idirafter', str(include / triplet), '-idirafter', str(include), '-DKEEP']


@pytest.mark.skipif(not shutil.which('c++') or os.name != 'posix', reason='requires a POSIX C++ compiler')
def test_cppflags_and_cpath_together_allow_include_next_without_host_headers(tmp_path):
    wrappers, headers = tmp_path / 'cxx', tmp_path / 'usr/include'
    wrappers.mkdir()
    headers.mkdir(parents=True)
    for name in ('math', 'stdlib'):
        (wrappers / f'c{name}').write_text(f'#include_next <{name}.h>\n')
        (headers / f'{name}.h').write_text(f'#define FOUND_{name} 1\n')
    script = packages.environment_file(tmp_path, TRIPLET)
    subprocess.run(
        ['sh', '-ec', script + 'exec c++ -nostdinc -isystem "$1" $CPPFLAGS -x c++ -fsyntax-only -', '_', str(wrappers)],
        input='#include <cmath>\n#include <cstdlib>\n#if !FOUND_math || !FOUND_stdlib\n#error missing C headers\n#endif\n',
        env={'PATH': os.environ['PATH']}, text=True, check=True,
    )


@pytest.mark.parametrize(('names', 'into'), [([], 'deps'), (['libssl-dev;rm'], 'deps'), (['-oFoo=1'], 'deps'),
                                              (['libssl-dev'], '/usr/local/deps')])
def test_bad_package_names_and_system_directories_are_refused(tmp_path, names, into):
    target = into if into.startswith('/') else tmp_path / into
    with pytest.raises(packages.SystemPackageError):
        packages.fetch(names, packages.Path(target), run=lambda argv: 0, triplet_name=TRIPLET)


def test_a_failed_fetch_says_which_step_failed(tmp_path):
    with pytest.raises(packages.SystemPackageError, match='could not fetch'):
        packages.fetch(['no-such-dev'], tmp_path / 'deps', run=lambda argv: int('install' in argv),
                       triplet_name=TRIPLET)


def test_the_image_clean_hook_line_is_dropped_from_apt_output(capsys):
    script = ("echo \"rm: cannot remove '/var/cache/apt/archives/partial/*.deb': Permission denied\"; "
              "echo 'Reading package lists...'")
    assert packages._run(['sh', '-c', script]) == 0
    assert capsys.readouterr().err == 'Reading package lists...\n'


def test_the_command_passes_the_carrier_static_rules_where_apt_installs_are_corrected():
    command = packages.COMMAND.replace('<packages>', 'libssl-dev zlib1g-dev')
    script = f'set -euo pipefail; {command}; . {{cache}}/deps/{packages.ENV_FILE}; ./configure --prefix={{cache}}/ruby'
    validate_static_rules([Command(id='install-ruby', argv=['bash', '-c', script])], NO_ACTIVATION,
                          'linux/aarch64', system_packages=False)


def test_the_correction_and_the_guidance_give_the_command_and_say_to_disable_missing_optional_tools():
    from types import SimpleNamespace

    from coordinare.services.environment_admission import GRAPH_GUIDANCE
    from coordinare.services.environment_capabilities import carrier_process_policy

    error = _rejected([Command(id='install-native', argv=['bash', '-c', 'apt-get install -y libssl-dev'])])
    assert packages.COMMAND in str(error) and packages.ENV_FILE in str(error)
    assert 'environment.system_packages' in GRAPH_GUIDANCE['system_package_install']
    resources = SimpleNamespace(max_seconds=7200, cpus=8)
    guidance = carrier_process_policy(SimpleNamespace(runtime=SimpleNamespace(resources=resources)))['installation_guidance']
    assert packages.COMMAND in guidance and packages.ENV_FILE in guidance
    assert 'xz-utils' in guidance and 'tar -xJ' in guidance and 'native extensions' in guidance
    assert 'Never put LD_LIBRARY_PATH in activation' in guidance
    # Dettmore e2e-57: PGXS called clang-19, and the repair faked it rather than turning the feature off.
    assert 'with_llvm=no' in guidance and 'faking the tool' in guidance


def test_the_module_runs_as_a_command():
    shown = subprocess.run([sys.executable, '-m', 'coordinare_service_inference.environment.system_packages', '--help'],
                           capture_output=True, text=True, check=True).stdout
    assert '--into' in shown


def test_each_unpacked_program_gets_a_launcher_that_finds_its_libraries_for_its_own_process(tmp_path):
    # Dettmore e2e-68: usr/bin/psql was Debian's pg_wrapper (a Perl script that cannot run relocated) and the real
    # usr/lib/postgresql/17/bin/psql could not load the unpacked libpq.so.5.
    into = tmp_path / 'deps'
    real = into / 'usr' / 'lib' / 'postgresql' / '17' / 'bin' / 'psql'
    real.parent.mkdir(parents=True)
    real.write_bytes(b'\x7fELF' + b'\0' * 60)
    real.chmod(0o755)
    wrapper = into / 'usr' / 'share' / 'postgresql-common' / 'pg_wrapper'
    wrapper.parent.mkdir(parents=True)
    wrapper.write_text('#!/usr/bin/perl\n')
    wrapper.chmod(0o755)
    (into / 'usr' / 'bin').mkdir(parents=True)
    (into / 'usr' / 'bin' / 'psql').symlink_to('../share/postgresql-common/pg_wrapper')
    libraries = [into / 'usr' / 'lib' / TRIPLET]
    assert packages.write_launchers(into, libraries) == ['psql']
    launcher = (into / 'bin' / 'psql').read_text()
    assert f'exec {real.resolve()} "$@"' in launcher and f'LD_LIBRARY_PATH="{libraries[0]}' in launcher
    env = packages.environment_file(into, TRIPLET)
    assert f':{into}/bin:{into}/usr/bin"' in env and 'LD_LIBRARY_PATH' not in env


def test_a_package_link_to_its_own_file_by_absolute_path_is_pointed_at_the_unpacked_copy(tmp_path):
    # nare-native-037: groff-base's usr/share/groff/site-tmac -> /etc/groff left the cache and the cache check refused
    # it, while the package had unpacked etc/groff under --into.
    into = (tmp_path / 'cache' / 'deps').absolute()
    (into / 'etc' / 'groff').mkdir(parents=True)
    (into / 'usr' / 'share' / 'groff').mkdir(parents=True)
    (into / 'usr' / 'share' / 'groff' / 'site-tmac').symlink_to('/etc/groff')
    (into / 'usr' / 'lib').mkdir(parents=True)
    (into / 'usr' / 'lib' / 'tool.so.1').write_bytes(b'elf')
    (into / 'usr' / 'lib' / 'by-cache-path').symlink_to(into / 'usr' / 'lib' / 'tool.so.1')
    (into / 'usr' / 'lib' / 'carrier-file').symlink_to('/usr/lib/os-release')  # a base-image path it did not unpack
    (into / 'usr' / 'lib' / 'host-only').symlink_to('/etc/not-unpacked')
    assert packages.relink_unpacked(into) == ['usr/lib/by-cache-path', 'usr/share/groff/site-tmac']
    assert os.readlink(into / 'usr' / 'share' / 'groff' / 'site-tmac') == '../../../etc/groff'
    assert (into / 'usr' / 'share' / 'groff' / 'site-tmac').resolve() == (into / 'etc' / 'groff').resolve()
    assert os.readlink(into / 'usr' / 'lib' / 'by-cache-path') == 'tool.so.1'
    assert os.readlink(into / 'usr' / 'lib' / 'carrier-file') == '/usr/lib/os-release'
    # Only the link nothing could fix is left, and it is reported: the cache check would refuse it.
    assert packages.escaping_links(into) == ['usr/lib/host-only -> /etc/not-unpacked']


def test_fetch_reports_escaping_links_and_the_command_warns_about_them_and_data_paths(tmp_path, monkeypatch, capsys):
    into = tmp_path / 'deps'

    def fetch(names, target):
        return {'fetched': ['groff.deb'], 'dangling': [], 'escaping': ['usr/lib/host-only -> /etc/not-unpacked'],
                'launchers': ['groff'], 'environment_file': str(target / packages.ENV_FILE)}

    monkeypatch.setattr(packages, 'fetch', fetch)
    monkeypatch.setattr(packages.shutil, 'which', lambda name: f'/usr/bin/{name}')
    assert packages.main(['--into', str(into), 'groff']) == 0
    shown = capsys.readouterr()
    assert 'usr/lib/host-only -> /etc/not-unpacked leaves the cache' in shown.err
    assert 'look for their own data files' in shown.out and 'search-path variables' in shown.out


@pytest.mark.parametrize('triplet', ['x86_64-linux-gnu', 'aarch64-linux-gnu'])
def test_fetch_relocates_the_libc_group_archive_without_replacing_the_runtime(tmp_path, triplet):
    into = tmp_path / 'deps'
    lib = into / 'usr/lib' / triplet
    script = lib / 'libc.so'
    prefix = f'/* GNU ld script */\nGROUP ( /lib/{triplet}/libc.so.6 '
    suffix = '  AS_NEEDED ( /lib64/ld-linux.so.2 ) )\n'

    def unpack(argv):
        if argv[0] == 'apt-get' and 'install' in argv:
            (into / '.apt/cache/archives/libc6-dev.deb').touch()
        if argv[0] == 'dpkg-deb':
            lib.mkdir(parents=True)
            script.write_text(prefix + f'/usr/lib/{triplet}/libc_nonshared.a' + suffix)
            (lib / 'libc_nonshared.a').write_bytes(b'!<arch>\n')
        return 0

    summary = packages.fetch(['libc6-dev'], into, run=unpack, triplet_name=triplet, library_root=tmp_path / 'base')
    assert script.read_text() == prefix + '-l:libc_nonshared.a' + suffix
    assert summary['linker_scripts_relocated'] == [f'usr/lib/{triplet}/libc.so']
    assert packages.relocate_libc_script(into, triplet) == []


@pytest.mark.parametrize('case', ['absent', 'elf', 'symlink', 'external-directory', 'archive-link', 'unrelated'])
def test_relocating_libc_leaves_ambiguous_or_external_files_untouched(tmp_path, case):
    into = tmp_path / 'deps'
    lib = into / 'usr/lib' / TRIPLET
    lib.parent.mkdir(parents=True)
    outside = tmp_path / 'outside'
    outside.mkdir()
    if case == 'external-directory':
        lib.symlink_to(outside, target_is_directory=True)
    else:
        lib.mkdir()
    script = lib / 'libc.so'
    archive = lib / 'libc_nonshared.a'
    payload = f'/* GNU ld script */\nGROUP ( /lib/{TRIPLET}/libc.so.6 /usr/lib/{TRIPLET}/libc_nonshared.a )\n'.encode()
    if case == 'elf':
        payload = b'\x7fELF\0' + payload
    elif case == 'unrelated':
        payload = payload.replace(b'libc.so.6', b'libother.so.6')
    if case == 'symlink':
        script.symlink_to(outside / 'original')
    if case == 'archive-link':
        archive.symlink_to(outside / 'archive')
    if case != 'absent':
        archive.write_bytes(b'!<arch>\n')
    script.write_bytes(payload)
    assert packages.relocate_libc_script(into, TRIPLET) == []
    assert script.read_bytes() == payload
