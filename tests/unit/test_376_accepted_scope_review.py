"""An accepted scope is reviewed again only for what is new (dettmore-native-054).

An author's read of a file outside the accepted scope reopened scope review twice. Each time the reviewer judged the
unchanged criteria afresh and raised objections it had not raised when it accepted them, and five scope revisions
went on a scope nothing had changed. An acceptance now stands for everything it read: a later review in the same
attempt raises a new finding only on a source the accepting review never read, a criterion changed since, or a
release request.
"""
from __future__ import annotations

import json

import pytest
from coordinare_service_inference.environment.findings import FindingLedger
from coordinare_service_inference.environment.scope import ScopeDefinition

from coordinare.services.environment_attempt import AttemptBudget
from coordinare.services.environment_discovery import DiscoveryLimits
from coordinare.services.environment_inspection import SourceInspection
from coordinare.services.environment_scope import (
    ACCEPTED_SCOPE_NOTE,
    _messages,
    _ResponseReferenceError,
    _validate_review,
    accepted_scope_review,
    conclude_review,
)
from tests.unit.test_353_scope_conflict_reopening import COMMIT, ENTRIES, FILES, fetch
from tests.unit.test_353_shard_review_fixes import full

LATER = 'new/retirement'  # the file an author reads after the scope was accepted


def inspection(budget, *, without=()):
    view = SourceInspection(ENTRIES, fetch, DiscoveryLimits(), budget)
    for path, content in FILES.items():
        if path not in without:
            view.admit_content(path, content, fetched=False)
    return view


def review(verdict, findings=()):
    return {'scope_assessment': {'verdict': verdict, 'rationale': 'Judged against the pinned sources',
                                 'sources': ['nested/operations'], 'findings': list(findings), 'decisions': []}}


def finding(sources, affected, kind='missing_obligation'):
    return {'category': 'coverage', 'issue': 'An objection', 'sources': list(sources), 'affected_ids': list(affected),
            'gap_kind': kind, 'inspection_requests': []}


async def accepted():
    """A scope the reviewer accepted having read every file but LATER."""
    budget = AttemptBudget()
    reviewer = inspection(budget, without=(LATER,))
    target = full('nested/operations', 'Run the widget scan')
    other = full('other/operations', 'Verify the independent storage operation')
    base = ScopeDefinition(source_commit=COMMIT, inventory_digest=reviewer.inventory_digest,
                           inputs=dict(reviewer.inputs), criteria=[target, other])
    budget.scope_definition, budget.scope_inputs = base, dict(reviewer.inputs)
    budget.scope_findings = FindingLedger(source_commit=COMMIT)
    assert accepted_scope_review(budget, base) is None  # nothing is restricted before an acceptance
    judged = _validate_review(review('accept'), reviewer=reviewer, definition=base, ledger=budget.scope_findings,
                              commit=COMMIT)
    contract = await conclude_review(budget, judged, definition=base, reviewer=reviewer)
    assert contract is not None and budget.scope_phase == 'accepted'
    return budget, base, target, other


def reopened(budget):
    """What observe_sources does when an author reads a file outside the accepted scope."""
    later = inspection(budget)
    budget.scope_inputs[LATER] = later.inputs[LATER]
    budget.scope_contract, budget.scope_phase = None, 'review'
    return later


def judge(budget, base, reviewer, findings):
    return _validate_review(review('revise', findings), reviewer=reviewer, definition=base,
                            ledger=budget.scope_findings, commit=COMMIT)


@pytest.mark.asyncio
async def test_an_acceptance_records_what_it_covered_and_the_next_review_is_told_what_is_new():
    budget, base, target, other = await accepted()
    assert budget.review_memory['scope']['accepted'] == {
        'criteria': sorted([target.id, other.id]), 'inputs': dict(sorted(base.inputs.items()))}
    assert accepted_scope_review(budget, base) == {
        'sources_read_since_acceptance': [], 'criteria_changed_since_acceptance': [], 'release_requests': []}
    reviewer = reopened(budget)
    focus = accepted_scope_review(budget, base)
    assert focus == {'sources_read_since_acceptance': [LATER], 'criteria_changed_since_acceptance': [],
                     'release_requests': []}
    system, user = _messages(reviewer, review=True, definition=base, evidence=[])
    assert system['content'].endswith(ACCEPTED_SCOPE_NOTE)
    assert json.loads(user['content'])['accepted_scope_review'] == focus


@pytest.mark.asyncio
async def test_a_new_finding_on_what_the_acceptance_already_read_is_sent_back_without_echoing_it():
    budget, base, target, _ = await accepted()
    reviewer = reopened(budget)
    with pytest.raises(_ResponseReferenceError) as caught:
        judge(budget, base, reviewer, [finding([LATER], []), finding(['nested/operations'], [target.id]),
                                       finding(['other/operations'], [])])
    (error,) = caught.value.errors
    assert error['code'] == 'review_finding_ungrounded' and error['ungrounded_finding_indices'] == ['1', '2']
    assert error['location'] == ['scope_assessment', 'findings', '1']
    assert error['sources_read_since_acceptance'] == [LATER] and 'An objection' not in json.dumps(error)
    assert budget.scope_findings.records == []  # nothing was published


@pytest.mark.asyncio
async def test_a_finding_citing_a_source_read_since_the_acceptance_is_admitted():
    budget, base, target, _ = await accepted()
    reviewer = reopened(budget)
    _, ledger, _ = judge(budget, base, reviewer, [finding([LATER, 'nested/operations'], [target.id], 'source_conflict')])
    assert ledger.open_ids() == ['F0001']


@pytest.mark.asyncio
async def test_a_finding_naming_a_criterion_changed_since_the_acceptance_is_admitted():
    budget, base, _, other = await accepted()
    replacement = full('nested/operations', 'Run the widget scan and its report')
    revised = ScopeDefinition.model_validate({**base.model_dump(), 'criteria': [replacement.model_dump(), other.model_dump()]})
    budget.scope_definition, budget.scope_contract, budget.scope_phase = revised, None, 'review'
    reviewer = inspection(budget, without=(LATER,))
    assert accepted_scope_review(budget, revised)['criteria_changed_since_acceptance'] == [replacement.id]
    _, ledger, _ = judge(budget, revised, reviewer, [finding(['nested/operations'], [replacement.id])])
    assert ledger.open_ids() == ['F0001']
    with pytest.raises(_ResponseReferenceError):
        judge(budget, revised, reviewer, [finding(['other/operations'], [other.id])])


@pytest.mark.asyncio
async def test_a_release_request_is_judged_on_an_unchanged_criterion():
    budget, base, target, _ = await accepted()
    budget.release_requests = [target.id]
    budget.scope_contract, budget.scope_phase = None, 'review'
    reviewer = inspection(budget, without=(LATER,))
    released = finding(['nested/operations'], [target.id], 'runtime_network') | {'category': 'runtime_network'}
    _, ledger, _ = judge(budget, base, reviewer, [released])
    assert ledger.open_ids() == ['F0001']


@pytest.mark.asyncio
async def test_another_source_commit_forgets_the_acceptance():
    budget, base, _, _ = await accepted()
    moved = ScopeDefinition.model_validate({**base.model_dump(), 'source_commit': 'b' * 40})
    assert accepted_scope_review(budget, moved) is None
    assert 'accepted' not in budget.review_memory['scope']


@pytest.mark.asyncio
async def test_each_shard_reviewer_is_told_and_held_to_the_same_rule():
    from coordinare.services.environment_scope import _Request
    from coordinare.services.environment_shard_scope import (
        ReviewMaterial,
        ShardedScope,
        ShardPlan,
        build_plan,
    )
    from coordinare.services.environment_shards import Shard

    budget, base, target, other = await accepted()
    reviewer = reopened(budget)

    async def chat(messages, *, response_schema):
        raise AssertionError

    plan = build_plan(ENTRIES, context_tokens=4096, max_file_bytes=4096)
    scope = ShardedScope(_Request(list(FILES), fetch, chat, COMMIT, DiscoveryLimits(), budget, entries=ENTRIES),
                         ENTRIES, plan, 2)
    scope._work = ShardPlan((Shard('first', ('nested/operations', 'nested/retirement'), 64, 0),
                            Shard('second', (LATER, 'other/operations'), 128, 0)), (), 8192,
                           {'nested/operations': 'first', 'nested/retirement': 'first', LATER: 'second',
                            'other/operations': 'second'})
    material = ReviewMaterial([target, other], [], [], 8, ('nested/operations',))
    system, user = scope._review_messages(reviewer, preamble='', definition=base, material=material)
    assert ACCEPTED_SCOPE_NOTE in system['content']
    assert json.loads(user['content'])['accepted_scope_review']['sources_read_since_acceptance'] == [LATER]
    with pytest.raises(_ResponseReferenceError) as caught:
        scope._validate_part(review('revise', [finding(['nested/operations'], [target.id])]), inspection=reviewer,
                             definition=base, material=material)
    assert [error['code'] for error in caught.value.errors] == ['review_finding_ungrounded']
    assessment, _ = scope._validate_part(review('revise', [finding([LATER], [target.id])]), inspection=reviewer,
                                         definition=base, material=material)
    assert len(assessment.findings) == 1
