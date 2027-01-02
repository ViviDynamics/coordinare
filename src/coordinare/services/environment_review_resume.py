"""A candidate whose review a provider failure interrupted is reviewed again on resume, and never authored again.

Dettmore resume-056i: a repair's revised delta was under review when the reviewer's provider refused every request.
The attempt resumed twice. The first resume replaced the finished revision with a full repair (a delta revision a
restart interrupts is not rebuilt), the second took that full repair's candidate as the base of another one, and both
resumes were spent on authoring before any review finished. The failure was the review's; the candidate was complete.

The candidate is saved with the attempt's parts just before its review starts, with what only its authoring knew: what
it was authored against, the evidence its authors bound, their finding responses, and the records the daemon put back
or retired while admitting it. A resume that finds one admits it again and sends it to review without an author call.
Finished review parts are reused as they always are, so only the missing parts are asked for.

A resumed review never continues in place: the authors' conversations were not rebuilt. An acceptance ends the repair.
Any other verdict is settled as usual and the repair starts again from the reviewed candidate, as a restart after that
review always did (a delta falls back to the full repair).

A first delta is not saved here: its saved parts already replay on resume, and it keeps its revision round that way.
"""
from __future__ import annotations

import hashlib
from typing import TYPE_CHECKING, Any, NamedTuple

from coordinare_service_inference.environment.models import EnvironmentManifest
from pydantic import ValidationError

from coordinare.services.environment_repair_triage import RepairTriage
from coordinare.services.environment_shard_construction import save_part, saved_part

if TYPE_CHECKING:
    from collections.abc import Collection, Mapping

    from coordinare.services.environment_attempt import AttemptBudget

KIND, NAME = 'awaiting', 'review'
# The detail of the delta fallback a resumed review causes, and of the candidate a resume could not admit again.
RESUMED_REVIEW = 'review resumed'
RESUME_REFUSED = 'resumed candidate not admitted'


def review_key(commit: str, failed: EnvironmentManifest | None) -> str:
    """One repair generation of one source commit: the manifest whose execution failed, or none before any ran."""
    return hashlib.sha256(f'{commit}:{failed.digest() if failed is not None else ""}'.encode()).hexdigest()


class Awaiting(NamedTuple):
    """A candidate going to review: its proposal, the manifest it was admitted as, the manifest its authors started
    from (None outside a repair) and the manifest whose execution failed (None before any ran)."""

    candidate: Mapping[str, Any]
    manifest: EnvironmentManifest
    base: EnvironmentManifest | None
    failed: EnvironmentManifest | None


def save_awaited(budget: AttemptBudget, awaiting: Awaiting, authored: Mapping[str, Any]) -> None:
    """Save the candidate now going to review; the flush before its review persists it.

    ``authored`` is what only the authoring knew (see ``authored_facts``). The base is kept whole only when it is not
    the failed manifest, which a resume is handed again."""
    candidate, manifest, base, failed = awaiting
    delta = bool(budget.repair_delta)
    if delta and not budget.delta_revisions:
        forget_awaited(budget)
        return
    triage = budget.repair_triage
    carried = base is not None and (failed is None or base.digest() != failed.digest())
    save_part(budget, KIND, NAME, review_key(manifest.source_commit, failed), manifest_digest=manifest.digest(),
              candidate=dict(candidate), delta=delta, delta_revisions=budget.delta_revisions,
              triage=triage.model_dump(mode='json') if delta and triage is not None else None,
              base_digest=base.digest() if base is not None else None,
              base=base.model_dump(mode='json') if carried and base is not None else None, **authored)


def authored_facts(budget: AttemptBudget, *, inputs: Mapping[str, str], finding_responses: list[dict[str, Any]],
                   delta_restored: Collection[str], reported_urls: Collection[str]) -> dict[str, Any]:
    """What a review packet shows that only the candidate's authoring produced; none of it is in the journal."""
    return {'inputs': dict(inputs), 'finding_responses': finding_responses, 'delta_restored': sorted(delta_restored),
            'reported_urls': sorted(reported_urls), 'restored_commands': sorted(budget.restored_commands),
            'retired_in_place': dict(budget.retired_in_place),
            'operator_edit_restored': sorted(budget.operator_edit_restored),
            'trial_observations': list(budget.trial_observations)}


def awaited_review(budget: Any) -> dict[str, Any] | None:
    """The saved candidate awaiting review, if any."""
    saved = ((getattr(budget, 'executable_parts', None) or {}).get(KIND) or {}).get(NAME)
    return saved if isinstance(saved, dict) else None


def forget_awaited(budget: Any) -> None:
    """Forget the saved candidate: its review gave a verdict, or its repair moved on without one."""
    parts = getattr(budget, 'executable_parts', None)
    if parts and KIND in parts:
        budget.executable_parts = {kind: part for kind, part in parts.items() if kind != KIND}


def adopt_awaited(budget: AttemptBudget, commit: str, failed: EnvironmentManifest | None, *, delta_allowed: bool) -> None:
    """Keep the saved candidate only while it is this repair's established candidate; a delta's triage (with the
    closure its revision widened) becomes the attempt's again. Anything else is forgotten, and the resume runs as one
    without a saved candidate does."""
    if awaited_review(budget) is None:
        return
    saved = saved_part(budget, KIND, NAME, review_key(commit, failed))
    established = budget.coverage_manifest
    triage = _triage(saved)
    if (saved is None or established is None or established.digest() != saved.get('manifest_digest')
            or not _shaped(saved) or not _base_known(saved, failed)
            or (saved['delta'] and not _delta_resumable(budget, saved, triage, failed, delta_allowed))):
        forget_awaited(budget)
        return
    if saved['delta']:
        budget.repair_triage = triage


def _shaped(saved: Mapping[str, Any]) -> bool:
    return (isinstance(saved.get('candidate'), dict) and isinstance(saved.get('inputs'), dict)
            and isinstance(saved.get('delta'), bool) and isinstance(saved.get('finding_responses'), list))


def _triage(saved: Mapping[str, Any] | None) -> RepairTriage | None:
    if saved is None or not isinstance(saved.get('triage'), dict):
        return None
    try:
        return RepairTriage.model_validate(saved['triage'])
    except ValidationError:
        return None


def _delta_resumable(budget: AttemptBudget, saved: Mapping[str, Any], triage: RepairTriage | None,
                     failed: EnvironmentManifest | None, delta_allowed: bool) -> bool:
    """A saved delta revision is reviewed as a delta only in the repair that authored it: same failed manifest, same
    revision round, and a delta repair still this generation's kind."""
    return (delta_allowed and triage is not None and failed is not None and triage.manifest_digest == failed.digest()
            and budget.delta_revisions > 0 and saved.get('delta_revisions') == budget.delta_revisions)


def _base_known(saved: Mapping[str, Any], failed: EnvironmentManifest | None) -> bool:
    try:
        base = awaited_base(saved, failed)
    except ValidationError:
        return False
    return (base.digest() if base is not None else None) == saved.get('base_digest')


def awaited_base(saved: Mapping[str, Any], failed: EnvironmentManifest | None) -> EnvironmentManifest | None:
    """What a saved candidate was authored against: nothing, the failed manifest, or the manifest kept with it."""
    if isinstance(saved.get('base'), dict):
        return EnvironmentManifest.model_validate(saved['base'])
    return failed if saved.get('base_digest') is not None else None
