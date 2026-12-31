"""Temporary, exact reassessment authority from the current independent source review."""
from __future__ import annotations

from typing import TYPE_CHECKING, NoReturn

from coordinare_service_inference.environment.scope import (
    SourceGapDecision,
    validate_source_assessment,
)

from coordinare.services.environment_attempt import EnvironmentDiscoveryError

if TYPE_CHECKING:
    from collections.abc import Collection

    from coordinare_service_inference.environment.scope import ScopeDefinition, ScopeFindingProposal

    from coordinare.services.environment_attempt import AttemptBudget


def _invalid() -> NoReturn:
    message = 'source conflict reassessment lacks current independent evidence'
    raise EnvironmentDiscoveryError(message, code='scope_reopening_identity') from None


# Gap kinds that say a named criterion's own text is wrong, without disputing that the obligation exists.
# dettmore-native-054: a reviewer objected five times that a required criterion demanded "a real browser-driven
# request cycle" the repository never configures (incomplete_success_condition, incomplete_runtime_needs). Only
# source_conflict reopened a required criterion, so the author kept it, added parallel criteria beside it, and the
# objection came back at every review until the scope revisions ran out.
AMENDMENT_KINDS = frozenset({'incomplete_success_condition', 'incomplete_runtime_needs'})


def _current_objections(budget: AttemptBudget, definition: ScopeDefinition, kinds: Collection[str], *,
                        finding_ids: Collection[str] | None = None,
                        ) -> dict[str, ScopeFindingProposal | SourceGapDecision]:
    """The current typed objections of these kinds, never their superseded ledger proposals."""
    saved, ledger = budget.scope_assessment, budget.scope_findings
    if saved is None or ledger is None or saved.assessment.verdict != 'revise':
        return {}
    if saved.review_sequence != len(ledger.reviews):
        _invalid()
    try:
        validate_source_assessment(saved, ledger=ledger, definition=definition)
    except (ValueError, KeyError, IndexError):
        _invalid()
    review = ledger.reviews[saved.review_sequence - 1]
    objections: list[tuple[str, ScopeFindingProposal | SourceGapDecision]] = [
        (identifier, finding) for identifier, finding in zip(review.added_ids, saved.assessment.findings, strict=True)
        if finding.gap_kind in kinds]
    objections.extend((decision.finding_id, decision) for decision in saved.assessment.decisions
                      if isinstance(decision, SourceGapDecision) and decision.gap_kind in kinds)
    allowed = set(ledger.open_ids())
    if finding_ids is not None:
        allowed.intersection_update(finding_ids)
    return {identifier: objection for identifier, objection in objections if identifier in allowed}


def _named_required(budget: AttemptBudget, definition: ScopeDefinition,
                    objections: dict[str, ScopeFindingProposal | SourceGapDecision]) -> set[str]:
    """The required criteria these objections name, whose sources the reviewer read at the scope's digests."""
    requested = {identifier for objection in objections.values() for identifier in objection.affected_ids}
    targets = [criterion for criterion in definition.criteria
               if criterion.id in requested and criterion.applicability == 'required']
    if any(budget.scope_assessment is None or budget.scope_assessment.reviewer_inputs.get(path) != definition.inputs[path]
           for criterion in targets for path in criterion.sources):
        _invalid()
    return {criterion.id for criterion in targets}


def current_source_conflicts(budget: AttemptBudget, definition: ScopeDefinition, *,
                             finding_ids: Collection[str] | None = None,
                             ) -> dict[str, ScopeFindingProposal | SourceGapDecision]:
    """The current typed conflicts, never their superseded ledger proposals."""
    return _current_objections(budget, definition, {'source_conflict'}, finding_ids=finding_ids)


def source_conflict_reopenings(budget: AttemptBudget, definition: ScopeDefinition, *,
                              finding_ids: Collection[str] | None = None) -> set[str]:
    """Only the latest, source-bound reviewer can reopen its explicitly named required criteria."""
    return _named_required(budget, definition, current_source_conflicts(budget, definition, finding_ids=finding_ids))


def criterion_amendments(budget: AttemptBudget, definition: ScopeDefinition, *,
                         finding_ids: Collection[str] | None = None) -> set[str]:
    """Required criteria whose own success condition or runtime needs the latest, source-bound reviewer found wrong.
    The author may correct them in place, and they stay required."""
    objections = _current_objections(budget, definition, AMENDMENT_KINDS, finding_ids=finding_ids)
    return _named_required(budget, definition, objections)


def correctable_criteria(budget: AttemptBudget, definition: ScopeDefinition, *,
                         finding_ids: Collection[str] | None = None) -> set[str]:
    """Every required criterion the latest reviewer's typed objections let the author replace in place."""
    return (source_conflict_reopenings(budget, definition, finding_ids=finding_ids)
            | criterion_amendments(budget, definition, finding_ids=finding_ids))
