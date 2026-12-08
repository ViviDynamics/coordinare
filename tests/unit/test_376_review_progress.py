"""Dettmore resume-012u: the review loop held as not converging while every round resolved what the last one left.

The open findings per round were F0024; F0025 and F0026; F0027; F0028. Each round resolved every finding the round
before it had left open, but the early stop compared counts: three rounds in a row left no fewer than one, and the
attempt held one finding short of an accepted repair. Two of those rounds were the delta's, counted against the full
repair it fell back to.

Maintainer ruling 2026-12-08: (b) a round makes progress when it resolved any finding the previous round left open,
judged by finding id, with a finding resolved as a duplicate counted as the retained finding it was merged onto; the
loop holds only while the same findings stay open for three rounds in a row. (c) The count restarts when a delta falls
back to the full repair, as it does for a new generation. resolved_per_round records what each round resolved.
"""
from __future__ import annotations

from types import SimpleNamespace

from coordinare.services.environment_attempt import AttemptBudget
from coordinare.services.environment_review_memory import (
    NON_CONVERGENCE_ROUNDS,
    merged_onto,
    not_converging,
    record_round,
)


def test_the_012u_rounds_each_resolving_the_last_never_hold() -> None:
    budget = AttemptBudget()
    for open_ids in (['F0024'], ['F0025', 'F0026'], ['F0027'], ['F0028'], ['F0029']):
        record_round(budget, 'coverage', open_ids, 'revise')
        assert not_converging(budget, 'coverage') is None
    convergence = budget.summary()['review_convergence']['coverage']
    assert convergence['open_per_round'] == [1, 2, 1, 1, 1]
    assert convergence['resolved_per_round'] == [[], ['F0024'], ['F0025', 'F0026'], ['F0027'], ['F0028']]
    assert convergence['flat_streak'] == 0


def test_the_same_findings_open_three_rounds_in_a_row_hold() -> None:
    budget = AttemptBudget()
    record_round(budget, 'coverage', ['F0028'], 'revise')
    for _ in range(NON_CONVERGENCE_ROUNDS - 1):
        record_round(budget, 'coverage', ['F0028'], 'revise')
        assert not_converging(budget, 'coverage') is None
    # A new finding beside the one still open is not progress.
    record_round(budget, 'coverage', ['F0028', 'F0030'], 'revise')
    error = not_converging(budget, 'coverage')
    assert error is not None and error.code == 'attempt_review_not_converging'
    assert "resolving none of the previous round's open findings" in (error.detail or '')
    assert 'still open F0028,F0030' in (error.detail or '')
    assert budget.summary()['review_convergence']['coverage']['flat_streak'] == NON_CONVERGENCE_ROUNDS


def _ledger(*decisions: tuple[str, str | None]) -> SimpleNamespace:
    review = SimpleNamespace(decisions=[SimpleNamespace(finding_id=finding_id, duplicate_of=target)
                                        for finding_id, target in decisions])
    return SimpleNamespace(reviews=[review])


def test_a_finding_merged_onto_a_retained_one_is_not_a_resolution() -> None:
    """F0031 open last round, then resolved as a duplicate of F0028, which stays open: the same finding is open."""
    budget = AttemptBudget()
    record_round(budget, 'coverage', ['F0028', 'F0031'], 'revise')
    merged = merged_onto(_ledger(('F0028', None), ('F0031', 'F0028')))
    assert merged == {'F0031': 'F0028'}
    for _ in range(NON_CONVERGENCE_ROUNDS - 1):
        record_round(budget, 'coverage', ['F0028'], 'revise', merged=merged)
        assert not_converging(budget, 'coverage') is None
    record_round(budget, 'coverage', ['F0028'], 'revise', merged=merged)
    assert not_converging(budget, 'coverage') is not None


def test_a_delta_falling_back_to_the_full_repair_restarts_the_count() -> None:
    from coordinare.services.environment_discovery import _fall_back

    budget = AttemptBudget()
    for _ in range(NON_CONVERGENCE_ROUNDS):
        record_round(budget, 'coverage', ['F0025'], 'revise')
    assert budget.summary()['review_convergence']['coverage']['flat_streak'] == NON_CONVERGENCE_ROUNDS - 1
    _fall_back(budget, 'repair_delta_rejected', 'open F0025')
    assert budget.summary()['review_convergence']['coverage']['flat_streak'] == 0
    # The full repair's first round has nothing to resolve; three flat rounds must follow it before a hold.
    for _ in range(NON_CONVERGENCE_ROUNDS):
        record_round(budget, 'coverage', ['F0025'], 'revise')
        assert not_converging(budget, 'coverage') is None
    record_round(budget, 'coverage', ['F0025'], 'revise')
    assert not_converging(budget, 'coverage') is not None
