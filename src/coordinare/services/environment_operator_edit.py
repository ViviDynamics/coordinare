"""A debug resume's operator edit, as the coverage reviewer sees and judges it (issue 376).

Maintainer ruling 2026-12-07 (Dettmore resume-012m). A debug resume (mode resume_debug) may carry an operator edit:
command records the operator replaced, with one reason, to see the services and checks behind a failure without
another multi-hour run. The edited records were never reviewed. In 012m the reviewer raised F0016 and F0020, each
asking only that the app-image build and check stand-ins (echo stubs the operator put in place of a build the
ruling of 2026-12-06 refuses) be undone; they stayed open and could never be answered by a repair.

So in a debug resume only:

- The reviewer is shown each operator-edited record id and the edit's reason (``operator_edit_packet``).
- Maintainer ruling 2026-12-08 (Dettmore resume-012t, whose full repair put the real app-image build back in place of
  the operator's echo stub): a repair author's change to an operator-edited record is put back exactly as edited,
  whatever the record's execution status, and removing one is refused as removing a locked record is
  (``restore_operator_edits``). It applies wherever a candidate is admitted (delta, full repair, divided merge), and
  the reviewer is shown the restored ids.
- A new finding that only asks to undo or restore an operator-edited record is out of scope: it is returned to the
  reviewer as a correctable review error naming the edit (``require_operator_scope``). Mechanically, a finding is
  judged that way when every id in its affected_ids is an operator-edited record the candidate still holds exactly as
  the operator edited it: the finding can then concern nothing but the edit. A finding whose affected_ids also name
  another record, or an edited record a repair has since changed, is judged normally. So is a finding naming no id.

Fresh and reviewed runs carry no operator edit (reviewed mode refuses one), so they are unchanged.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from coordinare_service_inference.environment.models import Command
from pydantic import ValidationError

from coordinare.services.environment_repair import _commands_by_id
from coordinare.services.environment_scope import _ResponseReferenceError

if TYPE_CHECKING:
    from collections.abc import Collection, Mapping

    from coordinare_service_inference.environment.models import (
        CoverageAssessmentProposal,
        EnvironmentManifest,
    )

REASON_CHARS = 4096
OPERATOR_EDIT_NOTE = (
    'operator_edits lists the command records the operator replaced for this debug run, with the edit\'s reason. The '
    'replacements are deliberate and out of scope for review: never report a finding that only asks to undo or restore '
    'an operator-edited record (for example, to put back a build or verification the edit replaced). Report any other '
    'problem normally, including one in a record that depends on an edited record. restored_ids, when present, lists '
    'edited records the repair author changed and the daemon put back exactly as the operator edited them.')
OUT_OF_SCOPE_GUIDANCE = (
    'This finding names only records the operator replaced for this debug run (operator_edits), each still exactly as '
    'the operator edited it, so it can only ask to undo or restore the edit, which is out of scope here. Drop it. If it '
    'reports a problem in another record as well, name that record in affected_ids too.')


def operator_edit_record(edit: Mapping[str, Any] | None, manifest: EnvironmentManifest) -> dict[str, Any] | None:
    """What a debug resume's attempt keeps of its operator edit: the edited ids, the reason and each edited record as
    the adopted manifest holds it. None when the run has no operator edit."""
    if not edit:
        return None
    ids = [identifier for identifier in edit.get('edited_ids') or [] if isinstance(identifier, str)]
    commands = _commands_by_id(manifest.model_dump(mode='json'))
    records = {identifier: commands[identifier] for identifier in ids if isinstance(commands.get(identifier), dict)}
    if not records:
        return None
    return {'edited_ids': sorted(records), 'reason': str(edit.get('reason') or '')[:REASON_CHARS], 'records': records}


def operator_edit_packet(edit: Mapping[str, Any] | None, restored: Collection[str] = ()) -> dict[str, Any]:
    """The review packet's view of the operator edit: ids, reason and the edited records a repair author's change to
    was undone, present only in a debug resume with one."""
    if not edit:
        return {}
    view: dict[str, Any] = {'edited_ids': list(edit['edited_ids']), 'reason': edit['reason']}
    if kept := sorted(set(restored) & set(edit['edited_ids'])):
        view['restored_ids'] = kept
    return {'operator_edits': view, 'operator_edits_note': OPERATOR_EDIT_NOTE}


def _same_command(item: Any, record: Mapping[str, Any]) -> bool:
    try:
        return isinstance(item, dict) and Command.model_validate(item).model_dump() == Command.model_validate(record).model_dump()
    except ValidationError:
        return False


def restore_operator_edits(candidate: dict[str, Any], edit: Mapping[str, Any] | None) -> tuple[list[str], list[str]]:
    """Put each operator-edited record the candidate changed back exactly as edited; return (restored, missing) ids.

    Every install, check and service lifecycle command with an edited id is replaced by the edited record, whether it
    passed, failed or never ran: the edit is the operator's, and only the operator changes it. A missing edited record
    is returned, never re-added: the caller refuses its removal. Without an operator edit nothing changes."""
    records: Mapping[str, Any] = (edit or {}).get('records') or {}
    if not records:
        return [], []
    found: set[str] = set()
    restored: list[str] = []

    def put_back(item: Any) -> Any:
        identifier = item.get('id') if isinstance(item, dict) else None
        if not isinstance(identifier, str) or identifier not in records:
            return item
        found.add(identifier)
        if _same_command(item, records[identifier]):
            return item
        restored.append(identifier)
        return dict(records[identifier])

    for key in ('install', 'checks'):
        if isinstance(candidate.get(key), list):
            candidate[key] = [put_back(item) for item in candidate[key]]
    for service in candidate.get('services') or []:
        if isinstance(service, dict):
            for phase in ('init', 'start', 'health', 'stop'):
                if isinstance(service.get(phase), dict):
                    service[phase] = put_back(service[phase])
    return sorted(set(restored)), sorted(set(records) - found)


def _as_edited(candidate: Mapping[str, Any], records: Mapping[str, Any]) -> set[str]:
    """The operator-edited ids the candidate still holds exactly as the operator edited them."""
    current = _commands_by_id(candidate)
    kept: set[str] = set()
    for identifier, record in records.items():
        try:
            same = (isinstance(current.get(identifier), dict) and Command.model_validate(current[identifier]).model_dump()
                    == Command.model_validate(record).model_dump())
        except ValidationError:
            same = False
        if same:
            kept.add(identifier)
    return kept


def operator_scope_errors(proposal: CoverageAssessmentProposal, candidate: Mapping[str, Any],
                          edit: Mapping[str, Any] | None) -> list[dict[str, Any]]:
    """A correctable error for each new finding that can only ask to undo or restore the operator edit."""
    if not edit or not proposal.findings:
        return []
    kept = _as_edited(candidate, edit['records'])
    errors: list[dict[str, Any]] = []
    for index, finding in enumerate(proposal.findings):
        named = set(finding.affected_ids)
        if named and named <= kept:
            errors.append({'code': 'review_findings_invalid', 'location': ['assessment', 'findings', str(index),
                                                                            'affected_ids'],
                           'operator_edited_ids': sorted(named),
                           'guidance': f'{OUT_OF_SCOPE_GUIDANCE} operator_edited_ids: {", ".join(sorted(named))}.'})
    return errors


def require_operator_scope(proposal: CoverageAssessmentProposal, candidate: Mapping[str, Any],
                           edit: Mapping[str, Any] | None) -> None:
    """Raises one correctable review error naming every out-of-scope finding; the native runtime shows the first
    error's guidance only, so it locates each finding in that text."""
    errors = operator_scope_errors(proposal, candidate, edit)
    if not errors:
        return
    if len(errors) > 1:
        located = '; '.join(f"findings[{error['location'][2]}] names {', '.join(error['operator_edited_ids'])}"
                            for error in errors)
        errors = [{**errors[0], 'guidance': f'{len(errors)} findings ask only to undo the operator edit. {located}. '
                                             f'{OUT_OF_SCOPE_GUIDANCE}'}, *errors[1:]]
    raise _ResponseReferenceError(errors)
