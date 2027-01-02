"""Autonomous dependency repair on fictional, offline bootstrap inputs."""
from __future__ import annotations

import json
import subprocess
from copy import deepcopy
from functools import partialmethod

import httpx2
import pytest
from coordinare_service_inference.environment.models import ExecutionCapabilities
from nare.schema import validate
from scripts import bootstrap_dependency_repair as repair
from scripts.bootstrap_glm import glm_config

from coordinare.services.environment_failure_class import failure_lines
from coordinare.services.environment_repair import FEEDBACK_MAX_BYTES, repair_feedback
from coordinare.services.environment_response_schema import final_response_schema

CAPS = ExecutionCapabilities(schema_version=1, image_ref='local@sha256:' + 'a' * 64, platform='linux/arm64',
    cache_mount_path='/tmp/cache', install_network='disabled', verify_network='disabled')
ROUTE = {'model': 'local/glm-fixture', 'base_url': 'https://models.invalid/v1', 'api_key_env': 'KEY', 'validated': True}


def working():
    return [*repair.PREFIX, '{cache}/packages', repair.CORE, repair.MATH]


@pytest.mark.parametrize(('repo', 'guide', 'check', 'bad_argument'), [
    ('orchard', 'README.md', 'jobs.py', '{cache}/jobs-old'),
    ('reed', 'docs/import.md', 'convert.py', 'vendor/python/reed_reader-1.0-py3-none-any.whl'),
    ('kiln', 'DEVELOPMENT.md', 'build.py', 'dist/themes/kiln_theme-1.0-py3-none-any.whl'),
    ('lantern', 'docs/search.md', 'search.py', 'packages/lantern_index-0.8-py3-none-any.whl'),
])
def test_dependency_projects_start_with_the_faulty_guide_and_a_fixed_consumer(repo, guide, check, bad_argument):
    import io
    import zipfile

    manifest = repair.initial(repo, CAPS)
    assert manifest.symphony_name == repo and manifest.checks[0].argv[:2] == ['python3', check]
    assert bad_argument in manifest.install[0].argv
    with zipfile.ZipFile(io.BytesIO(repair.execution.fixture_archive('repository', manifest))) as archive:
        text = archive.read('repo/' + guide).decode()
        assert ' '.join(manifest.install[0].argv) in text
        assert ' '.join(manifest.checks[0].argv) in text
        assert archive.read('repo/' + check)
        assert 'manifest.json' in archive.namelist()
    assert ('--no-deps' in manifest.install[0].argv) == (repo != 'kiln')
    if repo == 'reed':
        assert not any('reed_money' in arg for arg in manifest.install[0].argv)
    if repo == 'orchard':
        assert manifest.checks[0].env['PYTHONPATH'] == '{cache}/workers/site'


@pytest.mark.parametrize('edit', ['foreign-wheel', 'foreign-target', 'network', 'shell', 'consumer', 'activation'])
def test_each_repository_enforces_its_own_wheel_inventory_and_immutable_check(monkeypatch, edit):
    monkeypatch.setattr(subprocess, 'run', lambda *a, **kw: pytest.fail('unexpected Docker call'))
    manifest = repair.initial('reed', CAPS)
    if edit == 'foreign-wheel':
        manifest.install[0].argv.append('packages/lantern_tokens-1.0-py3-none-any.whl')
    elif edit == 'foreign-target':
        manifest.install[0].argv[-2] = '{cache}/workers/site'
    elif edit == 'network':
        manifest.install[0].argv.remove('--no-index')
    elif edit == 'shell':
        manifest.install[0].argv = ['sh', '-c', 'exit 0']
    elif edit == 'consumer':
        manifest.checks[0].argv = ['true']
    else:
        manifest.activation.env.clear()
    with pytest.raises(ValueError, match='Refusing'):
        repair.execute('reed', manifest, CAPS)


def test_project_repair_must_allow_partial_progress_without_supplying_a_solution():
    manifest = repair.initial('lantern', CAPS)
    original = manifest.install[0].argv.copy()
    command = manifest.install[0].model_dump()
    command['argv'][-1] = 'packages/lantern_index-1.0-py3-none-any.whl'
    answer = {'manifest_delta': {'install': [command]}, 'finding_responses': []}
    assert not repair.issues(answer, current=manifest, seen=[original])
    command['argv'].append('packages/not_a_package.whl')
    assert repair.issues(answer, current=manifest, seen=[original])


@pytest.mark.asyncio
async def test_consumer_failure_reaches_repair_and_changing_the_sample_cannot_count_as_success(monkeypatch):
    requests = []

    def execute(fault, manifest, caps):
        fixed = manifest.install[0].argv[-2] == '{cache}/workers/site'
        proof = result(manifest)
        proof.update(scenario='orchard', runner_passed=fixed)
        proof['evidence'] = {
            'wheels': {'dist/orchard_worker-1.0-py3-none-any.whl': 'a' * 64},
            'inputs': {'jobs.json': ('b' if fixed else 'c') * 64},
            'value': '[9, 25, 121]' if fixed else None,
            'results': [{'id': 'install-wheels', 'status': 'pass', 'exit_code': 0},
                        {'id': 'verify', 'status': 'pass' if fixed else 'fail', 'exit_code': 0 if fixed else 1,
                         'output': '' if fixed else "ModuleNotFoundError: No module named 'orchard_worker'"}]}
        return proof

    def provider(request):
        if request.method == 'GET':
            return httpx2.Response(200, json={'data': [{'model_name': ROUTE['model'],
                                                       'model_info': {'max_input_tokens': 100000}}]})
        messages = json.loads(request.content)['messages']
        pages = [p for m in messages if m['role'] == 'tool' for p in json.loads(m['content'])['pages']]
        packet = json.loads(''.join(p['content'] for p in pages if p['source'] == '@phase-packet'))
        requests.append(packet)
        command = deepcopy(packet['candidate']['install'][0])
        command['argv'][-2] = '{cache}/workers/site'
        reply = {'manifest_delta': {'install': [command]}, 'finding_responses': []}
        return httpx2.Response(200, json={
            'choices': [{'message': {'role': 'assistant', 'content': json.dumps(reply)}, 'finish_reason': 'stop'}],
            'usage': {'prompt_tokens': 100, 'completion_tokens': 60, 'total_tokens': 160}})

    monkeypatch.setattr(httpx2.AsyncClient, '__init__', partialmethod(httpx2.AsyncClient.__init__,
                        transport=httpx2.MockTransport(provider)))
    monkeypatch.setattr(repair, 'execute', execute)
    with pytest.raises(ValueError, match='repository inputs'):
        await repair.exercise('orchard', glm_config(ROUTE, {'KEY': 'fake'}), CAPS)
    assert len(requests) == 1
    failure = requests[0]['failure']['results'][0]
    assert failure['id'] == 'verify'
    assert failure['python_import_paths'] == {'pip_install_id': 'install-wheels', 'pip_target': '{cache}/jobs-old',
                                               'PYTHONPATH': '{cache}/workers/site', 'target_on_pythonpath': False}


@pytest.mark.parametrize(('fixture', 'fault'), [('unknown', ''), ('orchard', 'path'), ('', 'orchard'), ('../reed', '')])
def test_repair_selectors_refuse_unknown_or_ambiguous_projects_before_inference(monkeypatch, fixture, fault):
    monkeypatch.setenv('GLM_FIXTURE', fixture)
    monkeypatch.setenv('FAULT', fault)
    monkeypatch.setattr(repair, 'configured_glm', lambda: pytest.fail('unexpected inference'))
    assert repair.main() == 2


@pytest.mark.parametrize('fault', ['path', 'target', 'runtime', 'chain'])
def test_bad_instructions_reach_the_initial_install_without_showing_the_solution(fault):
    scenario = repair.FAULTS[fault]
    manifest = repair.initial(fault, CAPS)
    assert manifest.install[0].argv != working()
    assert ' '.join(manifest.install[0].argv) in scenario.guide
    assert ' '.join(working()) not in scenario.guide
    assert manifest.install[1].depends_on == [manifest.install[0].id]
    assert manifest.activation.env == {'PYTHONPATH': '{cache}/packages'}


@pytest.mark.parametrize('fault', ['shell', 'index', 'url', 'escape', 'flags', 'extra-file', 'environment', 'activation',
                                   'check', 'scope', 'changed-id', 'unrelated', 'unchanged'])
def test_dependency_repair_cannot_modify_the_test_or_install_nonfixture_inputs(fault):
    manifest = repair.initial('path', CAPS)
    record = manifest.install[0].model_dump()
    record['argv'] = working()
    delta = {'install': [record]}
    if fault == 'shell':
        record['argv'] = ['sh', '-c', 'echo private-value']
    elif fault == 'index':
        record['argv'].remove('--no-index')
    elif fault == 'url':
        record['argv'][-1] = 'https://wheels.invalid/runtime.whl'
    elif fault == 'escape':
        record['argv'][-3] = '{cache}/../../outside'
    elif fault == 'flags':
        record['argv'].append('--ignore-installed')
    elif fault == 'extra-file':
        record['argv'].append('vendor/another.whl')
    elif fault == 'environment':
        record['env'] = {'PATH': '/bin'}
    elif fault == 'scope':
        record['scope'] = ['other']
    elif fault == 'activation':
        delta['activation'] = {'env': {}}
    elif fault == 'check':
        delta['checks'] = [{'id': manifest.checks[0].id, 'argv': ['true']}]
    elif fault == 'changed-id':
        record['id'] = 'another'
    elif fault == 'unrelated':
        delta['install'].append(manifest.install[1].model_dump())
    else:
        record['argv'] = manifest.install[0].argv
    answer = {'manifest_delta': delta, 'finding_responses': []}
    snapshot = deepcopy(answer)
    errors = repair.issues(answer, current=manifest, seen=[manifest.install[0].argv])
    assert errors and answer == snapshot and 'private-value' not in repr(errors)


def test_safe_partial_repairs_can_execute_but_repeating_any_earlier_command_cannot():
    manifest = repair.initial('chain', CAPS)
    command = manifest.install[0].model_dump()
    command['argv'] = [*repair.PREFIX, '{cache}/packages', repair.CORE]
    answer = {'manifest_delta': {'install': [command]}, 'finding_responses': []}
    seen = [manifest.install[0].argv]
    assert not repair.issues(answer, current=manifest, seen=seen)
    assert repair.issues(answer, current=manifest, seen=[*seen, command['argv']])


@pytest.mark.parametrize(('section', 'value'), [
    ('activation', None), ('services', []), ('checks', []), ('requirements', []),
    ('criterion_checks', {}), ('local_credentials', []), ('checks', [{'id': 'private-value'}]),
])
def test_dependency_scope_rejects_even_empty_or_malformed_extra_sections(section, value):
    manifest = repair.initial('runtime', CAPS)
    command = manifest.install[0].model_dump()
    command['argv'] = working()
    answer = {'manifest_delta': {'install': [command], section: value}, 'finding_responses': []}
    before = deepcopy(answer)
    issues = repair.issues(answer, current=manifest, seen=[])
    assert any(i.code == 'fixture_repair_scope' and section in i.message for i in issues)
    assert answer == before and 'private-value' not in repr(issues)


def test_one_correction_can_address_both_extra_sections_and_a_repeated_install():
    manifest = repair.initial('runtime', CAPS)
    command = manifest.install[0].model_dump()
    answer = {'manifest_delta': {'install': [command], 'services': [], 'private-value': {}}, 'finding_responses': []}
    issues = repair.issues(answer, current=manifest, seen=[command['argv']])
    assert [i.code for i in issues] == ['fixture_repair_scope', 'fixture_repeated_command']
    assert 'services' in issues[0].message and 'private-value' not in repr(issues)


@pytest.mark.parametrize('repeat', [False, True])
@pytest.mark.asyncio
async def test_runtime_repair_advertises_only_install_and_never_executes_an_oversized_delta(monkeypatch, repeat):
    messages = []
    executions = []
    extras = ('activation', 'services', 'checks', 'requirements', 'criterion_checks')
    broad = final_response_schema('manifest_delta')

    def execute(fault, manifest, caps):
        executions.append(manifest.install[0].argv)
        return result(manifest, 'runtime' if len(executions) == 1 else None)

    def provider(request):
        if request.method == 'GET':
            return httpx2.Response(200, json={'data': [{'model_name': ROUTE['model'],
                                                       'model_info': {'max_input_tokens': 100000}}]})
        conversation = json.loads(request.content)['messages']
        messages.append(conversation)
        pages = [p for m in conversation if m['role'] == 'tool' for p in json.loads(m['content'])['pages']]
        packet = json.loads(''.join(p['content'] for p in pages if p['source'] == '@phase-packet'))
        candidate = packet['candidate']
        command = deepcopy(candidate['install'][0])
        command['argv'] = working()
        delta = {'install': [command]}
        if len(messages) == 1 or repeat:
            delta.update({name: candidate[name] for name in extras})
        reply = {'manifest_delta': delta, 'finding_responses': []}
        return httpx2.Response(200, json={
            'choices': [{'message': {'role': 'assistant', 'content': json.dumps(reply)}, 'finish_reason': 'stop'}],
            'usage': {'prompt_tokens': 100, 'completion_tokens': 60, 'total_tokens': 160}})

    monkeypatch.setattr(httpx2.AsyncClient, '__init__', partialmethod(httpx2.AsyncClient.__init__,
                        transport=httpx2.MockTransport(provider)))
    monkeypatch.setattr(repair, 'execute', execute)
    workflow = repair.exercise('runtime', glm_config(ROUTE, {'KEY': 'fake'}), CAPS, allow_correction=True)
    if repeat:
        with pytest.raises(ValueError, match='fixture_repair_scope'):
            await workflow
        assert executions == [repair.START['runtime']]
    else:
        assert (await workflow)['passed']
        assert executions == [repair.START['runtime'], working()]
    assert len(messages) == 2
    first, correction = messages
    assert 'Only include these fields inside "manifest_delta" (install)' in first[0]['content']
    schema = json.loads(next(m['content'] for m in first if m['role'] == 'user').splitlines()[-1])
    assert schema == json.loads(correction[-1]['content'].splitlines()[-1])
    assert final_response_schema('manifest_delta') == broad
    command = repair.initial('runtime', CAPS).install[0].model_dump()
    command['argv'] = working()
    clean = {'manifest_delta': {'install': [command]}, 'finding_responses': []}
    assert not validate(clean, schema)
    for commands in ([], [command, command]):
        assert validate({**clean, 'manifest_delta': {'install': commands}}, schema)
    assert validate({**clean, 'finding_responses': [{}]}, schema)
    for key in extras:
        assert key in correction[-1]['content'].splitlines()[0]
        assert validate({**clean, 'manifest_delta': {'install': [command], key: []}}, schema)
    assert not validate({'manifest_delta': {'checks': [command]}, 'finding_responses': []}, broad)


def test_recheck_rejects_changed_bindings_before_docker(monkeypatch):
    manifest = repair.initial('target', CAPS)
    monkeypatch.setattr(subprocess, 'run', lambda *a, **kw: pytest.fail('unexpected Docker call'))
    for field in ('checks', 'install'):
        unsafe = manifest.model_copy(deep=True)
        getattr(unsafe, field)[0].argv = ['true']
        with pytest.raises(ValueError):
            repair.execute('target', unsafe, CAPS)
    with pytest.raises(ValueError):
        repair.execute('path', manifest, CAPS)


@pytest.mark.parametrize('fault', ['', 'connected', 'workflow', 'all', '--help'])
def test_requires_explicit_dependency_case(monkeypatch, fault):
    monkeypatch.setenv('FAULT', fault)
    monkeypatch.setattr(subprocess, 'run', lambda *a, **kw: pytest.fail('unexpected Docker call'))
    assert repair.main() == 2


def test_unrecognized_repair_deadline_refuses_before_contacting_the_gateway(monkeypatch):
    monkeypatch.setenv('FAULT', 'target')
    monkeypatch.setenv('GLM_LONG_REPAIRS', 'on')
    monkeypatch.setattr(repair, 'configured_glm', lambda: pytest.fail('invalid option read the route'))
    assert repair.main() == 2


@pytest.mark.parametrize(('setting', 'enabled'), [(None, True), ('1', True), ('0', False), ('off', None)])
def test_path_evidence_is_opt_out_and_invalid_modes_stop_before_inference(monkeypatch, setting, enabled):
    monkeypatch.setenv('FAULT', 'target')
    monkeypatch.delenv('GLM_FIXTURE', raising=False)
    monkeypatch.delenv('GLM_PATH_EVIDENCE', raising=False)
    if setting is not None:
        monkeypatch.setenv('GLM_PATH_EVIDENCE', setting)

    async def exercise(fault, config, caps, **options):
        assert options['path_evidence'] is enabled
        return {'passed': True}

    def route():
        assert enabled is not None
        return glm_config(ROUTE, {'KEY': 'fake'})

    monkeypatch.setattr(repair, 'configured_glm', route)
    monkeypatch.setattr(repair.execution, 'image_capabilities', lambda: CAPS)
    monkeypatch.setattr(repair, 'exercise', exercise)
    assert repair.main() == (2 if enabled is None else 0)


def result(manifest, error=None):
    output = {'wheel': 'No such file or directory: vendor/missing.whl',
              'target': "ModuleNotFoundError: No module named 'canopy_core'",
              'runtime': "ModuleNotFoundError: No module named 'canopy_math'"}
    records = [] if not error else [
        {'id': manifest.install[int(error != 'wheel')].id, 'required': True, 'status': 'fail',
         'exit_code': 1, 'output': output[error]}]
    if error in {'target', 'runtime'}:
        records.insert(0, {'id': manifest.install[0].id, 'required': True, 'status': 'pass', 'exit_code': 0})
    return {'ok': True, 'runner_passed': not error, 'forced_cleanup': False, 'manifest_digest': manifest.digest(),
            'evidence': {'results': records, 'wheels': {repair.CORE: 'a' * 64, repair.MATH: 'b' * 64},
                         'service_absent': bool(error)}}


@pytest.mark.parametrize('target_args', [['--target={cache}/vendor'], ['-t', '{cache}/vendor']])
def test_import_failure_uses_the_failing_commands_path_and_matches_whole_directories(target_args):
    manifest = repair.initial('target', CAPS)
    manifest.install[0].argv = ['pip3', 'install', *target_args, 'vendor/package.whl']
    manifest.install[1].env = {'PYTHONPATH': '{cache}/vendor2:{cache}/vendor/', 'UNRELATED': 'private-value'}
    records = result(manifest, 'runtime')['evidence']['results']
    records[1]['output'] += '\n' + 'x' * 20000
    before = deepcopy(records)
    feedback = repair_feedback(manifest.digest(), records, manifest=manifest)
    paths = feedback['results'][0]['python_import_paths']
    assert paths == {'pip_install_id': 'install-wheels', 'pip_target': '{cache}/vendor',
                     'PYTHONPATH': '{cache}/vendor2:{cache}/vendor/', 'target_on_pythonpath': True}
    assert failure_lines(feedback)['failure_lines'][0]['python_import_paths'] == paths
    assert 'private-value' not in json.dumps(feedback)
    assert len(json.dumps(feedback).encode()) <= FEEDBACK_MAX_BYTES and records == before
    manifest.install[1].env['PYTHONPATH'] = '{cache}/vendor2'
    feedback = repair_feedback(manifest.digest(), records, manifest=manifest)
    assert feedback['results'][0]['python_import_paths']['target_on_pythonpath'] is False


@pytest.mark.parametrize('case', ['failed-pip', 'other-error', 'opaque', 'unset', 'unresolved', 'oversized', 'skipped'])
def test_no_speculative_install_destination_or_unrelated_environment_in_feedback(case):
    manifest = repair.initial('target', CAPS)
    records = result(manifest, 'target')['evidence']['results']
    if case == 'failed-pip':
        records[0].update(status='fail', exit_code=1)
    elif case == 'other-error':
        records[-1]['output'] = 'SyntaxError: invalid syntax'
    elif case == 'opaque':
        manifest.install[0].argv = ['echo', 'pip', 'install', '--target', '{cache}/wrong']
    elif case == 'unset':
        manifest.activation.env.clear()
    elif case == 'unresolved':
        manifest.install[1].env['PYTHONPATH'] = '${PRIVATE_PATH}'
    elif case == 'oversized':
        manifest.activation.env['PYTHONPATH'] = '{cache}/' + 'a' * 5000
    else:
        records[-1]['status'] = 'not_run'
    feedback = repair_feedback(manifest.digest(), records, manifest=manifest)
    assert 'python_import_paths' not in json.dumps(feedback)
    assert 'PRIVATE_PATH' not in json.dumps(feedback)


def test_multiple_pip_destinations_require_an_unambiguous_dependency():
    manifest = repair.initial('target', CAPS)
    other = manifest.install[0].model_copy(deep=True)
    other.id = 'install-tools'
    other.argv = ['pip', 'install', '-t', '{cache}/tools', 'tools.whl']
    manifest.install.append(other)
    records = result(manifest, 'target')['evidence']['results']
    records.insert(0, {'id': 'install-tools', 'status': 'pass', 'exit_code': 0})
    feedback = repair_feedback(manifest.digest(), records, manifest=manifest)
    assert feedback['results'][0]['python_import_paths']['pip_install_id'] == 'install-wheels'
    manifest.install[1].depends_on.clear()
    feedback = repair_feedback(manifest.digest(), records, manifest=manifest)
    assert 'python_import_paths' not in feedback['results'][0]


def test_path_evidence_never_displaces_the_traceback_or_another_failure(monkeypatch):
    from coordinare.services import environment_repair

    manifest = repair.initial('target', CAPS)
    records = result(manifest, 'target')['evidence']['results']
    records.append({'id': 'verify', 'status': 'fail', 'exit_code': 1, 'output': 'another required check failed'})
    original = repair_feedback(manifest.digest(), records, install_ids={'install-wheels', 'provision'})
    monkeypatch.setattr(environment_repair, 'FEEDBACK_MAX_BYTES', len(json.dumps(original).encode()))
    assert repair_feedback(manifest.digest(), records, manifest=manifest) == original


def test_first_and_resumed_repairs_both_see_confirmed_install_and_import_paths(tmp_path):
    from coordinare.services.environment_repair import (
        prepare_repair,
        record_execution_failure,
        repair_context,
    )
    from tests.unit.env_manifest_fixture import reviewed_metadata
    from tests.unit.test_353_execution_repair import cache_fixture, failed_report, started

    cache = cache_fixture(tmp_path)
    metadata = reviewed_metadata(
        capabilities=ExecutionCapabilities.model_validate(cache.environment_capabilities),
        symphony_name=cache.symphony_name, empty_reason='All inputs are bundled in the repository.',
        install=[{'id': 'populate', 'argv': ['python3', '-m', 'pip', 'install', '--target', '{cache}/old', 'tools.whl']}],
        activation={'env': {'PYTHONPATH': '{cache}/active'}},
        checks=[{'id': 'consumer', 'argv': ['python3', 'check.py']}])
    cache.environment_manifest = metadata['environment_manifest']
    cache.environment_assessment = metadata['environment_assessment']
    started(cache)
    report = failed_report(cache)
    report['results'][0]['output'] = "ModuleNotFoundError: No module named 'tools'"
    report['results'].append({'id': 'populate', 'status': 'pass', 'required': True, 'exit_code': 0,
                              'manifest_digest': report['manifest_digest']})
    assert record_execution_failure(cache, report, cleanup_confirmed=True, now=101)
    _, feedback = prepare_repair(cache, now=102)
    assert feedback['results'][0]['python_import_paths'] == {
        'pip_install_id': 'populate', 'pip_target': '{cache}/old',
        'PYTHONPATH': '{cache}/active', 'target_on_pythonpath': False}
    assert repair_context(cache)[1] == feedback


@pytest.mark.asyncio
@pytest.mark.parametrize('fault', ['wrong-digest', 'cleanup', 'empty-error', 'service-started', 'unexpected-pass',
                                   'no-exit', 'unexpected-artifact'])
async def test_no_model_request_for_unverified_execution(monkeypatch, fault):
    def execute(name, manifest, caps):
        evidence = result(manifest, None if fault == 'unexpected-pass' else 'wheel')
        if fault == 'wrong-digest':
            evidence['manifest_digest'] = 'f' * 64
        if fault == 'cleanup':
            evidence['forced_cleanup'] = True
        if fault == 'empty-error':
            evidence['evidence']['results'][0]['output'] = ''
        if fault == 'service-started':
            evidence['evidence']['service_absent'] = False
        if fault == 'no-exit':
            evidence['evidence']['results'][0]['exit_code'] = None
        if fault == 'unexpected-artifact':
            evidence['evidence']['wheels']['foreign.whl'] = 'f' * 64
        return evidence

    monkeypatch.setattr(repair, 'execute', execute)
    monkeypatch.setattr(repair, 'propose', lambda *a, **kw: pytest.fail('unverified evidence sent to GLM'))
    with pytest.raises(ValueError):
        await repair.exercise('path', glm_config(ROUTE, {'KEY': 'fake'}), CAPS)


@pytest.mark.asyncio
async def test_cannot_claim_recovery_after_substituting_the_missing_dependency(monkeypatch):
    def execute(name, manifest, caps):
        if manifest.install[0].argv == working():
            evidence = result(manifest)
            evidence['evidence']['wheels'][repair.MATH] = 'd' * 64
            return evidence
        return result(manifest, 'runtime')

    async def propose(name, manifest, *args, **kwargs):
        fixed = manifest.model_copy(deep=True)
        fixed.install[0].argv = working()
        return fixed, repair.AttemptBudget()

    monkeypatch.setattr(repair, 'execute', execute)
    monkeypatch.setattr(repair, 'propose', propose)
    with pytest.raises(ValueError, match='identity'):
        await repair.exercise('runtime', glm_config(ROUTE, {'KEY': 'fake'}), CAPS)


@pytest.mark.parametrize('path_evidence', [True, False])
@pytest.mark.parametrize(('extended', 'seconds'), [(False, 120), (True, 300)])
@pytest.mark.parametrize(('second_error', 'scope_correction'), [('target', False), ('runtime', False), ('target', True)])
@pytest.mark.asyncio
async def test_multiple_turns_preserve_real_errors_and_track_earlier_commands(
    monkeypatch, extended, seconds, second_error, scope_correction, path_evidence,
):
    requests = []
    corrections = []
    trials = []

    def execute(fault, manifest, caps):
        trials.append(manifest.install[0].argv)
        assert fault == 'chain' and caps == CAPS
        if len(trials) == 3:
            assert trials[-1] == working()
            return result(manifest)
        return result(manifest, error='wheel' if len(trials) == 1 else second_error)

    def provider(request):
        if request.method == 'GET':
            return httpx2.Response(200, json={'data': [{'model_name': ROUTE['model'],
                                                       'model_info': {'max_input_tokens': 100000}}]})
        body = json.loads(request.content)
        assert body['model'] == ROUTE['model'] and not body.get('tools')
        assert request.extensions['timeout']['read'] == seconds
        pages = [p for m in body['messages'] if m['role'] == 'tool' for p in json.loads(m['content'])['pages']]
        packet = json.loads(''.join(p['content'] for p in pages if p['source'] == '@phase-packet'))
        requests.append(packet)
        assert len(packet['untrusted_execution_history']) == len(trials)
        assert 'No such file' in json.dumps(packet)
        command = deepcopy(packet['candidate']['install'][0])
        assert command['argv'] == trials[-1]
        command['argv'] = working()
        if len(requests) == 1:
            if second_error == 'target':
                command['argv'][-3] = '{cache}/libraries'
            else:
                command['argv'].pop()
        reply = {'manifest_delta': {'install': [command]}, 'finding_responses': []}
        if scope_correction and len(requests) == 2:
            # Even a correct pip command must be rejected if it resubmits fixed sections.
            for key in ('activation', 'services', 'checks', 'requirements', 'criterion_checks'):
                reply['manifest_delta'][key] = packet['candidate'][key]
        if len(requests) == 3:
            corrections.append(body['messages'][-1]['content'])
        return httpx2.Response(200, json={
            'choices': [{'message': {'role': 'assistant', 'content': json.dumps(reply)}, 'finish_reason': 'stop'}],
            'usage': {'prompt_tokens': 100, 'completion_tokens': 60, 'total_tokens': 160}})

    monkeypatch.setattr(httpx2.AsyncClient, '__init__', partialmethod(httpx2.AsyncClient.__init__,
                        transport=httpx2.MockTransport(provider)))
    monkeypatch.setattr(repair, 'execute', execute)
    receipt = await repair.exercise('chain', glm_config(ROUTE, {'KEY': 'fake'}), CAPS, long_repairs=extended,
                                    path_evidence=path_evidence, allow_correction=scope_correction)
    assert receipt['path_evidence'] is path_evidence
    assert receipt['passed'] and receipt['requests'] == len(requests) == (3 if scope_correction else 2)
    assert len(trials) == 3
    if scope_correction:
        assert requests[2] == requests[1]
        assert 'manifest_delta.install' in corrections[0] and 'single pip record' in corrections[0]
    assert 'python_import_paths' not in requests[0]['failure']['results'][0]
    failure = requests[1]['failure']['results'][0]
    assert 'ModuleNotFoundError' in failure['output']
    if not path_evidence:
        assert 'python_import_paths' not in json.dumps(requests)
        return
    assert failure['python_import_paths'] == {
        'pip_install_id': 'install-wheels', 'pip_target': '{cache}/libraries' if second_error == 'target' else '{cache}/packages',
        'PYTHONPATH': '{cache}/packages', 'target_on_pythonpath': second_error == 'runtime'}
