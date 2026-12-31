"""Daemon-owned transitions for independently adjudicated coverage findings."""
from __future__ import annotations

import re
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, NoReturn, TypedDict, Unpack

from coordinare_service_inference.environment.findings import (
    TEXT_BYTES,
    FindingLedger,
    FindingProposal,
    FindingRecord,
    FindingReview,
)
from pydantic import ValidationError

from coordinare.services.environment_attempt import EnvironmentDiscoveryError

if TYPE_CHECKING:
    from collections.abc import Iterable, Mapping, Sequence

    from coordinare_service_inference.environment.findings import FindingResponse
    from coordinare_service_inference.environment.models import (
        CoverageAssessmentProposal,
        EnvironmentManifest,
        EnvironmentManifestProposal,
    )


MAX_FINDINGS = 128
CURRENT_REVIEW_VERSION = 2
RELEASE_CATEGORIES = frozenset({'remote_state', 'runtime_network', 'deployment_image'})


class HoldAttribution(TypedDict, total=False):
    """EnvironmentDiscoveryError's own attribution arguments, with its defaults."""

    global_owned: bool
    ids: Iterable[str]


class FindingValidationError(EnvironmentDiscoveryError):
    """Trusted diagnostic for correcting finding structure, never model prose."""

    def __init__(self, message: str, *, code: str, location: tuple[str, ...], rule: str | None = None,
                 **attribution: Unpack[HoldAttribution]) -> None:
        super().__init__(message, code=code, **attribution)
        self.location = location
        self.rule = rule


# Maintainer ruling 2026-10-31: an indeterminate judgment must say what blocks it. Dettmore e2e-36's c01 reviewer returned
# indeterminate with no finding, ruling or capability gap, and the attempt held with nothing an author could act on.
BARE_INDETERMINATE = ('An indeterminate verdict must name what prevents judgment: report a finding citing the missing or '
                      'conflicting evidence (or keep an existing finding open), or set capability_unavailable with an '
                      'open capability finding. Otherwise judge accept or revise.')


def refuse_finding(message: str, *, code: str = 'review_findings_invalid',
                   location: tuple[str, ...] = (), rule: str | None = None) -> NoReturn:
    raise FindingValidationError(message, code=code, location=location, rule=rule) from None


def manifest_obligation_ids(manifest: EnvironmentManifest | EnvironmentManifestProposal) -> set[str]:
    """Use the same record IDs for a review packet and for admission of its findings."""
    ids = {item.id for group in ('requirements', 'checks', 'install', 'services') for item in getattr(manifest, group)}
    for service in manifest.services:
        ids.update(command.id for command in (service.init, service.start, service.health, service.stop) if command is not None)
    return ids


# Model-chosen ids and paths are echoed only when they are plain names.
_SAFE_NAME = re.compile(r'[A-Za-z0-9_.:/@+-]{1,160}')


def _named(values: list[str]) -> str:
    return ', '.join(value if _SAFE_NAME.fullmatch(value) else '(unnamed)' for value in values[:8])


def _response_problem(response: FindingResponse, inspected: Mapping[str, str] | None, known: set[str]) -> str:
    unread = [path for path in response.sources if inspected is not None and path not in inspected]
    unknown = [identifier for identifier in response.affected_ids if identifier not in known]
    parts = [*([f'unread sources {_named(unread)}'] if unread else []),
             *([f'affected_ids that are not manifest record ids {_named(unknown)}'] if unknown else [])]
    return f'{_named([response.finding_id])} has ' + ' and '.join(parts) if parts else ''


# Dettmore resume-012m: the single reviewer named scope criterion ids (S9f138..., Sbbd49...) in affected_ids and was
# refused "finding refers to unknown manifest obligation", with no finding, no id and no rule; one reviewer spent three
# corrections on it and the last one four, the early stop holding the attempt. The divided review's part reviewers
# were always told (environment_shard_construction._finding_reference_errors); the single review now is too.
UNKNOWN_OBLIGATION_GUIDANCE = ('affected_ids must name manifest obligations (requirement, install, check or service '
                               'ids), never scope criterion ids. Name the check or requirement that should cover a '
                               'criterion, or leave affected_ids empty.')


def validate_finding_response_ids(responses: list[FindingResponse], ledger: FindingLedger) -> None:
    """One response to every open finding, none twice, and none to a finding the ledger does not hold."""
    ids = [response.finding_id for response in responses]
    if (len(set(ids)) != len(ids) or not set(ledger.open_ids()) <= set(ids)
            or not set(ids) <= {record.id for record in ledger.records}):
        refuse_finding('finding response IDs must match established objections', code='finding_response_ids_invalid')


def validate_finding_responses(responses: list[FindingResponse], *, ledger: FindingLedger,
                               inspected: Mapping[str, str], manifest: EnvironmentManifest) -> None:
    validate_finding_response_ids(responses, ledger)
    validate_finding_response_references(responses, known=manifest_obligation_ids(manifest), inspected=inspected)


def validate_finding_response_references(responses: list[FindingResponse], *, known: set[str],
                                          inspected: Mapping[str, str] | None) -> None:
    """Check record references together. Only the merge has every check author's inspected sources."""
    problems = [_response_problem(response, inspected, known) for response in responses]
    if any(problems):
        # Named, since Dettmore e2e-37's global author was told only that its responses were invalid: one listed
        # 'activation' in affected_ids, and three merge rounds passed without it learning which value to drop.
        named = '; '.join(problem for problem in problems if problem)[:1500]
        # Dettmore native-015 held executable_merge_invalid with error_detail review_findings_invalid alone. Only the
        # global author writes finding responses, so no check group is ever sent this (global_owned), and the hold names
        # the findings and the ids that are not records.
        flagged = [response for response, problem in zip(responses, problems, strict=True) if problem]
        ids = [response.finding_id for response in flagged] + [
            identifier for response in flagged for identifier in response.affected_ids if identifier not in known]
        partial = inspected is None
        first = next(index for index, problem in enumerate(problems) if problem)
        raise FindingValidationError(
            'finding responses must address every open objection with read evidence; correct: ' + named
            + '. Keep requirement, install, check, service and service command IDs in affected_ids. '
            'Describe activation, paths, variable and credential names in rationale. Use [] if no record applies. '
            'Cite only files you read in sources.', code='review_findings_invalid',
            location=('finding_responses', str(first), 'affected_ids') if partial else (),
            rule='global_response_targets' if partial else None,
            global_owned=True, ids=[identifier for identifier in ids if _SAFE_NAME.fullmatch(identifier)]) from None


DUPLICATE_RETAINED_GUIDANCE = ('A new finding never repeats a retained one: decide that finding in decisions instead, '
                               'open with this rationale or resolved. Reopening a resolved finding is judged as any '
                               'reopen is.')


def duplicate_finding_errors(proposal: CoverageAssessmentProposal,
                             records: Sequence[FindingRecord]) -> list[dict[str, Any]]:
    """A correctable error for each new finding with the category and the (non-empty) affected_ids of a retained one.

    Dettmore resume-012n: reviews 11 to 13 each filed about six new findings for issues the ledger already held open
    with the same category and affected_ids (gh as F0021, F0026 and F0031; cucumber as F0023, F0028 and F0033), so the
    open count grew by duplicates alone and the review loop held as not converging. merge_duplicate_findings only
    merged findings within one review."""
    retained: dict[tuple[str, frozenset[str]], list[str]] = {}
    for record in records:
        proposal_of = getattr(record, 'proposal', None)
        category, affected = getattr(proposal_of, 'category', None), getattr(proposal_of, 'affected_ids', None)
        if isinstance(category, str) and affected:
            retained.setdefault((category, frozenset(affected)), []).append(record.id)
    errors: list[dict[str, Any]] = []
    for index, finding in enumerate(proposal.findings):
        ids = retained.get((finding.category, frozenset(finding.affected_ids))) if finding.affected_ids else None
        if ids:
            errors.append({'code': 'review_findings_invalid', 'location': ['assessment', 'findings', str(index)],
                           'retained_ids': ids,
                           'guidance': f'finding {index} repeats {", ".join(ids)} (same category and affected_ids). '
                                       + DUPLICATE_RETAINED_GUIDANCE})
    return errors


def release_check_ids(manifest: EnvironmentManifest) -> frozenset[str]:
    """A validated scope mapping contains exactly the required criteria and their required, unscoped checks."""
    return frozenset(check for checks in manifest.criterion_checks.values() for check in checks)


def release_target_errors(proposal: CoverageAssessmentProposal, checks: frozenset[str] | None) -> list[dict[str, Any]]:
    """Executable release requests must reach independent scope review through a structured check ID."""
    if checks is None:
        return []
    return [{'code': 'review_findings_invalid', 'location': ['assessment', 'findings', str(index), 'affected_ids'],
             'guidance': 'For a release request, put the affected check ID from criterion_checks in affected_ids. '
                         'A criterion ID or a name in the issue text cannot route the request. For an uncovered '
                         'obligation, report the coverage gap instead.'}
            for index, finding in enumerate(proposal.findings)
            if finding.category in RELEASE_CATEGORIES and checks.isdisjoint(finding.affected_ids)]


def apply_finding_review(ledger: FindingLedger, *, manifest: EnvironmentManifest,
                         proposal: CoverageAssessmentProposal, reviewer_inputs: Mapping[str, str]) -> FindingLedger:
    if manifest.scope_contract and (errors := release_target_errors(proposal, release_check_ids(manifest))):
        refuse_finding(errors[0]['guidance'], location=tuple(errors[0]['location']), rule='missing_release_check')
    if duplicates := duplicate_finding_errors(proposal, ledger.records):
        named = '; '.join(error['guidance'].removesuffix(DUPLICATE_RETAINED_GUIDANCE).strip() for error in duplicates)
        refuse_finding(f'{named} {DUPLICATE_RETAINED_GUIDANCE}', location=tuple(duplicates[0]['location']),
                       rule='duplicate_retained_finding')
    subject = ReviewSubject(manifest.source_commit, manifest.digest(), manifest_obligation_ids(manifest))
    result = apply_evidence_review(ledger, subject=subject,
        proposal=proposal, reviewer_inputs=reviewer_inputs)
    # Executable review only: a source review's indeterminate on unknown applicability still holds as designed.
    if proposal.verdict == 'indeterminate' and not result.open_ids():
        refuse_finding(BARE_INDETERMINATE, location=('verdict',), rule='indeterminate_without_finding')
    return result


@dataclass(frozen=True)
class ReviewSubject:
    source_commit: str
    digest: str
    obligation_ids: set[str]


def _check_duplicate_decisions(ledger: FindingLedger, proposal: CoverageAssessmentProposal) -> None:
    retained = {record.id for record in ledger.records}
    for index, decision in enumerate(proposal.decisions):
        target = decision.duplicate_of
        if target is None:
            continue
        location = ('decisions', str(index))
        if decision.status != 'resolved':
            refuse_finding('A duplicate entry must use status resolved; its original finding remains independently blocking.',
                location=(*location, 'status'), rule='duplicate_must_be_resolved')
        if target not in retained or target == decision.finding_id:
            refuse_finding('duplicate_of must name another retained finding ID, never itself or a new finding.',
                location=(*location, 'duplicate_of'), rule='invalid_duplicate_target')


ALSO_REPORTED = '\n\nAlso reported: '


def merge_duplicate_findings(findings: list[FindingProposal]) -> list[FindingProposal]:
    """One finding per category and set of affected ids in a review: their texts and sources are kept in the first.

    nare-native-034: two reviewers of a divided manifest filed F0010 and F0011 for the same install-aws launcher, with
    the same category and affected ids, and the author answered both. A finding naming no ids is never merged."""
    merged: dict[tuple[str, frozenset[str]], FindingProposal] = {}
    kept: list[FindingProposal] = []
    for finding in findings:
        key = (finding.category, frozenset(finding.affected_ids))
        first = merged.get(key) if finding.affected_ids else None
        if first is None:
            if finding.affected_ids:
                merged[key] = finding
            kept.append(finding)
            continue
        issue = (first.issue + ALSO_REPORTED + finding.issue).encode()[:TEXT_BYTES].decode(errors='ignore')
        update: dict[str, Any] = {
            'issue': issue, 'sources': [*first.sources, *(path for path in finding.sources if path not in first.sources)]}
        if hasattr(first, 'inspection_requests'):
            # Scope findings keep every request either reviewer asked for, bound to the one finding id.
            update['inspection_requests'] = _merged_requests(first, finding)
        combined = first.model_copy(update=update)
        kept[kept.index(first)] = combined
        merged[key] = combined
    return kept


# A scope finding's inspection requests, as ScopeFindingProposal bounds them.
MAX_MERGED_REQUESTS = 8


def _merged_requests(first: FindingProposal, other: FindingProposal) -> list[Any]:
    """Both scope findings' inspection requests, first's first, without repeats and within the finding's bound."""
    merged: list[Any] = []
    for request in [*getattr(first, 'inspection_requests', []), *getattr(other, 'inspection_requests', [])]:
        if request not in merged:
            merged.append(request)
    return merged[:MAX_MERGED_REQUESTS]


def apply_evidence_review(ledger: FindingLedger, *, subject: ReviewSubject, proposal: CoverageAssessmentProposal,
                          reviewer_inputs: Mapping[str, str]) -> FindingLedger:
    """Produce a new checked ledger; never mutate history during model correction."""
    proposal = proposal.model_copy(update={'findings': merge_duplicate_findings(list(proposal.findings))})
    source_commit, subject_digest, obligation_ids = subject.source_commit, subject.digest, subject.obligation_ids
    if ledger.source_commit != source_commit:
        refuse_finding('finding source identity changed', code='source_identity')
    _check_duplicate_decisions(ledger, proposal)
    if len(ledger.records) + len(proposal.findings) > MAX_FINDINGS:
        refuse_finding(f'At most {MAX_FINDINGS-len(ledger.records)} new findings fit; adjudicate retained IDs in decisions instead of re-adding them.',
            code='review_findings_limit', location=('findings',))
    for index, finding in enumerate(proposal.findings):
        location = ('assessment', 'findings', str(index))
        if unread := [path for path in finding.sources if path not in reviewer_inputs]:
            refuse_finding(f'finding {index} cites unread evidence ({_named(unread)}): cite only files indexed in '
                           'mandatory_evidence or read with tools', code='review_citations_invalid',
                           location=(*location, 'sources'))
        if unknown := [identifier for identifier in finding.affected_ids if identifier not in obligation_ids]:
            refuse_finding(f'finding {index} names {_named(unknown)} in affected_ids, which are not manifest '
                           'obligations. ' + UNKNOWN_OBLIGATION_GUIDANCE, location=(*location, 'affected_ids'),
                           rule='unknown_manifest_id')
    for decision in proposal.decisions:
        if not set(decision.sources) <= reviewer_inputs.keys():
            refuse_finding('decision cites unread evidence', code='review_citations_invalid')
    records = [*ledger.records]
    added_ids = []
    for finding in proposal.findings:
        fid = f'F{len(records)+1:04}'
        added_ids.append(fid)
        records.append(FindingRecord(id=fid, proposal=finding, manifest_digest=subject_digest,
            source_commit=source_commit, inputs={path: reviewer_inputs[path] for path in finding.sources}))
    try:
        result = FindingLedger(source_commit=ledger.source_commit, records=records,
            reviews=[*ledger.reviews, FindingReview(sequence=len(ledger.reviews)+1,
                manifest_digest=subject_digest, inputs=dict(reviewer_inputs), decisions=proposal.decisions,
                added_ids=added_ids)])
    except ValidationError as exc:
        # Growth beyond trusted aggregate bounds is terminal; malformed model
        # decisions remain correctable within the existing schema allowance.
        if len(records) > MAX_FINDINGS or any(error.get('type') == 'finding_ledger_limit' for error in exc.errors()):
            refuse_finding('finding ledger limit exceeded', code='review_findings_limit')
        refuse_finding('finding adjudication is incomplete or invalid', location=('assessment', 'decisions'),
                       rule='invalid_finding_decisions')
    if (proposal.verdict == 'accept' and result.open_ids()) or (proposal.verdict == 'revise' and not result.open_ids()):
        refuse_finding('verdict contradicts explicit finding decisions', location=('assessment', 'verdict'),
                       rule='verdict_conflicts_with_findings')
    categories = {record.id: record.proposal.category for record in result.records}
    if proposal.capability_unavailable and (proposal.verdict == 'accept'
            or not any(categories[fid] == 'capability' for fid in result.open_ids())):
        refuse_finding('capability_unavailable requires an open cited capability finding; '
                       'set it false when capability impossibility is not established, preserving all blocking findings',
                       location=('assessment', 'capability_unavailable'), rule='missing_open_capability_finding')
    return result


def coverage_summary(value: object) -> dict[str, object] | None:
    """Public projections must never expose raw findings, inputs or model prose."""
    from coordinare_service_inference.environment.findings import finding_summary
    from coordinare_service_inference.environment.models import CoverageAssessment

    try:
        assessment = CoverageAssessment.model_validate(value)
    except (ValueError, TypeError):
        return None
    current = assessment.schema_version == CURRENT_REVIEW_VERSION
    return {'schema_version': assessment.schema_version, 'manifest_digest': assessment.manifest_digest,
            'verdict': assessment.verdict if current else 'refresh_required',
            'rationale': ('Independent coverage review accepted; source identities validated by daemon.'
                          if current and assessment.verdict == 'accept' else
                          'Coverage review requires attention; inspect private evidence.'),
            **finding_summary(assessment.finding_ledger)}
