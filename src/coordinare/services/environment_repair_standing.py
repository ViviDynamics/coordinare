"""In an execution repair, review's acceptance stands for the records the repair left alone.

Maintainer ruling 2027-01-01 (issue 376). Dettmore resume-056e: review had accepted a manifest whose install then
failed on two commands. The repair changed install records only, yet its review reopened four findings it had resolved
at acceptance, against checks that were byte for byte what it had accepted (one was resolved because the check "accepts
only exit statuses 0 and 1" and reopened because it "accepts status 1 unconditionally"), and raised three more on other
unchanged checks. A repair's author may not change a record that never ran, so the one permitted revision could close
none of them; the repair fell back to re-authoring the whole manifest and the attempt ran out of time.

The sticky review (ruling 2026-12-04) already keeps a resolved finding resolved while nothing it was decided on
changed, but it counts a changed prerequisite as a change, and every repaired install is a prerequisite of the checks
behind it. This narrows that for a repair, and nare-native-031 with it: the review of an execution repair judges the
records the repair changed or added and the records that ran and failed. Every other record is as review accepted it.
A finding resolved at acceptance cannot reopen on such records alone, and a new finding cannot be raised on them alone.
A defect in one of them is found when it runs: it is then a record that ran and failed, and the next repair's to fix.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

import structlog

from coordinare.services.environment_delta import changed_ids

if TYPE_CHECKING:
    from collections.abc import Callable, Collection, Mapping, Sequence

    from coordinare_service_inference.environment.models import EnvironmentManifest

log = structlog.get_logger()

REPAIR_REVIEW_RULE = (
    "This is the review of an execution repair. The manifest it repairs was accepted by review and then executed. "
    "repair_review.reviewable_ids are the records this repair changed or added and the records that ran and failed: "
    "judge those. Every other record is as review accepted it and its acceptance stands, so a finding that names only "
    "such records, or a resolved finding reopened on them alone, is set aside by the daemon. A defect in a record that "
    "has not run yet is found when it runs.")


@dataclass(frozen=True)
class RepairStanding:
    """What a repair's review may judge: ``reviewable`` records, and coverage as a whole only when the repair changed
    which records exist or what the criteria map to."""

    reviewable: frozenset[str]
    coverage_changed: bool

    def stands(self, named: Collection[str]) -> bool:
        """True when nothing these ids name is this repair's to be judged on. A finding naming no record is about the
        candidate's coverage as a whole, which stands unless the repair changed it."""
        if not named:
            return not self.coverage_changed
        return self.reviewable.isdisjoint(named)

    def packet(self) -> dict[str, Any]:
        return {"repair_review": {"rule": REPAIR_REVIEW_RULE, "reviewable_ids": sorted(self.reviewable)}}


def repair_standing(accepted: EnvironmentManifest | None, candidate: EnvironmentManifest,
                    roots: Collection[str]) -> RepairStanding | None:
    """The standing of ``candidate``'s records against the manifest review accepted and the installer then ran.

    None when there is no such manifest, or the reviewed scope changed since (an unchanged record then answers
    different criteria, so nothing stands)."""
    if accepted is None or accepted.scope_contract_digest != candidate.scope_contract_digest:
        return None
    changes = changed_ids(accepted, candidate.model_dump(mode="json"))
    coverage_changed = bool(changes["removed"]) or accepted.criterion_checks != candidate.criterion_checks
    return RepairStanding(frozenset({*changes["changed"], *changes["added"], *roots}), coverage_changed)


def settle_standing(data: Mapping[str, Any], standing: RepairStanding, *, prior: Mapping[str, Mapping[str, Any]],
                    cited: Callable[[str], Collection[str]], records: Callable[[Collection[str]], Collection[str]],
                    ) -> tuple[dict[str, Any], list[str], list[list[str]]]:
    """A repair review with its acceptance-breaking parts set aside.

    Each decision reopening a finding the last review resolved, whose cited records all stand, is replaced by that
    resolved decision; each new finding whose records all stand is dropped. Returns the assessment, the finding ids
    kept resolved and the affected ids of each dropped finding. ``cited`` gives a retained finding's ids, ``records``
    the records a list of ids names (a requirement stands for its checks)."""
    kept: list[Any] = []
    refused: list[str] = []
    for decision in _items(data.get("decisions")):
        finding_id = decision.get("finding_id") if isinstance(decision, dict) else None
        before = prior.get(finding_id) if isinstance(finding_id, str) else None
        if (isinstance(finding_id, str) and before is not None and before.get("status") == "resolved"
                and decision.get("status") == "open" and standing.stands(records(cited(finding_id)))):
            kept.append(dict(before))
            refused.append(finding_id)
        else:
            kept.append(decision)
    findings: list[Any] = []
    dropped: list[list[str]] = []
    for finding in _items(data.get("findings")):
        named = finding.get("affected_ids") if isinstance(finding, dict) else None
        if isinstance(named, list) and all(isinstance(item, str) for item in named) and standing.stands(records(named)):
            dropped.append(sorted(named))
        else:
            findings.append(finding)
    if refused or dropped:
        # Ids only: both are schema-validated record and finding names.
        log.info("env_cache.repair_acceptance_stands", kept_resolved=refused, findings_set_aside=dropped)
    return {**data, "decisions": kept, "findings": findings}, refused, dropped


def _items(value: Any) -> Sequence[Any]:
    return value if isinstance(value, list) else []
