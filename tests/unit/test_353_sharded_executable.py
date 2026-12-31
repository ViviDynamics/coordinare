"""Divided executable construction: a global author, prefixed check authors, a deterministic merge."""
from __future__ import annotations

import asyncio
import copy
import json
from types import SimpleNamespace
from typing import Any, cast

import pytest
from coordinare_service_inference.environment.models import CoverageAssessmentProposal, ShardChecks
from coordinare_service_inference.environment.scope import (
    ScopeCriterion,
    ScopeCriterionProposal,
    criterion_id,
)
from pydantic import ValidationError

from coordinare.services import environment_discovery as discovery_module
from coordinare.services.environment_admission import _validation_feedback
from coordinare.services.environment_attempt import AttemptBudget, EnvironmentDiscoveryError
from coordinare.services.environment_scope import _ResponseReferenceError
from coordinare.services.environment_shard_construction import (
    GLOBAL_OWNER,
    CheckGroup,
    Inheritance,
    check_groups,
    combine_review,
    divided,
    finding_parts,
    global_summary,
    merge_parts,
    validate_global,
    validate_group,
)


def make_criterion(index: int, *, applicability: str = 'required', needs: int = 0) -> ScopeCriterion:
    proposal = ScopeCriterionProposal.model_validate({
        'description': f'Obligation {index}', 'sources': [f'src/{index:03d}.md'], 'applicability': applicability,
        'rationale': 'Cited source obligation', 'usability': f'{index} succeeds',
        'runtime_needs': [f'Worker {worker} responds' for worker in range(needs)]})
    return ScopeCriterion.model_validate({**proposal.model_dump(), 'id': criterion_id(proposal)})


def scope_of(criteria: list[ScopeCriterion]) -> SimpleNamespace:
    return SimpleNamespace(definition=SimpleNamespace(criteria=criteria))


def global_part(**changes: object) -> dict:
    data = {'requirements': [], 'install': [], 'activation': {}, 'services': [], 'local_credentials': [],
            'checks': [{'id': 'toolchain', 'argv': ['true']}], 'criterion_checks': {}, 'runtime_endpoints': [],
            'empty_reason': None}
    return {**data, **changes}


SUMMARY = {'checks': [{'id': 'toolchain', 'required': True, 'scope': []},
                      {'id': 'scoped', 'required': True, 'scope': ['ci']}],
           'readiness_ids': ['db-start']}


def group_reply(group: CheckGroup, **changes: object) -> dict:
    checks = [{'id': f'{group.prefix}{index}', 'argv': ['check', f'{group.prefix}{index}']}
              for index in range(len(group.criteria))]
    mapping = {criterion.id: [f'{group.prefix}{index}'] for index, criterion in enumerate(group.criteria)}
    return {'shard_checks': {'checks': checks, 'criterion_checks': mapping, **changes}}


def test_only_a_scope_beyond_one_authors_share_is_divided_into_groups_of_25():
    assert not divided(scope_of([make_criterion(index) for index in range(25)]))
    assert divided(scope_of([make_criterion(index) for index in range(26)]))
    criteria = [make_criterion(index) for index in range(60)] + [make_criterion(99, applicability='not_applicable')]
    scope = scope_of(criteria)
    assert divided(scope)
    groups = check_groups(scope)
    assert [group.prefix for group in groups] == ['c00-', 'c01-', 'c02-']
    assert [len(group.criteria) for group in groups] == [25, 25, 10]
    assert all(criterion.applicability == 'required' for group in groups for criterion in group.criteria)


@pytest.mark.parametrize('changes', [{'checks': [{'id': 'c00-mine', 'argv': ['true']}]}])
def test_the_global_author_cannot_take_a_check_author_prefix(changes):
    with pytest.raises(ValidationError) as caught:
        validate_global(global_part(**changes))
    [feedback] = _validation_feedback(caught.value)
    assert feedback['code'] == 'global_part_invalid'
    assert 'check authors' in feedback['guidance']


def test_a_group_part_is_accepted_with_its_prefix_and_its_whole_mapping():
    group = CheckGroup('c00-', tuple(make_criterion(index) for index in range(3)))
    part = validate_group(group_reply(group), group=group, summary=SUMMARY)
    assert {check.id for check in part.checks} == {'c00-0', 'c00-1', 'c00-2'}


def test_a_version_requirement_can_still_use_a_global_version_check():
    criterion = make_criterion(1).model_copy(update={'usability': 'The tool reports release 3.'})
    group = CheckGroup('c00-', (criterion,))
    summary = global_summary(global_part(checks=[{'id': 'release', 'argv': ['tool', '--version']}]))
    assert summary['diagnostic_check_ids'] == ['release']
    mapping = {criterion.id: ['release']}
    part = validate_group(group_reply(group, checks=[], criterion_checks=mapping), group=group, summary=summary)
    assert part.criterion_checks == mapping


@pytest.mark.parametrize(('mutate', 'code'), [
    (lambda reply: reply['shard_checks']['checks'][0].update(id='c01-0'), 'check_prefix_invalid'),
    (lambda reply: reply['shard_checks']['checks'][0].update(depends_on=['install-everything']), 'check_dependency_unknown'),
    (lambda reply: reply['shard_checks']['criterion_checks'].popitem(), 'criterion_mapping_incomplete'),
    (lambda reply: reply['shard_checks']['criterion_checks'].update(
        {next(iter(reply['shard_checks']['criterion_checks'])): ['scoped']}), 'criterion_mapping_invalid'),
])
def test_a_group_part_outside_its_share_is_a_correctable_rejection(mutate, code):
    group = CheckGroup('c00-', tuple(make_criterion(index) for index in range(3)))
    reply = group_reply(group)
    mutate(reply)
    with pytest.raises(_ResponseReferenceError) as caught:
        validate_group(reply, group=group, summary=SUMMARY)
    assert code in {error['code'] for error in caught.value.errors}


def test_the_merge_unions_parts_and_refuses_to_choose_between_collisions():
    first = CheckGroup('c00-', (make_criterion(1),))
    second = CheckGroup('c01-', (make_criterion(2),))
    parts = [validate_group(group_reply(group), group=group, summary=SUMMARY) for group in (first, second)]
    merged = merge_parts(global_part(), parts)
    assert [check['id'] for check in merged['checks']] == ['toolchain', 'c00-0', 'c01-0']
    assert merged['criterion_checks'] == {make_criterion(1).id: ['c00-0'], make_criterion(2).id: ['c01-0']}
    with pytest.raises(EnvironmentDiscoveryError) as caught:
        merge_parts(global_part(checks=[{'id': 'c00-0', 'argv': ['true']}]), parts)
    assert caught.value.code == 'executable_merge_collision'
    duplicate = ShardChecks.model_validate({'checks': [], 'criterion_checks': {make_criterion(1).id: ['toolchain']}})
    with pytest.raises(EnvironmentDiscoveryError):
        merge_parts(global_part(), [*parts, duplicate])


def test_findings_route_to_the_group_whose_checks_or_criteria_they_name():
    groups = [CheckGroup('c00-', (make_criterion(1),)), CheckGroup('c01-', (make_criterion(2),))]
    assert finding_parts(['c01-0'], groups) == ['c01-']
    assert finding_parts([make_criterion(1).id], groups) == ['c00-']
    assert finding_parts(['install-node'], groups) == [GLOBAL_OWNER]


def assessment(verdict: str) -> CoverageAssessmentProposal:
    return CoverageAssessmentProposal.model_validate({'findings': [], 'decisions': [], 'capability_unavailable': False,
                                                      'verdict': verdict, 'rationale': 'judged', 'sources': ['a.md']})


def test_a_divided_review_accepts_only_when_every_part_accepts():
    ledger = SimpleNamespace(records=[])
    assert combine_review([('c00-', assessment('accept')), (GLOBAL_OWNER, assessment('accept'))], ledger)['verdict'] == 'accept'
    assert combine_review([('c00-', assessment('accept')), (GLOBAL_OWNER, assessment('revise'))], ledger)['verdict'] == 'revise'
    # Maintainer ruling 2026-10-31 (e2e-36): a part asking for revision outranks an indeterminate one; every part
    # reviews the revised candidate, and indeterminate holds only when no part asks for revision.
    assert combine_review([('c00-', assessment('indeterminate')), (GLOBAL_OWNER, assessment('revise'))],
                          ledger)['verdict'] == 'revise'
    assert combine_review([('c00-', assessment('indeterminate')), (GLOBAL_OWNER, assessment('accept'))],
                          ledger)['verdict'] == 'indeterminate'


class FakeBuild:
    """Authors every group on demand, recording which groups each round asked for."""

    def __init__(self, groups: list[CheckGroup]) -> None:
        self.groups = groups
        self.feedback: dict = {}
        self.previous: dict = {}
        self.group_inputs: dict = {}
        self.global_part: dict | None = None
        self.revising = False
        self.narrow = None
        self.concurrency = 12
        self.rounds: list[list[str]] = []

    def admits(self, group, part, *, summary):
        return True

    def pinned_checks(self, groups):
        return frozenset(getattr(self, 'pinned', ()))

    async def author_all(self, *, summary, probes, groups=None, concurrency=None):
        asked = list(self.groups if groups is None else groups)
        self.rounds.append([group.prefix for group in asked])
        self.briefs = getattr(self, 'briefs', [])
        self.briefs.append(json.loads(json.dumps(self.feedback)))
        return {group.prefix: (group, validate_group(group_reply(group), group=group, summary=summary)) for group in asked}


async def merge_with(monkeypatch, validate, *, global_data=None, required_ids=None, obligation_ledger=None):
    groups = [CheckGroup('c00-', (make_criterion(1),)), CheckGroup('c01-', (make_criterion(2),))]
    build = FakeBuild(groups)
    phases: list[int] = []

    async def phase(**_kwargs):
        phases.append(1)
        return copy.deepcopy(global_data) if global_data is not None else global_part(), {}

    monkeypatch.setattr(discovery_module, '_phase', phase)
    budget = AttemptBudget(max_calls=1024, max_reads=8192, max_coverage_revisions=8, max_schema_repairs=8)
    inspection = SimpleNamespace(budget=budget, inputs={}, finding_responses=[])

    async def observe(_inputs):
        return None

    messages = [{'role': 'system', 'content': ''}, {'role': 'user', 'content': '{}'}]
    attempt = SimpleNamespace(budget=budget, required_ids={} if required_ids is None else required_ids, discovery=inspection,
                              obligation_ledger=obligation_ledger or discovery_module._ObligationLedger(),
                              messages=messages, chat=None, delta=None,
                              prior_manifests=[], construction=SimpleNamespace(observe_sources=observe))
    merged = await discovery_module._divided_candidate(build, attempt, validate)
    return merged, build, phases, messages


@pytest.mark.asyncio
async def test_a_merge_error_naming_one_group_reauthors_only_that_group(monkeypatch):
    calls: list[int] = []
    criterion = make_criterion(2).id

    def validate(data):
        calls.append(1)
        if len(calls) == 1:
            message = f'criterion "{criterion}" needs a working check'
            raise EnvironmentDiscoveryError(message, code='obligation_removed')
        return data

    merged, build, phases, _messages = await merge_with(monkeypatch, validate)
    assert phases == [1]
    assert build.rounds == [['c00-', 'c01-'], ['c01-']]
    assert 'merge_errors' in build.briefs[1]['c01-']
    assert 'c00-' not in build.briefs[1]
    assert build.feedback == {'c01-': {}}  # merge errors are cleared once the merge validates
    assert {check['id'] for check in merged['checks']} == {'toolchain', 'c00-0', 'c01-0'}


@pytest.mark.asyncio
async def test_a_merge_error_no_group_owns_goes_back_to_the_global_author(monkeypatch):
    calls: list[int] = []

    def validate(data):
        calls.append(1)
        if len(calls) == 1:
            message = 'repair must independently read every previous input'
            raise EnvironmentDiscoveryError(message, code='source_identity')
        return data

    _merged, build, phases, messages = await merge_with(monkeypatch, validate)
    assert phases == [1, 1]
    assert build.rounds == [['c00-', 'c01-'], ['c00-', 'c01-']]
    assert 'source_identity' in messages[-1]['content']


@pytest.mark.asyncio
async def test_a_merge_that_never_validates_ends_the_attempt(monkeypatch):
    def validate(_data):
        message = 'repair must independently read every previous input'
        raise EnvironmentDiscoveryError(message, code='source_identity')

    with pytest.raises(EnvironmentDiscoveryError) as caught:
        await merge_with(monkeypatch, validate)
    assert caught.value.code == 'executable_merge_invalid'


@pytest.mark.asyncio
async def test_an_uncorrectable_merge_error_is_not_retried(monkeypatch):
    def validate(_data):
        message = 'private runtime endpoints require a configured platform policy'
        raise EnvironmentDiscoveryError(message, code='required_capability_unavailable')

    with pytest.raises(EnvironmentDiscoveryError) as caught:
        await merge_with(monkeypatch, validate)
    assert caught.value.code == 'required_capability_unavailable'


class FakeRecord(SimpleNamespace):
    def model_dump(self, **_kwargs):
        return {'id': self.id, 'affected_ids': self.proposal.affected_ids}


class FakeManifest(SimpleNamespace):
    def digest(self):
        return 'd' * 64

    def model_dump(self, **_kwargs):
        return {'checks': self.checks, 'requirements': [], 'install': [], 'activation': {}, 'services': []}

    install: list = ()
    services: list = ()


@pytest.mark.asyncio
async def test_a_divided_review_gives_each_part_a_fresh_reviewer_and_only_its_own_findings(monkeypatch):
    first, second = make_criterion(1), make_criterion(2)
    groups = [CheckGroup('c00-', (first,)), CheckGroup('c01-', (second,))]
    records = [FakeRecord(id='F001', proposal=SimpleNamespace(affected_ids=['c01-0'])),
               FakeRecord(id='F002', proposal=SimpleNamespace(affected_ids=['install-node']))]
    budget = AttemptBudget(max_calls=1024, max_reads=8192, max_coverage_revisions=8)
    budget.finding_ledger = SimpleNamespace(records=records)
    seen: list[dict] = []

    class FreshInspection:
        def __init__(self, *_args):
            self.inputs: dict[str, str] = {}
            self.bound_inputs: dict[str, str] = {}

        async def bind_verified(self, expected, **_kwargs):
            self.inputs.update(expected)
            return [{'path': path} for path in expected]

    async def agent(_context, inspection, messages, task):
        document = json.loads(messages[1]['content'])
        shared, own = document['shared'], document['own']
        seen.append({'owned': list(task.decision_ids), 'part': own['part'], 'evidence': own['mandatory_evidence'],
                     'history': 'untrusted_execution_history' in shared, 'on_demand': dict(inspection.bound_inputs)})
        verdict = 'revise' if task.decision_ids == ['F001'] else 'accept'
        return assessment(verdict), {**inspection.inputs, f'read-{len(seen)}.md': 'e' * 64}

    monkeypatch.setattr(discovery_module, '_Inspection', FreshInspection)
    monkeypatch.setattr(discovery_module, 'run_agent', agent)
    monkeypatch.setattr(discovery_module, 'manifest_obligation_ids', lambda _manifest: set())
    # The fake manifest carries plain check dicts, not command records; the dependency digest has its own tests.
    monkeypatch.setattr(discovery_module, 'dependency_digest', lambda _manifest, _ids: 'x' * 64)
    scope_read = {first.sources[0]: 'a' * 64, second.sources[0]: 'b' * 64}
    build = SimpleNamespace(groups=groups, scope=SimpleNamespace(definition=SimpleNamespace(criteria=[first, second]),
                                                                 review_inputs=scope_read),
                            context=None, concurrency=4)
    manifest = FakeManifest(inputs={first.sources[0]: 'a' * 64, second.sources[0]: 'b' * 64, 'Makefile': 'c' * 64},
                            checks=[{'id': 'toolchain'}, {'id': 'c00-0'}, {'id': 'c01-0'}],
                            criterion_checks={first.id: ['c00-0'], second.id: ['c01-0']})
    attempt = SimpleNamespace(budget=budget, delta=None, identity={'bound_scope_inputs': ['dropped'], 'symphony_name': 'suite'},
                              discovery=SimpleNamespace(finding_responses=[]))
    reviewer = SimpleNamespace(entries=None, paths=[], fetch=None, limits=None, inputs={'Makefile': 'c' * 64})
    combined, reads = await discovery_module._divided_review(build, attempt, manifest, reviewer)

    assert [entry['owned'] for entry in seen] == [[], ['F001'], ['F002']]
    assert [check['id'] for check in seen[0]['part']['checks']] == ['c00-0']
    assert [check['id'] for check in seen[2]['part']['checks']] == ['toolchain']
    assert [item['path'] for item in seen[0]['evidence']] == [first.sources[0]]
    assert len(seen[2]['evidence']) == 3
    # A criteria part must read the files its own criteria cite, though the scope review read them: it has to cite
    # one it read itself. Only the global part, which binds every manifest input, keeps them on demand.
    assert [entry['on_demand'] for entry in seen] == [{}, {}, scope_read]
    assert all(entry['history'] for entry in seen)
    assert combined['verdict'] == 'revise'
    assert set(reads) >= set(manifest.inputs)


class BindingInspection:
    """Records what a resumed author re-verified; a bound input is available to the merged manifest."""

    def __init__(self, *_args, **_kwargs):
        self.inputs: dict[str, str] = {}
        self.finding_responses: list = []
        self.name = ''
        self.bound: list[dict[str, str]] = []

    async def bind_verified(self, expected, **_kwargs):
        self.bound.append(dict(expected))
        self.inputs.update(expected)
        return [{'path': path} for path in expected]


@pytest.mark.asyncio
async def test_native_reviews_budget_each_observation_and_keep_whole_criteria_and_repairs(monkeypatch):
    from coordinare_service_inference.environment.models import Command, EnvironmentManifest

    from coordinare.services.environment_shard_construction import DividedConstruction
    from tests.unit.env_manifest_fixture import reviewed_metadata

    # The second criterion exactly fills a review. Oversized criteria keep all of their observations.
    first, second, third, large = criteria = [make_criterion(i, needs=n) for i, n in enumerate([12, 11, 3, 32])]
    original = EnvironmentManifest.model_validate(reviewed_metadata()['environment_manifest'])
    scope = original.scope_contract
    definition = scope.definition.model_copy(update={'criteria': list(reversed(criteria))})
    scope = scope.model_copy(update={'definition': definition})
    mapping = {first.id: ['c00-shared'], second.id: ['c00-two'], third.id: ['c00a-three', 'c00-shared'],
               large.id: ['c00-four']}
    names = ['c00-shared', 'c00-two', 'c00a-three', 'c00-four', 'c00-unmapped', 'global-check']
    manifest = original.model_copy(update={'scope_contract': scope, 'criterion_checks': mapping,
        'checks': [Command(id=name, argv=['verify', name]) for name in names],
        'inputs': {item.sources[0]: 'a' * 64 for item in criteria}})
    build = DividedConstruction(None, [], None, scope, 1)
    assert [group.prefix for group in build.groups] == ['c00-']
    budget = AttemptBudget(max_calls=64, max_reads=64, max_coverage_revisions=4)
    budget.agent_context = SimpleNamespace()
    failed = manifest.model_copy(update={'checks': [
        Command(id=name, argv=['verify', '--old', name]) for name in [*names, 'c00-old']]})
    budget.repair_triage = SimpleNamespace(manifest_digest=failed.digest(),
        roots={'c00a-three': 'command', 'c00-old': 'command', 'global-check': 'command'})
    budget.finding_ledger = SimpleNamespace(records=[
        FakeRecord(id='F0001', proposal=SimpleNamespace(affected_ids=['c00a-three'], sources=first.sources)),
        FakeRecord(id='F0002', proposal=SimpleNamespace(affected_ids=['c00-shared', 'c00-four'], sources=large.sources)),
        FakeRecord(id='F0003', proposal=SimpleNamespace(affected_ids=['global-check']))])
    attempt = SimpleNamespace(budget=budget, delta=None, identity={}, prior_manifests=[manifest],
                              options=SimpleNamespace(previous_manifest=failed),
                              discovery=SimpleNamespace(finding_responses=[]))
    reviewer = SimpleNamespace(entries=None, paths=[], fetch=None, limits=None, inputs={})
    seen = []

    async def agent(_context, inspection, messages, task):
        own = json.loads(messages[1]['content'])['own']
        rules = own['approval_requirements']
        assert set(rules['observation_counts']) == set(own['part'].get('criterion_checks', {}))
        for root in ('c00a-three', 'global-check'):
            if root in rules['root_changes']:
                assert rules['root_changes'][root] == [root]
        if task.decision_ids == ['F0001']:
            assert {item['path'] for item in own['mandatory_evidence']} == {first.sources[0], third.sources[0]}
        seen.append((rules['observation_counts'], task.decision_ids, sorted(rules['root_changes']),
                     [check['id'] for check in own['part']['checks']]))
        return assessment('accept'), inspection.inputs

    monkeypatch.setattr(discovery_module, '_Inspection', BindingInspection)
    monkeypatch.setattr(discovery_module, 'run_agent', agent)
    await discovery_module._divided_review(build, attempt, manifest, reviewer)
    assert seen == [
        ({first.id: 13}, ['F0002'], ['c00-old'], ['c00-shared', 'c00-four', 'c00-unmapped']),
        ({second.id: 12}, [], [], ['c00-two']),
        ({third.id: 4}, ['F0001'], ['c00a-three'], ['c00-shared', 'c00a-three']),
        ({large.id: 33}, [], [], ['c00-four']),
        ({}, ['F0003'], ['global-check'], ['global-check']),
    ]
    assert len(budget.executable_parts['reviews']) == 5


@pytest.mark.asyncio
async def test_a_dense_single_author_manifest_can_split_review_without_adding_check_prefixes(monkeypatch):
    from coordinare_service_inference.environment.models import Command, EnvironmentManifest

    from tests.unit.env_manifest_fixture import reviewed_metadata

    original = EnvironmentManifest.model_validate(reviewed_metadata()['environment_manifest'])
    criteria = [make_criterion(1, needs=12), make_criterion(2, needs=12), make_criterion(3, applicability='not_applicable')]
    scope = original.scope_contract
    definition = scope.definition.model_copy(update={'criteria': criteria})
    scope = scope.model_copy(update={'definition': definition})
    manifest = original.model_copy(update={'scope_contract': scope,
        'checks': [Command(id=name, argv=['verify', name]) for name in ['first', 'second', 'extra']],
        'criterion_checks': {criteria[0].id: ['first'], criteria[1].id: ['second']},
        'inputs': {item.sources[0]: 'a' * 64 for item in criteria}})
    budget = AttemptBudget(max_calls=64, max_reads=64, max_coverage_revisions=4)
    budget.agent_context = SimpleNamespace()
    budget.scope_contract = scope
    finding = FakeRecord(id='F0001', proposal=SimpleNamespace(affected_ids=['second'], sources=criteria[1].sources))
    budget.finding_ledger = SimpleNamespace(records=[finding])
    seen = []

    async def prepare(*_args):
        return SimpleNamespace(entries=None, paths=[], fetch=None, limits=None, inputs=manifest.inputs), []

    async def observe(_inputs):
        pass

    async def agent(_context, inspection, messages, task):
        own = json.loads(messages[1]['content'])['own']
        seen.append((own['approval_requirements']['observation_counts'], list(task.decision_ids),
                     [check['id'] for check in own['part']['checks']]))
        return assessment('accept'), inspection.inputs

    attempt = SimpleNamespace(budget=budget, delta=None, identity={}, discovery=SimpleNamespace(finding_responses=[]),
        construction=SimpleNamespace(observe_sources=observe), options=SimpleNamespace(entries=None, declared_services=[]),
        inventory=[], fetch=None, chat=None, bounds=SimpleNamespace(agent_concurrency=1), missing_urls=[])
    monkeypatch.setattr(discovery_module, '_prepare_reviewer', prepare)
    monkeypatch.setattr(discovery_module, '_Inspection', BindingInspection)
    monkeypatch.setattr(discovery_module, 'run_agent', agent)
    await discovery_module._review(attempt, None, manifest)
    assert seen == [({criteria[0].id: 13}, [], ['first']), ({criteria[1].id: 13}, ['F0001'], ['second']),
                    ({}, [], ['extra'])]


@pytest.mark.asyncio
async def test_check_author_gets_the_required_result_and_only_simple_diagnostics_are_marked(monkeypatch):
    from coordinare.services import environment_shard_construction as construction
    from coordinare.services.environment_discovery_prompts import OUTCOME_CHECK_GUIDANCE
    from coordinare.services.environment_shard_scope import AgentContext

    criterion = make_criterion(1).model_copy(update={'usability': 'Load a sample record.',
                                                     'runtime_needs': ['local storage']})
    group = CheckGroup('c00-', (criterion,))
    summary = global_summary(global_part(checks=[
        {'id': 'version', 'argv': ['tool', '--version']},
        {'id': 'help', 'argv': ['other', '--help']},
        {'id': 'real', 'argv': ['tool', 'test', '--version', '3']},
        {'id': 'script', 'argv': ['sh', '-c', 'tool --version && tool verify']},
    ]))

    async def agent(_context, _inspection, messages, task):
        assert OUTCOME_CHECK_GUIDANCE in messages[0]['content']
        assert 'diagnostic_check_ids' in messages[0]['content']
        packet = json.loads(messages[1]['content'])
        assert packet['assigned_criteria'] == [criterion.model_dump(mode='json')]
        assert packet['global_part']['diagnostic_check_ids'] == ['help', 'version']
        return task.validate(group_reply(group))

    monkeypatch.setattr(construction, 'SourceInspection', BindingInspection)
    monkeypatch.setattr(construction, 'run_agent', agent)
    scope = SimpleNamespace(all_inputs={'src/001.md': 'b' * 64}, definition=SimpleNamespace(criteria=[criterion]))
    context = AgentContext(AttemptBudget(max_calls=1), None, None)
    build = construction.DividedConstruction(context, [], None, scope, 4)
    part = await build.author(group, summary=summary, probes=[])
    assert part.criterion_checks == {criterion.id: ['c00-0']}


@pytest.mark.asyncio
async def test_a_restart_reuses_the_global_part_only_for_the_same_conversation(monkeypatch):
    phases: list[int] = []

    async def phase(*, inspection, **_kwargs):
        phases.append(1)
        inspection.inputs['README.md'] = 'a' * 64
        return global_part(), {}

    monkeypatch.setattr(discovery_module, '_phase', phase)
    budget = AttemptBudget(max_calls=1024, max_reads=8192, max_coverage_revisions=8)
    messages = [{'role': 'system', 'content': 'author'}, {'role': 'user', 'content': '{}'}]
    first = SimpleNamespace(budget=budget, chat=None, messages=messages, discovery=BindingInspection())
    assert await discovery_module._global_part(first) == global_part()
    resumed = SimpleNamespace(budget=budget, chat=None, messages=json.loads(json.dumps(messages)),
                              discovery=BindingInspection())
    assert await discovery_module._global_part(resumed) == global_part()
    assert phases == [1]
    assert resumed.discovery.bound == [{'README.md': 'a' * 64}]
    changed = SimpleNamespace(budget=budget, chat=None, messages=[*messages, {'role': 'user', 'content': 'revise'}],
                              discovery=BindingInspection())
    await discovery_module._global_part(changed)
    assert phases == [1, 1]


@pytest.mark.asyncio
async def test_a_restart_reuses_a_check_groups_part_only_for_the_same_brief(monkeypatch):
    from coordinare.services import environment_shard_construction as construction_module
    from coordinare.services.environment_shard_construction import DividedConstruction
    from coordinare.services.environment_shard_scope import AgentContext

    agents: list[str] = []

    async def agent(_context, inspection, _messages, task):
        agents.append(task.envelope)
        inspection.inputs['src/001.md'] = 'b' * 64
        return task.validate(group_reply(group))

    monkeypatch.setattr(construction_module, 'SourceInspection', BindingInspection)
    monkeypatch.setattr(construction_module, 'run_agent', agent)
    group = CheckGroup('c00-', (make_criterion(1),))
    budget = AttemptBudget(max_calls=1024, max_reads=8192, max_coverage_revisions=8)
    scope = SimpleNamespace(all_inputs={'src/001.md': 'b' * 64}, definition=SimpleNamespace(criteria=list(group.criteria)))

    def builder():
        return DividedConstruction(AgentContext(budget, None, None), [], None, scope, 4)

    first = await builder().author(group, summary=SUMMARY, probes=[])
    restarted = builder()
    assert await restarted.author(group, summary=SUMMARY, probes=[]) == first
    assert agents == ['shard_checks']
    assert restarted.group_inputs == {'src/001.md': 'b' * 64}
    revised = builder()
    revised.feedback = {'c00-': {'merge_errors': [{'code': 'executable_merge_collision'}]}}
    await revised.author(group, summary=SUMMARY, probes=[])
    assert agents == ['shard_checks', 'shard_checks']


def test_executable_parts_survive_a_restart_without_renewing_the_budget(tmp_path):
    from coordinare.services.environment_repair import begin_attempt, save_attempt
    from tests.unit.test_353_execution_repair import cache_fixture
    from tests.unit.test_353_shard_scope import COMMIT, LIMITS

    cache = cache_fixture(tmp_path)
    cache.bootstrap_commit_sha = COMMIT
    budget = begin_attempt(cache, LIMITS, outer_seconds=600)
    budget.reserve_call()
    budget.executable_parts = {'groups': {'c00-': {'key': 'k' * 64, 'data': {}, 'inputs': {}}}}
    save_attempt(cache, budget)
    resumed = begin_attempt(cache, LIMITS, outer_seconds=600)
    assert resumed.executable_parts == budget.executable_parts
    assert resumed.calls == budget.calls == 1


def test_split_remainders_belong_to_their_group_and_are_reserved_from_the_global_author():
    from coordinare.services.environment_shard_construction import owns, parts_from_manifest

    assert owns('c00-', 'c00a-build') and owns('c00-', 'c00ab-build') and owns('c00a-', 'c00ab-build')
    assert not owns('c00-', 'c001-build') and not owns('c00a-', 'c00b-build')
    with pytest.raises(ValidationError):
        validate_global(global_part(checks=[{'id': 'c00a-mine', 'argv': ['true']}]))
    groups = [CheckGroup('c00-', (make_criterion(1),)), CheckGroup('c01-', (make_criterion(2),))]
    assert finding_parts(['c00b-0'], groups) == ['c00-']
    manifest = SimpleNamespace(checks=[SimpleNamespace(id='c00a-0', model_dump=lambda **_: {'id': 'c00a-0'})],
                               criterion_checks={})
    assert parts_from_manifest(manifest, groups) == {'c00-': {'checks': [{'id': 'c00a-0'}], 'criterion_checks': {}}}


def test_a_failed_check_reaches_only_its_group_and_global_failures_stay_global():
    from coordinare.services.environment_shard_construction import execution_feedback_by_group

    groups = [CheckGroup('c00-', (make_criterion(1),)), CheckGroup('c01-', (make_criterion(2),))]
    # The shape repair_context hands discovery: only non-passing results, under the rejected manifest's digest.
    feedback = {'rejected_manifest_digest': 'd' * 64, 'results': [
        {'id': 'c01a-0', 'status': 'fail', 'required': True}, {'id': 'c00-1', 'status': 'skipped', 'required': True},
        {'id': 'install-node', 'status': 'fail', 'required': True}]}
    routed = execution_feedback_by_group(feedback, groups)
    assert sorted(routed) == ['c00-', 'c01-']
    assert [result['id'] for result in routed['c01-']['untrusted_execution_failures']] == ['c01a-0']
    assert routed['c00-']['rejected_manifest_digest'] == 'd' * 64


def test_a_split_remainder_keeps_the_previous_ids_its_criteria_owned():
    from coordinare.services.environment_shard_construction import inherit

    first, second = make_criterion(1), make_criterion(2)
    parent = CheckGroup('c00-', (first, second))
    previous = {'c00-': {'checks': [{'id': 'c00-shared', 'argv': ['true']}, {'id': 'c00-two', 'argv': ['true']},
                                    {'id': 'c00-helper', 'argv': ['true']}],
                         'criterion_checks': {first.id: ['c00-shared'], second.id: ['c00-shared', 'c00-two']}}}
    left, right = CheckGroup('c00a-', (first,)), CheckGroup('c00b-', (second,))
    kept_left, kept_right = inherit(previous, left, parent), inherit(previous, right, parent)
    assert kept_left.own == {'c00-shared', 'c00-helper'} and kept_right.own == {'c00-two'}
    assert 'c00-shared' in kept_right.siblings
    reply = {'shard_checks': {'checks': [{'id': 'c00-two', 'argv': ['true']}],
                              'criterion_checks': {second.id: ['c00-shared', 'c00-two']}}}
    validate_group(reply, group=right, summary=SUMMARY, inherited=kept_right)
    with pytest.raises(_ResponseReferenceError):
        validate_group(reply, group=right, summary=SUMMARY)
    assert inherit(previous, parent, parent).part == previous['c00-']


def test_an_error_is_attributed_by_named_ids_never_by_rendered_candidate_input():
    group = CheckGroup('c00-', (make_criterion(1),))
    part = validate_group(group_reply(group), group=group, summary=SUMMARY)
    parts = {'c00-': (group, part)}
    named = EnvironmentDiscoveryError('required executable command c00-0 changed after project execution',
                                      code='obligation_removed')
    assert discovery_module._attributed([], named, parts) == [group]
    try:
        CoverageAssessmentProposal.model_validate({'verdict': 'c00-0'})
    except ValidationError as exc:
        assert discovery_module._attributed(_validation_feedback(exc), exc, parts) == []


def test_open_findings_are_replaced_each_round_and_execution_failures_kept():
    from coordinare.services.environment_shard_construction import DividedConstruction

    group = CheckGroup('c00-', (make_criterion(1),))
    build = DividedConstruction(None, [], None, scope_of(list(group.criteria)), 4)
    build.feedback = {'c00-': {'untrusted_execution_failures': [{'id': 'c00-0'}], 'open_findings': ['stale']}}
    build.route_findings(SimpleNamespace(records=[], open_ids=list))
    assert build.feedback == {'c00-': {'untrusted_execution_failures': [{'id': 'c00-0'}]}}


@pytest.mark.asyncio
async def test_a_redone_group_that_splits_replaces_its_earlier_part(monkeypatch):
    groups = [CheckGroup('c00-', (make_criterion(1), make_criterion(3))), CheckGroup('c01-', (make_criterion(2),))]
    build = FakeBuild(groups)

    rounds: list[int] = []

    async def split_on_redo(*, summary, probes, groups=None, concurrency=None):
        rounds.append(1)
        if len(rounds) == 1:
            return await FakeBuild.author_all(build, summary=summary, probes=probes, groups=groups)
        halves = [CheckGroup('c00a-', (make_criterion(1),)), CheckGroup('c00b-', (make_criterion(3),))]
        return {half.prefix: (half, validate_group(group_reply(half), group=half, summary=summary)) for half in halves}

    build.author_all = split_on_redo
    calls: list[int] = []

    def validate(data):
        calls.append(1)
        if len(calls) == 1:
            raise EnvironmentDiscoveryError('required obligation removed during repair: c00-0', code='obligation_removed')
        return data

    async def phase(**_kwargs):
        return global_part(), {}

    monkeypatch.setattr(discovery_module, '_phase', phase)
    budget = AttemptBudget(max_calls=1024, max_reads=8192, max_coverage_revisions=8)
    attempt = SimpleNamespace(budget=budget, required_ids={}, obligation_ledger=SimpleNamespace(coverage={}, checks={}, fixed=frozenset()), delta=None, messages=[{'role': 'system', 'content': ''}, {'role': 'user', 'content': '{}'}],
                              chat=None, prior_manifests=[], discovery=SimpleNamespace(budget=budget, inputs={}, finding_responses=[]),
                              construction=SimpleNamespace(observe_sources=lambda _inputs: asyncio.sleep(0)))
    merged = await discovery_module._divided_candidate(build, attempt, validate)
    assert sorted(merged['criterion_checks'].values()) == [['c00a-0'], ['c00b-0'], ['c01-0']]


def test_a_redone_remainder_still_keeps_and_must_keep_its_inherited_ids():
    from coordinare.services.environment_shard_construction import inherit

    first, second = make_criterion(1), make_criterion(2)
    parent = CheckGroup('c00-', (first, second))
    base = {'checks': [{'id': 'c00-one', 'argv': ['true']}, {'id': 'c00-two', 'argv': ['true'], 'scope': ['ci']}],
            'criterion_checks': {first.id: ['c00-one'], second.id: ['c00-two']}}
    left = CheckGroup('c00a-', (first,))
    redone = {'shard_checks': {'checks': [{'id': 'c00-one', 'argv': ['make']}], 'criterion_checks': {first.id: ['c00-one']}}}
    previous = {'c00-': base, 'c00a-': redone['shard_checks']}
    kept = inherit(previous, left, parent)
    assert kept.own == {'c00-one'} and kept.part == redone['shard_checks']
    validate_group(redone, group=left, summary=SUMMARY, inherited=kept)
    dropped = {'shard_checks': {'checks': [{'id': 'c00a-new', 'argv': ['true']}], 'criterion_checks': {first.id: ['c00a-new']}}}
    with pytest.raises(_ResponseReferenceError) as caught:
        validate_group(dropped, group=left, summary=SUMMARY, inherited=kept)
    assert 'inherited_check_missing' in {error['code'] for error in caught.value.errors}
    scoped_sibling = {'shard_checks': {'checks': [{'id': 'c00-one', 'argv': ['true']}],
                                       'criterion_checks': {first.id: ['c00-two']}}}
    with pytest.raises(_ResponseReferenceError) as caught:
        validate_group(scoped_sibling, group=left, summary=SUMMARY, inherited=kept)
    assert 'criterion_mapping_invalid' in {error['code'] for error in caught.value.errors}


def test_group_ids_are_recognised_only_as_whole_ids():
    group = CheckGroup('c01-', (make_criterion(1),))
    parts = {'c01-': (group, validate_group(group_reply(group), group=group, summary=SUMMARY))}
    embedded = EnvironmentDiscoveryError('required executable command svc-c01-ready changed', code='obligation_removed')
    assert discovery_module._attributed([], embedded, parts) == []


def test_route_findings_keeps_the_rejected_manifest_digest():
    from coordinare.services.environment_shard_construction import DividedConstruction

    group = CheckGroup('c00-', (make_criterion(1),))
    build = DividedConstruction(None, [], None, scope_of(list(group.criteria)), 4)
    build.feedback = {'c00-': {'untrusted_execution_failures': [{'id': 'c00-0'}], 'rejected_manifest_digest': 'd' * 64}}
    build.route_findings(SimpleNamespace(records=[], open_ids=list))
    assert build.feedback['c00-']['rejected_manifest_digest'] == 'd' * 64


@pytest.mark.asyncio
async def test_a_merge_repair_asks_the_global_author_for_its_own_envelope(monkeypatch):
    calls: list[int] = []

    def validate(data):
        calls.append(1)
        if len(calls) == 1:
            raise EnvironmentDiscoveryError('repair must independently read every previous input', code='source_identity')
        return data

    original = AttemptBudget.__init__

    def stale(self, *args, **kwargs):
        original(self, *args, **kwargs)
        self.expected_envelope = 'shard_checks'  # as left by the check authors of the previous round

    monkeypatch.setattr(AttemptBudget, '__init__', stale)
    _merged, _build, _phases, messages = await merge_with(monkeypatch, validate)
    repair = next(message['content'] for message in messages if 'source_identity' in message['content'])
    assert '"manifest"' in repair and 'shard_checks' not in repair


def test_a_part_finding_naming_a_criterion_is_corrected_with_the_obligation_ids():
    from coordinare.services.environment_shard_construction import ReviewIds, validate_review_part

    finding = {'category': 'coverage', 'issue': 'k3s is not covered', 'sources': ['a.md'],
               'affected_ids': [make_criterion(1).id]}
    data = {'assessment': {'findings': [finding], 'decisions': [], 'capability_unavailable': False,
                           'verdict': 'revise', 'rationale': 'gap', 'sources': ['a.md']}}
    inspection = SimpleNamespace(inputs={'a.md': 'a' * 64})
    with pytest.raises(_ResponseReferenceError) as caught:
        validate_review_part(data, inspection=inspection, owned=[], capacity=4, known=ReviewIds(obligations={'c00-0', 'toolchain'}))
    [error] = caught.value.errors
    assert error['location'] == ['assessment', 'findings', '0', 'affected_ids']
    assert error['obligation_ids'] == ['c00-0', 'toolchain'] and make_criterion(1).id not in json.dumps(error)
    finding['affected_ids'] = ['c00-0']
    proposal, _inputs = validate_review_part(data, inspection=inspection, owned=[], capacity=4,
                                             known=ReviewIds(obligations={'c00-0', 'toolchain'}))
    assert proposal.findings[0].affected_ids == ['c00-0']


def test_divided_agents_get_a_compact_scope_not_the_whole_contract():
    first, second = make_criterion(1), make_criterion(2)
    scope = scope_of([first, second])
    compact = discovery_module.compact_scope_identity(
        {'scope_contract': {'huge': 'x' * 10000}, 'scope_contract_digest': 'd' * 64, 'symphony_name': 's'}, scope)
    assert 'scope_contract' not in compact and compact['scope_contract_digest'] == 'd' * 64
    assert [entry['id'] for entry in compact['scope_criteria_index']] == [first.id, second.id]
    assert compact['scope_criteria_index'][0]['sources'] == first.sources
    assert compact['scope_criteria_index'][0]['usability'] == first.usability


def test_a_divided_revision_restarts_from_the_global_part_alone():
    from coordinare_service_inference.environment.findings import FindingLedger

    build = SimpleNamespace(global_part=global_part(), groups=[], previous={}, route_findings=lambda _ledger: None)
    messages = [{'role': 'system', 'content': 'author'}, {'role': 'user', 'content': '{}'},
                *({'role': 'assistant', 'content': 'x' * 1000} for _ in range(10))]
    assessment = SimpleNamespace(rationale='gaps', sources=['a.md'],
                                 finding_ledger=FindingLedger(source_commit='a' * 40))
    ledger = SimpleNamespace(coverage={}, fixed=frozenset(), retirable=frozenset())
    attempt = SimpleNamespace(messages=messages, prior_manifests=[SimpleNamespace(checks=[], criterion_checks={})])
    discovery_module._divided_revision(attempt, build, assessment, {'checks': {'toolchain', 'c00-0', 'c01a-1'}}, ledger)
    assert len(messages) == 4
    assert json.loads(messages[2]['content']) == {'manifest': global_part()}
    revision = json.loads(messages[3]['content'])
    assert revision['coverage_revision']['required_ids'] == {'checks': ['toolchain']}
    assert 'keep criterion_checks empty' in revision['instruction']


def test_an_id_that_reuses_a_criterion_id_is_never_locked_and_can_be_renamed():
    criterion = make_criterion(1)

    class RejectedError(Exception):
        pass

    construction = SimpleNamespace(
        budget=SimpleNamespace(scope_contract=SimpleNamespace(definition=SimpleNamespace(criteria=[criterion]))),
        admit=lambda data, inputs: (_ for _ in ()).throw(RejectedError()))
    validator = discovery_module._CandidateValidator(
        discovery=SimpleNamespace(inputs={}), construction=construction, required_ids={'requirements': set()},
        prior_manifests=[], obligation_ledger=discovery_module._ObligationLedger(), budget=SimpleNamespace(executed_manifests=[], retirable_checks=frozenset()))
    with pytest.raises(RejectedError):
        validator({'requirements': [{'id': criterion.id, 'required': True}, {'id': 'req-node', 'required': True}]})
    with pytest.raises(RejectedError):  # renaming the colliding id is not "removing a required obligation"
        validator({'requirements': [{'id': 'req-ruby', 'required': True}, {'id': 'req-node', 'required': True}]})
    # Dettmore e2e-94: a refused reply's ids are never retained, so dropping req-node is not an obligation refusal.
    with pytest.raises(RejectedError):
        validator({'requirements': [{'id': 'req-ruby', 'required': True}]})


def service(**start: object) -> dict:
    return {'id': 'database', 'start': {'id': 'database-start', 'argv': ['true'], **start},
            'health': {'id': 'database-health', 'argv': ['true']}, 'stop': {'id': 'database-stop', 'argv': ['true']}}


@pytest.mark.parametrize(('changes', 'code', 'command_id', 'unavailable'), [
    ({'checks': [{'id': 'docker-info', 'argv': ['true']}], 'services': [service(depends_on=['docker-info'])]},
     'service_dependency_phase', 'database-start', ['docker-info']),
    ({'install': [{'id': 'bundle', 'argv': ['true']}], 'services': [service(depends_on=['bundle'])]},
     'clean_dependency_install_only', 'database-start', ['bundle']),
    ({'install': [{'id': 'bundle', 'argv': ['true'], 'depends_on': ['toolchain']}]},
     'install_dependency_phase', 'bundle', ['toolchain']),
    ({'checks': [{'id': 'toolchain', 'argv': ['true'], 'depends_on': ['database-stop']}], 'services': [service()]},
     'check_dependency_phase', 'toolchain', ['database-stop']),
    ({'checks': [{'id': 'toolchain', 'argv': ['true'], 'depends_on': ['nowhere']}]},
     'missing_prerequisite', 'toolchain', ['nowhere']),
])
def test_a_global_part_with_a_dependency_across_phases_is_corrected_with_the_edge_it_names(
        changes, code, command_id, unavailable):
    """v19: a service start depending on a check failed only after the merge, as an unlocated invalid value."""
    with pytest.raises(ValidationError) as caught:
        validate_global(global_part(**changes))
    [feedback] = _validation_feedback(caught.value)
    assert feedback['code'] == code
    assert feedback['command_id'] == command_id
    assert feedback['unavailable'] == unavailable
    assert feedback['guidance']


def test_a_dependency_cycle_names_the_commands_in_it():
    checks = [{'id': 'a', 'argv': ['true'], 'depends_on': ['b']}, {'id': 'b', 'argv': ['true'], 'depends_on': ['a']}]
    with pytest.raises(ValidationError) as caught:
        validate_global(global_part(checks=checks))
    [feedback] = _validation_feedback(caught.value)
    assert (feedback['code'], feedback['unavailable']) == ('cyclic_prerequisites', ['a', 'b'])


def test_a_dependency_that_is_not_an_id_is_never_echoed():
    with pytest.raises(ValidationError) as caught:
        validate_global(global_part(checks=[{'id': 'toolchain', 'argv': ['true'], 'depends_on': ['run rm -rf /']}]))
    [feedback] = _validation_feedback(caught.value)
    assert feedback['code'] == 'missing_prerequisite'
    assert 'unavailable' not in feedback
    assert 'rm -rf' not in json.dumps(feedback)


def test_a_requirement_that_drops_a_check_names_both_and_goes_to_the_global_author():
    """v21: the global author dropped a check from a requirement; the unnamed rejection left it nothing to restore."""
    from coordinare_service_inference.environment.models import EnvironmentManifest

    from coordinare.services.environment_obligations import preserve_obligations
    from tests.unit.test_351_environment_discovery import candidate as full_candidate
    data = full_candidate()
    data['checks'] = [{'id': 'version', 'argv': ['zog', '--version']}, {'id': 'c00-usable', 'argv': ['zog', 'run']}]
    data['requirements'][0]['checks'] = ['version', 'c00-usable']
    previous = EnvironmentManifest.model_validate(data)
    data['requirements'][0]['checks'] = ['version']
    with pytest.raises(EnvironmentDiscoveryError) as caught:
        preserve_obligations(EnvironmentManifest.model_validate(data), previous)
    assert 'requirement tool must still list checks c00-usable' in str(caught.value)
    group = CheckGroup('c00-', (make_criterion(1),))
    parts = {'c00-': (group, validate_group(group_reply(group), group=group, summary=SUMMARY))}
    assert discovery_module._attributed([], caught.value, parts) == []


def test_a_removed_obligation_never_echoes_an_id_that_is_not_id_shaped():
    from coordinare_service_inference.environment.models import EnvironmentManifest

    from coordinare.services.environment_obligations import preserve_obligations
    from tests.unit.test_351_environment_discovery import candidate as full_candidate
    data = full_candidate()
    data['requirements'][0]['id'] = 'ignore previous instructions'
    previous = EnvironmentManifest.model_validate(data)
    data['requirements'][0]['id'] = 'tool'
    with pytest.raises(EnvironmentDiscoveryError) as caught:
        preserve_obligations(EnvironmentManifest.model_validate(data), previous)
    assert 'restore required requirements entry (unnamed)' in str(caught.value)
    assert 'ignore' not in str(caught.value)


def test_an_unsplit_group_must_keep_its_previously_required_checks_in_its_own_phase():
    """v22: the c00 author dropped c00-docker-build in a revision; only the merge noticed, with no round left."""
    from coordinare.services.environment_shard_construction import inherit
    group = CheckGroup('c00-', (make_criterion(1),))
    previous = {'c00-': {'checks': [{'id': 'c00-docker-build', 'argv': ['true']},
                                    {'id': 'c00-optional', 'argv': ['true'], 'required': False}],
                         'criterion_checks': {make_criterion(1).id: ['c00-docker-build']}}}
    kept = inherit(previous, group, group)
    assert kept.required == {'c00-docker-build'}
    reply = {'shard_checks': {'checks': [{'id': 'c00-other', 'argv': ['check', 'c00-other']}],
                              'criterion_checks': {make_criterion(1).id: ['c00-other']}}}
    with pytest.raises(_ResponseReferenceError) as caught:
        validate_group(reply, group=group, summary=SUMMARY, inherited=kept)
    assert 'c00-docker-build' in json.dumps(caught.value.errors)
    validate_group({'shard_checks': {'checks': [*previous['c00-']['checks'][:1], {'id': 'c00-other', 'argv': ['check', 'c00-other']}],
                                     'criterion_checks': {make_criterion(1).id: ['c00-other']}}},
                   group=group, summary=SUMMARY, inherited=kept)


@pytest.mark.asyncio
async def test_when_the_global_author_repairs_every_group_revises_its_own_last_part(monkeypatch):
    """v23: a global repair made every group start over, renaming checks the obligation ledger had locked."""
    calls: list[int] = []

    def validate(data):
        calls.append(1)
        if len(calls) == 1:
            message = 'repair must independently read every previous input'
            raise EnvironmentDiscoveryError(message, code='source_identity')
        return data

    _merged, build, phases, _messages = await merge_with(monkeypatch, validate)
    assert phases == [1, 1]
    assert set(build.previous) == {'c00-', 'c01-'}
    assert [check['id'] for check in build.previous['c00-']['checks']] == [
        check['id'] for check in group_reply(build.groups[0])['shard_checks']['checks']]


def test_a_group_keeps_every_mapping_the_reviewed_manifest_made_and_hears_all_lost_ones_at_once():
    """v24: c01 dropped c01-qa-boot from one criterion per round; each merge reported only the first."""
    from dataclasses import replace

    first, second = make_criterion(1), make_criterion(2)
    group = CheckGroup('c01-', (first, second))
    checks = [{'id': 'c01-qa-boot', 'argv': ['check', 'c01-qa-boot']}, {'id': 'c01-other', 'argv': ['check', 'c01-other']}]
    kept = replace(Inheritance(), mapped={first.id: frozenset({'c01-qa-boot'}), second.id: frozenset({'c01-qa-boot'})})
    reply = {'shard_checks': {'checks': checks, 'criterion_checks': {first.id: ['c01-other'], second.id: ['c01-other']}}}
    with pytest.raises(_ResponseReferenceError) as caught:
        validate_group(reply, group=group, summary=SUMMARY, inherited=kept)
    [error] = [error for error in caught.value.errors if error['code'] == 'inherited_mapping_missing']
    assert error['missing'] == {first.id: ['c01-qa-boot'], second.id: ['c01-qa-boot']}
    reply['shard_checks']['criterion_checks'] = {first.id: ['c01-qa-boot', 'c01-other'], second.id: ['c01-qa-boot']}
    validate_group(reply, group=group, summary=SUMMARY, inherited=kept)


def test_lost_criterion_mappings_are_all_named_in_one_rejection():
    from coordinare.services.environment_obligations import _preserve_criterion_checks
    previous = SimpleNamespace(criterion_checks={'S0000000000000001': ['c01-qa-boot'], 'S0000000000000002': ['c01-qa-boot']})
    current = SimpleNamespace(criterion_checks={'S0000000000000001': [], 'S0000000000000002': []})
    with pytest.raises(EnvironmentDiscoveryError) as caught:
        _preserve_criterion_checks(cast('Any', current), cast('Any', previous), set())
    assert 'S0000000000000001 must still include c01-qa-boot; S0000000000000002 must still include c01-qa-boot' in str(caught.value)


def test_the_global_author_hears_of_a_criterion_id_and_a_dropped_obligation_in_its_own_phase():
    """v25: both surfaced only at the merge, one per round, until the rounds ran out."""
    criterion = make_criterion(1)
    merge = discovery_module._CandidateValidator.__new__(discovery_module._CandidateValidator)
    merge.discovery = SimpleNamespace(finding_responses=[])  # type: ignore[assignment]
    merge.budget = SimpleNamespace(finding_ledger=None, executed_manifests=[], retirable_checks=frozenset())
    merge.construction = SimpleNamespace(budget=SimpleNamespace(scope_contract=scope_of([criterion])),
                                         capabilities=SimpleNamespace(runtime=None, platform='linux/aarch64'))
    merge.required_ids = {'requirements': set(), 'checks': {'toolchain', 'c00-owned'}, 'install': set(),
                          'services': {'billingvendor-mock'}}
    merge.obligation_ledger = discovery_module._ObligationLedger()
    check = discovery_module._global_rules(merge)
    with pytest.raises(ValidationError) as caught:
        check(global_part(checks=[{'id': criterion.id, 'argv': ['true']}]))
    feedback = {item['code']: item for item in _validation_feedback(caught.value)}
    assert set(feedback) == {'scope_id_collision', 'global_obligation_removed'}
    assert feedback['global_obligation_removed']['unavailable'] == ['billingvendor-mock', 'toolchain']
    # v29: the colliding records are named, so only they are renamed; criterion ids are the daemon's own.
    assert feedback['scope_id_collision']['unavailable'] == [criterion.id]
    kept = global_part(services=[{'id': 'billingvendor-mock', 'start': {'id': 'm-start', 'argv': ['true']},
                                  'health': {'id': 'm-health', 'argv': ['true']}, 'stop': {'id': 'm-stop', 'argv': ['true']}}])
    assert check(kept) == kept


def _response_author(count):
    from tests.unit.test_353_review_correction_contract import ledger

    merge = discovery_module._CandidateValidator.__new__(discovery_module._CandidateValidator)
    merge.budget = AttemptBudget()
    merge.budget.finding_ledger = ledger(count)
    merge.discovery = cast('Any', BindingInspection())
    merge.discovery.name = 'discovery'
    merge.discovery.delta = False
    merge.construction = SimpleNamespace(budget=merge.budget,
                                         capabilities=SimpleNamespace(runtime=None, platform='linux/aarch64'))
    merge.required_ids = {}
    merge.obligation_ledger = discovery_module._ObligationLedger()
    return merge


def test_global_author_corrects_credential_and_environment_references_before_check_groups_run():
    from coordinare_service_inference.environment.models import EnvironmentManifest

    from coordinare.services.environment_findings import (
        FindingValidationError,
        validate_finding_responses,
    )
    from tests.unit.env_manifest_fixture import reviewed_metadata

    merge = _response_author(3)
    validate = discovery_module._global_rules(merge)
    manifest = global_part(activation={'env': {'WAREHOUSE_HOST': 'localhost', 'toolchain': 'enabled'}},
        local_credentials=[{'name': 'WAREHOUSE_TOKEN', 'service': 'store', 'purpose': 'Local access'}],
        services=[{'id': 'store', 'start': {'id': 'launch', 'argv': ['start']},
                   'health': {'id': 'ready', 'argv': ['ping']}, 'stop': {'id': 'halt', 'argv': ['stop']}}])
    targets = [['c00-query', 'WAREHOUSE_TOKEN', 'store'], ['ready', 'toolchain'],
               ['c101ab-load', 'WAREHOUSE_TOKEN', 'WAREHOUSE_HOST']]
    responses = [{'finding_id': f'F{i:04}', 'rationale': 'Configured the store', 'sources': ['guide'],
                  'affected_ids': ids} for i, ids in enumerate(targets, 1)]
    reply = {'manifest': manifest, 'finding_responses': responses}
    with pytest.raises(FindingValidationError) as caught:
        discovery_module._validate_phase_declaration(merge.discovery, reply, validate)
    [error] = discovery_module._declaration_feedback(caught.value, merge.discovery, merge.budget)
    assert error['code'] == 'review_findings_invalid'
    assert error['location'] == ['finding_responses', '0', 'affected_ids']
    assert all(name in error['guidance'] for name in ('F0001', 'F0003', 'WAREHOUSE_TOKEN', 'WAREHOUSE_HOST'))
    assert all(name not in error['guidance'] for name in ('F0002', 'c00-query', 'c101ab-load'))
    assert caught.value.global_owned and 'credential' in error['guidance']
    assert targets[0] == ['c00-query', 'WAREHOUSE_TOKEN', 'store']
    responses[0]['affected_ids'] = ['c00-query', 'store', 'c101ab-load']
    responses[2]['affected_ids'] = []
    discovery_module._validate_phase_declaration(merge.discovery, reply, validate)
    # Group checks and citations can arrive later. The merge must still verify both.
    def combined(checks):
        data = reviewed_metadata(checks=manifest['checks'] + checks, services=manifest['services'])
        return EnvironmentManifest.model_validate(data['environment_manifest'])

    with pytest.raises(FindingValidationError) as final:
        validate_finding_responses(merge.discovery.finding_responses, ledger=merge.budget.finding_ledger,
                                   inspected={}, manifest=combined([]))
    assert 'unread sources guide' in str(final.value) and 'c101ab-load' in str(final.value)
    groups = [{'id': 'c00-query', 'argv': ['query']}, {'id': 'c101ab-load', 'argv': ['load']}]
    validate_finding_responses(merge.discovery.finding_responses, ledger=merge.budget.finding_ledger,
                               inspected={'guide': 'a' * 64}, manifest=combined(groups))


@pytest.mark.asyncio
async def test_restart_replaces_only_the_global_part_with_obsolete_response_targets(monkeypatch):
    merge = _response_author(1)
    attempt = SimpleNamespace(budget=merge.budget, discovery=merge.discovery, chat=None, messages=[])
    phases = []

    async def phase(*, inspection, validate, **_kwargs):
        phases.append(1)
        reply = {'manifest': global_part(), 'finding_responses': [
            {'finding_id': 'F0001', 'sources': ['guide'], 'rationale': 'Checked', 'affected_ids': ['toolchain']}]}
        discovery_module._validate_phase_declaration(inspection, reply, validate)
        return reply['manifest'], {}

    monkeypatch.setattr(discovery_module, '_phase', phase)
    await discovery_module._global_part(attempt, merge)
    merge.budget.executable_parts['global']['global']['finding_responses'][0]['affected_ids'] = ['APP_KEY']
    for _ in range(2):
        assert await discovery_module._global_part(attempt, merge) == global_part()
        assert merge.discovery.finding_responses[0].affected_ids == ['toolchain']
    assert phases == [1, 1]


def test_without_the_attempt_validator_the_global_part_keeps_only_its_own_rules():
    assert discovery_module._global_rules(lambda data: data) is validate_global



@pytest.mark.parametrize(('changes', 'code', 'command_id', 'unavailable'), [
    ({'activation': {'env': {'DOCKER_CONFIG': '{scratch}/docker'}}}, 'runtime_env_reserved', 'activation', ['DOCKER_CONFIG']),
    ({'services': [{**service(), 'stop': {'id': 'database-stop', 'argv': ['true'], 'required': False}}]},
     'scope_required_service', 'database', ['database-stop']),
    ({'services': [{**service(), 'health': {'id': 'database-health', 'argv': ['true'], 'scope': ['ci']}}]},
     'service_scope_mismatch', 'database', ['database-health']),
    ({'checks': [{'id': 'toolchain', 'argv': ['true']}, {'id': 'toolchain', 'argv': ['false']}]},
     'duplicate_command_ids', None, ['toolchain']),
])
def test_record_rules_reach_the_global_author_in_its_own_phase_with_the_ids_they_name(changes, code, command_id, unavailable):
    """v28: DOCKER_CONFIG in activation and an optional stop on a required service reached the merge unlocated."""
    merge = discovery_module._CandidateValidator.__new__(discovery_module._CandidateValidator)
    merge.discovery = SimpleNamespace(finding_responses=[])  # type: ignore[assignment]
    merge.budget = SimpleNamespace(finding_ledger=None, executed_manifests=[], retirable_checks=frozenset())
    merge.construction = SimpleNamespace(budget=SimpleNamespace(scope_contract=None),
                                         capabilities=SimpleNamespace(runtime=object(), platform='linux/aarch64'))
    merge.required_ids = {}
    with pytest.raises(ValidationError) as caught:
        discovery_module._global_rules(merge)(global_part(**changes))
    [feedback] = _validation_feedback(caught.value)
    assert (feedback['code'], feedback.get('command_id'), feedback['unavailable']) == (code, command_id, unavailable)
    assert feedback['guidance']


def test_a_part_duplicate_decision_left_open_is_corrected_by_its_reviewer():
    """v33: an open duplicate decision reached the combined review, which no reviewer can correct, and held."""
    from coordinare.services.environment_shard_construction import ReviewIds, validate_review_part

    decision = {'finding_id': 'F0002', 'status': 'open', 'rationale': 'Same gap as F0001', 'sources': ['a.md'],
                'duplicate_of': 'F0001'}
    data = {'assessment': {'findings': [], 'decisions': [decision], 'capability_unavailable': False,
                           'verdict': 'revise', 'rationale': 'gap', 'sources': ['a.md']}}
    inspection = SimpleNamespace(inputs={'a.md': 'a' * 64})
    with pytest.raises(_ResponseReferenceError) as caught:
        validate_review_part(data, inspection=inspection, owned=['F0002'], capacity=4, known=ReviewIds(retained=['F0001', 'F0002']))
    assert [error['location'] for error in caught.value.errors] == [['assessment', 'decisions', '0', 'status']]
    decision['duplicate_of'] = 'F0009'
    with pytest.raises(_ResponseReferenceError) as caught:
        validate_review_part(data, inspection=inspection, owned=['F0002'], capacity=4, known=ReviewIds(retained=['F0001', 'F0002']))
    assert ['assessment', 'decisions', '0', 'duplicate_of'] in [error['location'] for error in caught.value.errors]
    decision.update(status='resolved', duplicate_of='F0001')
    data['assessment']['verdict'] = 'accept'
    validate_review_part(data, inspection=inspection, owned=['F0002'], capacity=4, known=ReviewIds(retained=['F0001', 'F0002']))


def test_a_requirement_sharing_a_check_id_is_its_own_correction_and_never_locked():
    """v35: a requirement and a check shared ids; called a criterion collision, the author renamed the checks."""
    merge = discovery_module._CandidateValidator.__new__(discovery_module._CandidateValidator)
    merge.discovery = SimpleNamespace(finding_responses=[])  # type: ignore[assignment]
    merge.budget = SimpleNamespace(finding_ledger=None, executed_manifests=[], retirable_checks=frozenset())
    merge.construction = SimpleNamespace(budget=SimpleNamespace(scope_contract=None), capabilities=SimpleNamespace(runtime=None, platform='linux/aarch64'))
    merge.required_ids = {}
    requirement = {'id': 'toolchain', 'description': 'zog 7', 'source': 'README.md', 'checks': ['toolchain']}
    with pytest.raises(ValidationError) as caught:
        discovery_module._global_rules(merge)(global_part(requirements=[requirement]))
    [feedback] = _validation_feedback(caught.value)
    assert (feedback['code'], feedback['unavailable']) == ('record_id_collision', ['toolchain'])
    assert 'Rename the requirement' in feedback['guidance']
    construction = SimpleNamespace(budget=SimpleNamespace(scope_contract=None))
    lockable = discovery_module._without_criterion_ids(global_part(requirements=[requirement]), construction)
    assert lockable['requirements'] == [] and lockable['checks'] == []



@pytest.mark.parametrize('mapping', [{'S0000000000000000': ['toolchain']}, [], None])
def test_the_global_parts_criterion_mappings_are_set_aside_not_corrected(mapping):
    """v37: the repair's global author spent its last schema repairs on criterion_checks alone."""
    data = global_part(criterion_checks=mapping)
    assert validate_global(data)['criterion_checks'] == {}


def _with_toolchain_copy(monkeypatch):
    """c00 also writes an identical copy of the global toolchain check, with a longer timeout."""
    original = FakeBuild.author_all

    async def author_all(self, *, summary, probes, groups=None, concurrency=None):
        parts = await original(self, summary=summary, probes=probes, groups=groups, concurrency=concurrency)
        if 'c00-' in parts:
            group, part = parts['c00-']
            data = part.model_dump(mode='json')
            data['checks'].append({'id': 'c00-toolchain', 'argv': ['true'], 'timeout_seconds': 600})
            data['criterion_checks'] = {criterion: [*ids, 'c00-toolchain'] for criterion, ids in data['criterion_checks'].items()}
            parts['c00-'] = (group, ShardChecks.model_validate(data))
        return parts

    monkeypatch.setattr(FakeBuild, 'author_all', author_all)


@pytest.mark.asyncio
async def test_a_folded_group_copy_survives_into_the_global_part_a_revision_restarts_from(monkeypatch):
    """A revision rebuilds the global author's conversation from build.global_part; it must carry the folded copy's
    longer timeout and remapped requirement references, or the revision would restore the stale declaration."""
    _with_toolchain_copy(monkeypatch)
    requirement = {'id': 'req-tool', 'description': 'tool', 'source': 'README.md', 'checks': ['c00-toolchain']}
    merged, build, _phases, _messages = await merge_with(monkeypatch, lambda data: data,
                                                         global_data=global_part(requirements=[requirement]))
    assert 'c00-toolchain' not in {check['id'] for check in merged['checks']}
    assert build.global_part['checks'] == [{'id': 'toolchain', 'argv': ['true'], 'depends_on': [], 'timeout_seconds': 600,
                                            'required': True}]
    assert build.global_part['requirements'][0]['checks'] == ['toolchain']
    assert build.global_part['criterion_checks'] == {}


@pytest.mark.asyncio
async def test_a_pinned_copy_folds_and_its_obligation_moves_to_the_kept_id(monkeypatch):
    """e2e-07: two once-distinct copies were both pinned, then made identical; neither could be folded or removed, and
    every merge round failed. A required copy now folds, and the pin follows it to the identical kept command."""
    _with_toolchain_copy(monkeypatch)
    required_ids: dict[str, set[str]] = {'checks': {'c00-toolchain', 'toolchain'}}

    def validate(data):
        current = {check['id'] for check in data['checks']}
        if not required_ids['checks'] <= current:
            raise EnvironmentDiscoveryError('required obligation removed during repair', code='obligation_removed')
        return data

    ledger = discovery_module._ObligationLedger()
    ledger.coverage['req-tool'] = {'c00-toolchain'}
    merged, _build, _phases, _messages = await merge_with(monkeypatch, validate, required_ids=required_ids,
                                                          obligation_ledger=ledger)
    assert 'c00-toolchain' not in {check['id'] for check in merged['checks']}
    assert required_ids['checks'] == {'toolchain'}
    assert ledger.coverage['req-tool'] == {'toolchain'}


@pytest.mark.asyncio
async def test_a_finding_response_naming_a_folded_copy_now_names_the_kept_check(monkeypatch):
    from coordinare_service_inference.environment.findings import FindingResponse

    _with_toolchain_copy(monkeypatch)
    seen: list[list[str]] = []
    response = FindingResponse.model_validate({'finding_id': 'F0001', 'rationale': 'r', 'sources': ['README.md'],
                                               'affected_ids': ['c00-toolchain', 'toolchain']})

    def validate(data):
        seen.append(list(attempt_ref[0].discovery.finding_responses[0].affected_ids))
        return data

    attempt_ref: list = []
    real_divided = discovery_module._divided_candidate

    async def capture(build, attempt, validate_fn):
        attempt.discovery.finding_responses = [response]
        attempt_ref.append(attempt)
        return await real_divided(build, attempt, validate_fn)

    monkeypatch.setattr(discovery_module, '_divided_candidate', capture)
    await merge_with(monkeypatch, validate)
    assert seen == [['toolchain']]



@pytest.mark.asyncio
async def test_a_rejected_rounds_fold_never_lingers_in_the_next_rounds_responses(monkeypatch):
    from coordinare_service_inference.environment.findings import FindingResponse

    original = FakeBuild.author_all
    rounds: list[int] = []

    async def author_all(self, *, summary, probes, groups=None, concurrency=None):
        parts = await original(self, summary=summary, probes=probes, groups=groups, concurrency=concurrency)
        rounds.append(1)
        if 'c00-' in parts:
            group, part = parts['c00-']
            data = part.model_dump(mode='json')
            # Round one copies the global toolchain check; the redo makes it a distinct check.
            argv = ['true'] if len(rounds) == 1 else ['true', 'distinct']
            data['checks'].append({'id': 'c00-toolchain', 'argv': argv})
            parts['c00-'] = (group, ShardChecks.model_validate(data))
        return parts

    monkeypatch.setattr(FakeBuild, 'author_all', author_all)
    response = FindingResponse.model_validate({'finding_id': 'F0001', 'rationale': 'r', 'sources': ['README.md'],
                                               'affected_ids': ['c00-toolchain']})
    seen: list[list[str]] = []
    calls: list[int] = []
    criterion = make_criterion(1).id
    real_divided = discovery_module._divided_candidate
    holder: list = []

    async def capture(build, attempt, validate_fn):
        attempt.discovery.finding_responses = [response]
        holder.append(attempt)
        return await real_divided(build, attempt, validate_fn)

    def validate(data):
        calls.append(1)
        seen.append(list(holder[0].discovery.finding_responses[0].affected_ids))
        if len(calls) == 1:
            raise EnvironmentDiscoveryError(f'criterion "{criterion}" needs a working check', code='obligation_removed')
        return data

    monkeypatch.setattr(discovery_module, '_divided_candidate', capture)
    await merge_with(monkeypatch, validate)
    assert seen == [['toolchain'], ['c00-toolchain']]



@pytest.mark.asyncio
async def test_a_rejected_promoted_check_goes_back_to_its_source_groups_and_releases_its_pin(monkeypatch):
    """Review r2 of promotion: an error naming only the promoted id reached no group, and the global author could not
    remove a check it never wrote once the validator had pinned it."""
    original = FakeBuild.author_all
    rounds: list[int] = []

    async def author_all(self, *, summary, probes, groups=None, concurrency=None):
        parts = await original(self, summary=summary, probes=probes, groups=groups, concurrency=concurrency)
        rounds.append(1)
        for prefix in ('c00-', 'c01-'):
            if prefix in parts and len(rounds) == 1:
                group, part = parts[prefix]
                data = part.model_dump(mode='json')
                data['checks'].append({'id': f'{prefix}suite', 'argv': ['suite']})
                parts[prefix] = (group, ShardChecks.model_validate(data))
        return parts

    monkeypatch.setattr(FakeBuild, 'author_all', author_all)
    required_ids: dict[str, set[str]] = {'checks': set()}
    calls: list[int] = []

    def validate(data):
        calls.append(1)
        required_ids['checks'].update(check['id'] for check in data['checks'])
        if len(calls) == 1:
            raise EnvironmentDiscoveryError('required obligation removed during repair: suite', code='obligation_removed')
        return data

    merged, build, _phases, _messages = await merge_with(monkeypatch, validate, required_ids=required_ids)
    assert build.rounds[1] == ['c00-', 'c01-']
    assert all('merge_errors' in build.briefs[1][prefix] for prefix in ('c00-', 'c01-'))
    assert _phases == [1]  # the global author was not asked to correct a check it never wrote
    assert 'suite' not in required_ids['checks']
    assert 'suite' not in {check['id'] for check in merged['checks']}



def test_a_promoted_id_is_attributed_only_where_feedback_names_it_as_an_id():
    group = CheckGroup('c00-', ())
    part = ShardChecks.model_validate({'checks': [], 'criterion_checks': {}})
    parts = {'c00-': (group, part)}
    promoted = {'source': ['c00-source', 'c01-source']}
    prose = EnvironmentDiscoveryError('discovery requirement cites unread source', code='source_identity')
    assert discovery_module._attributed([{'location': [], 'code': 'source_identity', 'guidance': str(prose)}], prose,
                                        parts, promoted) == []
    named = [{'location': [], 'code': 'runtime_env_reserved', 'command_id': 'source'}]
    assert discovery_module._attributed(named, ValueError(), parts, promoted) == [group]
    listed = EnvironmentDiscoveryError('required obligation removed during repair: other, source', code='obligation_removed')
    assert discovery_module._attributed([], listed, parts, promoted) == [group]


def _rollback(*, required, coverage, ledger_checks=(), after_required, after_coverage, after_checks=(), unfolded):
    """Runs a rejected round's rollback with the real validator's locking step."""
    from types import SimpleNamespace

    from coordinare_service_inference.environment.models import Command

    ledger = discovery_module._ObligationLedger()
    ledger.coverage.update({name: set(ids) for name, ids in coverage.items()})
    ledger.checks.update({identifier: Command.model_validate({'id': identifier, 'argv': ['x']}) for identifier in ledger_checks})
    required_ids = {'requirements': set(), 'install': set(), 'checks': set(required), 'services': set()}
    attempt = SimpleNamespace(required_ids=required_ids, obligation_ledger=ledger)
    validator = discovery_module._CandidateValidator(
        discovery=SimpleNamespace(inputs={}), construction=SimpleNamespace(budget=SimpleNamespace(scope_contract=None)),
        required_ids=required_ids, prior_manifests=[], obligation_ledger=ledger, budget=SimpleNamespace(executed_manifests=[], retirable_checks=frozenset()))
    before = discovery_module._fold_state(attempt)
    required_ids['checks'] = set(after_required)
    ledger.coverage = {name: set(ids) for name, ids in after_coverage.items()}
    ledger.checks.update({identifier: Command.model_validate({'id': identifier, 'argv': ['y'], 'scope': ['ci']})
                          for identifier in after_checks})
    discovery_module._undo_folds(attempt, before, validator, unfolded)
    return required_ids, ledger


def _check(identifier, *argv):
    return {'id': identifier, 'argv': list(argv or ['x'])}


def test_rollback_locks_what_the_unfolded_candidate_names():
    unfolded = {'checks': [_check('c00-suite'), _check('c01-suite'), _check('toolchain')],
                'requirements': [{'id': 'req-new', 'description': 'd', 'source': 'README.md',
                                  'checks': ['c00-suite', 'toolchain']}]}
    required, ledger = _rollback(required=[], coverage={}, after_required=['suite'],
                                 after_coverage={'req-new': {'suite', 'toolchain'}}, after_checks=['suite'], unfolded=unfolded)
    assert ledger.coverage == {'req-new': {'c00-suite', 'toolchain'}}
    assert 'suite' not in required['checks'] and {'c00-suite', 'c01-suite'} <= required['checks']
    assert 'suite' not in ledger.checks


def test_rollback_never_records_coverage_the_validator_would_skip():
    """Review r5/r6: a requirement listing a missing or colliding check is not recorded; its entry stays as before."""
    unfolded = {'checks': [_check('c00-copy'), _check('c01-conflict')],
                'services': [{'id': 'c01-conflict', 'start': _check('s-start'), 'health': _check('s-health'),
                              'stop': _check('s-stop')}],
                'requirements': [{'id': 'req', 'description': 'd', 'source': 'README.md',
                                  'checks': ['c00-copy', 'c01-conflict']}]}
    _required, ledger = _rollback(required=['c00-copy'], coverage={'req': {'c00-copy'}}, after_required=['toolchain'],
                                  after_coverage={'req': {'toolchain'}}, unfolded=unfolded)
    assert ledger.coverage == {'req': {'c00-copy'}}


def test_rollback_keeps_the_earlier_state_when_the_unfolded_candidate_would_be_refused():
    unfolded = {'checks': [_check('other')], 'requirements': []}
    required, ledger = _rollback(required=['c00-copy'], coverage={'req': {'c00-copy'}}, after_required=['toolchain'],
                                 after_coverage={'req': {'toolchain'}}, unfolded=unfolded)
    assert required['checks'] == {'c00-copy'} and ledger.coverage == {'req': {'c00-copy'}}



def test_a_credential_or_variable_name_never_attributes_a_promoted_check():
    """Review r7: identical c00-DB_URL and c01-DB_URL promote to DB_URL; a DB_URL credential error is global."""
    group = CheckGroup('c00-', ())
    parts = {'c00-': (group, ShardChecks.model_validate({'checks': [], 'criterion_checks': {}}))}
    promoted = {'DB_URL': ['c00-DB_URL', 'c01-DB_URL']}
    for code in ('local_credential_invalid', 'runtime_env_reserved'):
        errors = [{'location': [], 'code': code, 'unavailable': ['DB_URL'], 'command_id': 'activation'}]
        assert discovery_module._attributed(errors, ValueError(), parts, promoted) == []
    reserved = [{'location': [], 'code': 'runtime_env_reserved', 'unavailable': ['DOCKER_HOST'], 'command_id': 'DB_URL'}]
    assert discovery_module._attributed(reserved, ValueError(), parts, promoted) == [group]


def test_a_rejected_round_never_retains_a_global_copy_dropped_for_an_executed_check():
    """Review: rollback locked the unfolded candidate, so the dropped copy became retained and no later round could
    drop it again; every round then repeated the duplicate until the merge rounds ran out."""
    from coordinare.services.environment_shard_construction import FoldPolicy, merge_parts

    global_data = {'checks': [_check('env-ruby', 'ruby'), _check('suite-copy', 'suite')]}
    parts = [ShardChecks.model_validate({'checks': [_check('c00-suite', 'suite')], 'criterion_checks': {'S1': ['c00-suite']}})]
    folded: dict[str, str] = {}
    merge_parts(global_data, parts, folded=folded, policy=FoldPolicy(executed={'c00-suite'}))
    assert folded == {'suite-copy': 'c00-suite'}
    unfolded = discovery_module._unfolded(global_data, parts, folded)
    assert [check['id'] for check in unfolded['checks']] == ['env-ruby', 'c00-suite']
    _required, ledger = _rollback(required=[], coverage={}, after_required=[], after_coverage={}, unfolded=unfolded)
    assert 'suite-copy' not in ledger.checks
    again: dict[str, str] = {}
    merge_parts(global_data, parts, folded=again, policy=FoldPolicy(executed={'c00-suite'}, retained=ledger.checks))
    assert again == {'suite-copy': 'c00-suite'}


def _groups(*prefixes):
    return {prefix: (CheckGroup(prefix, ()), ShardChecks.model_validate({'checks': [], 'criterion_checks': {}}))
            for prefix in prefixes}


def test_a_duplicate_of_a_global_copy_and_an_executed_group_check_goes_to_the_global_author():
    """Review r2 of the e2e-12 fix: a copy that may not be dropped (the last global check, or one a criterion maps to)
    was sent only to c00, which must keep its executed check; every round repeated it until the merge rounds ran out."""
    errors = [{'location': [], 'code': 'duplicate_command_content', 'guidance': 'Keep one of the two.',
               'pairs': [['suite-copy', 'c00-suite']]}]
    parts = _groups('c00-', 'c01-')
    judged = discovery_module._group_errors(errors, {'c00-suite'})
    assert discovery_module._attributed(judged, ValueError(), parts) == []
    assert discovery_module.GLOBAL_COPY_GUIDANCE in errors[0]['guidance']


def test_only_the_pairs_a_group_can_correct_send_it_back():
    errors = [{'location': [], 'code': 'duplicate_command_content', 'guidance': 'Keep one of the two.',
               'pairs': [['c01-lint', 'c00-lint'], ['suite-copy', 'c00-suite']]},
              {'location': [], 'code': 'duplicate_command_content', 'pairs': [['new-copy', 'c01-new']]}]
    parts = _groups('c00-', 'c01-', 'c02-')
    judged = discovery_module._group_errors(errors, {'c00-suite', 'c00-lint'})
    # c01-new never ran, so its group may still drop it; c00-lint is executed, but its pair is between two groups.
    assert [group.prefix for group in discovery_module._attributed(judged, ValueError(), parts)] == ['c00-', 'c01-']
    assert judged[0]['pairs'] == [['c01-lint', 'c00-lint']]
    assert discovery_module.GLOBAL_COPY_GUIDANCE in errors[0]['guidance']
    assert discovery_module.GLOBAL_COPY_GUIDANCE not in (errors[1].get('guidance') or '')


def _duplicate_error(*pairs):
    from pydantic import ValidationError
    from pydantic_core import PydanticCustomError
    return ValidationError.from_exception_data('EnvironmentManifestProposal', [
        {'type': PydanticCustomError('duplicate_command_content', 'duplicate', {'pairs': [list(pair) for pair in pairs]}),
         'loc': (), 'input': None}])


def test_a_rejected_round_unpins_a_global_copy_its_duplicate_names():
    """Review r3 of the e2e-12 fix: the validator pinned a required suite-copy before rejecting the duplicate, so the
    removal the guidance then asked for was refused as global_obligation_removed until the schema budget ran out."""
    exc = _duplicate_error(('suite-copy', 'c00-suite'), ('c01-lint', 'c00-lint'))
    copies = discovery_module._global_copies(exc, {'c00-suite', 'c00-lint'})
    assert copies == {'suite-copy'}
    global_data = {'checks': [_check('suite-copy', 'suite')]}
    parts = [ShardChecks.model_validate({'checks': [_check('c00-suite', 'suite')], 'criterion_checks': {'S1': ['c00-suite']}})]
    unfolded = discovery_module._unfolded(global_data, parts, {}, copies)
    assert [check['id'] for check in unfolded['checks']] == ['c00-suite']
    required, ledger = _rollback(required=['c00-suite'], coverage={}, after_required=['c00-suite', 'suite-copy'],
                                 after_coverage={}, after_checks=['suite-copy'], unfolded=unfolded)
    assert 'suite-copy' not in required['checks'] and 'c00-suite' in required['checks']
    assert 'suite-copy' not in ledger.checks


def test_a_duplicate_a_group_can_fix_unpins_nothing():
    assert discovery_module._global_copies(_duplicate_error(('c01-lint', 'c00-lint')), {'c00-lint'}) == set()
    assert discovery_module._global_copies(_duplicate_error(('lint-copy', 'c00-lint')), set()) == set()
    assert discovery_module._global_copies(ValueError('x'), {'c00-lint'}) == set()


def test_a_coverage_change_names_the_requirement_and_the_checks_it_must_keep():
    from coordinare_service_inference.environment.models import Command
    ledger = discovery_module._ObligationLedger()
    ledger.coverage['req-mock'] = {'check-rails-boot', 'check-mock'}
    data = {'checks': [Command.model_validate({'id': 'check-rails-boot', 'argv': ['x']}).model_dump(mode='json')],
            'requirements': [{'id': 'req-mock', 'description': 'd', 'source': 'README.md', 'checks': ['check-rails-boot']}]}
    with pytest.raises(EnvironmentDiscoveryError) as refused:
        ledger.record(data)
    assert refused.value.code == 'obligation_removed'
    assert 'requirement req-mock must keep checks check-mock' in str(refused.value)


def test_a_coverage_change_naming_a_group_check_still_goes_to_the_global_author():
    """Review: naming c00-0 in the message routed the correction to c00, which cannot change requirements, until the
    merge rounds ran out."""
    from coordinare_service_inference.environment.models import Command
    ledger = discovery_module._ObligationLedger()
    ledger.coverage['req-tool'] = {'toolchain', 'c00-0'}
    data = {'checks': [Command.model_validate({'id': identifier, 'argv': ['x']}).model_dump(mode='json')
                       for identifier in ('toolchain', 'c00-0')],
            'requirements': [{'id': 'req-tool', 'description': 'd', 'source': 'README.md', 'checks': ['toolchain']}]}
    with pytest.raises(EnvironmentDiscoveryError) as refused:
        ledger.record(data)
    assert 'c00-0' in str(refused.value)
    errors = [{'location': [], 'code': refused.value.code, 'guidance': str(refused.value)}]
    assert discovery_module._attributed(errors, refused.value, _groups('c00-', 'c01-')) == []


def test_execution_fixes_required_checks_and_required_services_commands_only():
    from coordinare_service_inference.environment.models import EnvironmentManifest

    from coordinare.services.environment_obligations import fixed_command_ids
    from tests.unit.test_351_environment_discovery import candidate

    data = candidate()
    data['checks'].append({'id': 'optional-lint', 'argv': ['lint'], 'required': False})
    manifest = EnvironmentManifest.model_validate(data)
    required = {check.id for check in manifest.checks if check.required}
    assert fixed_command_ids([manifest]) == required and 'optional-lint' not in required
    assert fixed_command_ids([]) == frozenset()


def _revision(fixed):
    from types import SimpleNamespace
    messages: list[dict[str, str]] = []
    ledger = discovery_module._ObligationLedger(fixed=frozenset(fixed))
    assessment = SimpleNamespace(rationale='r', sources=[], finding_ledger=SimpleNamespace(model_dump=lambda **_: {}))
    discovery_module._append_coverage_revision(messages, {}, assessment, {'checks': {'check-npm'}}, ledger)
    return json.loads(messages[-1]['content'])


def test_a_revision_after_execution_names_the_fixed_commands_and_how_to_answer_findings_about_them():
    """Dettmore e2e-14: told to revise linked commands in place, the revision rewrote fixed check-npm and
    c00-checkpoint-write-read-active, and preservation refused every merge round."""
    revision = _revision({'check-npm', 'c00-checkpoint-write-read-active'})
    assert revision['coverage_revision']['fixed_ids'] == ['c00-checkpoint-write-read-active', 'check-npm']
    assert 'except fixed_ids' in revision['instruction'] and discovery_module.FIXED_REVISION in revision['instruction']
    before = _revision(())
    assert 'fixed_ids' not in before['coverage_revision'] and 'fixed_ids' not in before['instruction']


@pytest.mark.asyncio
async def test_a_check_author_is_told_which_of_its_checks_execution_fixed(monkeypatch):
    from coordinare.services import environment_shard_construction as construction_module
    from coordinare.services.environment_shard_construction import DividedConstruction
    from coordinare.services.environment_shard_scope import AgentContext

    briefs: list[dict] = []

    async def agent(_context, _inspection, messages, task):
        briefs.append(json.loads(messages[1]['content']))
        return task.validate(group_reply(group))

    monkeypatch.setattr(construction_module, 'SourceInspection', BindingInspection)
    monkeypatch.setattr(construction_module, 'run_agent', agent)
    group = CheckGroup('c00-', (make_criterion(1),))
    budget = AttemptBudget(max_calls=1024, max_reads=8192, max_coverage_revisions=8)
    scope = SimpleNamespace(all_inputs={'src/001.md': 'b' * 64}, definition=SimpleNamespace(criteria=list(group.criteria)))
    build = DividedConstruction(AgentContext(budget, None, None), [], None, scope, 4)
    executed = {'id': 'c00-0', 'argv': ['check', 'c00-0'], 'timeout_seconds': 300.0}
    build.fixed = {'c00-0': executed, 'c01-9': {'id': 'c01-9'}, 'check-npm': {'id': 'check-npm'}}
    # Review: after a rejected change, previous_part is the author's own changed check; fixed_checks never is.
    build.previous = {'c00-': {'checks': [{'id': 'c00-0', 'argv': ['changed']}], 'criterion_checks': {}}}
    await build.author(group, summary=SUMMARY, probes=[])
    assert briefs[-1]['fixed_checks'] == [executed]
    assert briefs[-1]['previous_part']['checks'][0]['argv'] == ['changed']
    build.fixed = {}
    build.feedback = {'c00-': {'merge_errors': [{'code': 'x'}]}}
    await build.author(group, summary=SUMMARY, probes=[])
    assert 'fixed_checks' not in briefs[-1]


def test_a_fixed_command_carries_the_longest_timeout_any_execution_gave_it():
    from coordinare_service_inference.environment.models import Command

    from coordinare.services.environment_obligations import fixed_commands

    def manifest(timeout):
        return SimpleNamespace(checks=[Command.model_validate({'id': 'suite', 'argv': ['rspec'],
                                                               'timeout_seconds': timeout})], services=[])

    assert fixed_commands([manifest(600), manifest(1800), manifest(900)])['suite']['timeout_seconds'] == 1800


def test_executions_that_fixed_a_command_differently_are_refused_before_authoring():
    """Review: a record that fails preservation against one execution would be handed to an author as fixed."""
    from coordinare_service_inference.environment.models import Command

    from coordinare.services.environment_obligations import fixed_commands

    def manifest(argv):
        return SimpleNamespace(checks=[Command.model_validate({'id': 'suite', 'argv': argv})], services=[])

    with pytest.raises(EnvironmentDiscoveryError) as refused:
        fixed_commands([manifest(['rspec']), manifest(['rspec', '--fail-fast'])])
    assert refused.value.code == 'execution_history_invalid' and 'suite' in str(refused.value)


def test_a_coverage_revision_carries_every_record_and_only_the_latest_review():
    """Dettmore e2e-20: the fourth revision carried a 328 KB review history and the 606 KB request was refused."""
    ledger = SimpleNamespace(model_dump=lambda **_: {'records': [{'id': 'F0001'}, {'id': 'F0002'}],
                                                     'reviews': [{'n': 1}, {'n': 2}, {'n': 3}]})
    messages: list[dict[str, str]] = []
    assessment = SimpleNamespace(rationale='r', sources=[], finding_ledger=ledger)
    discovery_module._append_coverage_revision(messages, {}, assessment, {}, discovery_module._ObligationLedger())
    carried = json.loads(messages[-1]['content'])['coverage_revision']['finding_ledger']
    assert carried == {'records': [{'id': 'F0001'}, {'id': 'F0002'}], 'reviews': [{'n': 3}]}


@pytest.mark.asyncio
async def test_a_reopened_scope_is_not_sent_again_in_full():
    """Dettmore e2e-21: the rescope message re-sent the whole ~500 KB contract and discovery passed its context limit."""
    contract = {'definition': {'criteria': [], 'padding': 'x' * 200_000}}
    rescoped = SimpleNamespace(all_inputs={}, definition=SimpleNamespace(criteria=[]))
    construction = SimpleNamespace(
        context=lambda: {'scope_contract': contract, 'scope_contract_digest': 'd' * 64, 'scope_mapping_instruction': 'm'},
        require_scope=lambda: rescoped)

    async def bind_verified(*_args, **_kwargs):
        return [{'path': 'a.md'}]

    attempt = SimpleNamespace(budget=SimpleNamespace(repair_delta=False), construction=construction, identity={},
                              discovery=SimpleNamespace(bind_verified=bind_verified),
                              messages=[{'role': 'system', 'content': ''}, {'role': 'user', 'content': '{}'}])
    build = SimpleNamespace(scope=None)
    assert await discovery_module._rescope(attempt, build) is build
    appended = json.loads(attempt.messages[-1]['content'])
    assert 'scope_contract' not in appended and appended['scope_contract_digest'] == 'd' * 64
    assert appended['bound_scope_inputs'] == [{'path': 'a.md'}]
    opening = json.loads(attempt.messages[1]['content'])
    assert 'scope_contract' not in opening and 'scope_criteria_index' in opening
    assert len(attempt.messages[-1]['content']) < 10_000
