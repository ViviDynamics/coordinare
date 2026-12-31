"""Convergence and digest-keyed sticky review for the bootstrap's two review loops (issue 376).

Maintainer rulings 2026-12-04. In large-monorepo runs neither loop converged: reviewers flipped the same findings
between resolved and open from round to round, each executable review round re-ran every part review (about 28
calls a round, with no drop over eight rounds), and the runs held on the revision budgets after three to four and
a half hours.

1. Early stop. A loop holds once NON_CONVERGENCE_ROUNDS consecutive review rounds were flat. Maintainer ruling
   2026-12-08 (Dettmore resume-012u, whose rounds left F0024; F0025 and F0026; F0027; F0028 open, each resolving
   everything before it, and held as not converging one finding short of acceptance): a round makes progress when it
   resolved any finding the previous round left open, judged by finding id, with a finding resolved as a duplicate
   counted as the retained finding it was merged onto. A round that resolved none is flat, so the loop holds only
   while the same findings stay open. An accepting round never holds and ends the loop, so the next loop (a new
   generation, a reopened scope, or the full repair a delta falls back to) starts afresh. The revision budgets stay
   the outer limit: a round that runs out of revisions holds on the budget's own code first.

2. Sticky review. A finding, once resolved, stays resolved unless an input it was decided on changed: the manifest
   records (or scope criteria) it and its author's response name, with everything they depend on, and the pinned
   sources it cites. A reviewer reopening it with those unchanged is refused for that finding, and the refusal is
   recorded. A review part whose cited inputs are all unchanged, and which accepted last time, keeps its verdict
   without a model call (recorded as carried, with its digest). The memory is keyed on the attempt's identity inputs
   (source commit, capabilities, review policy), so nothing is carried across a change of any of them.
"""
from __future__ import annotations

import hashlib
import json
from typing import TYPE_CHECKING, Any, Literal

from coordinare.services.environment_attempt import EnvironmentDiscoveryError

if TYPE_CHECKING:
    from collections.abc import Callable, Collection, Mapping, Sequence

    from coordinare_service_inference.environment.findings import FindingLedger, FindingRecord

    from coordinare.services.environment_attempt import AttemptBudget

# Maintainer ruling 2026-12-04: three flat rounds in a row, not two.
NON_CONVERGENCE_ROUNDS = 3
REVIEW_MEMORY_VERSION = 1
ReviewLoop = Literal['coverage', 'scope']
# "coverage" is the executable review loop (its budget's name predates the split), "scope" the source scope's.
NOT_CONVERGING_CODES: dict[str, str] = {'coverage': 'attempt_review_not_converging',
                                        'scope': 'attempt_scope_review_not_converging'}
# Audit history kept per loop; the streak itself needs only the minimum and the count.
MAX_ROUND_HISTORY = 64


def _digest(value: Any) -> str:
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(',', ':'), ensure_ascii=False,
                                     default=str).encode()).hexdigest()


def review_policy(budget: AttemptBudget) -> dict[str, Any]:
    """What the review loops are bound by: the convergence threshold, the revision budgets and the memory format."""
    return {'review_memory_version': REVIEW_MEMORY_VERSION, 'non_convergence_rounds': NON_CONVERGENCE_ROUNDS,
            'max_coverage_revisions': budget.max_coverage_revisions, 'max_scope_revisions': budget.max_scope_revisions}


def review_policy_digest(budget: AttemptBudget) -> str:
    return _digest(review_policy(budget))


def review_identity(budget: AttemptBudget, *, source_commit: str | None,
                    capabilities_digest: str | None = None, **more: str | None) -> str:
    """The identity a loop's memory is valid for; a change discards every carried verdict and resolution digest."""
    return _digest({'source_commit': source_commit, 'capabilities_digest': capabilities_digest,
                    'policy_digest': review_policy_digest(budget), **more})


def _new_state(identity: str | None) -> dict[str, Any]:
    return {'identity': identity, 'rounds': [], 'best': None, 'streak': 0, 'last_open': None, 'resolved': {},
            'pending': {'carried': {}, 'refused': []}}


def loop_state(budget: AttemptBudget, loop: ReviewLoop, identity: str | None = None) -> dict[str, Any]:
    """One loop's memory, reset (except its audit history and streak) when its identity changed."""
    memory = budget.review_memory if isinstance(budget.review_memory, dict) else {}
    memory.setdefault('version', REVIEW_MEMORY_VERSION)
    saved = memory.get(loop)
    # Updated in place, so a caller's reference stays the loop's memory.
    state: dict[str, Any] = saved if isinstance(saved, dict) else {}
    state.update({key: value for key, value in _new_state(identity).items() if key not in state})
    if identity is not None and state['identity'] != identity:
        if state['identity'] is not None:
            state['identity_changes'] = int(state.get('identity_changes', 0)) + 1
        state.update(identity=identity, resolved={}, pending={'carried': {}, 'refused': []})
        state.pop('accepted', None)
    memory[loop] = state
    budget.review_memory = memory
    return state


def note_carried(budget: AttemptBudget, loop: ReviewLoop, owner: str, digest: str) -> None:
    loop_state(budget, loop)['pending']['carried'][owner] = digest


def note_refused(budget: AttemptBudget, loop: ReviewLoop, finding_ids: Collection[str]) -> None:
    pending = loop_state(budget, loop)['pending']
    pending['refused'] = sorted({*pending['refused'], *finding_ids})


def merged_onto(ledger: Any) -> dict[str, str]:
    """Each finding a review resolved as a duplicate, mapped to the retained finding it was merged onto, as its latest
    decision has it."""
    merged: dict[str, str] = {}
    for review in getattr(ledger, 'reviews', None) or []:
        for decision in review.decisions:
            if decision.duplicate_of is not None:
                merged[decision.finding_id] = decision.duplicate_of
            else:
                merged.pop(decision.finding_id, None)
    return merged


def _retained(finding_id: str, merged: Mapping[str, str]) -> str:
    seen = {finding_id}
    while (target := merged.get(finding_id)) is not None and target not in seen:
        seen.add(target)
        finding_id = target
    return finding_id


def record_round(budget: AttemptBudget, loop: ReviewLoop, open_ids: Collection[str], verdict: str, *,
                 merged: Mapping[str, str] | None = None) -> dict[str, Any]:
    """One completed review round: flat unless it resolved a finding the previous round left open (``merged`` maps a
    duplicate onto its retained finding). The fewest open findings is kept for the hold's detail."""
    state = loop_state(budget, loop)
    count = len(open_ids)
    current = sorted({_retained(finding_id, merged or {}) for finding_id in open_ids})
    previous = state.get('last_open')
    entry: dict[str, Any] = {'open': count, 'verdict': verdict}
    if isinstance(previous, list):
        # A finding open last round and merged onto a retained one this round is that finding, still open.
        entry['resolved'] = sorted({_retained(finding_id, merged or {}) for finding_id in previous} - set(current))
    if verdict == 'accept':
        # An accepted loop is over; whatever follows it (a new generation, a reopened scope) is a new loop.
        state['best'], state['streak'], state['last_open'] = None, 0, None
    else:
        if state['best'] is None or count < state['best']:
            state['best'] = count
        if not isinstance(previous, list) or entry['resolved']:
            state['streak'] = 0
        else:
            state['streak'] += 1
            entry['flat'] = True
        state['last_open'] = current
    pending = state['pending']
    if pending['carried']:
        entry['carried'] = dict(sorted(pending['carried'].items()))
    if pending['refused']:
        entry['refused_reopens'] = list(pending['refused'])
    state['pending'] = {'carried': {}, 'refused': []}
    state['rounds'] = [*state['rounds'], entry][-MAX_ROUND_HISTORY:]
    return entry


def reset_convergence(memory: dict[str, Any] | None, loop: ReviewLoop) -> dict[str, Any] | None:
    """A new loop (an execution repair's generation) starts without the earlier loop's minimum or streak."""
    if isinstance(memory, dict) and isinstance(state := memory.get(loop), dict):
        state['best'], state['streak'], state['last_open'] = None, 0, None
    return memory


def not_converging(budget: AttemptBudget, loop: ReviewLoop) -> EnvironmentDiscoveryError | None:
    """The hold for a loop whose last NON_CONVERGENCE_ROUNDS rounds were all flat, with the counts that show it."""
    state = loop_state(budget, loop)
    if state['streak'] < NON_CONVERGENCE_ROUNDS:
        return None
    counts = ','.join(str(entry['open']) for entry in state['rounds'][-(NON_CONVERGENCE_ROUNDS + 1):])
    still = ','.join((state.get('last_open') or [])[:16])
    detail = (f"open findings per round {counts}; fewest {state['best']}; {state['streak']} rounds in a row "
              f"resolving none of the previous round's open findings (limit {NON_CONVERGENCE_ROUNDS}); still open "
              f"{still or 'none'}")
    message = f"environment {loop} review is not converging"
    return EnvironmentDiscoveryError(message, code=NOT_CONVERGING_CODES[loop], detail=detail)


async def hold_if_not_converging(budget: AttemptBudget, loop: ReviewLoop) -> None:
    if (error := not_converging(budget, loop)) is None:
        return
    budget.error_code, budget.error_detail = error.code, error.detail
    await budget.flush()
    raise error


def convergence_summary(memory: Mapping[str, Any] | None) -> dict[str, Any]:
    """Counts, codes and ids only: each loop's per-round open counts and what was carried or refused."""
    loops: dict[str, Any] = {}
    for loop in NOT_CONVERGING_CODES:
        state = memory.get(loop) if isinstance(memory, dict) else None
        rounds = state.get('rounds', []) if isinstance(state, dict) else []
        loops[loop] = {'open_per_round': [entry.get('open') for entry in rounds],
                       'resolved_per_round': [entry.get('resolved', []) for entry in rounds],
                       'flat_streak': state.get('streak', 0) if isinstance(state, dict) else 0,
                       'carried_parts': sum(len(entry.get('carried') or {}) for entry in rounds),
                       'refused_reopens': sorted({fid for entry in rounds for fid in entry.get('refused_reopens') or []})}
    return {'review_convergence': loops, 'non_convergence_rounds': NON_CONVERGENCE_ROUNDS}


# ----- sticky resolutions -----

def finding_digest(record: FindingRecord, ids: Sequence[str], view: Callable[[Collection[str]], Any]) -> str:
    """What a finding was decided on: the records it and its response name (as ``view`` renders them, with their
    dependencies) and the pinned sources it cites."""
    return _digest({'ids': sorted(ids), 'records': view(ids), 'sources': dict(record.inputs)})


def remember_resolutions(state: dict[str, Any], ledger: FindingLedger, *,
                         cited_ids: Callable[[FindingRecord], Collection[str]],
                         view: Callable[[Collection[str]], Any]) -> None:
    """After a review: each resolved finding keeps the digest it was (first, or last re-) decided on; open ones none."""
    if not ledger.reviews:
        return
    last = ledger.reviews[-1]
    records = {record.id: record for record in ledger.records}
    resolved: dict[str, Any] = state['resolved']
    for decision in last.decisions:
        if decision.status != 'resolved':
            resolved.pop(decision.finding_id, None)
            continue
        record = records[decision.finding_id]
        kept = resolved.get(decision.finding_id)
        if isinstance(kept, dict) and kept.get('digest') == finding_digest(record, kept.get('ids', []), view):
            continue
        ids = sorted(set(cited_ids(record)))
        resolved[decision.finding_id] = {'ids': ids, 'digest': finding_digest(record, ids, view),
                                         'review': last.sequence}
    for finding_id in last.added_ids:
        resolved.pop(finding_id, None)


def reopen_refused(state: Mapping[str, Any], ledger: FindingLedger, finding_id: str,
                   view: Callable[[Collection[str]], Any]) -> bool:
    """True when the finding was resolved in the last review and nothing it was decided on has changed since.

    Conservative: a finding without a recorded resolution digest may always reopen."""
    if not ledger.reviews:
        return False
    previous = {decision.finding_id: decision.status for decision in ledger.reviews[-1].decisions}
    kept = state['resolved'].get(finding_id)
    record = next((item for item in ledger.records if item.id == finding_id), None)
    if previous.get(finding_id) != 'resolved' or not isinstance(kept, dict) or record is None:
        return False
    return bool(kept.get('digest') == finding_digest(record, kept.get('ids', []), view))


def refuse_unchanged_reopens(decisions: Sequence[dict[str, Any]], *, is_open: Callable[[Mapping[str, Any]], bool],
                             prior: Mapping[str, dict[str, Any]],
                             refused_reopen: Callable[[str], bool]) -> tuple[list[dict[str, Any]], list[str]]:
    """Each decision reopening a resolved finding with unchanged inputs is replaced by its prior resolved decision.

    `refused_reopen` is `reopen_refused` bound to the loop's state, ledger and view."""
    kept: list[dict[str, Any]] = []
    refused: list[str] = []
    for decision in decisions:
        finding_id = decision.get('finding_id')
        if (isinstance(finding_id, str) and is_open(decision) and finding_id in prior
                and refused_reopen(finding_id)):
            kept.append(dict(prior[finding_id]))
            refused.append(finding_id)
        else:
            kept.append(decision)
    return kept, refused


# ----- carried review parts -----

def carry_digest(identity: str, payload: Mapping[str, Any]) -> str:
    """A review part's cited inputs under the loop's identity."""
    return _digest({'identity': identity, **payload})


__all__ = [
    'MAX_ROUND_HISTORY',
    'NON_CONVERGENCE_ROUNDS',
    'NOT_CONVERGING_CODES',
    'REVIEW_MEMORY_VERSION',
    'carry_digest',
    'convergence_summary',
    'finding_digest',
    'hold_if_not_converging',
    'loop_state',
    'not_converging',
    'note_carried',
    'note_refused',
    'record_round',
    'refuse_unchanged_reopens',
    'remember_resolutions',
    'reopen_refused',
    'reset_convergence',
    'review_identity',
    'review_policy',
    'review_policy_digest',
]
