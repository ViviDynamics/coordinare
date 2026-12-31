"""Pure, shape-guarded review diagnostics; final domain admission stays authoritative."""
from __future__ import annotations

import json
import re
from typing import TYPE_CHECKING, Any, TypedDict, Unpack

from coordinare_service_inference.environment.findings import REVIEW_RATIONALE_BYTES, TEXT_BYTES

from coordinare.services.agent_runtime.models import AdmissionIssue

# nare-native-042: the phase packet is cited as @phase-packet in evidence results, a shard reviewer cited it, was told
# to read each uninspected cited file with read_source, and spent invalid evidence calls on it twice.
PACKET_SOURCE = '@phase-packet'
PACKET_CITATION_NOTE = (f' {PACKET_SOURCE} is your task packet, not a repository file: remove it from sources and '
                        'never read it with read_source.')


def packet_citation_note(sources: Sequence[Any], invalid: Sequence[int | str]) -> str:
    """The packet note when an uninspected citation names the task packet rather than a file; otherwise ''."""
    named = [sources[int(index)] for index in invalid if 0 <= int(index) < len(sources)]
    return PACKET_CITATION_NOTE if PACKET_SOURCE in named else ''

if TYPE_CHECKING:
    from collections.abc import Mapping, Sequence

    from coordinare.services.environment_review_evidence import ApprovalRequirements

# This policy is checkpoint-bound by the phase adapter. Changing the selected
# fields or their meaning requires a version change, even if JSON Schema is stable.
REVIEW_DIAGNOSTICS_POLICY = 'review_evidence_and_references_v15'
REVIEW_ENVELOPES = frozenset({'scope_assessment', 'assessment'})
# The domain bounds FindingEvidence.bounded_text applies: a finding's issue, and a reviewer's rationale.
REVIEW_TEXT_MAX_UTF8_BYTES = TEXT_BYTES
REVIEW_RATIONALE_MAX_UTF8_BYTES = REVIEW_RATIONALE_BYTES
# nare-native-004: told only to rewrite within the bound, a shard reviewer trimmed 22-84 bytes per correction
# (2252, 2200, 2178, 2094, 2076, 2052) until its shared correction allowance was spent. A concrete target with margin
# lets one rewrite land; the bound and the allowance are unchanged.
REVIEW_TEXT_TARGET_UTF8_BYTES = REVIEW_TEXT_MAX_UTF8_BYTES * 4 // 5


def text_bound(field: str) -> tuple[int, int]:
    """A bounded field's maximum and its target with margin, in UTF-8 bytes."""
    maximum = REVIEW_RATIONALE_MAX_UTF8_BYTES if field == 'rationale' else REVIEW_TEXT_MAX_UTF8_BYTES
    return maximum, maximum * 4 // 5
UTF8_BYTES_PER_WORD = 6
# One correction names at most this many command faults, and this many root faults.
MAX_SECTION_ISSUES = 8


def exact_command_excerpt(excerpt: str, command_text: str) -> bool:
    """Compare against the command's quotable text (its own env assignments, then its argv, joined with spaces),
    without shell quoting or normalization."""
    return bool(excerpt.strip()) and excerpt in command_text


def root_fix_guidance(*, has_roots: bool) -> str:
    if not has_roots:
        return 'Omit root_fixes entirely because root_changes is empty. Do not put it inside outcome_evidence.'
    return ('For acceptance, put assessment.root_fixes before assessment.outcome_evidence as a separate field. '
            'Use each failed root ID in root_changes exactly once with one listed changed_id and a concrete '
            'reason the change addresses the failure. If a root has no listed changes, revise and identify '
            'the unresolved failure. Never invent a changed_id.')


def _shortened_criterion(evidence: dict[str, Any], counts: Mapping[str, int], extra: set[str]) -> str | None:
    """Point out one contiguous omission without echoing a rejected key or transferring its proof."""
    missing = counts.keys() - evidence.keys()
    if len(missing) != 1 or len(extra) != 1:
        return None
    expected, = missing
    received, = extra
    if not isinstance(received, str) or not re.fullmatch(r'S[0-9a-f]{16}', expected):
        return None
    gap = len(expected) - len(received)
    if gap <= 0 or not received.startswith('S') or not isinstance(evidence[received], list):
        return None
    # Prefer the longest matching prefix when the reviewer skipped a repeated sequence.
    for offset in range(len(received), 0, -1):
        if expected[:offset] + expected[offset + gap:] == received:
            position = next(i for i, key in enumerate(evidence, start=1) if key == received)
            return diagnostic_message('shortened criterion ID', {
                'code': 'review_unassigned_criterion', 'criterion_id': expected, 'key_position': position,
                'guidance': f'Check key {position} in outcome_evidence (counting from 1). '
                            f'Insert "{expected[offset:offset + gap]}" after the first {offset} characters '
                            f'to spell {expected} exactly. Verify the observations prove this criterion. '
                            'If they do not, revise. Return the complete assessment.'})
    return None


def _command_issues(evidence: dict[str, Any], requirements: ApprovalRequirements,
                    command_text: Mapping[str, str] | None) -> list[AdmissionIssue]:
    """Compare each shaped observation with the actual manifest, even on a schema rejection."""
    issues: list[AdmissionIssue] = []
    fixes = root_fix_guidance(has_roots=bool(requirements['root_changes']))
    counts = requirements['observation_counts']
    if extra := evidence.keys() - counts.keys():
        issues.append(AdmissionIssue('review_unassigned_criterion',
            _shortened_criterion(evidence, counts, extra) or
            'Keep the observations for assigned criterion IDs. Remove all other keys from outcome_evidence. '
            'Put rationale, verdict, sources and capability_unavailable directly inside assessment. ' + fixes,
            ('assessment', 'outcome_evidence')))
    for key, groups in requirements['eligible_commands'].items():
        observations = evidence.get(key)
        if not isinstance(observations, list):
            continue
        for group in groups:
            allowed = group['command_ids']
            for position in group['positions']:
                if position > len(observations):
                    continue
                item = observations[position - 1]
                if not isinstance(item, dict):
                    continue
                location = ('assessment', 'outcome_evidence', key, position - 1)
                identifier, excerpt = item.get('command_id'), item.get('excerpt')
                if isinstance(identifier, str) and identifier not in allowed:
                    details = {'code': 'review_ineligible_command', 'criterion_id': key, 'position': position,
                               'eligible_command_ids': allowed[:16], 'remaining_choices': max(0, len(allowed) - 16),
                               'guidance': ('Use eligible_commands for this position. Update command_id, excerpt and '
                                            'demonstrates together from the same candidate command. Reuse a command '
                                            'where it proves multiple outcomes. If none proves the outcome, revise. '
                                            if allowed else
                                            'The candidate has no eligible command for this position, so this criterion '
                                            'cannot be accepted. Revise with a finding that names the criterion. ')
                                           + 'Return the complete assessment. ' + fixes}
                    issues.append(AdmissionIssue('review_ineligible_command',
                        diagnostic_message('ineligible evidence command', details), (*location, 'command_id')))
                elif (isinstance(identifier, str) and isinstance(excerpt, str) and command_text is not None
                      and identifier in command_text and not exact_command_excerpt(excerpt, command_text[identifier])):
                    issues.append(AdmissionIssue('review_excerpt_mismatch',
                        diagnostic_message('excerpt must occur in the cited command', {
                            'code': 'review_excerpt_mismatch', 'criterion_id': key, 'position': position,
                            'guidance': 'First reconsider the verdict using the actual candidate argv. If no '
                                        'eligible command proves this outcome, revise. Keep assigned blockers open. '
                                        'For a new defect cite the affected record from permitted_manifest_ids in '
                                        'affected_ids. If the command proves the outcome, copy a nonblank substring '
                                        'of its argv joined with single spaces, or one of its own env entries as '
                                        'NAME=value. Quote only the command itself, not a file or script it runs. '
                                        'Do not add shell quotes, brackets or commas. Check every position using '
                                        'this command.'}),
                        (*location, 'excerpt')))
                if isinstance(item.get('demonstrates'), str) and not item['demonstrates'].strip():
                    issues.append(AdmissionIssue('review_empty_explanation',
                        'Explain how the command proves this outcome.', (*location, 'demonstrates')))
                if len(issues) >= MAX_SECTION_ISSUES:
                    return issues[:MAX_SECTION_ISSUES]
    return issues


def _root_issues(fixes: object, changes: Mapping[str, list[str]]) -> list[AdmissionIssue]:
    """Only daemon-assigned keys may appear in diagnostic paths."""
    if not isinstance(fixes, dict):
        return []
    issues = []
    if fixes.keys() - changes.keys():
        issues.append(AdmissionIssue('review_unassigned_root',
            root_fix_guidance(has_roots=bool(changes)), ('assessment', 'root_fixes')))
    for key, allowed in changes.items():
        location = ('assessment', 'root_fixes', key)
        fix = fixes.get(key)
        changed = fix.get('changed_id') if isinstance(fix, dict) else None
        reason = fix.get('reason') if isinstance(fix, dict) else None
        if not allowed:
            issues.append(AdmissionIssue('review_root_unchanged',
                'No eligible change addresses this root. Use revise and keep the relevant finding open or '
                'report the missing repair as a new finding. Do not invent a changed_id.', location))
        elif key not in fixes or (isinstance(changed, str) and changed not in allowed):
            missing = key not in fixes
            code = 'review_root_missing' if missing else 'review_root_change'
            issues.append(AdmissionIssue(code, diagnostic_message('missing or ineligible root fix', {
                'code': code, 'eligible_changed_ids': allowed[:16], 'remaining_choices': max(0, len(allowed) - 16),
                'guidance': 'Use a changed_id from root_changes for this root and explain how it fixes the '
                            'failure. If none does, revise with a finding.'}),
                location if missing else (*location, 'changed_id')))
        if allowed and isinstance(reason, str) and not reason.strip():
            issues.append(AdmissionIssue('review_root_reason',
                'Explain how the change addresses the failure.', (*location, 'reason')))
        if len(issues) >= MAX_SECTION_ISSUES:
            return issues[:MAX_SECTION_ISSUES]
    return issues


def _acceptance_issues(assessment: dict[str, Any], requirements: ApprovalRequirements,
                       command_text: Mapping[str, str] | None) -> list[AdmissionIssue]:
    issues: list[AdmissionIssue] = []
    evidence = assessment.get('outcome_evidence', {})
    if isinstance(evidence, dict):
        mismatches = []
        for key, expected in requirements['observation_counts'].items():
            observations = evidence.get(key, [])
            if isinstance(observations, list) and len(observations) != expected:
                mismatches.append(f'{key} expected {expected}, received {len(observations)}')
        if mismatches:
            issues.append(AdmissionIssue('review_outcome_count',
                diagnostic_message('incomplete outcome_evidence', {
                    'code': 'review_outcome_count', 'counts': mismatches[:16],
                    'guidance': 'For acceptance, give one observation for usability followed by one per runtime '
                                'need in order. Repeat the command with a separate explanation for each outcome '
                                'it proves. If evidence is insufficient, revise with findings.'}),
                ('assessment', 'outcome_evidence')))
        issues.extend(_command_issues(evidence, requirements, command_text))
    issues.extend(_root_issues(assessment.get('root_fixes', {}), requirements['root_changes']))
    rulings = assessment.get('criterion_rulings')
    if isinstance(rulings, list):
        for index, ruling in enumerate(rulings):
            if isinstance(ruling, dict) and ruling.get('verdict') == 'revise':
                issues.append(AdmissionIssue('review_verdict_conflict',
                    'Preserve unresolved criterion rulings and request revision.',
                    ('assessment', 'criterion_rulings', index, 'verdict')))
                break
    return issues


def _manifest_id_issues(location: tuple[str | int, ...], record: dict[str, Any],
                        permitted: set[str]) -> list[AdmissionIssue]:
    ids = record.get('affected_ids')
    invalid_ids = ([index for index, key in enumerate(ids) if isinstance(key, str) and key not in permitted]
                   if isinstance(ids, list) else [])
    if not invalid_ids:
        return []
    return [AdmissionIssue('review_unknown_manifest_id',
        diagnostic_message('affected_ids must reference permitted manifest records', {
            'code': 'review_unknown_manifest_id', 'invalid_indices': invalid_ids[:16],
            'remaining_invalid': max(0, len(invalid_ids) - 16),
            'guidance': 'Keep the finding and valid references. At the listed zero-based indices, '
                        'remove criterion IDs, finding IDs and other unlisted values. For a defective '
                        'check use its candidate id from permitted_manifest_ids. Use [] only when '
                        'no record applies.'}), (*location, 'affected_ids'))]


def _citation_issues(location: tuple[str | int, ...], record: dict[str, Any], envelope: str,
                     inspected: Mapping[str, str]) -> list[AdmissionIssue]:
    sources = record.get('sources')
    if not isinstance(sources, list):
        return []
    invalid = [index for index, path in enumerate(sources) if isinstance(path, str) and path not in inspected]
    if not invalid:
        return []
    code = 'scope_citations_invalid' if envelope == 'scope_assessment' else 'review_citations_invalid'
    details = {'code': code, 'invalid_source_indices': invalid, 'inspected_files': sorted(inspected)[:200],
               'more_inspected_files': max(0, len(inspected) - 200),
               'guidance': 'Read each uninspected cited file with read_source({"path":...}) before '
               'answering. Preserve the evidence needed for the judgment and return the complete envelope.'
               + packet_citation_note(sources, invalid)}
    return [AdmissionIssue(code, diagnostic_message('cites files not yet read', details), (*location, 'sources'))]


def _length_issues(location: tuple[str | int, ...], record: dict[str, Any], envelope: str) -> list[AdmissionIssue]:
    issues = []
    bounded_fields = (('rationale',) if envelope == 'scope_assessment' else ()) if len(location) == 1 else (
        ('issue',) if location[1] == 'findings' else ('rationale',))
    for field in bounded_fields:
        value = record.get(field)
        if not isinstance(value, str):
            continue
        try:
            byte_length = len(value.encode('utf-8'))
        except UnicodeEncodeError:
            issues.append(AdmissionIssue('response_utf8_invalid', 'Use valid Unicode text.', (*location, field)))
            continue
        maximum, target = text_bound(field)
        if byte_length > maximum:
            excess = byte_length - maximum
            cut = cut_point(value, target)
            details = {'max_utf8_bytes': maximum, 'actual_utf8_bytes': byte_length,
                       'actual_characters': len(value), 'remove_at_least_utf8_bytes': excess,
                       'target_utf8_bytes': target,
                       'passage_past_target': cut,
                       'guidance': f'Shorten this summary by at least {excess} UTF-8 bytes, and aim for '
                       f'{target} bytes or fewer (about '
                       f'{target // UTF8_BYTES_PER_WORD} words) so one rewrite is enough: '
                       'trimming a few words at a time spends a correction each. The target is reached at the '
                       'passage quoted in passage_past_target: end the summary before it, folding anything '
                       'essential from that passage and what follows into the text before it. Keep findings, '
                       'decisions, sources and all other fields unchanged.'}
            issues.append(AdmissionIssue('response_utf8_limit',
                                         diagnostic_message(f'exceeds {maximum} UTF-8 bytes',
                                                            details), (*location, field)))
    return issues


class ReviewAssignment(TypedDict, total=False):
    """What the daemon assigned the reviewer, where the phase has it. Each defaults to None."""

    approval_requirements: ApprovalRequirements | None
    command_text: Mapping[str, str] | None
    permitted_manifest_ids: Sequence[str] | None


def review_response_diagnostics(candidate: object, *, envelope: str, inspected: Mapping[str, str],
                                **assignment: Unpack[ReviewAssignment]) -> list[AdmissionIssue]:
    """Report independent citation, length, verdict and evidence faults without normalizing a model.

    Wrong-shaped values belong to the strict schema. No arbitrary candidate text
    is returned: diagnostics carry trusted field paths, indices, and counts.
    """
    approval_requirements = assignment.get('approval_requirements')
    permitted_manifest_ids = assignment.get('permitted_manifest_ids')
    if envelope not in REVIEW_ENVELOPES or not isinstance(candidate, dict):
        return []
    assessment = candidate.get(envelope)
    if not isinstance(assessment, dict):
        return []
    records: list[tuple[tuple[str | int, ...], dict[str, Any]]] = [((envelope,), assessment)]
    for field in ('findings', 'decisions'):
        items = assessment.get(field)
        if isinstance(items, list):
            records.extend(((envelope, field, index), item) for index, item in enumerate(items)
                           if isinstance(item, dict))
    issues = []
    accepting = assessment.get('verdict') == 'accept'
    field, opened = ('disposition', 'source_gap') if envelope == 'scope_assessment' else ('status', 'open')
    if accepting and any(location[1] == 'findings' or record.get(field) == opened for location, record in records[1:]):
        issues.append(AdmissionIssue('review_verdict_conflict',
            diagnostic_message('accept conflicts with unresolved findings', {
                'code': 'review_verdict_conflict',
                'guidance': 'Preserve genuine blockers and use revise. Accept requires empty findings and no open '
                            'decisions. Put positive evidence in rationale.'}), (envelope, 'verdict')))
    # A schema error elsewhere in the reply would otherwise hide missing observations until
    # the next turn. The domain still checks the commands, excerpts and outcomes on admission.
    if envelope == 'assessment' and accepting and approval_requirements:
        issues.extend(_acceptance_issues(assessment, approval_requirements, assignment.get('command_text')))
    permitted = set(permitted_manifest_ids) if envelope == 'assessment' and permitted_manifest_ids is not None else None
    for location, record in records:
        if permitted is not None and len(location) > 1 and location[1] == 'findings':
            issues.extend(_manifest_id_issues(location, record, permitted))
        issues.extend(_citation_issues(location, record, envelope, inspected))
        issues.extend(_length_issues(location, record, envelope))
    return issues


# nare names a check by the text before ", got " (nare.corrections.code_of), so that a rule still broken is never
# reported as fixed just because its value changed. Each diagnostic states its rule first and its varying details
# after that separator (nare-native-009: four byte counts read as four different checks, three of them "fixed").
GOT = ', got '
PASSAGE_CHARACTERS = 80


def diagnostic_message(rule: str, details: dict[str, Any]) -> str:
    return rule + GOT + json.dumps(details, sort_keys=True)


def diagnostic_details(message: str) -> dict[str, Any]:
    details: dict[str, Any] = json.loads(message.partition(GOT)[2])
    return details


def cut_point(value: str, target_bytes: int) -> str:
    """The passage that begins where the text passes ``target_bytes``, as the model can find it in its own text."""
    start = len(value.encode('utf-8')[:target_bytes].decode('utf-8', errors='ignore'))
    return ' '.join(value[start:start + PASSAGE_CHARACTERS].split())
