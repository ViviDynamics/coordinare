"""Reviewer findings that quote a rejected generation's command the candidate no longer contains.

Maintainer ruling 2026-12-04 (issue 376, dettmore-scope-009): the second repair removed ``--ignore-buildable-images``
from i_docker_images in every reply, yet four new findings said the step was "resubmitted with the same unsupported
flag", quoting the failed generation's command from the execution history. The open findings never shrank and the
attempt held as not converging. Two changes follow:

- The review packet shows each repaired command's previous and current argv side by side (``repaired_commands``).
- A new finding that quotes command text present in a rejected generation but absent from the candidate is returned to
  the reviewer for correction, naming the candidate's current command. A quote is judged only when it is provably
  absent: it must occur in a rejected generation's command and nowhere in any of the candidate's commands. A finding
  that also quotes text only the candidate's version of that command has (it compared both) is not refused.
"""

from __future__ import annotations

import json
import re
from typing import TYPE_CHECKING, Any

from coordinare.services.environment_repair import _commands_by_id
from coordinare.services.environment_scope import _ResponseReferenceError

if TYPE_CHECKING:
    from collections.abc import Mapping, Sequence

    from coordinare_service_inference.environment.models import CoverageAssessmentProposal

# A single quote opens or closes a quotation only outside a word, so an apostrophe ("candidate's") is not one.
_QUOTE = re.compile(r"(?<![A-Za-z0-9])'([^'\n]{8,400})'(?![A-Za-z0-9])|\"([^\"\n]{8,400})\"|`([^`\n]{8,400})`")
_SPACE = re.compile(r"\s+")
REPAIRED_COMMANDS_LIMIT = 64
REPAIRED_ARGV_BYTES = 2048
STALE_GUIDANCE = ("This finding quotes command text from a rejected generation that this candidate no longer contains "
                  "(stale_quotes; see repaired_commands). current_commands shows what the candidate runs now. Judge "
                  "the current command: report a problem it still has, quoting it, or drop the finding.")
REPAIRED_COMMANDS_NOTE = ('repaired_commands lists each command whose argv changed since the last rejected manifest, '
                          'with previous_argv (what failed or was refused) and current_argv (this candidate). Judge '
                          'current_argv; previous_argv and untrusted_execution_history are history. Quote only '
                          'current_argv when a finding concerns what this candidate runs.')


def _normal(text: str) -> str:
    return _SPACE.sub(" ", text).strip()


def _command_texts(manifest: Mapping[str, Any]) -> dict[str, str]:
    """Each command's argv as one normalized line, by id; activation has no argv and is left out."""
    texts: dict[str, str] = {}
    for identifier, command in _commands_by_id(manifest).items():
        argv = command.get("argv") if isinstance(command, dict) else None
        if isinstance(argv, list):
            texts[identifier] = _normal(" ".join(str(word) for word in argv))
    return texts


def _bounded(argv: Any) -> Any:
    if not isinstance(argv, list):
        return argv
    return [word if len(str(word)) <= REPAIRED_ARGV_BYTES else str(word)[:REPAIRED_ARGV_BYTES] + "..." for word in argv]


def repaired_commands(candidate: Mapping[str, Any], history: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    """The review packet's side-by-side view against the last rejected manifest, empty when nothing changed."""
    if not history or not isinstance(history[-1].get("manifest"), dict):
        return {}
    previous, current = _commands_by_id(history[-1]["manifest"]), _commands_by_id(candidate)
    rows: list[dict[str, Any]] = []
    for identifier in sorted({*previous, *current} - {"activation"}):
        old, new = previous.get(identifier), current.get(identifier)
        old_argv = old.get("argv") if isinstance(old, dict) else None
        new_argv = new.get("argv") if isinstance(new, dict) else None
        if old_argv is not None and old_argv != new_argv:
            rows.append({"id": identifier, "previous_argv": _bounded(old_argv), "current_argv": _bounded(new_argv)})
    if not rows:
        return {}
    return {"repaired_commands": rows[:REPAIRED_COMMANDS_LIMIT], "repaired_commands_note": REPAIRED_COMMANDS_NOTE}


# Dettmore resume-012n: the review packet is paged in key order, so the candidate (manifest) came early and
# untrusted_execution_history last; compaction had elided the early pages by the time reviewers judged, and four reviews
# in a row judged the failed generation's manifest and results as the candidate's. F0031 said "no install step provides
# gh under {cache} or on the activation PATH" of a candidate holding install-gh and {cache}/opt/gh/bin on its PATH.
# The last history entry now says it is not the candidate and what the candidate changed since it ran.
NOT_THE_CANDIDATE = ('This manifest ran and failed before the candidate under review was authored; its results are '
                     'history, not the candidate\'s. The candidate is manifest and has not run. candidate_changes lists '
                     'what the candidate adds, retires and changes relative to this manifest: judge those records as '
                     'the candidate defines them.')
CANDIDATE_CHANGES_LIMIT = 64


def _activation(manifest: Mapping[str, Any]) -> dict[str, Any]:
    activation = manifest.get('activation')
    return activation if isinstance(activation, dict) else {}


def candidate_changes(candidate: Mapping[str, Any], previous: Mapping[str, Any]) -> dict[str, Any]:
    """What the candidate adds, retires and changes relative to an executed manifest: added and changed commands with
    their current argv, retired check ids, and the activation before and after when it changed."""
    before, after = _commands_by_id(previous), _commands_by_id(candidate)
    before.pop('activation', None)
    after.pop('activation', None)
    added = [{'id': identifier, 'argv': _bounded(command.get('argv')), 'required': command.get('required', True)}
             for identifier, command in sorted(after.items()) if identifier not in before]
    changed = [{'id': identifier, 'current_argv': _bounded(command.get('argv'))}
               for identifier, command in sorted(after.items())
               if identifier in before and command.get('argv') != before[identifier].get('argv')]
    retired = sorted(identifier for identifier, command in after.items() if identifier in before
                     and command.get('required', True) is False and before[identifier].get('required', True) is not False)
    changes: dict[str, Any] = {}
    if added:
        changes['added'] = added[:CANDIDATE_CHANGES_LIMIT]
    if changed:
        changes['changed'] = changed[:CANDIDATE_CHANGES_LIMIT]
    if retired:
        changes['retired'] = retired[:CANDIDATE_CHANGES_LIMIT]
    if (now := _activation(candidate)) != (then := _activation(previous)):
        changes['activation'] = {'previous': then, 'current': now}
    return changes


def history_for_review(candidate: Mapping[str, Any], history: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
    """The execution history as a reviewer is shown it: unchanged, but for the last entry, which says it is not the
    candidate and carries candidate_changes against it."""
    shown = [dict(entry) for entry in history]
    if shown and isinstance(shown[-1].get('manifest'), dict):
        shown[-1] = {'not_the_candidate': NOT_THE_CANDIDATE,
                     'candidate_changes': candidate_changes(candidate, shown[-1]['manifest']), **shown[-1]}
    return shown


def _quotes(text: str) -> list[str]:
    return [_normal(next(group for group in match.groups() if group is not None)) for match in _QUOTE.finditer(text)]


def stale_finding_errors(proposal: CoverageAssessmentProposal, candidate: Mapping[str, Any],
                         history: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
    """A correctable error for each new finding that quotes a rejected generation's command text the candidate lacks."""
    rejected = [_command_texts(entry["manifest"]) for entry in history if isinstance(entry.get("manifest"), dict)]
    if not rejected or not proposal.findings:
        return []
    current = _command_texts(candidate)
    everything = "\n".join(current.values())
    previous: dict[str, list[str]] = {}
    for texts in rejected:
        for identifier, text in texts.items():
            previous.setdefault(identifier, []).append(text)
    errors: list[dict[str, Any]] = []
    for index, finding in enumerate(proposal.findings):
        quotes = _quotes(finding.issue)
        stale = [quote for quote in quotes
                 if quote not in everything and any(quote in text for texts in previous.values() for text in texts)]
        # Text only the candidate's version of a command has shows the reviewer compared both versions.
        compared = any(quote in text and not any(quote in old for old in previous.get(identifier, []))
                       for quote in quotes for identifier, text in current.items())
        if not stale or compared:
            continue
        sources = sorted(identifier for identifier, texts in previous.items()
                         if any(quote in text for quote in stale for text in texts))
        commands = {identifier: current.get(identifier, "(removed from this candidate)")[:REPAIRED_ARGV_BYTES]
                    for identifier in sources[:8]}
        # The native runtime returns only the guidance text to the reviewer, so it carries the quotes and commands too.
        guidance = (f"{STALE_GUIDANCE} stale_quotes: {json.dumps(stale[:8])}. "
                    f"current_commands: {json.dumps(commands, ensure_ascii=False)}.")
        errors.append({"code": "review_findings_invalid", "location": ["assessment", "findings", str(index), "issue"],
                       "stale_quotes": stale[:8], "current_commands": commands, "guidance": guidance})
    return errors


def require_current_quotes(proposal: CoverageAssessmentProposal, candidate: Mapping[str, Any],
                           history: Sequence[Mapping[str, Any]]) -> None:
    """Raises one correctable review error naming every stale finding: the native runtime shows the first error's
    guidance only, so it lists each finding's location in that text."""
    errors = stale_finding_errors(proposal, candidate, history)
    if not errors:
        return
    if len(errors) > 1:
        located = "; ".join(f"findings[{error['location'][2]}]: {error['guidance']}" for error in errors)
        errors = [{**errors[0], "guidance": f"{len(errors)} findings quote stale command text. {located}"}, *errors[1:]]
    raise _ResponseReferenceError(errors)
