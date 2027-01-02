"""Maintainer ruling 2026-12-04 (issue 376): a review loop whose open findings stop shrinking holds early.

Large-monorepo runs spent three to four and a half hours in review loops whose open findings never fell, then held
on the revision budgets. A loop now holds after three consecutive flat rounds; the budgets stay the outer limit.
"""
from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest

from coordinare.services import environment_scope
from coordinare.services.environment_attempt import AttemptBudget, EnvironmentDiscoveryError
from coordinare.services.environment_review_memory import (
    NON_CONVERGENCE_ROUNDS,
    NOT_CONVERGING_CODES,
    not_converging,
    record_round,
    reset_convergence,
    review_policy_digest,
)
from tests.unit.test_353_discovery_repair import PATH, Replies, candidate, run


def review(*, verdict='accept', findings=None, decisions=None):
    return {'assessment': {'verdict': verdict, 'sources': [PATH], 'rationale': 'Independent source review',
            'findings': findings or [], 'decisions': decisions or [], 'capability_unavailable': False}}


def finding(issue='Required executable coverage is incomplete'):
    return {'category': 'coverage', 'issue': issue, 'sources': [PATH], 'affected_ids': []}


def decision(finding_id='F0001', status='open'):
    return {'finding_id': finding_id, 'status': status, 'rationale': 'Pinned source establishes this decision',
            'sources': [PATH], 'duplicate_of': None}


def response(finding_id='F0001'):
    return {'finding_id': finding_id, 'rationale': 'Source evidence addresses this objection', 'sources': [PATH],
            'affected_ids': []}


def revision(*finding_ids):
    return {'manifest': candidate(), 'finding_responses': [response(finding_id) for finding_id in finding_ids]}


def test_the_threshold_is_three_and_is_part_of_the_review_policy_digest(monkeypatch):
    from coordinare.services import environment_review_memory

    budget = AttemptBudget()
    assert NON_CONVERGENCE_ROUNDS == 3
    before = review_policy_digest(budget)
    monkeypatch.setattr(environment_review_memory, 'NON_CONVERGENCE_ROUNDS', 2)
    assert review_policy_digest(budget) != before
    assert review_policy_digest(AttemptBudget(max_coverage_revisions=3)) != before


@pytest.mark.parametrize('loop', ['coverage', 'scope'])
def test_three_flat_rounds_hold_with_the_loops_own_code(loop):
    budget = AttemptBudget()
    record_round(budget, loop, ['F0001', 'F0002'], 'revise')
    for _ in range(NON_CONVERGENCE_ROUNDS - 1):
        record_round(budget, loop, ['F0001', 'F0002'], 'revise')
        assert not_converging(budget, loop) is None
    # Equal to, or more than, the fewest seen is flat.
    record_round(budget, loop, ['F0001', 'F0002', 'F0003'], 'revise')
    error = not_converging(budget, loop)
    assert error is not None and error.code == NOT_CONVERGING_CODES[loop]
    assert 'open findings per round 2,2,2,3' in (error.detail or '')
    other = 'scope' if loop == 'coverage' else 'coverage'
    assert not_converging(budget, other) is None


def test_a_round_that_resolves_a_finding_resets_the_streak():
    """Maintainer ruling 2026-12-08: progress is a resolved finding, not a smaller count (test_376_review_progress)."""
    budget = AttemptBudget()
    for count in (3, 3, 3, 2, 2, 2):
        record_round(budget, 'coverage', [f'F{index:04}' for index in range(count)], 'revise')
        assert not_converging(budget, 'coverage') is None
    record_round(budget, 'coverage', ['F0000', 'F0001'], 'revise')
    assert not_converging(budget, 'coverage') is not None


def test_an_accepting_round_never_holds_and_a_new_generation_starts_afresh():
    budget = AttemptBudget()
    for _ in range(NON_CONVERGENCE_ROUNDS):
        record_round(budget, 'coverage', ['F0001'], 'revise')
    record_round(budget, 'coverage', [], 'accept')
    assert not_converging(budget, 'coverage') is None
    # The next loop's first round sets its own minimum, never the accepted round's zero.
    record_round(budget, 'coverage', ['F0002'], 'revise')
    assert not_converging(budget, 'coverage') is None
    budget.review_memory = reset_convergence(budget.review_memory, 'coverage')
    # After a reset the first round sets the minimum again; three flat rounds follow it.
    for _ in range(NON_CONVERGENCE_ROUNDS):
        record_round(budget, 'coverage', ['F0002'], 'revise')
        assert not_converging(budget, 'coverage') is None
    record_round(budget, 'coverage', ['F0002'], 'revise')
    assert not_converging(budget, 'coverage') is not None
    assert budget.summary()['review_convergence']['coverage']['open_per_round'] == [1, 1, 1, 0, 1, 1, 1, 1, 1]


@pytest.mark.asyncio
async def test_executable_review_holds_after_three_flat_rounds_and_records_its_counts():
    budget = AttemptBudget(max_coverage_revisions=8)
    values = [{'tool': 'read_file', 'path': PATH}, {'manifest': candidate()}, review(verdict='revise', findings=[finding()])]
    for _ in range(NON_CONVERGENCE_ROUNDS):
        values.extend([revision('F0001'), review(verdict='revise', decisions=[decision()])])
    replies = Replies(values)
    events: list[dict] = []
    with pytest.raises(EnvironmentDiscoveryError) as caught:
        await run(replies, budget=budget, diagnostics=events.append)
    assert caught.value.code == 'attempt_review_not_converging'
    assert budget.error_code == 'attempt_review_not_converging'
    assert 'open findings per round 1,1,1,1' in (budget.error_detail or '')
    # No further author or reviewer call after the hold, and budget left over.
    assert len(replies.messages) == 3 + 2 * NON_CONVERGENCE_ROUNDS
    assert budget.coverage_revisions < budget.max_coverage_revisions
    assert events[-1]['review_convergence']['coverage']['open_per_round'] == [1, 1, 1, 1]


@pytest.mark.asyncio
async def test_executable_review_shrinking_then_accepting_never_holds():
    budget = AttemptBudget(max_coverage_revisions=8)
    both = [decision('F0001'), decision('F0002')]
    values = [{'tool': 'read_file', 'path': PATH}, {'manifest': candidate()},
              review(verdict='revise', findings=[finding(), finding('Another obligation is uncovered')]),
              revision('F0001', 'F0002'), review(verdict='revise', decisions=both),
              revision('F0001', 'F0002'), review(verdict='revise', decisions=both),
              # Fewer open findings than ever: the streak starts again.
              revision('F0001', 'F0002'), review(verdict='revise', decisions=[decision('F0001', 'resolved'), decision('F0002')]),
              revision('F0002'), review(verdict='revise', decisions=[decision('F0001', 'resolved'), decision('F0002')]),
              revision('F0002'), review(verdict='revise', decisions=[decision('F0001', 'resolved'), decision('F0002')]),
              # Would be the third flat round, but it accepts.
              revision('F0002'), review(decisions=[decision('F0001', 'resolved'), decision('F0002', 'resolved')])]
    replies = Replies(values)
    _, assessment = await run(replies, budget=budget)
    assert assessment.verdict == 'accept'
    assert budget.summary()['review_convergence']['coverage']['open_per_round'] == [2, 2, 2, 1, 1, 1, 0]


@pytest.mark.asyncio
async def test_the_revision_budget_stays_the_outer_limit():
    budget = AttemptBudget(max_coverage_revisions=2)
    values = [{'tool': 'read_file', 'path': PATH}, {'manifest': candidate()}, review(verdict='revise', findings=[finding()])]
    for _ in range(2):
        values.extend([revision('F0001'), review(verdict='revise', decisions=[decision()])])
    with pytest.raises(EnvironmentDiscoveryError) as caught:
        await run(Replies(values), budget=budget)
    assert caught.value.code == 'attempt_coverage_limit'


def scope_round(budget: AttemptBudget, open_ids: list[str], verdict: str = 'revise') -> None:
    ledger = SimpleNamespace(open_ids=lambda: list(open_ids), reviews=[], records=[])
    definition = SimpleNamespace(digest=lambda: 'a' * 64, criteria=[])
    record = SimpleNamespace(assessment=SimpleNamespace(decisions=[]))
    asyncio.run(environment_scope.conclude_review(budget, (SimpleNamespace(verdict=verdict), ledger, record),
                                                  definition=definition, reviewer=SimpleNamespace(inputs={})))


def test_scope_review_holds_after_three_flat_rounds_with_its_own_code():
    budget = AttemptBudget(max_scope_revisions=8)
    for open_ids in (['F0001', 'F0002'], ['F0001'], ['F0001'], ['F0001']):
        scope_round(budget, open_ids)
    with pytest.raises(EnvironmentDiscoveryError) as caught:
        scope_round(budget, ['F0001', 'F0003'])
    assert caught.value.code == 'attempt_scope_review_not_converging'
    assert budget.error_code == 'attempt_scope_review_not_converging'
    assert budget.summary()['review_convergence']['scope']['open_per_round'] == [2, 1, 1, 1, 2]


def test_scope_revision_budget_still_holds_first():
    budget = AttemptBudget(max_scope_revisions=2)
    scope_round(budget, ['F0001'])
    scope_round(budget, ['F0001'])
    with pytest.raises(EnvironmentDiscoveryError) as caught:
        scope_round(budget, ['F0001'])
    assert caught.value.code == 'attempt_scope_revision_limit'


def test_round_history_survives_a_restart(tmp_path):
    from coordinare.services.environment_discovery import DiscoveryLimits
    from coordinare.services.environment_repair import begin_attempt, save_attempt
    from tests.unit.test_353_execution_repair import cache_fixture

    cache = cache_fixture(tmp_path)
    limits = DiscoveryLimits(max_coverage_revisions=8)
    budget = begin_attempt(cache, limits, outer_seconds=3600, now=100)
    for _ in range(NON_CONVERGENCE_ROUNDS):
        record_round(budget, 'coverage', ['F0001'], 'revise')
    save_attempt(cache, budget)
    resumed = begin_attempt(cache, limits, outer_seconds=3600, now=110)
    assert not_converging(resumed, 'coverage') is None
    record_round(resumed, 'coverage', ['F0001'], 'revise')
    assert not_converging(resumed, 'coverage') is not None
