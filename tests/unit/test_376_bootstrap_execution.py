"""Exercise isolated GLM authoring and the execution boundary without a gateway or Docker."""
from __future__ import annotations

import io
import json
import subprocess
import zipfile
from copy import deepcopy
from functools import partialmethod

import httpx2
import pytest
from coordinare_service_inference.environment.models import ExecutionCapabilities
from scripts import bootstrap_execution as execution
from scripts import bootstrap_glm
from scripts.bootstrap_glm import glm_config

ROUTE = {'model': 'local/glm-fixture', 'base_url': 'https://models.invalid/v1',
         'api_key_env': 'FIXTURE_KEY', 'validated': True}


def answer(stage, key):
    def command(name):
        return {'id': name, 'argv': ['python3', 'beacon.py', name, '{scratch}']}

    manifest = {
        'requirements': [{'id': 'outcome', 'description': 'Local development', 'source': 'README.md', 'checks': ['verify']}],
        'install': [], 'activation': {}, 'services': [], 'checks': [command('verify')],
        'criterion_checks': {key: ['verify']}, 'empty_reason': None,
    }
    if stage == 'install':
        manifest['install'] = [{'id': 'install-package', 'argv': [
            'python3', '-m', 'pip', 'install', '--no-index', '--no-deps', '--target', '{cache}/packages',
            'vendor/canopy_core-1.0-py3-none-any.whl']}]
        manifest['activation'] = {'env': {'PYTHONPATH': '{cache}/packages'}}
        manifest['checks'][0]['argv'] = ['python3', 'verify.py', '{cache}/packages']
    else:
        manifest['services'] = [{'id': 'server', **{phase: command(phase) for phase in ('init', 'start', 'health', 'stop')}}]
        manifest['services'][0]['health']['timeout_seconds'] = 6
        if stage == 'combined':
            setup = answer('install', key)['manifest']
            manifest['install'] = setup['install']
            manifest['install'][0]['argv'].insert(6, '--upgrade')
            manifest['install'].append({'id': 'provision', 'argv': ['python3', 'harbor.py', 'provision', '{cache}/bin'],
                                        'depends_on': ['install-package']})
            manifest['activation'] = {**setup['activation'], 'path': ['{cache}/bin']}
            for phase in ('init', 'start', 'health', 'stop'):
                manifest['services'][0][phase]['argv'] = ['harbor', phase, '{scratch}']
            manifest['checks'][0]['argv'] = ['harbor', 'verify', '{scratch}']
    return {'manifest': manifest, 'finding_responses': []}


@pytest.mark.parametrize('stage', ['install', 'services', 'combined'])
@pytest.mark.asyncio
async def test_isolated_author_uses_one_source_and_the_real_manifest_contract(monkeypatch, stage):
    sent = []

    def provider(request):
        assert request.url.host == 'models.invalid'
        if request.method == 'GET':
            return httpx2.Response(200, json={'data': [{'model_name': ROUTE['model'],
                                                       'model_info': {'max_input_tokens': 100000}}]})
        body = json.loads(request.content)
        assert not body.get('tools') and body['model'] == ROUTE['model']
        pages = [page for msg in body['messages'] if msg['role'] == 'tool' for page in json.loads(msg['content'])['pages']]
        assert {page['source'] for page in pages} == {'README.md', '@phase-packet'}
        assert execution.CASES[stage].guide in [page['content'] for page in pages]
        packet = json.loads(''.join(p['content'] for p in pages if p['source'] == '@phase-packet'))
        sent.append(packet)
        response = answer(stage, packet['criteria'][0]['id'])
        return httpx2.Response(200, json={
            'choices': [{'message': {'role': 'assistant', 'content': json.dumps(response)}, 'finish_reason': 'stop'}],
            'usage': {'prompt_tokens': 100, 'completion_tokens': 60, 'total_tokens': 160}})

    monkeypatch.setattr(httpx2.AsyncClient, '__init__', partialmethod(httpx2.AsyncClient.__init__,
                        transport=httpx2.MockTransport(provider)))
    monkeypatch.setattr(subprocess, 'run', lambda *a, **kw: pytest.fail('authoring must not execute commands'))
    caps = ExecutionCapabilities(schema_version=1, image_ref='example@sha256:' + 'a' * 64, platform='linux/arm64',
        cache_mount_path='/tmp/cache', install_network='disabled', verify_network='disabled')
    manifest, budget = await execution.author(stage, glm_config(ROUTE, {'FIXTURE_KEY': 'fake'}), caps)
    assert budget.calls == len(sent) == 1
    assert ('one install command' if stage == 'install' else 'one required service') in sent[0]['task']
    assert 'unused install and services' not in sent[0]['task']
    assert manifest.schema_version == 3 and manifest.scope_contract.current
    assert bool(manifest.install) == (stage != 'services')
    assert bool(manifest.services) == (stage != 'install')
    if stage == 'combined':
        assert manifest.install[1].depends_on == [manifest.install[0].id]
        assert manifest.activation.path == ['{cache}/bin']
        assert manifest.activation.env == {'PYTHONPATH': '{cache}/packages'}


@pytest.mark.parametrize('stage', ['install', 'services'])
@pytest.mark.parametrize('fault', ['shell', 'extra-env', 'extra-record', 'directory', 'optional', 'wrong-activation',
                                    'other-stage', 'unbound', 'startup-script', 'missing'])
def test_execution_refuses_any_out_of_fixture_operation(stage, fault):
    case = execution.CASES[stage]
    data = answer(stage, case.criterion.id)
    manifest = data['manifest']
    target = manifest['install'][0] if stage == 'install' else manifest['services'][0]['start']
    if fault == 'shell':
        target['argv'] = ['sh', '-c', 'echo private-argument']
    elif fault == 'extra-env':
        target['env'] = {'PYTHONHOME': 'private-argument'}
    elif fault == 'extra-record':
        manifest['checks'].append({'id': 'other', 'argv': ['true']})
    elif fault == 'directory':
        target['cwd'] = '{scratch}'
    elif fault == 'optional':
        target['required'] = False
    elif fault == 'wrong-activation':
        manifest['activation'] = {'path': ['/bin']}
    elif fault == 'other-stage':
        other = 'services' if stage == 'install' else 'install'
        manifest[other] = answer(other, case.criterion.id)['manifest'][other]
    elif fault == 'unbound':
        manifest['criterion_checks'] = {}
    elif fault == 'startup-script':
        manifest['activation']['env'] = {'PYTHONSTARTUP': 'private-argument'}
    elif stage == 'services':
        del manifest['services'][0]['init']
    else:
        manifest['install'] = []
    before = deepcopy(data)
    issues = execution.plan_issues(data, case=case)
    assert issues and data == before
    assert 'private-argument' not in repr(issues)


@pytest.mark.parametrize(('stage', 'key'), [('install', 'install'), ('services', 'services'), ('install', 'checks')])
@pytest.mark.parametrize(('field', 'value'), [('argv', ['private-value']), ('depends_on', ['another']),
                                              ('cwd', '{scratch}'), ('timeout_seconds', 240)])
def test_correction_identifies_the_field_without_echoing_the_rejected_command(stage, key, field, value):
    case = execution.CASES[stage]
    data = answer(stage, case.criterion.id)
    command = data['manifest'][key][0]
    path = ('manifest', key, 0)
    if key == 'services':
        command = command['start']
        path += ('start',)
    command[field] = value
    issues = execution.plan_issues(data, case=case)
    assert [issue.location for issue in issues] == [(*path, field)]
    assert 'private-value' not in repr(issues)


@pytest.mark.parametrize('stage', ['', 'author', 'workflow', 'all', 'service', '--help'])
def test_execution_needs_an_explicit_isolated_stage(monkeypatch, stage):
    monkeypatch.setenv('STAGE', stage)
    monkeypatch.setattr(subprocess, 'run', lambda *a, **kw: pytest.fail('invalid stage launched Docker'))
    assert execution.main() == 2


def bound(stage):
    case = execution.CASES[stage]

    async def fetch(path):
        return case.guide

    inspection = bootstrap_glm.SourceInspection([case.source], fetch, bootstrap_glm.DiscoveryLimits(), bootstrap_glm.AttemptBudget())
    inspection.admit_content(case.source, case.guide, fetched=False)
    caps = ExecutionCapabilities(schema_version=1, image_ref='example@sha256:' + 'a' * 64, platform='linux/arm64',
        cache_mount_path='/tmp/cache', install_network='disabled', verify_network='disabled')
    return execution._bind(answer(stage, case.criterion.id), inspection, case=case, capabilities=caps), caps


@pytest.mark.parametrize('stage', ['install', 'services', 'combined'])
def test_execute_checks_the_bound_plan_again_before_docker(monkeypatch, stage):
    manifest, caps = bound(stage)
    monkeypatch.setattr(subprocess, 'run', lambda *a, **kw: pytest.fail('launched Docker'))
    with pytest.raises(ValueError, match='unapproved'):
        execution.execute(stage, manifest, caps.model_copy(update={'platform': 'linux/amd64'}))
    manifest.checks[0].argv = ['sh', '-c', 'echo wrong']
    with pytest.raises(ValueError, match='unapproved'):
        execution.execute(stage, manifest, caps)


@pytest.mark.parametrize('stage', ['install', 'services', 'combined'])
def test_each_scenario_gets_a_fresh_offline_container_with_only_its_fixture(monkeypatch, stage):
    manifest, caps = bound(stage)
    container_labels = []
    scenarios = []
    monkeypatch.setenv('FIXTURE_KEY', 'must-stay-on-host')
    monkeypatch.setattr(execution, '_docker', lambda: '/mock/bin/docker')
    monkeypatch.setattr(execution, 'carrier_seccomp_path', lambda: 'test-profile')

    def docker(command, **kw):
        assert kw['check'] and kw['timeout'] <= 45
        if command[1] == 'ps':
            assert command[-1] == 'label=' + container_labels[-1]
            return subprocess.CompletedProcess(command, 0, '')
        assert command[1] == 'run' and command[-2] == stage
        assert set(command) >= {'--read-only', '--network=none', '--pull=never', '--cap-drop=ALL', '--rm',
                                '--security-opt=no-new-privileges', 'seccomp=test-profile', 'sha256:' + 'a' * 64}
        assert not set(command) & {'--mount', '-v', '--volume', '-e', '--env', '--env-file', '--privileged'}
        container_labels.append(command[command.index('--label') + 1])
        with zipfile.ZipFile(io.BytesIO(kw['input'])) as archive:
            expected = {'manifest.json', 'worker.py', 'verify.py' if stage == 'install' else 'beacon.py'}
            if stage == 'combined':
                expected.add('harbor.py')
                plan = json.loads(archive.read('manifest.json'))
                assert plan['activation']['path'] == (['{cache}/missing-bin'] if command[-1] == 'activation' else ['{cache}/bin'])
                assert plan['install'][1]['depends_on'] == ['install-package']
            assert {name for name in archive.namelist() if not name.startswith('coordinare_service_inference/')} == expected
            assert 'coordinare_service_inference/environment/runner.py' in archive.namelist()
            assert b'must-stay-on-host' not in archive.read('manifest.json')
        scenarios.append(command[-1])
        return subprocess.CompletedProcess(command, 0, json.dumps({'scenario': command[-1], 'ok': True}))

    monkeypatch.setattr(subprocess, 'run', docker)
    results = execution.execute(stage, manifest, caps)
    assert scenarios == {'install': ['healthy', 'unusable', 'missing'], 'services': ['healthy', 'unhealthy'],
                         'combined': ['healthy', 'missing', 'unusable', 'unhealthy', 'activation']}[stage]
    assert len(set(container_labels)) == len(results) == len(scenarios)
    assert all(not result['forced_cleanup'] for result in results)


def test_timed_out_execution_cleans_up_only_its_own_container(monkeypatch):
    manifest, caps = bound('services')
    monkeypatch.setattr(execution, '_docker', lambda: '/mock/bin/docker')
    monkeypatch.setattr(execution, 'carrier_seccomp_path', lambda: 'test-profile')
    calls = []

    def docker(command, **kw):
        calls.append(command)
        if command[1] == 'run':
            raise subprocess.TimeoutExpired(command, 45)
        if command[1] == 'ps':
            assert command[-1] == 'label=' + calls[0][calls[0].index('--label') + 1]
            return subprocess.CompletedProcess(command, 0, 'a' * 64 if len(calls) == 2 else '')
        assert command[1:] == ['rm', '--force', 'a' * 64]
        return subprocess.CompletedProcess(command, 0)

    monkeypatch.setattr(subprocess, 'run', docker)
    with pytest.raises(subprocess.TimeoutExpired):
        execution.execute('services', manifest, caps)
    assert [command[1] for command in calls] == ['run', 'ps', 'rm', 'ps']


@pytest.mark.parametrize('fault', ['omit-edge', 'other-edge', 'wrong-install', 'extra-install', 'client-bypass',
                                   'health-bypass', 'wrong-path', 'empty-env', 'service-install-edge'])
def test_combined_author_cannot_weaken_dependencies_or_bypass_activation(fault):
    case = execution.CASES['combined']
    data = answer('combined', case.criterion.id)
    plan = data['manifest']
    if fault == 'omit-edge':
        del plan['install'][1]['depends_on']
    elif fault == 'other-edge':
        plan['install'][1]['depends_on'] = ['unknown']
    elif fault == 'wrong-install':
        plan['install'][1]['argv'] = ['true']
    elif fault == 'extra-install':
        plan['install'].append({'id': 'extra', 'argv': ['true']})
    elif fault == 'client-bypass':
        plan['checks'][0]['argv'][0] = '{cache}/bin/harbor'
    elif fault == 'health-bypass':
        plan['services'][0]['health']['argv'] = ['true']
    elif fault == 'wrong-path':
        plan['activation']['path'] = ['{cache}/missing-bin']
    elif fault == 'empty-env':
        plan['activation']['env'] = {}
    else:
        plan['services'][0]['start']['depends_on'] = ['install-package']
    assert execution.plan_issues(data, case=case)


@pytest.mark.asyncio
@pytest.mark.parametrize('fault', ['unrelated', 'wrong-path', 'missing-env', 'none'])
async def test_combined_repair_requires_actual_failure_and_only_restores_activation(monkeypatch, fault):
    manifest, caps = bound('combined')
    broken = execution.activation_fault(manifest)
    assert broken.activation.path == ['{cache}/missing-bin']
    assert manifest.activation.path == ['{cache}/bin']
    failure = {'scenario': 'activation', 'ok': True, 'runner_passed': False, 'manifest_digest': broken.digest(),
               'statuses': {'activation': 'fail', 'verify': 'not_run'},
               'evidence': {'diagnostic': 'declared activation path missing: {cache}/missing-bin'}}
    calls = []

    def provider(request):
        if request.method == 'GET':
            return httpx2.Response(200, json={'data': [{'model_name': ROUTE['model'],
                                                       'model_info': {'max_input_tokens': 100000}}]})
        body = json.loads(request.content)
        assert body['model'] == ROUTE['model'] and not body.get('tools')
        pages = [page for msg in body['messages'] if msg['role'] == 'tool' for page in json.loads(msg['content'])['pages']]
        packet = json.loads(''.join(p['content'] for p in pages if p['source'] == '@phase-packet'))
        calls.append(packet)
        assert packet['candidate']['activation'] == broken.activation.model_dump()
        assert packet['failure']['diagnostic'] == failure['evidence']['diagnostic']
        delta = {'activation': manifest.activation.model_dump()}
        if fault == 'unrelated':
            delta['checks'] = [{'id': 'other', 'argv': ['true']}]
        if fault == 'wrong-path':
            delta['activation']['path'] = ['{cache}/extra']
        if fault == 'missing-env':
            delta['activation']['env'] = {}
        response = {'manifest_delta': delta, 'finding_responses': []}
        return httpx2.Response(200, json={
            'choices': [{'message': {'role': 'assistant', 'content': json.dumps(response)}, 'finish_reason': 'stop'}],
            'usage': {'prompt_tokens': 100, 'completion_tokens': 60, 'total_tokens': 160}})

    monkeypatch.setattr(httpx2.AsyncClient, '__init__', partialmethod(httpx2.AsyncClient.__init__,
                        transport=httpx2.MockTransport(provider)))
    config = glm_config(ROUTE, {'FIXTURE_KEY': 'fake'})
    with pytest.raises(ValueError):
        await execution.repair_activation(manifest, dict(failure, manifest_digest=manifest.digest()), config, caps)
    assert not calls
    if fault == 'none':
        fixed, budget = await execution.repair_activation(manifest, failure, config, caps)
        assert budget.calls == 1 and fixed == manifest
    else:
        with pytest.raises(ValueError):
            await execution.repair_activation(manifest, failure, config, caps)
    assert len(calls) == 1
