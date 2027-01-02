"""Isolated bootstrap stages never require a repository deployment or paid credentials."""
from __future__ import annotations

import json
from functools import partialmethod
from pathlib import Path

import pytest
from scripts import bootstrap_stages as stages
from scripts.bootstrap_fixtures import FIXTURES, ORCHARD


def test_offline_selection_is_strict_and_every_suite_exists(monkeypatch):
    monkeypatch.setenv('OPENAI_API_KEY', 'must-be-ignored')
    for name in stages.SUITES:
        targets = stages.select(name)
        assert targets and all(Path(t.split('::')[0]).is_file() for t in targets)
        assert all(t.startswith('tests/unit/') for t in targets)
    assert 'tests/unit/test_353_repair_trial.py' in stages.select('trial')
    assert set(stages.select('combined')) == set().union(*(stages.select(s) for s in ('install', 'activation', 'services')))
    assert 'tests/unit/test_376_bootstrap_dependency_repair.py' in stages.select('dependency-repair')
    assert len(stages.select('all')) == len(set(stages.select('all')))
    for invalid in ('glm', '--collect-only', '../', '', 'unknown'):
        with pytest.raises(ValueError):
            stages.select(invalid)


ROUTE = {'model': 'local/glm-fixture', 'base_url': 'https://models.invalid/v1',
         'api_key_env': 'FIXTURE_KEY', 'validated': True}


@pytest.mark.parametrize('override', [
    {'model': 'unrelated'}, {'model': 'local/non-glm-1'}, {'base_url': ''}, {'validated': False},
    {'base_url': 'http://models.invalid'}, {'base_url': 'https://secret@models.invalid/v1'},
    {'model': 'glm-5,paid'}, {'api_key_env': 'OTHER_KEY'},
])
def test_glm_refuses_implicit_or_different_routes(override):
    from scripts.bootstrap_glm import glm_config
    with pytest.raises(ValueError):
        glm_config({**ROUTE, **override}, {'OPENAI_API_KEY': 'unused', 'FIXTURE_KEY': 'fixture'})


@pytest.mark.parametrize('mode', ['json_object', 'json_schema', 'tool_call'])
def test_native_validation_honours_explicit_answer_encoding(mode):
    from scripts.validate_environment_repositories import Profile, native_conducting

    from coordinare.services.agent_runtime.configuration import resolve_conducting

    profile = Profile(model=ROUTE['model'], base_url=ROUTE['base_url'], api_key_env='FIXTURE_KEY',
                      structured_transport=mode)
    config = resolve_conducting(native_conducting(profile), environ={'FIXTURE_KEY': 'fixture'})
    assert config.structured_transport == mode


def fixture_answers(repo=ORCHARD):
    check = repo.availability_check
    check_id = check['id']

    base = {'sources': [repo.source], 'rationale': 'The guide describes this local workflow.',
            'findings': [], 'decisions': [], 'verdict': 'accept'}
    part = {'checks': [dict(check, argv=list(repo.verify))], 'criterion_checks': {'stack': [check_id]}}
    return {
        'scope': {'scope': {'criteria': [{k: v for k, v in repo.criterion.items() if k != 'id'}]},
                  'finding_responses': []},
        'scope-review': {'scope_assessment': base},
        'probe': {'probe': {'commands': [check], 'citations': {check_id: [repo.source]},
                            'questions': {check_id: 'Is the tool available?'}}},
        'author': {'manifest': dict(part, activation={}, services=[], requirements=[], install=[],
                                    empty_reason='The tool is bundled.'), 'finding_responses': []},
        'checks': {'shard_checks': part},
        'review': {'assessment': {**base, 'verdict': 'revise', 'capability_unavailable': False,
            'findings': [{'category': 'coverage', 'issue': 'The version query omits the workflow.',
                          'sources': [repo.source], 'affected_ids': [check_id]}]}},
        'repair': {'manifest_delta': part, 'finding_responses': []},
    }


@pytest.mark.parametrize('ids', [['stack'], ['check-worker', 'stack'], ['worker'], ['check-worker', 'other']])
def test_isolated_review_requires_the_worker_and_only_manifest_references(ids):
    from scripts.bootstrap_glm import matches

    answer = fixture_answers()['review']
    answer['assessment']['findings'][0]['affected_ids'] = ids
    assert not matches('review', answer)


def test_isolated_repair_rejects_a_correct_command_that_changes_unrelated_fields():
    from scripts.bootstrap_glm import matches

    answer = fixture_answers()['repair']
    answer['manifest_delta']['checks'][0]['timeout_seconds'] = 12
    assert not matches('repair', answer)


def test_probe_command_must_be_documented_in_the_fictional_guide():
    from scripts.bootstrap_glm import matches

    assert ' '.join(ORCHARD.version) in ORCHARD.guide
    answer = fixture_answers()['probe']
    command = answer['probe']['commands'][0]
    answer['probe']['commands'][0] = dict(command, argv=['./orchard', 'version'])
    assert not matches('probe', answer)


def test_glm_fixture_selection_is_explicit_and_never_reads_a_supplied_project(monkeypatch, capsys):
    from scripts.bootstrap_glm import main

    monkeypatch.setenv('STAGE', 'workflow')
    monkeypatch.setenv('GLM_FIXTURE', '../README.md')
    monkeypatch.delenv('BOOTSTRAP_GLM_ROUTE', raising=False)
    assert main() == 2
    assert 'GLM_FIXTURE' in capsys.readouterr().err


@pytest.mark.parametrize('name', ['orchard', 'reed', 'kiln', 'lantern'])
def test_isolated_check_must_cover_its_own_repository_with_the_exact_argument_list(name):
    import shlex

    from scripts.bootstrap_glm import matches

    repo = FIXTURES[name]
    assert shlex.join(repo.verify) in repo.guide
    assert shlex.join(repo.version) in repo.guide
    for argv in [repo.version, repo.defect, *[other.verify for other in FIXTURES.values() if other != repo]]:
        draft = fixture_answers(repo)['checks']
        draft['shard_checks']['checks'][0]['argv'] = list(argv)
        assert not matches('checks', draft, repo=repo)
    draft['shard_checks']['checks'][0]['argv'] = list(repo.verify)
    assert matches('checks', draft, repo=repo)
    draft['shard_checks']['criterion_checks']['stack'].append('missing-id')
    assert not matches('checks', draft, repo=repo)


@pytest.mark.parametrize('stage', ['workflow', 'review', 'checks', 'repair'])
def test_glm_cli_passes_selected_fixture_to_the_requested_mode(monkeypatch, tmp_path, stage):
    from scripts import bootstrap_glm as runner

    route = tmp_path / 'route.json'
    route.write_text(json.dumps(ROUTE))
    monkeypatch.setenv('STAGE', stage)
    monkeypatch.setenv('GLM_FIXTURE', 'lantern')
    monkeypatch.setenv('GLM_LONG_REVIEWS', '1')
    monkeypatch.setenv('GLM_LONG_REPAIRS', '1')
    monkeypatch.setenv('BOOTSTRAP_GLM_ROUTE', str(route))
    monkeypatch.setenv('FIXTURE_KEY', 'fixture')
    invoked = []

    async def record(*args, repo, **kwargs):
        invoked.append((repo, kwargs['long_reviews'], kwargs['long_repairs']))
        return 1

    monkeypatch.setattr(runner, 'run_workflow' if stage == 'workflow' else 'run_stage', record)
    assert runner.main() == 0
    assert invoked == [(FIXTURES['lantern'], True, True)]


@pytest.mark.parametrize('option', ['GLM_LONG_REVIEWS', 'GLM_LONG_REPAIRS'])
def test_glm_rejects_unknown_deadline_before_loading_a_route(monkeypatch, capsys, option):
    from scripts import bootstrap_glm as runner

    monkeypatch.setenv('STAGE', 'review')
    monkeypatch.setenv(option, 'unbounded')
    monkeypatch.delenv('BOOTSTRAP_GLM_ROUTE', raising=False)
    assert runner.main() == 2
    assert option in capsys.readouterr().err


@pytest.mark.asyncio
@pytest.mark.parametrize('timeout', [False, True])
async def test_glm_request_timing_distinguishes_timeout_from_received_reply(monkeypatch, capsys, timeout):
    import httpx2
    from scripts.bootstrap_glm import glm_config, run_stage

    posts = []

    def provider(request):
        if request.method == 'GET':
            return httpx2.Response(200, json={'data': [{'model_name': ROUTE['model'],
                                                       'model_info': {'max_input_tokens': 100000}}]})
        posts.append(request.extensions['timeout']['read'])
        if timeout:
            raise httpx2.ReadTimeout('private response detail', request=request)
        return httpx2.Response(200, json={
            'choices': [{'message': {'role': 'assistant', 'content': json.dumps(fixture_answers()['review'])},
                         'finish_reason': 'stop'}],
            'usage': {'prompt_tokens': 100, 'completion_tokens': 60, 'total_tokens': 160}})

    monkeypatch.setattr(httpx2.AsyncClient, '__init__', partialmethod(httpx2.AsyncClient.__init__,
                        transport=httpx2.MockTransport(provider)))
    config = glm_config(ROUTE, {'FIXTURE_KEY': 'private credential'})
    if timeout:
        with pytest.raises(ValueError, match='provider_request_failed') as exc:
            await run_stage('review', config, long_reviews=True)
        assert 'private' not in str(exc.value)
    else:
        assert await run_stage('review', config, long_reviews=True) == 1
    assert posts == [300]
    output = capsys.readouterr().out
    assert 'GLM review request 1 took ' in output
    assert ('read timeout' if timeout else '100 input, 60 output tokens') in output
    assert 'private' not in output and ORCHARD.guide not in output


@pytest.mark.asyncio
@pytest.mark.parametrize(('stage', 'reviews', 'repairs', 'correction', 'seconds', 'limit'), [
    ('review', False, False, False, 120, 150), ('review', False, True, True, 120, 150),
    ('review', True, False, False, 300, 330), ('review', True, True, True, 300, 630),
    ('scope-review', True, True, True, 120, 150), ('repair', True, False, True, 120, 150),
    ('repair', False, True, False, 300, 330), ('repair', True, True, True, 300, 630),
    ('checks', True, True, True, 120, 150),
])
async def test_glm_phase_deadlines(monkeypatch, stage, reviews, repairs, correction, seconds, limit):
    from types import SimpleNamespace

    from scripts import bootstrap_glm as runner

    async def capture(request):
        assert request.runtime._config.request_timeout == seconds
        assert request.budget.timeout_seconds == request.phase_timeout_seconds == limit
        assert request.budget.max_calls == request.max_model_calls == 1 + int(correction)
        assert request.budget.max_schema_repairs == int(correction)
        return SimpleNamespace(value=True)

    monkeypatch.setattr(runner, 'run_environment_phase', capture)
    config = runner.glm_config(ROUTE, {'FIXTURE_KEY': 'fixture'})
    if correction:
        await runner._request(stage, config, {'task': 'review', 'findings': []}, lambda *_: True,
                              repo=ORCHARD, allow_correction=True, long_reviews=reviews, long_repairs=repairs)
    else:
        await runner.run_stage(stage, config, long_reviews=reviews, long_repairs=repairs)
    assert config.request_timeout == 120


def check_review_examples(system, *, has_findings):
    """Examples sent to a model must themselves fit the wire types for this review."""
    from coordinare_service_inference.environment.models import CoverageAssessmentProposal

    if has_findings:
        assert 'only top-level key' in system
        assert 'eligible_commands' in system and 'version check' in system
        assert 'command_id, excerpt and demonstrates' in system
        assert 'distinct' in system
        example, = [json.loads(line) for line in system.splitlines() if line.startswith('{"assessment":{')]
        assert set(example) == {'assessment'}
        approved = CoverageAssessmentProposal.model_validate(example['assessment'])
        assert approved.verdict == 'accept' and not approved.findings
        assert approved.decisions[0].status == 'resolved'
        assert set(approved.outcome_evidence) == {'criterion-id'}
        assert [obs.command_id for obs in approved.outcome_evidence['criterion-id']] == ['check-export'] * 2
        assert 'root_fixes' not in example['assessment'] and approved.root_fixes == {}
        return
    samples = [json.loads(line) for line in system.splitlines()
               if line.startswith(('{"findings":', '{"decisions":', '{"outcome_evidence":'))]
    assert len(samples) == 3
    finding, decisions, evidence = samples
    assert 'Read the actual candidate argv' in system
    assert 'If no eligible command proves the outcome, revise' in system
    assert 'Keep criterion IDs and finding IDs out of affected_ids' in system
    assert 'permitted_manifest_ids' in system
    draft = fixture_answers()['review']['assessment']
    rejected = CoverageAssessmentProposal.model_validate({**draft, **finding})
    assert rejected.findings[0].affected_ids
    accepted = CoverageAssessmentProposal.model_validate(
        {**draft, 'verdict': 'accept', 'findings': [], **decisions, **evidence})
    assert not accepted.decisions
    assert set(rejected.findings[0].affected_ids).isdisjoint(accepted.outcome_evidence)
    observations, = accepted.outcome_evidence.values()
    assert len(observations) == 2 and observations[0].demonstrates != observations[1].demonstrates
    assert 'root_fixes' not in evidence and accepted.root_fixes == {}


@pytest.mark.parametrize('ids', [['F0007'], ['F0004', 'F0032']])
def test_final_review_example_matches_active_schema_and_assigned_decisions(ids):
    from nare.schema import validate

    from coordinare.services.agent_runtime.nare_runtime import _native_schema
    from coordinare.services.environment_agent import _assessment_examples
    from coordinare.services.environment_response_schema import final_response_schema

    schema = final_response_schema('assessment', review_decision_ids=ids)
    system = _assessment_examples(schema)
    check_review_examples(system, has_findings=True)
    example, = [json.loads(line) for line in system.splitlines() if line.startswith('{"assessment":{')]
    assert not validate(example, _native_schema(schema))
    assert [item['finding_id'] for item in example['assessment']['decisions']] == ids


def test_final_review_examples_keep_large_ledgers_bounded_and_untrusted_ids_out_of_instructions():
    from coordinare.services.environment_agent import _assessment_examples
    from coordinare.services.environment_response_schema import final_response_schema

    for ids in [['private-finding-text'], [f'F{i:04d}' for i in range(1, 21)]]:
        schema = final_response_schema('assessment', review_decision_ids=ids)
        system = _assessment_examples(schema)
        assert 'private-finding-text' not in system and 'F0020' not in system
        assert 'each assigned finding_id' in system


def check_scope_example(system):
    from coordinare_service_inference.environment.scope import ScopeEnvelope

    example, = [json.loads(line) for line in system.splitlines()
                if line.startswith('{"finding_responses":[],"scope":')]
    parsed = ScopeEnvelope.model_validate(example)
    criterion, = parsed.scope.criteria
    assert criterion.runtime_needs and criterion.usability and criterion.sources
    assert not parsed.finding_responses
    assert all(repo.source not in criterion.sources for repo in FIXTURES.values())
    assert 'affected_ids' not in json.dumps(example)
    assert 'Write "finding_responses" first' in system


def test_scope_example_keeps_assigned_responses_outside_the_complete_criterion():
    from coordinare_service_inference.environment.scope import ScopeEnvelope

    from coordinare.services.environment_agent import _scope_example

    example, = [line for line in _scope_example(assigned=True).splitlines() if line.startswith('{')]
    parsed = ScopeEnvelope.model_validate_json(example)
    response, = parsed.finding_responses
    assert response.finding_id and response.sources
    assert parsed.scope.criteria[0].runtime_needs


@pytest.mark.asyncio
@pytest.mark.parametrize('repo', FIXTURES.values(), ids=lambda repo: repo.name)
@pytest.mark.parametrize('stage', ['scope', 'scope-review', 'probe', 'author', 'checks', 'review', 'repair',
                                   'malformed', 'open-object', 'two-documents', 'duplicate-key', 'packet-citation'])
async def test_isolated_stage_uses_one_native_request_and_no_executor(monkeypatch, stage, repo):
    import httpx2
    from scripts.bootstrap_glm import STAGES, glm_config, run_stage

    answers = fixture_answers(repo)
    assert answers.keys() == STAGES.keys()
    seen = []

    def provider(request):
        if request.method == 'GET':
            return httpx2.Response(200, json={'data': [{'model_name': ROUTE['model'],
                                                       'model_info': {'max_input_tokens': 100000}}]})
        assert str(request.url) == 'https://models.invalid/v1/chat/completions'
        data = json.loads(request.content)
        seen.append(data)
        assert repo.source in json.dumps(data['messages'])
        assert sum('Your final answer must be a JSON document' in str(m) for m in data['messages']) == 1
        assert not {'trial', 'probe', 'run_command'} & {t['function']['name'] for t in data.get('tools', [])}
        if stage == 'open-object':
            # The model stopped inside the envelope. Without the comma only a closer is missing, which nare has settled
            # itself since 2026.12.24 (nare issue 428).
            text = json.dumps(answers['review'])[:-1] + ','
        elif stage == 'two-documents':
            text = json.dumps(answers['review']) + '\n\n' + json.dumps(answers['review'])
        elif stage == 'duplicate-key':
            text = json.dumps(answers['review']).replace('"verdict":', '"verdict": "accept", "verdict":')
        elif stage == 'packet-citation':
            result = answers['review']
            result['assessment']['sources'].append('@phase-packet')
            text = json.dumps(result)
        elif stage == 'malformed':
            result = answers['review']
            del result['assessment']['capability_unavailable']
            text = json.dumps(result)
        else:
            text = json.dumps(answers[stage])
        return httpx2.Response(200, json={
            'choices': [{'message': {'role': 'assistant', 'content': text}, 'finish_reason': 'stop'}],
            'usage': {'prompt_tokens': 100, 'completion_tokens': 60, 'total_tokens': 160}})

    monkeypatch.setattr(httpx2.AsyncClient, '__init__', partialmethod(httpx2.AsyncClient.__init__,
                        transport=httpx2.MockTransport(provider)))
    config = glm_config(ROUTE, {'FIXTURE_KEY': 'fixture'})
    invalid = {'malformed': 'capability_unavailable', 'open-object': 'unclosed JSON object',
               'two-documents': 'multiple JSON documents', 'duplicate-key': 'duplicate JSON key',
               'packet-citation': 'review_citations_invalid'}
    if reason := invalid.get(stage):
        with pytest.raises(ValueError, match=reason):
            await run_stage('review', config, repo=repo)
    else:
        assert await run_stage(stage, config, repo=repo) == 1
    body, = seen
    assert body['model'] == 'local/glm-fixture'
    assert body['reasoning_effort'] == ('medium' if stage == 'repair' else 'low')
    assert body.get('response_format') == {'type': 'json_object'}
    assert not body.get('tools') and not body.get('tool_choice')
    if stage in {'review', 'scope-review', 'packet-citation'}:
        assert 'never cite @phase-packet' in body['messages'][0]['content']
        assert f'available repository paths are ["{repo.source}"]' in body['messages'][1]['content']
    if stage in STAGES:
        system = body['messages'][0]['content']
        envelope = STAGES[stage][1]
        if stage == 'scope-review':
            assert 'Only include these fields inside "scope_assessment"' in system
            assert 'verdict, rationale, sources, findings, decisions' in system
            assert 'source_gap' in system and '"findings":[]' in system
        if stage == 'scope':
            check_scope_example(system)
            assert 'Close it before' not in system
        elif 'finding_responses' in answers[stage]:
            shape = json.dumps({envelope: {}, 'finding_responses': []}, separators=(',', ':'))
            assert shape in system
            assert 'no assigned findings' in system
        else:
            assert '"finding_responses":[]' not in system
    delivered = [json.loads(m['content']) for m in body['messages'] if m['role'] == 'tool']
    assert delivered[-1]['unread_count'] == 0
    assert repo.guide in [page['content'] for batch in delivered for page in batch['pages']]
    if stage in {'review', 'repair'}:
        packet = json.loads(''.join(page['content'] for batch in delivered for page in batch['pages']
                                    if page['source'] == '@phase-packet'))
        check_id = repo.availability_check['id']
        assert packet['permitted_manifest_ids'] == sorted([check_id, repo.requirement])
        assert 'permitted_manifest_ids' in system
        if stage == 'review':
            assert packet['approval_requirements']['eligible_commands']['stack'] == [
                {'positions': [1, 2], 'command_ids': [check_id]}]


@pytest.mark.asyncio
@pytest.mark.parametrize(('stage', 'fault', 'reason'), [
    ('scope', 'nested', 'missing finding_responses'),
    ('scope', 'extra', 'unexpected_property at scope.finding_responses'),
    ('repair', 'no-sources', 'missing sources'),
    ('scope', 'invented', 'finding_response_ids_invalid'),
    ('author', 'invented', 'finding_response_ids_invalid'),
    ('repair', 'invented', 'finding_response_ids_invalid'),
])
async def test_isolated_author_must_return_an_empty_top_level_response_list(monkeypatch, stage, fault, reason):
    import httpx2
    from scripts.bootstrap_glm import glm_config, run_stage

    answer = fixture_answers()[stage]
    if fault == 'nested':
        answer['scope']['finding_responses'] = answer.pop('finding_responses')
    elif fault == 'extra':
        answer['scope']['finding_responses'] = []
    else:
        response = {'finding_id': 'F0001', 'rationale': 'Fixed worker coverage.', 'affected_ids': []}
        if fault != 'no-sources':
            response['sources'] = [ORCHARD.source]
        answer['finding_responses'].append(response)
    sent = []

    def provider(request):
        if request.method == 'GET':
            return httpx2.Response(200, json={'data': [{'model_name': ROUTE['model'],
                                                       'model_info': {'max_input_tokens': 100000}}]})
        sent.append(request.method)
        return httpx2.Response(200, json={
            'choices': [{'message': {'role': 'assistant', 'content': json.dumps(answer)}, 'finish_reason': 'stop'}],
            'usage': {'prompt_tokens': 100, 'completion_tokens': 60, 'total_tokens': 160}})

    monkeypatch.setattr(httpx2.AsyncClient, '__init__', partialmethod(httpx2.AsyncClient.__init__,
                        transport=httpx2.MockTransport(provider)))
    config = glm_config(ROUTE, {'FIXTURE_KEY': 'fixture'})
    with pytest.raises(ValueError, match=reason):
        await run_stage(stage, config)
    assert sent == ['POST']


def test_connected_probe_diagnostics_distinguish_failures_without_revealing_the_answer():
    from copy import deepcopy

    from scripts.bootstrap_glm import _probe_diagnostics

    def diagnose(answer):
        before = deepcopy(answer)
        issues = _probe_diagnostics(answer, repo=ORCHARD)
        assert answer == before
        assert 'private-' not in repr(issues) and '--version' not in repr(issues)
        return [(issue.code, issue.location) for issue in issues]

    for answer in (None, False, {}, {'probe': ['unexpected']}, {'probe': {'commands': True}},
                   {'probe': {'commands': [{'id': [], 'argv': None}], 'citations': [{}]}}):
        assert not diagnose(answer)
    valid = fixture_answers()['probe']
    assert not diagnose(valid)
    probe = valid['probe']
    check = probe['commands'][0]
    assert diagnose({'probe': dict(probe, commands=[])}) == [('probe_command_count', ('probe', 'commands'))]
    assert diagnose({'probe': dict(probe, commands=[dict(check, argv=['private-argument'])])}) == [
        ('probe_version_argv', ('probe', 'commands', 0, 'argv'))]
    for citations in ({}, {'private-id': [ORCHARD.source]}, {check['id']: ['private-path']},
                      {check['id']: [ORCHARD.source, ORCHARD.source]}):
        assert diagnose({'probe': dict(probe, citations=citations)}) == [('probe_citations', ('probe', 'citations'))]
    many = {'probe': dict(probe, commands=[dict(check, argv=['private-arg'])] * 1000)}
    assert 2 <= len(diagnose(many)) <= 8


def test_connected_manifest_diagnostics_are_bounded_and_safe_on_partial_records():
    from copy import deepcopy

    from scripts.bootstrap_glm import _global_diagnostics

    from coordinare.services.environment_response_diagnostics import diagnostic_details

    for answer in (None, [], {'manifest': 4}, {'manifest': {'requirements': True, 'checks': 'invalid'}}):
        assert not _global_diagnostics(answer)
    manifest = {'requirements': [{'id': 'tool', 'checks': ['version']}, {'id': []}, None],
                'checks': [{'id': 'version'}], 'criterion_checks': {'tool': ['version']},
                'services': [None, {'id': 'service', 'start': [], 'health': {'id': 'health'}}]}
    assert not _global_diagnostics({'manifest': manifest})
    manifest['install'] = [{'id': 'health'}]
    manifest['requirements'].extend({'id': f'private-{i}'} for i in range(12) for _ in range(2))
    before = deepcopy(manifest)
    issues = _global_diagnostics({'manifest': manifest})
    assert manifest == before
    assert len(issues) == 8 and all(issue.code == 'record_id_collision' for issue in issues)
    assert 'private-' not in repr(issues)
    assert ['manifest.install.0.id', 'manifest.services.1.health.id'] in [
        diagnostic_details(issue.message)['shared_by'] for issue in _global_diagnostics(
            {'manifest': {'install': manifest['install'], 'services': manifest['services']}})]


@pytest.mark.asyncio
@pytest.mark.parametrize(('repo', 'fault', 'expected_calls'), [
    *(pytest.param(repo, 'none', 8, id=repo.name) for repo in FIXTURES.values()),
    pytest.param(ORCHARD, 'probe-all', 9, id='probe-count-argv-citation-and-schema-together'),
    pytest.param(ORCHARD, 'probe-repeat', 4, id='probe-stop-before-binding-bad-results'),
    pytest.param(FIXTURES['reed'], 'guide-evidence', 9, id='reed-guide-operation-missing-from-candidate'),
    pytest.param(FIXTURES['reed'], 'criterion-reference', 9, id='reed-criterion-in-affected-ids'),
    pytest.param(FIXTURES['reed'], 'manifest-count', 9, id='reed-two-checks-with-invalid-env'),
    pytest.param(FIXTURES['reed'], 'manifest-collision', 9, id='reed-shared-requirement-check-id'),
    pytest.param(FIXTURES['reed'], 'manifest-both', 9, id='reed-correct-three-errors-together'),
    pytest.param(FIXTURES['reed'], 'manifest-repeat', 5, id='reed-stop-before-workflow-author'),
    pytest.param(FIXTURES['lantern'], 'quoted-phrase', 9, id='lantern-extra-field-and-two-excerpt-errors'),
    *((ORCHARD, fault, calls) for fault, calls in [
        ('echoed-criteria', 2), ('workflow-as-probe', 3), ('wrong-mapping', 5), ('missed-fault', 6),
        ('missing-response', 7), ('changed-unrelated-check', 7), ('missing-proof', 8), ('open-finding', 8),
        ('correct-both', 9), ('invalid-id', 6), ('two-review-faults', 7),
        ('unrelated-response', 7), ('another-revision', 8), ('different-workflow-command', 7), ('extra-check', 7),
        ('accept-with-investigation', 2), ('global-workflow-check', 4), ('duplicated-version', 7),
        ('two-findings', 8), ('restore-timeout', 9), ('restore-response', 9),
        ('availability-only', 5), ('help-only', 5), ('other-command', 5), ('short-criterion', 9),
    ]),
])
async def test_glm_workflow_passes_real_outputs_and_stops_at_first_bad_handoff(
        monkeypatch, capsys, repo, fault, expected_calls):
    import httpx2
    from coordinare_service_inference.environment.scope import ScopeCriterionProposal, criterion_id
    from scripts.bootstrap_glm import glm_config, run_workflow

    replies = fixture_answers(repo)
    criterion = replies['scope']['scope']['criteria'][0]
    criterion['description'] = 'From the scope author. ' + repo.description
    key = criterion_id(ScopeCriterionProposal.model_validate(criterion))
    criteria = [dict(criterion, id=key)]
    version = {'id': 'bundle-ready', 'argv': list(repo.version), 'required': True}
    workflow_check = {'id': f'c00-{repo.requirement}-result', 'argv': list(repo.verify), 'required': True}
    multiple = fault in {'two-findings', 'restore-timeout', 'restore-response'}
    if multiple:
        workflow_check.update(id='c00-queue-receipt', timeout_seconds=47, env={'QUEUE_MODE': 'local'})
    finding = {'category': 'coverage', 'issue': 'The command skips the required outcome.', 'sources': [repo.source],
               'affected_ids': [workflow_check['id']]}
    response = {'finding_id': 'F0001', 'sources': [repo.source], 'rationale': 'Now verifies the outcome.',
                'affected_ids': [workflow_check['id']]}
    findings = [finding]
    responses = [response]
    if multiple:
        findings.append(dict(finding, category='execution_definition', issue='The command starts no worker.'))
        responses.append(dict(response, finding_id='F0002', rationale='The documented command starts a worker.'))
    ids = [reply['finding_id'] for reply in responses]
    packets = []
    author_correction = fault.startswith('manifest-')
    probe_correction = fault in {'probe-all', 'probe-repeat'}

    def answer(packet):
        packets.append(packet)
        step = len(packets) - int(author_correction and len(packets) > 4)
        step -= int(probe_correction and len(packets) > 3)
        if step == 1:
            assert 'only the "criteria" array' in packet['task']
            return replies['scope']
        assert packet['criteria'] == criteria
        if step == 2:
            if fault == 'echoed-criteria':
                replies['scope-review']['scope_assessment']['criteria'] = criteria
            if fault == 'accept-with-investigation':
                replies['scope-review']['scope_assessment']['findings'] = [
                    dict(finding, affected_ids=[key], gap_kind='unread_source',
                         inspection_requests=[{'operation': 'read_file', 'path': repo.source}])]
            return replies['scope-review']
        if step == 3:
            if probe_correction and (len(packets) == 3 or fault == 'probe-repeat'):
                probe = replies['probe']['probe']
                check = dict(probe['commands'][0], argv=['./private-program', 'private-flag'])
                if fault == 'probe-repeat':
                    return {'probe': dict(probe, commands=[check])}
                return {'probe': dict(probe, commands=[check, dict(check, id='private-id')],
                                      questions=[], citations={check['id']: ['private-source']})}
            if fault == 'workflow-as-probe':
                replies['probe']['probe']['commands'][0] = dict(replies['probe']['probe']['commands'][0], argv=list(repo.verify))
            return replies['probe']
        if step == 4:
            report = packet['simulated_probe']
            assert report['results'][0]['id'] == report['plan']['request']['commands'][0]['id'] == repo.availability_check['id']
            bundle_checks = [version, dict(workflow_check, id='global-job')] if fault == 'global-workflow-check' else [version]
            requirement_id = 'tool'
            if author_correction and (len(packets) == 4 or fault == 'manifest-repeat'):
                if fault != 'manifest-count':
                    requirement_id = version['id']
                if fault in {'manifest-count', 'manifest-both'}:
                    bundle_checks = [dict(version, env=[]), dict(version, id='private-second-id', env=[])]
            return {'manifest': {'checks': bundle_checks, 'requirements': [
                {'id': requirement_id, 'source': repo.source, 'description': 'Bundled CLI', 'checks': [version['id']]}],
                'activation': {}, 'services': [], 'install': [], 'criterion_checks': {}, 'empty_reason': None},
                'finding_responses': []}
        if step == 5:
            assert packet['global_part']['checks'][0]['id'] == version['id']
            assert packet['global_part']['diagnostic_check_ids'] == [version['id']]
            assert packet['check_id_prefix'] == 'c00-'
            mapped = 'stack' if fault == 'wrong-mapping' else key
            if fault in {'availability-only', 'help-only', 'other-command'}:
                argv = {'availability-only': version['argv'], 'help-only': list(repo.defect),
                        'other-command': ['./orchard', 'private-invented-argument']}[fault]
                return {'shard_checks': {'checks': [dict(workflow_check, argv=argv)], 'criterion_checks': {key: [workflow_check['id']]}}}
            return {'shard_checks': {'checks': [workflow_check], 'criterion_checks': {mapped: [workflow_check['id']]}}}
        candidate = packet['candidate']
        assert packet['permitted_manifest_ids'] == sorted([workflow_check['id'], version['id'], 'tool'])
        if 'approval_requirements' in packet:
            # The global version check is mapped to no criterion, so it may evidence the runtime need but not usability.
            assert packet['approval_requirements']['eligible_commands'] == {
                key: [{'positions': [1], 'command_ids': [workflow_check['id']]},
                      {'positions': [2], 'command_ids': sorted([version['id'], workflow_check['id']])}]}
        assert candidate['criterion_checks'] == {key: [workflow_check['id']]}
        assert candidate['checks'][0]['argv'] == version['argv']
        assert candidate['checks'][1]['id'] == workflow_check['id']
        assert candidate['checks'][1]['argv'] == (list(repo.verify) if 'required_decision_ids' in packet else list(repo.defect))
        assessment = replies['review']['assessment']
        if step == 6 or (step == 7 and fault in {'two-review-faults', 'guide-evidence', 'criterion-reference'}):
            assert not packet['findings']
            if step == 6 and fault == 'guide-evidence':
                proof = [{'command_id': workflow_check['id'], 'excerpt': ' '.join(repo.verify[1:]),
                          'demonstrates': outcome} for outcome in [criterion['usability'], *criterion['runtime_needs']]]
                return {'assessment': dict(assessment, verdict='accept', findings=[], outcome_evidence={key: proof})}
            if step == 6 and fault == 'criterion-reference':
                bad = dict(finding, affected_ids=[workflow_check['id'], key])
                return {'assessment': dict(assessment, findings=[bad])}
            if fault == 'two-review-faults' and step == 6:
                bad = dict(finding, affected_ids=['private-model-text'])
                return {'assessment': dict(assessment, findings=[bad], root_fixes=[])}
            if fault in {'invalid-id', 'two-review-faults'}:
                bad = dict(finding, affected_ids=['private-model-text'])
                return {'assessment': dict(assessment, findings=[bad])}
            if fault == 'missed-fault':
                return {'assessment': dict(assessment, verdict='accept', findings=[])}
            return {'assessment': dict(assessment, findings=findings)}
        assert packet['findings'] == [dict(item, finding_id=key) for item, key in zip(findings, ids, strict=True)]
        if 'required_decision_ids' not in packet:
            assert packet['required_finding_ids'] == ids
            assert packet['repair_target'] == {'check_id': workflow_check['id'], 'field': 'argv'}
            assert list(repo.verify) not in [item['argv'] for item in candidate['checks']]
            delta = [workflow_check]
            if step == 7 and fault == 'restore-timeout':
                delta = [dict(workflow_check, timeout_seconds=180)]
            if step == 7 and fault == 'restore-response':
                return {'manifest_delta': {'checks': delta},
                        'finding_responses': [response, dict(responses[1], affected_ids=[version['id']])]}
            if fault == 'changed-unrelated-check':
                delta.append(dict(version, required=False))
            if fault == 'extra-check':
                delta.append(version)
            if fault == 'unrelated-response':
                return {'manifest_delta': {'checks': delta},
                        'finding_responses': [dict(response, affected_ids=[version['id']])]}
            if fault == 'different-workflow-command':
                delta = [dict(workflow_check, argv=list(repo.defect))]
            if fault == 'duplicated-version':
                delta = [dict(workflow_check, argv=version['argv'])]
            return {'manifest_delta': {'checks': delta},
                    'finding_responses': [] if fault == 'missing-response' else responses}
        assert step == 8 or (step == 9 and fault in {'correct-both', 'quoted-phrase', 'restore-timeout',
                                                     'restore-response', 'guide-evidence', 'criterion-reference',
                                                     'short-criterion'})
        assert packet['finding_responses'] == responses
        assert packet['required_decision_ids'] == ids
        assert packet['approval_requirements']['observation_counts'] == {key: 2}
        decision = {'finding_id': 'F0001', 'status': 'open' if fault == 'open-finding' else 'resolved',
                    'rationale': 'The command verifies the outcome.', 'sources': [repo.source]}
        if fault == 'another-revision':
            return {'assessment': dict(assessment, decisions=[decision],
                                       findings=[dict(finding, issue='A private new concern.')])}
        proof = [{'command_id': workflow_check['id'], 'excerpt': ' '.join(repo.verify[1:]), 'demonstrates': outcome}
                 for outcome in [criterion['usability'], *criterion['runtime_needs']]]
        if fault == 'short-criterion' and step == 8:
            return {'assessment': dict(assessment, verdict='accept', findings=[], decisions=[decision],
                                       outcome_evidence={key[:7] + key[10:]: proof})}
        if fault in {'correct-both', 'quoted-phrase'} and step == 8:
            ruling = {'criterion_id': key, 'verdict': 'accept', 'rationale': 'Verified.', 'sources': [repo.source]}
            wrong = dict(proof[0], command_id=version['id'], excerpt='--version')
            observations = ([dict(item, excerpt="--query 'red fox'") for item in proof]
                            if fault == 'quoted-phrase' else [wrong])
            return {'assessment': dict(assessment, verdict='accept', findings=[], decisions=[decision],
                                       outcome_evidence={key: observations}, criterion_rulings=[ruling])}
        decisions = [dict(decision, finding_id=identifier) for identifier in ids]
        return {'assessment': dict(assessment, verdict='accept', findings=[], decisions=decisions,
                                   outcome_evidence={} if fault == 'missing-proof' else {key: proof})}

    def generation(request):
        assert str(request.url) == 'https://models.invalid/v1/chat/completions'
        extended = ((fault == 'correct-both' and len(packets) in {5, 6, 7, 8})
                    or (fault == 'restore-timeout' and len(packets) in {6, 7}))
        assert request.extensions['timeout']['read'] == (300 if extended else 120)
        body = json.loads(request.content)
        assert body['model'] == ROUTE['model'] and not body.get('tools')
        assert body['response_format'] == {'type': 'json_object'}
        pages = [p for m in body['messages'] if m['role'] == 'tool' for p in json.loads(m['content'])['pages']]
        assert {p['source'] for p in pages} == {repo.source, '@phase-packet'}
        assert repo.guide in [p['content'] for p in pages]
        assert all(other.guide not in str(pages) for other in FIXTURES.values() if other != repo)
        packet = json.loads(''.join(p['content'] for p in pages if p['source'] == '@phase-packet'))
        assert packet['source'] == repo.source
        system = body['messages'][0]['content']
        assert body['reasoning_effort'] == ('medium' if 'repair_target' in packet else 'low')
        assert packet['task'] in system
        assert criterion['description'] not in system
        if not packets:
            check_scope_example(system)
        if len(packets) == 2:
            assert 'Only include these fields inside "probe"' in system
            assert 'commands, citations, questions' in system
        if probe_correction and len(packets) == 3:
            assert packet == packets[-1] and 'simulated_probe' not in packet
            feedback = body['messages'][-1]['content']
            assert 'probe_version_argv' in feedback and 'probe.commands[0].argv' in feedback
            assert 'private-' not in feedback and '--version' not in feedback
            if fault == 'probe-all':
                assert 'probe_command_count' in feedback and 'probe_citations' in feedback
                assert 'probe.questions' in feedback and 'probe.commands[1].argv' in feedback
        if probe_correction and len(packets) == 4:
            assert packet['simulated_probe']['plan']['request']['commands'][0]['argv'] == list(repo.version)
            assert 'private-' not in str(packet)
        if author_correction and len(packets) == 4:
            assert packet == packets[-1] and 'simulated_probe' in packet
            feedback = json.dumps(body['messages'][-1])
            assert 'private-second-id' not in feedback and version['id'] not in feedback
            if fault != 'manifest-count':
                assert 'record_id_collision' in feedback
                assert 'requirements.0.id' in feedback and 'checks.0.id' in feedback
            if fault in {'manifest-count', 'manifest-both'}:
                assert 'expected_one_availability_check' in feedback
                assert 'checks[0].env' in feedback and 'checks[1].env' in feedback
        if 'global_part' in packet:
            from coordinare.services.environment_discovery_prompts import OUTCOME_CHECK_GUIDANCE
            assert OUTCOME_CHECK_GUIDANCE in system
            assert 'diagnostic_check_ids' in system
            assert '{"shard_checks":{"checks":' in system
            assert ' '.join(repo.verify) not in system and key not in system
        if fault == 'none' and len(packets) in {5, 7}:
            check_review_examples(system, has_findings=len(packets) == 7)
        if 'candidate' in packet:
            assert 'permitted_manifest_ids' in system
            assert workflow_check['id'] not in system and key not in system
        if 'approval_requirements' in packet:
            assert 'eligible_commands' in system
            assert 'Do not add shell quotes' in system
            assert 'Omit criterion_rulings unless required_criterion_ids' in system
            assert 'commands' not in packet['approval_requirements']
            if packet.get('required_decision_ids'):
                assert 'distinct' in system
        if len(packets) == 6 and fault == 'two-review-faults':
            feedback = json.dumps(body['messages'][-1])
            assert 'root_fixes' in feedback and 'permitted_manifest_ids' in feedback
            assert 'private-model-text' not in feedback
        if len(packets) == 6 and fault in {'guide-evidence', 'criterion-reference'}:
            feedback = json.dumps(body['messages'][-1])
            if fault == 'guide-evidence':
                assert 'review_excerpt_mismatch' in feedback and 'reconsider the verdict' in feedback
                assert 'revise' in feedback and 'affected_ids' in feedback
                assert ' '.join(repo.verify[1:]) not in feedback
            else:
                assert 'invalid_indices' in feedback and 'permitted_manifest_ids' in feedback
                assert 'criterion IDs' in feedback and key not in feedback
        if 'repair_target' in packet:
            assert 'This task has no assigned findings' not in body['messages'][0]['content']
            assert 'Answer each finding' in body['messages'][0]['content']
            assert '"finding_responses":[]' not in system
            assert 'required_finding_ids' in system
            assert ' '.join(repo.verify) not in system
            if len(packets) == 7 and fault in {'restore-timeout', 'restore-response'}:
                feedback = json.dumps(body['messages'][-1])
                assert ('timeout_seconds' if fault == 'restore-timeout' else 'affected_ids') in feedback
        if len(packets) == 8 and fault == 'short-criterion':
            feedback = body['messages'][-1]['content']
            assert 'review_unassigned_criterion' in feedback and 'Insert' in feedback
            assert key in feedback and key[:7] + key[10:] not in feedback
        if len(packets) == 8 and fault == 'correct-both':
            feedback = json.dumps(body['messages'][-1])
            assert 'unexpected property' in feedback and 'sources' in feedback
            assert 'review_outcome_count' in feedback and key in feedback
            assert 'expected 2' in feedback and 'received 1' in feedback
            assert 'review_ineligible_command' in feedback and workflow_check['id'] in feedback
            assert 'command_id, excerpt and demonstrates' in feedback
            assert 'outcome_evidence' in feedback and 'root_fixes' in feedback
        if len(packets) == 8 and fault == 'quoted-phrase':
            feedback = json.dumps(body['messages'][-1])
            assert 'unexpected property' in feedback and 'sources' in feedback
            assert 'review_excerpt_mismatch' in feedback and key in feedback
            assert 'shell quotes' in feedback and 'red fox' not in feedback
        text = json.dumps(answer(packet))
        return httpx2.Response(200, json={
            'choices': [{'message': {'role': 'assistant', 'content': text}, 'finish_reason': 'stop'}],
            'usage': {'prompt_tokens': 100, 'completion_tokens': 60, 'total_tokens': 160}})

    def provider(request):
        if request.method == 'GET':
            return httpx2.Response(200, json={'data': [{'model_name': ROUTE['model'],
                                                       'model_info': {'max_input_tokens': 100000}}]})
        try:
            return generation(request)
        except Exception as error:
            # A bad handoff must not pass as an expected model rejection.
            pytest.fail(str(error))

    monkeypatch.setattr(httpx2.AsyncClient, '__init__', partialmethod(httpx2.AsyncClient.__init__,
                        transport=httpx2.MockTransport(provider)))
    config = glm_config(ROUTE, {'FIXTURE_KEY': 'fixture'})
    if fault in {'none', 'correct-both', 'quoted-phrase', 'two-findings', 'restore-timeout', 'restore-response',
                 'guide-evidence', 'criterion-reference', 'manifest-count', 'manifest-collision', 'manifest-both',
                 'probe-all', 'short-criterion'}:
        assert await run_workflow(config, repo=repo, allow_correction=expected_calls == 9,
                                  long_reviews=fault == 'correct-both',
                                  long_repairs=fault in {'correct-both', 'restore-timeout'}) == expected_calls
        if probe_correction:
            log = capsys.readouterr().out
            assert 'GLM probe answer 1' in log and 'type at probe.questions' in log
            assert 'probe_citations at probe.citations' in log and 'probe_command_count at probe.commands' in log
            assert 'probe_version_argv at probe.commands.0.argv' in log and 'private-' not in log
        if author_correction:
            log = capsys.readouterr().out
            assert 'GLM author answer 1' in log and 'GLM checks answer' not in log
            if fault in {'manifest-count', 'manifest-both'}:
                assert 'type at manifest.checks.0.env' in log and 'type at manifest.checks.1.env' in log
                assert 'expected_one_availability_check at manifest.checks' in log
            if fault != 'manifest-count':
                assert 'record_id_collision at manifest.requirements.0.id' in log
            assert 'private-second-id' not in log and version['id'] not in log
        if fault == 'correct-both':
            log = capsys.readouterr().out
            assert 'final-review answer 1' in log
            assert 'review_outcome_count at assessment.outcome_evidence' in log
            assert f'review_ineligible_command at assessment.outcome_evidence.{key}.0.command_id' in log
            assert 'unexpected_property at assessment.criterion_rulings.0.sources' in log
        if fault == 'quoted-phrase':
            log = capsys.readouterr().out
            assert 'unexpected_property at assessment.criterion_rulings.0.sources' in log
            for index in range(2):
                assert f'review_excerpt_mismatch at assessment.outcome_evidence.{key}.{index}.excerpt' in log
            assert 'red fox' not in log
    elif fault == 'probe-repeat':
        with pytest.raises(ValueError, match='probe failed') as error:
            await run_workflow(config, repo=repo, allow_correction=True)
        assert str(error.value).count('probe_version_argv at probe.commands.0.argv') == 2
        assert all('simulated_probe' not in packet for packet in packets)
    elif fault == 'manifest-repeat':
        with pytest.raises(ValueError, match='author failed') as error:
            await run_workflow(config, repo=repo, allow_correction=True)
        assert str(error.value).count('record_id_collision at manifest.requirements.0.id') == 2
        assert all('global_part' not in packet for packet in packets)
    elif fault in {'availability-only', 'help-only', 'other-command'}:
        with pytest.raises(ValueError, match='checks failed') as error:
            await run_workflow(config, allow_correction=True)
        rule = {'availability-only': 'availability_only', 'help-only': 'injected_defect',
                'other-command': 'unexpected_command'}[fault]
        assert f'shard_checks.checks.0.argv ({rule})' in str(error.value)
        assert 'private-invented-argument' not in str(error.value)
    elif fault in {'invalid-id', 'two-review-faults'}:
        with pytest.raises(ValueError, match='review failed') as error:
            await run_workflow(config, allow_correction=fault == 'two-review-faults')
        detail = str(error.value)
        assert 'review_unknown_manifest_id at assessment.findings.0.affected_ids' in detail
        assert 'private-model-text' not in detail
        if fault == 'two-review-faults':
            assert 'answer 1' in detail and 'type at assessment.root_fixes' in detail
            assert detail.count('review_unknown_manifest_id') == 2
            assert 'answer 2' in detail
    elif fault in {'another-revision', 'extra-check', 'different-workflow-command', 'unrelated-response',
                   'accept-with-investigation', 'global-workflow-check', 'duplicated-version'}:
        with pytest.raises(ValueError) as error:
            await run_workflow(config)
        detail = str(error.value)
        assert {
            'duplicated-version': 'duplicate_command_content at manifest_delta.checks.0',
            'global-workflow-check': 'expected_one_availability_check at manifest.checks',
            'accept-with-investigation': 'review_verdict_conflict at scope_assessment.verdict',
            'another-revision': 'assessment.verdict (revise)',
            'extra-check': 'manifest_delta.checks (expected_one_check)',
            'different-workflow-command': 'manifest_delta.checks.0.argv (workflow_command_changed)',
            'unrelated-response': 'finding_responses.0.affected_ids (workflow_id_missing)',
        }[fault] in detail
        assert 'private new concern' not in detail
        if fault == 'another-revision':
            assert 'coverage' in detail and 'workflow_check' in detail
    else:
        with pytest.raises(ValueError, match={2: 'unexpected_property at scope_assessment.criteria',
                                              3: 'probe_version_argv at probe.commands.0.argv',
                                              5: 'checks', 6: 'review', 7: 'repair', 8: 'final-review'}[expected_calls]):
            await run_workflow(config)
    assert len(packets) == expected_calls


@pytest.mark.asyncio
async def test_answer_only_with_optional_evidence_refuses_before_any_request(tmp_path):
    from dataclasses import replace

    from coordinare.services.environment_agent import run_environment_phase
    from coordinare.services.environment_attempt import EnvironmentDiscoveryError
    from tests.unit.test_353_review_findings_flow import review
    from tests.unit.test_376_environment_review import ReviewerTransport, phase

    transport = ReviewerTransport(review())
    request = replace(phase(tmp_path, transport), answer_only=True, max_model_calls=2)
    with pytest.raises(EnvironmentDiscoveryError) as caught:
        await run_environment_phase(request)
    assert caught.value.code == 'agent_context_missing'
    assert request.budget.calls == transport.calls == 0


@pytest.mark.asyncio
@pytest.mark.parametrize('corrected', [True, False])
@pytest.mark.parametrize('phase', ['scope', 'scope-review'])
async def test_workflow_can_correct_one_rejected_answer_without_restarting_or_enabling_tools(
        monkeypatch, corrected, phase):
    import httpx2
    from scripts.bootstrap_glm import glm_config, run_workflow

    replies = fixture_answers()
    answers = [replies['scope'], replies['scope-review'], replies['probe']]
    index = 0 if phase == 'scope' else 1
    bad = (dict(replies['scope'], runtime_needs=['misplaced']) if phase == 'scope'
           else {'scope_assessment': dict(replies['scope-review']['scope_assessment'], criteria=[])})
    answers[index:index + 1] = [bad, replies[phase] if corrected else bad]
    requests = []

    def provider(request):
        if request.method == 'GET':
            return httpx2.Response(200, json={'data': [{'model_name': ROUTE['model'],
                                                       'model_info': {'max_input_tokens': 100000}}]})
        requests.append(json.loads(request.content))
        if len(requests) > len(answers):
            # Stop at the next phase's transport boundary. Transport retries remain disabled.
            return httpx2.Response(503, json={'error': 'fixture outage'})
        return httpx2.Response(200, json={
            'choices': [{'message': {'role': 'assistant', 'content': json.dumps(answers[len(requests)-1])},
                         'finish_reason': 'stop'}],
            'usage': {'prompt_tokens': 100, 'completion_tokens': 60, 'total_tokens': 160}})

    monkeypatch.setattr(httpx2.AsyncClient, '__init__', partialmethod(httpx2.AsyncClient.__init__,
                        transport=httpx2.MockTransport(provider)))
    config = glm_config(ROUTE, {'FIXTURE_KEY': 'fixture'})
    with pytest.raises(ValueError, match='author failed' if corrected else f'{phase} failed'):
        await run_workflow(config, allow_correction=True)
    assert len(requests) == (5 if corrected else index + 2)
    assert all(r['model'] == ROUTE['model'] and not r.get('tools') and not r.get('tool_choice')
               and r['response_format'] == {'type': 'json_object'} for r in requests)
    assert 'unexpected property' in json.dumps(requests[index + 1]['messages'])
    assert requests[index]['messages'][0] == requests[index + 1]['messages'][0]
    if corrected:
        assert 'unexpected property' not in json.dumps(requests[index + 2]['messages'])


@pytest.mark.asyncio
@pytest.mark.parametrize('fault', ['open-object', 'two-documents', 'open-verdict', 'duplicate-verdict'])
async def test_open_review_can_read_more_then_correct_a_malformed_reply(monkeypatch, tmp_path, fault):
    """Keep navigation while it is useful. Only the structural correction is an answer turn."""
    from dataclasses import replace

    import httpx2
    from scripts.validate_environment_repositories import Profile, native_conducting

    from coordinare.services.agent_runtime.configuration import resolve_conducting
    from coordinare.services.agent_runtime.nare_runtime import NareRuntime
    from coordinare.services.environment_agent import run_environment_phase
    from tests.unit.test_353_review_findings_flow import finding, review
    from tests.unit.test_376_environment_review import ReviewerTransport, phase

    bodies = []
    corrected = review(verdict='revise', findings=[finding()]) if fault.endswith('verdict') else review()
    answer = json.dumps(corrected)
    draft = json.dumps(review(), sort_keys=True)
    assert draft.endswith('"accept"}}')
    malformed = {
        # Nare 2026.12.24 settles a finished answer's missing final closers itself; a dangling comma is still refused.
        'open-object': answer[:-1] + ',',
        'two-documents': answer + '\n\n' + answer,
        'open-verdict': draft[:-3] + '}}',
        'duplicate-verdict': draft[:-2] + ', "verdict": "revise"}}',
    }[fault]

    def provider(request):
        if request.method == 'GET':
            return httpx2.Response(200, json={'data': [{'model_name': ROUTE['model'],
                                                       'model_info': {'max_input_tokens': 100000}}]})
        bodies.append(json.loads(request.content))
        text = malformed if len(bodies) == 1 else answer
        return httpx2.Response(200, json={
            'choices': [{'message': {'role': 'assistant', 'content': text}, 'finish_reason': 'stop'}],
            'usage': {'prompt_tokens': 100, 'completion_tokens': 60, 'total_tokens': 160}})

    monkeypatch.setattr(httpx2.AsyncClient, '__init__', partialmethod(httpx2.AsyncClient.__init__,
                        transport=httpx2.MockTransport(provider)))
    profile = Profile(model=ROUTE['model'], base_url=ROUTE['base_url'], api_key_env='FIXTURE_KEY',
                      structured_transport='json_object')
    config = resolve_conducting(native_conducting(profile), environ={'FIXTURE_KEY': 'fixture'})
    req = replace(phase(tmp_path, ReviewerTransport(review())), runtime=NareRuntime(config=config))
    result = await run_environment_phase(req)
    assert result.agent.status == 'accepted'
    assert result.value.verdict == corrected['assessment']['verdict']
    assert req.budget.calls == 2 and req.budget.reviewer_schema_repairs == 1
    first, correction = bodies
    assert 'reread_evidence' in {t['function']['name'] for t in first['tools']}
    assert 'response_format' not in first
    assert 'close both objects' in json.dumps(first['messages'])
    assert 'already delivered' in first['messages'][0]['content']
    assert 'using review_evidence' not in first['messages'][1]['content']
    assert not correction.get('tools')
    assert correction['response_format'] == {'type': 'json_object'}
    restated = correction['messages'][-1]['content']
    assert 'verdict first' in restated and 'closing quote' in restated
    assert 'each key once' in restated and 'status' in restated
    assert 'outcome_evidence last' in restated
    schema = json.loads(restated[restated.index('{"$defs"'):])
    proposal = schema['$defs']['CoverageAssessmentProposal']
    assert next(iter(proposal['properties'])) == proposal['required'][0] == 'verdict'
    assert list(proposal['properties'])[-1] == 'outcome_evidence'


@pytest.mark.parametrize('ids', [[], ['F0001']])
def test_failed_root_example_precedes_evidence_as_a_sibling(ids):
    from coordinare_service_inference.environment.models import CoverageAssessmentProposal

    from coordinare.services.environment_agent import _assessment_examples
    from coordinare.services.environment_response_schema import final_response_schema

    schema = final_response_schema('assessment', review_decision_ids=ids)
    system = _assessment_examples(schema, has_roots=True)
    sample, = [json.loads(line) for line in system.splitlines() if line.startswith(('{"assessment":', '{"root_fixes":'))]
    fields = sample.get('assessment', sample)
    assert list(fields)[-2:] == ['root_fixes', 'outcome_evidence']
    draft = fixture_answers()['review']['assessment']
    proposal = CoverageAssessmentProposal.model_validate({**draft, **fields})
    assert proposal.root_fixes['check-export'].changed_id == 'check-export'
    assert set(proposal.outcome_evidence) == {'criterion-id'}
