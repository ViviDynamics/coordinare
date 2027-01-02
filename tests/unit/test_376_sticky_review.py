"""Maintainer ruling 2026-12-04 (issue 376): digest-keyed sticky review.

A finding, once resolved, stays resolved unless an input it was decided on changed, and a review part is run again
only when the inputs it cites changed. Large-monorepo runs flipped the same findings between resolved and open from
round to round and re-ran every part review each round.
"""
from __future__ import annotations

import copy
import json
from functools import partial
from types import SimpleNamespace

import pytest
from coordinare_service_inference.environment.models import CoverageAssessmentProposal

from coordinare.services import environment_discovery as discovery_module
from coordinare.services.environment_attempt import AttemptBudget
from coordinare.services.environment_review_memory import (
    loop_state,
    refuse_unchanged_reopens,
    remember_resolutions,
    reopen_refused,
)
from coordinare.services.environment_shard_construction import CheckGroup
from tests.unit.test_353_discovery_repair import PATH, Replies, candidate, run
from tests.unit.test_353_sharded_executable import FakeManifest, FakeRecord, make_criterion
from tests.unit.test_376_review_convergence import decision, finding, response, review


def revision(*finding_ids, manifest=None):
    return {'manifest': manifest or candidate(), 'finding_responses': [response(finding_id) for finding_id in finding_ids]}


@pytest.mark.asyncio
async def test_a_reopen_with_unchanged_inputs_is_refused_and_recorded():
    budget = AttemptBudget(max_coverage_revisions=8)
    replies = Replies([{'tool': 'read_file', 'path': PATH}, {'manifest': candidate()},
        review(verdict='revise', findings=[finding()]),
        revision('F0001'), review(verdict='revise', findings=[finding('A second obligation is uncovered')],
                                  decisions=[decision('F0001', 'resolved')]),
        # The candidate is unchanged, so F0001 cannot reopen: only F0002 was left, and it is resolved.
        revision('F0002'), review(verdict='revise', decisions=[decision('F0001', 'open'), decision('F0002', 'resolved')])])
    _, assessment = await run(replies, budget=budget)
    assert assessment.verdict == 'accept'
    last = assessment.finding_ledger.reviews[-1]
    assert {item.finding_id: item.status for item in last.decisions} == {'F0001': 'resolved', 'F0002': 'resolved'}
    rounds = budget.review_memory['coverage']['rounds']
    assert rounds[-1]['refused_reopens'] == ['F0001']
    assert budget.summary()['review_convergence']['coverage']['refused_reopens'] == ['F0001']
    assert len(replies.messages) == 7


@pytest.mark.asyncio
async def test_a_changed_input_lets_a_resolved_finding_reopen():
    changed = candidate()
    changed['checks'].append({'id': 'help', 'argv': ['zog', '--help'], 'required': False})
    budget = AttemptBudget(max_coverage_revisions=8)
    replies = Replies([{'tool': 'read_file', 'path': PATH}, {'manifest': candidate()},
        review(verdict='revise', findings=[finding()]),
        revision('F0001'), review(verdict='revise', findings=[finding('A second obligation is uncovered')],
                                  decisions=[decision('F0001', 'resolved')]),
        # F0001 named no record, so it was decided on the whole candidate, which has now changed.
        revision('F0002', manifest=changed),
        review(verdict='revise', decisions=[decision('F0001', 'open'), decision('F0002', 'resolved')]),
        revision('F0001', manifest=changed),
        review(decisions=[decision('F0001', 'resolved'), decision('F0002', 'resolved')])])
    _, assessment = await run(replies, budget=budget)
    statuses = [{item.finding_id: item.status for item in entry.decisions} for entry in assessment.finding_ledger.reviews]
    assert statuses[2] == {'F0001': 'open', 'F0002': 'resolved'}
    assert all('refused_reopens' not in entry for entry in budget.review_memory['coverage']['rounds'])


def test_a_reopen_is_refused_only_while_its_cited_records_are_unchanged():
    from coordinare_service_inference.environment.findings import FindingLedger

    from coordinare.services.environment_findings import ReviewSubject, apply_evidence_review

    commit = 'c' * 40
    digest = 'a' * 64
    subject = ReviewSubject(commit, 'd' * 64, {'check-a', 'check-b'})

    def proposal(verdict, findings=(), decisions=()):
        return CoverageAssessmentProposal.model_validate({'verdict': verdict, 'rationale': 'judged', 'sources': ['a.md'],
            'capability_unavailable': False, 'findings': list(findings), 'decisions': list(decisions)})

    raised = {'category': 'coverage', 'issue': 'check-a does not run the suite', 'sources': ['a.md'], 'affected_ids': ['check-a']}
    resolved = {'finding_id': 'F0001', 'status': 'resolved', 'rationale': 'fixed', 'sources': ['a.md'], 'duplicate_of': None}
    ledger = apply_evidence_review(FindingLedger(source_commit=commit), subject=subject,
                                   proposal=proposal('revise', [raised]), reviewer_inputs={'a.md': digest})
    ledger = apply_evidence_review(ledger, subject=subject, proposal=proposal('accept', decisions=[resolved]),
                                   reviewer_inputs={'a.md': digest})
    records = {'check-a': {'argv': ['suite']}, 'check-b': {'argv': ['other']}}

    def view(ids):
        return {identifier: records.get(identifier) for identifier in sorted(ids)}

    budget = AttemptBudget()
    state = loop_state(budget, 'coverage', 'identity')
    remember_resolutions(state, ledger, cited_ids=lambda record: record.proposal.affected_ids, view=view)
    reopen = [{**resolved, 'status': 'open'}]
    prior = {'F0001': resolved}
    kept, refused = refuse_unchanged_reopens(reopen, is_open=lambda item: item['status'] == 'open', prior=prior,
                                             refused_reopen=partial(reopen_refused, state, ledger, view=view))
    assert refused == ['F0001'] and kept == [resolved]
    # A record the finding does not name changing is not a changed input.
    records['check-b'] = {'argv': ['changed']}
    assert refuse_unchanged_reopens(reopen, is_open=lambda item: item['status'] == 'open', prior=prior,
                                    refused_reopen=partial(reopen_refused, state, ledger, view=view))[1] == ['F0001']
    records['check-a'] = {'argv': ['changed']}
    kept, refused = refuse_unchanged_reopens(reopen, is_open=lambda item: item['status'] == 'open', prior=prior,
                                             refused_reopen=partial(reopen_refused, state, ledger, view=view))
    assert refused == [] and kept == reopen
    # An identity change forgets every resolution digest: a reopen is then always allowed.
    records['check-a'] = {'argv': ['suite']}
    assert refuse_unchanged_reopens(reopen, is_open=lambda item: item['status'] == 'open', prior=prior, refused_reopen=partial(
        reopen_refused, loop_state(budget, 'coverage', 'other identity'), ledger, view=view))[1] == []


def accepted(decision_ids) -> CoverageAssessmentProposal:
    return CoverageAssessmentProposal.model_validate({'findings': [], 'capability_unavailable': False, 'verdict': 'accept',
        'rationale': 'judged', 'sources': ['a.md'],
        'decisions': [{'finding_id': fid, 'status': 'resolved', 'rationale': 'covered', 'sources': ['a.md'],
                       'duplicate_of': None} for fid in decision_ids]})


class DividedRounds:
    """Runs the divided executable review repeatedly over one budget, recording which parts called a model."""

    def __init__(self, monkeypatch) -> None:
        first, second = make_criterion(1), make_criterion(2)
        self.first, self.second = first, second
        self.groups = [CheckGroup('c00-', (first,)), CheckGroup('c01-', (second,))]
        self.budget = AttemptBudget(max_calls=1024, max_reads=8192, max_coverage_revisions=8)
        self.records: list = []
        self.calls: list[str] = []
        self.checks = [{'id': 'toolchain', 'argv': ['true']}, {'id': 'c00-0', 'argv': ['a']}, {'id': 'c01-0', 'argv': ['b']}]
        self.identity = {'bound_scope_inputs': ['dropped'], 'symphony_name': 'suite', 'source_commit': 'c' * 40,
                         'execution_capabilities': {'image_ref': 'one', 'cache_mount_path': '/cache/g0'}}
        rounds = self

        class FreshInspection:
            def __init__(self, *_args):
                self.inputs: dict[str, str] = {}

            async def bind_verified(self, expected, **_kwargs):
                self.inputs.update(expected)
                return [{'path': path} for path in expected]

        async def agent(_context, inspection, messages, task):
            own = json.loads(messages[1]['content'])['own']
            owner = own['part']['checks'][0]['id'].split('-')[0] if own['part'].get('criteria') else 'global'
            rounds.calls.append(owner)
            return accepted(task.decision_ids), {**inspection.inputs, 'a.md': 'e' * 64}

        monkeypatch.setattr(discovery_module, '_Inspection', FreshInspection)
        monkeypatch.setattr(discovery_module, 'run_agent', agent)
        monkeypatch.setattr(discovery_module, 'manifest_obligation_ids', lambda _manifest: set())
        monkeypatch.setattr(discovery_module, 'dependency_digest',
                            lambda manifest, ids: json.dumps([c for c in manifest.checks if c['id'] in ids], sort_keys=True))

    async def review(self) -> list[str]:
        self.calls = []
        self.budget.finding_ledger = SimpleNamespace(records=list(self.records))
        first, second = self.first, self.second
        build = SimpleNamespace(groups=self.groups, scope=SimpleNamespace(definition=SimpleNamespace(criteria=[first, second])),
                                context=None, concurrency=1)
        manifest = FakeManifest(inputs={first.sources[0]: 'a' * 64, second.sources[0]: 'b' * 64},
                                checks=copy.deepcopy(self.checks), criterion_checks={first.id: ['c00-0'], second.id: ['c01-0']})
        attempt = SimpleNamespace(budget=self.budget, delta=None, identity=copy.deepcopy(self.identity),
                                  discovery=SimpleNamespace(finding_responses=[]))
        reviewer = SimpleNamespace(entries=None, paths=[], fetch=None, limits=None, inputs={})
        combined, _reads = await discovery_module._divided_review(build, attempt, manifest, reviewer)
        assert combined['verdict'] == 'accept'
        return sorted(self.calls)


def c01_findings() -> list[FakeRecord]:
    """Findings about c01 only: c01 has decisions to make, and every part's share of finding capacity shrinks."""
    return [FakeRecord(id=f'F{index:04}', proposal=SimpleNamespace(affected_ids=['c01-0'])) for index in range(1, 5)]


@pytest.mark.asyncio
async def test_carried_parts_make_no_model_calls_and_are_recorded_with_their_digests(monkeypatch):
    rounds = DividedRounds(monkeypatch)
    assert await rounds.review() == ['c00', 'c01', 'global']
    # Findings elsewhere change every part's finding capacity and c01's decisions; only c01 cites a changed input.
    rounds.records = c01_findings()
    assert await rounds.review() == ['c01']
    carried = rounds.budget.review_memory['coverage']['pending']['carried']
    assert set(carried) == {'c00-', 'global'} and all(len(digest) == 64 for digest in carried.values())
    saved = rounds.budget.executable_parts['reviews']
    assert saved['c00-']['carried'] is True and saved['c00-']['cited'] == carried['c00-']
    assert 'carried' not in saved['c01-']


@pytest.mark.asyncio
async def test_a_changed_digest_forces_a_fresh_review(monkeypatch):
    rounds = DividedRounds(monkeypatch)
    await rounds.review()
    rounds.records = c01_findings()
    await rounds.review()
    rounds.checks[1] = {'id': 'c00-0', 'argv': ['a', '--changed']}
    assert await rounds.review() == ['c00']


@pytest.mark.asyncio
async def test_an_identity_change_disables_carry_forward(monkeypatch):
    rounds = DividedRounds(monkeypatch)
    await rounds.review()
    # A new generation's relocated cache is not an identity change.
    rounds.identity['execution_capabilities']['cache_mount_path'] = '/cache/g1'
    assert await rounds.review() == []
    rounds.identity['execution_capabilities']['image_ref'] = 'two'
    assert await rounds.review() == ['c00', 'c01', 'global']
    rounds.identity['source_commit'] = 'd' * 40
    assert await rounds.review() == ['c00', 'c01', 'global']


@pytest.mark.asyncio
async def test_a_part_that_did_not_accept_is_reviewed_again(monkeypatch):
    rounds = DividedRounds(monkeypatch)
    await rounds.review()
    saved = rounds.budget.executable_parts['reviews']['c00-']
    saved['data']['assessment']['verdict'] = 'revise'
    rounds.records = c01_findings()
    assert await rounds.review() == ['c00', 'c01']


def scope_review_state(usability: str = 'The documented command succeeds'):
    """A scope ledger whose F0001 the last review resolved as covered by the definition's one criterion."""
    from coordinare_service_inference.environment.findings import FindingLedger
    from coordinare_service_inference.environment.scope import (
        ScopeAssessmentProposal,
        SourceAssessmentRecord,
    )

    from coordinare.services.environment_findings import ReviewSubject, apply_evidence_review
    from coordinare.services.environment_scope import scope_cited_ids, scope_identity, scope_view

    commit, digest = 'c' * 40, 'a' * 64
    criterion = make_criterion(1)
    definition = SimpleNamespace(criteria=[criterion], source_commit=commit, inventory_digest='b' * 64,
                                 digest=lambda: 'd' * 64)
    subject = ReviewSubject(commit, 'd' * 64, {criterion.id})
    raised = CoverageAssessmentProposal.model_validate({'verdict': 'revise', 'rationale': 'judged', 'sources': ['guide'],
        'capability_unavailable': False, 'decisions': [], 'findings': [
            {'category': 'coverage', 'issue': 'Obligation is too broad', 'sources': ['guide'], 'affected_ids': [criterion.id]}]})
    covered = {'finding_id': 'F0001', 'disposition': 'covered', 'criterion_ids': [criterion.id],
               'rationale': 'The criterion states the obligation', 'sources': ['guide']}
    resolved = CoverageAssessmentProposal.model_validate({'verdict': 'accept', 'rationale': 'judged', 'sources': ['guide'],
        'capability_unavailable': False, 'findings': [], 'decisions': [
            {'finding_id': 'F0001', 'status': 'resolved', 'rationale': covered['rationale'], 'sources': ['guide']}]})
    ledger = apply_evidence_review(FindingLedger(source_commit=commit), subject=subject, proposal=raised,
                                   reviewer_inputs={'guide': digest})
    ledger = apply_evidence_review(ledger, subject=subject, proposal=resolved, reviewer_inputs={'guide': digest})
    record = SourceAssessmentRecord(review_sequence=2, scope_digest='d' * 64, source_commit=commit,
        inventory_digest='b' * 64, reviewer_inputs={'guide': digest}, assessment=ScopeAssessmentProposal.model_validate(
            {'verdict': 'accept', 'rationale': 'judged', 'sources': ['guide'], 'findings': [], 'decisions': [covered]}))
    budget = AttemptBudget()
    budget.scope_findings, budget.scope_assessment = ledger, record
    state = loop_state(budget, 'scope', scope_identity(budget, definition))
    remember_resolutions(state, ledger, cited_ids=scope_cited_ids(budget, record), view=scope_view(definition))
    return budget, definition, ledger, covered


def test_a_scope_shard_whose_resolved_findings_cite_unchanged_criteria_is_carried():
    from coordinare.services.environment_shard_scope import ShardedScope

    budget, definition, ledger, covered = scope_review_state()
    scope = SimpleNamespace(budget=budget)
    carryable = ShardedScope._carryable(scope, definition, ledger)
    assert carryable == {'F0001': covered}
    reviewer = SimpleNamespace(inputs={})
    data = {'scope_assessment': {'verdict': 'accept', 'rationale': 'r', 'sources': ['guide'], 'findings': [], 'decisions': []}}
    carried, sources = ShardedScope._carry_decisions(scope, data, definition, ledger, owned={'s1': ['F0001']},
                                                     carryable=carryable)
    previous = {'guide': 'a' * 64}
    reviewer.inputs.update({path: previous[path] for path in sources if path in previous})
    assert carried['scope_assessment']['decisions'] == [covered]
    assert reviewer.inputs == {'guide': 'a' * 64}
    assert set(budget.review_memory['scope']['pending']['carried']) == {'s1'}


def test_a_changed_criterion_puts_its_scope_shard_back_under_review():
    from coordinare.services.environment_shard_scope import ShardedScope

    budget, definition, ledger, _covered = scope_review_state()
    changed = SimpleNamespace(**{**vars(definition), 'criteria': [make_criterion(2)]})
    assert ShardedScope._carryable(SimpleNamespace(budget=budget), changed, ledger) == {}
    # And across an identity change nothing is carried, even with the criteria unchanged.
    moved = SimpleNamespace(**{**vars(definition), 'source_commit': 'e' * 40})
    assert ShardedScope._carryable(SimpleNamespace(budget=budget), moved, ledger) == {}


@pytest.fixture
def runtime_reviews(monkeypatch):
    from coordinare_service_inference.environment.findings import FindingLedger
    from coordinare_service_inference.environment.models import Command, EnvironmentManifest

    from tests.unit.env_manifest_fixture import reviewed_metadata
    from tests.unit.test_353_sharded_executable import BindingInspection

    original = EnvironmentManifest.model_validate(reviewed_metadata()['environment_manifest'])
    first, second = criteria = [make_criterion(i, needs=1) for i in range(2)]
    definition = original.scope_contract.definition.model_copy(update={'criteria': criteria})
    scope = original.scope_contract.model_copy(update={'definition': definition})
    install = [Command(id='compiler', argv=['get', 'compiler']),
               Command(id='worker', argv=['setup', '--worker', 'one'], depends_on=['compiler']),
               Command(id='queue', argv=['setup', '--queue']), Command(id='extra', argv=['setup', '--extra'])]
    checks = [Command(id=name, argv=['verify', name]) for name in ('c00-work', 'c01-read', 'toolchain')]
    manifest = original.model_copy(update={'scope_contract': scope, 'install': install, 'checks': checks,
        'inputs': {item.sources[0]: 'a' * 64 for item in criteria},
        'criterion_checks': {first.id: ['c00-work'], second.id: ['c01-read']}})
    groups = [CheckGroup('c00-', (first,)), CheckGroup('c01-', (second,))]
    build = SimpleNamespace(groups=groups, scope=scope, context=None, concurrency=1)
    budget = AttemptBudget(max_calls=64)
    budget.agent_context = SimpleNamespace()
    budget.finding_ledger = FindingLedger(source_commit=manifest.source_commit)
    attempt = SimpleNamespace(budget=budget, delta=None, identity={'source_commit': manifest.source_commit},
                              discovery=SimpleNamespace(finding_responses=[]))
    reviewer = SimpleNamespace(entries=None, paths=[], fetch=None, limits=None, inputs=manifest.inputs)
    calls = []

    async def agent(_context, inspection, messages, task):
        packet = json.loads(messages[1]['content'])
        commands = {item['id']: item['argv'] for item in packet['shared']['global_part']['install']}
        part = packet['own']['part']
        evidence = {}
        for key, (check,) in part.get('criterion_checks', {}).items():
            setup = 'worker' if key == first.id else 'queue'
            evidence[key] = [
                {'command_id': check, 'excerpt': check, 'demonstrates': 'The check runs the workflow.'},
                {'command_id': setup, 'excerpt': commands[setup][1], 'demonstrates': 'The service is installed.'}]
        calls.append(next(iter(evidence), 'global'))
        return task.validate({'assessment': {**accepted([]).model_dump(mode='json'),
                              'sources': sorted(inspection.inputs), 'outcome_evidence': evidence}})

    monkeypatch.setattr(discovery_module, '_Inspection', BindingInspection)
    monkeypatch.setattr(discovery_module, 'run_agent', agent)

    async def review_parts(candidate):
        calls.clear()
        result, _ = await discovery_module._divided_review(build, attempt, candidate, reviewer)
        assert result['verdict'] == 'accept'
        return list(calls)

    return SimpleNamespace(review=review_parts, manifest=manifest, attempt=attempt, groups=groups)


@pytest.mark.asyncio
@pytest.mark.parametrize('carry', [False, True], ids=['same-brief', 'carry'])
@pytest.mark.parametrize('edit', ['quoted-flag', 'retained-excerpt', 'prerequisite', 'unrelated'])
async def test_saved_reviews_follow_commands_cited_as_runtime_evidence(runtime_reviews, carry, edit):
    from coordinare.services.environment_findings import FindingValidationError

    manifest, attempt, groups = runtime_reviews.manifest, runtime_reviews.attempt, runtime_reviews.groups
    budget, review_parts = attempt.budget, runtime_reviews.review
    first, second = manifest.scope_contract.definition.criteria
    assert await review_parts(manifest) == [first.id, second.id, 'global']
    # Persist and restore the review parts before changing any command. The check mappings do not change.
    budget.executable_parts = json.loads(json.dumps(budget.executable_parts))
    assert await review_parts(manifest) == []
    changed = manifest.model_copy(deep=True)
    if carry:
        changed.checks[-1].argv.append('updated')  # Changes the global summary but neither group's checks.
    if edit == 'quoted-flag':
        changed.install[1].argv[1] = '--new-worker'
    elif edit == 'retained-excerpt':
        changed.install[1].argv[-1] = 'two'
    elif edit == 'prerequisite':
        changed.install[0].argv.append('updated')
    else:
        changed.install[-1].argv.append('updated')
    if edit == 'quoted-flag':
        prior = budget.executable_parts['reviews']['c00-']['data']['assessment']
        requirements = discovery_module._review_requirements(attempt, changed, groups=groups, group=groups[0])
        with pytest.raises(FindingValidationError, match='Invalid outcome_evidence'):
            requirements.validate(CoverageAssessmentProposal.model_validate(prior))
    assert await review_parts(changed) == (['global'] if edit == 'unrelated' else [first.id, 'global'])
    saved = budget.executable_parts['reviews']
    if edit == 'quoted-flag':
        assert saved['c00-']['data']['assessment']['outcome_evidence'][first.id][1]['excerpt'] == '--new-worker'
    if carry:
        assert saved['c01-']['carried'] and bool(saved['c00-'].get('carried')) == (edit == 'unrelated')
    assert await review_parts(changed) == []


@pytest.mark.asyncio
async def test_legacy_reviews_reestablish_cited_command_evidence_once(runtime_reviews):
    manifest, review = runtime_reviews.manifest, runtime_reviews.review
    await review(manifest)
    for saved in runtime_reviews.attempt.budget.executable_parts['reviews'].values():
        saved.pop('evidence_digest', None)
    assert await review(manifest) == [criterion.id for criterion in manifest.scope_contract.definition.criteria]
    assert await review(manifest) == []


@pytest.mark.asyncio
async def test_refresh_still_refuses_invalid_new_evidence(runtime_reviews, monkeypatch):
    from coordinare.services.environment_findings import FindingValidationError

    manifest, review = runtime_reviews.manifest, runtime_reviews.review
    await review(manifest)
    saved = runtime_reviews.attempt.budget.executable_parts['reviews']['c00-']

    async def repeat_obsolete_answer(_context, _inspection, _messages, task):
        return task.validate(saved['data'])

    monkeypatch.setattr(discovery_module, 'run_agent', repeat_obsolete_answer)
    manifest.install[1].argv[1] = '--new-worker'
    with pytest.raises(FindingValidationError, match='Invalid outcome_evidence'):
        await review(manifest)


@pytest.mark.parametrize('target', ['activation', 'fixture'])
def test_review_digest_includes_noncommand_root_fixes(target):
    from coordinare_service_inference.environment.models import RootFix

    from tests.unit.test_353_repair_trial import runtime_manifest
    from tests.unit.test_376_bootstrap_reliability import service

    manifest = runtime_manifest().model_copy(update={'services': [service()]})
    response = accepted([])
    response.root_fixes['health'] = RootFix(changed_id=target, reason='Corrects the service prerequisites.')
    original = discovery_module._review_evidence_digest(manifest, response)
    manifest.activation.env['WORKER_HOME'] = '{cache}/worker'
    assert (discovery_module._review_evidence_digest(manifest, response) != original) == (target == 'activation')
    manifest.services[0].required = False
    assert discovery_module._review_evidence_digest(manifest, response) != original
