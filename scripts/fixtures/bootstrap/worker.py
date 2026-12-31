"""Container-only test driver. Exercise the checkout's runner on one disposable scenario."""
from __future__ import annotations

import asyncio
import errno
import hashlib
import json
import os
import shutil
import socket
import sys
import zipfile
from pathlib import Path
from typing import Any

from coordinare_service_inference.environment.models import EnvironmentManifest
from coordinare_service_inference.environment.runner import (
    ACTIVATION_CONSEQUENCE,
    HEALTH_STABLE_PASSES,
    run_manifest,
)

CODE = Path(__file__).resolve().parent
WHEEL = 'canopy_core-1.0-py3-none-any.whl'


def _package(vendor: Path, name: str, files: dict[str, bytes], *, requires: str = '', version: str = '1.0') -> None:
    """Make the same bytes in every new container, including ZIP timestamps and package metadata."""
    info = f'{name}-{version}.dist-info/'
    metadata = f'Metadata-Version: 2.1\nName: {name.replace("_", "-")}\nVersion: {version}\n'
    if requires:
        metadata += f'Requires-Dist: {requires}\n'
    files[info + 'METADATA'] = (metadata + '\n').encode()
    files[info + 'WHEEL'] = b'Wheel-Version: 1.0\nRoot-Is-Purelib: true\nTag: py3-none-any\n\n'
    record = info + 'RECORD'
    files[record] = ''.join(f'{path},,\n' for path in [*files, record]).encode()
    with zipfile.ZipFile(vendor / f'{name}-{version}-py3-none-any.whl', 'w') as archive:
        for path, body in files.items():
            archive.writestr(zipfile.ZipInfo(path), body)


async def repository(manifest: EnvironmentManifest, repo: Path, cache: Path, scratch: Path) -> dict[str, Any]:
    """Materialize the same inputs for every attempt. Only the admitted pip arguments may differ."""
    project = json.loads((CODE / 'project.json').read_bytes())
    shutil.copytree(CODE / 'repo', repo, dirs_exist_ok=True)
    vendor = repo / project['vendor']
    vendor.mkdir(parents=True)
    for spec in project['wheels']:
        module = spec['module']
        body = spec['source'].encode() if spec['source'] else (CODE / 'application.py').read_bytes()
        _package(vendor, module, {module + '/__init__.py': body}, requires=spec['requires'], version=spec['version'])

    def hashes() -> dict[str, str]:
        return {str(path.relative_to(repo)): hashlib.sha256(path.read_bytes()).hexdigest()
                for path in repo.rglob('*') if path.is_file()}

    before = hashes()
    report = await run_manifest(manifest, cache=cache, repo=repo, scratch=scratch, install=True)
    records = {item.id: item for item in report.results}
    install, check = records[manifest.install[0].id], records[manifest.checks[0].id]
    statuses = {'install': install.status, 'verify': check.status}
    value = check.output.strip() if check.status == 'pass' else None
    if report.passed:
        observed = install.status == check.status == 'pass' and value == project['expected']
    else:
        observed = ((install.status == 'fail' and check.status == 'not_run')
                    or (install.status == 'pass' and check.status == 'fail'))
    ok = (observed and before == hashes() and report.manifest_digest == manifest.digest() and len(report.results) == 2
          and all(item.required and item.manifest_digest == report.manifest_digest for item in report.results))
    evidence = {'wheels': {name: digest for name, digest in before.items() if name.endswith('.whl')},
                'inputs': before, 'value': value,
                'results': [item.model_dump(mode='json', exclude={'output'} if item.status != 'fail' else set())
                            for item in report.results]}
    return {'scenario': manifest.symphony_name, 'ok': ok, 'runner_passed': report.passed,
            'manifest_digest': report.manifest_digest, 'statuses': statuses, 'evidence': evidence}


def wheel(repo: Path, scenario: str, *, combined: bool = False) -> None:
    source = 'harbor.py' if combined else 'verify.py'
    shutil.copyfile(CODE / source, repo / source)
    vendor = repo / 'vendor'
    vendor.mkdir(exist_ok=True)
    if scenario == 'missing':
        return
    total = b'def total(items):\n    return sum(items)\n'
    files = {'canopy_core/__init__.py': b'from .missing_runtime import total\n' if scenario == 'unusable' else total}
    if combined:
        files['canopy_core/beacon.py'] = (CODE / 'beacon.py').read_bytes()
    if scenario == 'dependency':
        _package(vendor, 'canopy_math', {'canopy_math/__init__.py': total})
        files['canopy_core/__init__.py'] = b'from canopy_math import total\n'
        _package(vendor, 'canopy_core', files, requires='canopy-math==1.0')
    else:
        _package(vendor, 'canopy_core', files)


def service_evidence(scratch: Path, offset: int = 0) -> dict[str, Any]:
    events = (scratch / 'events').read_text().splitlines()[offset:]
    pid = int((scratch / 'pid').read_text())
    port = int((scratch / 'port').read_text())
    with socket.socket() as client:
        client.settimeout(1)
        closed = client.connect_ex(('127.0.0.1', port)) == errno.ECONNREFUSED
    return {'events': events, 'process_gone': not Path(f'/proc/{pid}').exists(), 'port_closed': closed,
            'value': (scratch / 'value').read_text()}


def lines(path: Path) -> list[str]:
    return path.read_text().splitlines() if path.exists() else []


async def attempt(manifest: EnvironmentManifest, scenario: str, repo: Path, cache: Path, scratch: Path) -> dict[str, Any]:
    """Score a single installer run, using only evidence produced during this attempt."""
    events = len(lines(scratch / 'events'))
    activated = len(lines(scratch / 'activated'))
    report = await run_manifest(manifest, cache=cache, repo=repo, scratch=scratch, install=True)
    records = {result.id: result for result in report.results}
    roles = {phase: getattr(manifest.services[0], phase).id for phase in ('init', 'start', 'health', 'stop')}
    roles.update(install=manifest.install[0].id, provision=manifest.install[1].id, verify=manifest.checks[0].id)
    if 'activation' in records:
        roles['activation'] = 'activation'
    statuses = {role: records[key].status for role, key in roles.items()}
    expected = dict.fromkeys(roles, 'pass')
    commands = lines(scratch / 'activated')[activated:]
    evidence: dict[str, Any] = {
        'wheel_installed': (cache / 'packages/canopy_core/__init__.py').is_file(),
        'cli_installed': (cache / 'bin/harbor').is_file(), 'activated_commands': commands}
    if scenario == 'dependency' and not report.passed:
        # The failing action comes from the runner. Never infer it from the injected fault.
        expected = dict.fromkeys(roles, 'not_run')
        failed = 'install' if statuses['install'] == 'fail' else 'provision'
        if failed == 'provision':
            expected['install'] = 'pass'
        expected[failed] = 'fail'
        evidence['service_absent'] = not any((scratch / p).exists() for p in ('events', 'pid', 'port', 'value'))
        observed = (not commands and evidence['service_absent'] and 'activation' in records
                    and records['activation'].output.startswith(ACTIVATION_CONSEQUENCE)
                    and roles[failed] in records['activation'].output and not evidence['cli_installed'])
    elif scenario in ('missing', 'unusable', 'activation'):
        evidence['service_absent'] = not any((scratch / file).exists() for file in ('events', 'pid', 'port', 'value'))
        observed = evidence['service_absent'] and not commands and 'activation' in records
        diagnostic = records['activation'].output if 'activation' in records else ''
        expected.update(init='not_run', start='not_run', health='not_run', verify='not_run', stop='not_run')
        if scenario == 'activation':
            expected.update(activation='fail', init='fail', stop='fail')
            if diagnostic == 'declared activation path missing: {cache}/missing-bin':
                evidence['diagnostic'] = diagnostic
            observed = observed and 'diagnostic' in evidence and evidence['cli_installed'] and evidence['wheel_installed']
        else:
            failed = 'install' if scenario == 'missing' else 'provision'
            blocked = diagnostic.startswith(ACTIVATION_CONSEQUENCE) and roles[failed] in diagnostic
            evidence['blocked_by_install'] = blocked
            expected.update(activation='not_run', provision='not_run')
            expected[failed] = 'fail'
            output = records[roles[failed]].output
            if scenario == 'missing':
                evidence['missing_wheel'] = WHEEL in output and 'No such file' in output
                observed = observed and evidence['missing_wheel'] and not evidence['wheel_installed']
            else:
                evidence['missing_runtime'] = 'ModuleNotFoundError' in output and 'missing_runtime' in output
                observed = observed and evidence['missing_runtime'] and evidence['wheel_installed']
            observed = observed and blocked and not evidence['cli_installed']
    else:
        evidence.update(service_evidence(scratch, events))
        middle = ['healthy'] * HEALTH_STABLE_PASSES + ['write', 'read']
        actions = ['health'] * HEALTH_STABLE_PASSES + ['verify']
        if scenario == 'unhealthy':
            expected.update(health='fail', verify='not_run')
            runs = max(1, evidence['events'].count('unhealthy'))
            middle = ['unhealthy'] * runs
            actions = ['health'] * runs
        observed = (evidence['events'] == ['init', 'start', *middle, 'stop', 'exit']
                    and commands == ['init', 'start', *actions, 'stop']
                    and evidence['process_gone'] and evidence['port_closed'] and 'activation' not in roles
                    and evidence['cli_installed'] and evidence['wheel_installed']
                    and evidence['value'] == ('initial' if scenario == 'unhealthy' else 'harbor-42'))
    ok = (observed and (scenario == 'dependency' or report.passed == (scenario in ('healthy', 'recovered', 'repaired')))
          and statuses == expected
          and report.manifest_digest == manifest.digest() and len(report.results) == len(roles)
          and all(result.required for result in report.results))
    if scenario == 'dependency':
        evidence['wheels'] = {str(path.relative_to(repo)): hashlib.sha256(path.read_bytes()).hexdigest()
                              for path in sorted((repo / 'vendor').glob('*.whl'))}
        evidence['results'] = [item.model_dump(mode='json', exclude={'output'} if item.status != 'fail' else set())
                               for item in report.results]
    return {'scenario': scenario, 'ok': ok, 'runner_passed': report.passed, 'manifest_digest': report.manifest_digest,
            'statuses': statuses, 'evidence': evidence}


async def combined(manifest: EnvironmentManifest, scenario: str, repo: Path, cache: Path, scratch: Path) -> dict[str, Any]:
    wheel(repo, scenario, combined=True)
    if scenario == 'unhealthy':
        (scratch / 'unhealthy').touch()
    result = await attempt(manifest, scenario, repo, cache, scratch)
    if result['ok'] and scenario in ('missing', 'unusable', 'unhealthy'):
        # Restore just the failed input, leaving the previous cache, scratch, installed files and plan in place.
        if scenario == 'unhealthy':
            (scratch / 'unhealthy').unlink()
        else:
            wheel(repo, 'healthy', combined=True)
        result['recovery'] = await attempt(manifest, 'recovered', repo, cache, scratch)
        result['ok'] = result['recovery']['ok']
    return result


async def run(stage: str, scenario: str) -> dict[str, Any]:
    os.environ.clear()
    os.environ.update(PATH='/usr/local/bin:/usr/bin:/bin', HOME='/tmp/home', PYTHONDONTWRITEBYTECODE='1',
                      PIP_CONFIG_FILE='/dev/null', PIP_NO_CACHE_DIR='1', PIP_DISABLE_PIP_VERSION_CHECK='1')
    manifest = EnvironmentManifest.model_validate_json((CODE / 'manifest.json').read_bytes())
    repo, cache, scratch = (Path('/tmp') / name for name in ('repo', 'cache', 'scratch'))
    for directory in (repo, cache, scratch, Path(os.environ['HOME'])):
        directory.mkdir(exist_ok=directory == cache and stage in ('combined', 'dependency'))
    if stage == 'repository':
        if scenario != manifest.symphony_name or any(cache.iterdir()):
            raise ValueError('Expected the selected repository and a fresh cache.')
        return await repository(manifest, repo, cache, scratch)
    if stage == 'dependency':
        if scenario != 'dependency' or any(cache.iterdir()):
            raise ValueError('Expected an empty dependency test cache.')
        wheel(repo, scenario, combined=True)
        return await attempt(manifest, scenario, repo, cache, scratch)
    if stage == 'combined':
        return await combined(manifest, scenario, repo, cache, scratch)
    if stage == 'install':
        wheel(repo, scenario)
        roles = {'install': manifest.install[0].id}
    else:
        shutil.copyfile(CODE / 'beacon.py', repo / 'beacon.py')
        if scenario == 'unhealthy':
            (scratch / scenario).touch()
        roles = {role: getattr(manifest.services[0], role).id for role in ('init', 'start', 'health', 'stop')}
    roles['verify'] = manifest.checks[0].id
    report = await run_manifest(manifest, cache=cache, repo=repo, scratch=scratch, install=stage == 'install')
    records = {result.id: result for result in report.results}
    statuses = {role: records[key].status for role, key in roles.items()}
    expected = dict.fromkeys(roles, 'pass')
    evidence: dict[str, Any]
    if stage == 'install':
        check = records[roles['verify']].output
        pip = records[roles['install']].output
        evidence = {'installed': (cache / 'packages/canopy_core/__init__.py').is_file(),
                    'fresh_read_only': 'fresh checkout and read-only cache' in check,
                    'correct_total': 'cached package returned 42' in check,
                    'missing_runtime': 'ModuleNotFoundError' in check and 'missing_runtime' in check,
                    'missing_wheel': WHEEL in pip and 'No such file' in pip}
        if scenario == 'missing':
            expected.update(install='fail', verify='not_run')
        elif scenario == 'unusable':
            expected['verify'] = 'fail'
        observed = evidence == {'installed': scenario != 'missing', 'fresh_read_only': scenario != 'missing',
                                'correct_total': scenario == 'healthy', 'missing_runtime': scenario == 'unusable',
                                'missing_wheel': scenario == 'missing'}
    else:
        evidence = service_evidence(scratch)
        middle = ['healthy'] * HEALTH_STABLE_PASSES + ['write', 'read']
        if scenario == 'unhealthy':
            expected.update(health='fail', verify='not_run')
            middle = ['unhealthy'] * max(1, evidence['events'].count('unhealthy'))
        observed = (evidence['events'] == ['init', 'start', *middle, 'stop', 'exit']
                    and evidence['process_gone'] and evidence['port_closed']
                    and evidence['value'] == ('initial' if scenario == 'unhealthy' else 'beacon-42'))
    ok = (observed and report.passed == (scenario == 'healthy') and statuses == expected
          and report.manifest_digest == manifest.digest() and len(report.results) == len(roles)
          and all(result.required for result in report.results))
    return {'scenario': scenario, 'ok': ok, 'runner_passed': report.passed, 'statuses': statuses, 'evidence': evidence}


if __name__ == '__main__':
    sys.stdout.write(json.dumps(asyncio.run(run(*sys.argv[1:]))) + '\n')
