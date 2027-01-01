"""Delta repair: an execution repair re-authors only the closure of its failure, as changed and added records.

The failed accepted manifest is the base. A touched author returns the records it changes or adds; the daemon applies
them to the base by id, so every untouched record carries over unchanged. The result then passes the full admission
pipeline, including the closure guard. A patch never removes a record: an omitted base record is kept.
"""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from coordinare_service_inference.environment.models import (
    Activation,
    Command,
    Requirement,
    Service,
    content_key,
)
from pydantic import ValidationError

from coordinare.services.environment_delta_schema import RECORD_GROUPS
from coordinare.services.environment_obligations import (
    PartView,
    frozen_records,
    part_records,
    refuse_frozen,
    refuse_unrepaired_roots,
    releasable_paths,
)
from coordinare.services.environment_repair_triage import (
    ACTIVATION,
    GLOBAL,
    RepairTriage,
    depends_on_closure,
    is_admission,
    part_of,
    repair_parts,
)
from coordinare.services.environment_shard_construction import (
    CheckGroup,
    base_prefix,
    global_view,
    owns,
    parts_from_manifest,
)

if TYPE_CHECKING:
    from collections.abc import Collection, Iterable, Mapping

    from coordinare_service_inference.environment.models import EnvironmentManifest

    from coordinare.services.environment_repeated_failure import RepeatedFailure

# Failures a delta repair does not correct in place: the full repair runs instead while budget remains.
# nare-native-036: a group's mappings still named global checks the global author retired, and the error held the
# attempt with 5.8 hours left; the full repair can re-derive every mapping.
DELTA_FALLBACK = frozenset({"attempt_schema_limit", "repair_delta_rejected", "executable_merge_invalid", "repair_triage_stale",
                            "execution_command_changed", "criterion_mapping_invalid", "inherited_mapping_missing"})
# Proposal fields a manifest's standing review depends on; provenance and cache-only facts never change a judgment.
STANDING_EXCLUDED = frozenset({"manifest_digest", "probe_evidence", "untrusted_execution_history", "repaired_commands",
                               "repair_review",
                               "repaired_commands_note",
                               "untrusted_trial_observations", "daemon_restored_records", "daemon_retired_checks",
                               "daemon_retired_checks_note", "fixed_ids",
                               "execution_capabilities", "capabilities_digest",
                               # Every part's mappings: a part's standing is its own records (Dettmore native-011).
                               "criterion_mapping_facts", "criterion_mapping_facts_note"})
_PROPOSAL_FIELDS = ("runtime_endpoints", "criterion_checks", "requirements", "install", "checks", "activation", "services",
                    "empty_reason", "local_credentials")


# nare-native-036: a retirement that also dropped the check's depends_on read as a rewrite, and retire_edited minted a
# replacement running the same argv, which admission then refused as duplicate content naming an id the author never
# wrote. What a check depends on is not what it runs.
_COMMAND_CONTENT_EXCLUDED = ('required', 'timeout_seconds', 'depends_on')
# The timeout a command record gets when it names none.
DEFAULT_COMMAND_TIMEOUT: float = Command.model_fields['timeout_seconds'].default


def _same_command(item: Mapping[str, Any], original: Mapping[str, Any]) -> bool:
    """Whether a check record runs what the original ran: everything but required and the timeout."""
    try:
        current, before = Command.model_validate(item), Command.model_validate(original)
    except ValidationError:
        return True  # an unparsable record is left for admission to report
    excluded = set(_COMMAND_CONTENT_EXCLUDED)
    return bool(current.model_dump(mode='json', exclude=excluded) == before.model_dump(mode='json', exclude=excluded))


def _as_ran(item: dict[str, Any], original: Mapping[str, Any]) -> dict[str, Any]:
    """The same command as it ran: its executed dependencies, and at least its executed timeout."""
    kept = _ran_timeout(item, original)
    ran = list(original.get('depends_on') or [])
    return kept if list(kept.get('depends_on') or []) == ran else {**kept, 'depends_on': ran}


def _ran_timeout(item: dict[str, Any], original: Mapping[str, Any]) -> dict[str, Any]:
    """The record with at least the timeout its executed original ran with. nare-native-031: a check author resent two
    retirements without timeout_seconds; the 180 s default replaced 1800 s and 300 s and the merge refused the delta."""
    timeout, ran = item.get('timeout_seconds', DEFAULT_COMMAND_TIMEOUT), original.get('timeout_seconds')
    if type(ran) in {int, float} and type(timeout) in {int, float} and timeout < ran:
        return {**item, 'timeout_seconds': ran}
    return item


def _content(item: Mapping[str, Any]) -> str | None:
    """The duplicate-content key of a check record (argv, cwd, env and scope), or None when it does not parse."""
    try:
        return str(content_key(Command.model_validate(item)))
    except ValidationError:
        return None


def _same_record(model: type[Command | Service | Requirement], item: Any, original: Any) -> bool:
    """Whether a submitted record is its original as admission reads it, defaults filled in; raw equality when either
    does not parse."""
    try:
        return bool(model.model_validate(item).model_dump(mode='json') == model.model_validate(original).model_dump(mode='json'))
    except ValidationError:
        return bool(item == original)


def _same_field(name: str, value: Any, original: Any) -> bool:
    """Whether a submitted top-level field is the original; activation is compared as admission reads it."""
    if name != 'activation':
        return bool(value == original)
    try:
        return bool(Activation.model_validate(value or {}).model_dump(mode='json')
                    == Activation.model_validate(original or {}).model_dump(mode='json'))
    except ValidationError:
        return bool(value == original)


def _restore_activation(base: Mapping[str, Any], candidate: Any, releasable: Collection[str] = ()) -> dict[str, Any]:
    """Frozen activation as it was, with the author's growth the guard allows: new PATH entries after the existing
    ones, in the author's order, and new environment keys. nare-native-028: the global delta author reordered the
    PATH entries, was refused nine times, and the delta was rejected.

    A ``releasable`` entry (one only closure installs create, releasable_paths) stays only when the author's submitted
    PATH still lists it; an author that submits no PATH keeps every entry."""
    new: dict[str, Any] = candidate if isinstance(candidate, dict) else {}
    new_path: list[Any] = path if isinstance(path := new.get('path'), list) else []
    submitted = isinstance(new.get('path'), list)
    old_path = [entry for entry in base.get('path') or [] if not submitted or entry not in releasable or entry in new_path]
    old_env = dict(base.get('env') or {})
    new_env: dict[str, Any] = values if isinstance(values := new.get('env'), dict) else {}
    return {**new, 'path': [*old_path, *(entry for entry in new_path if entry not in old_path)],
            'env': {**new_env, **old_env}}


def _renamed(renamed: Mapping[str, str], identifier: Any) -> Any:
    """The replacement of a retired check id; anything that is not an id is left for admission to report."""
    return renamed.get(identifier, identifier) if isinstance(identifier, str) else identifier


def _renamed_ids(renamed: Mapping[str, str], identifiers: list[Any]) -> list[Any]:
    """An id list with each retired check moved to its replacement, once: a replacement that already sat beside the
    retired check is not listed twice."""
    moved = [_renamed(renamed, identifier) for identifier in identifiers]
    return [item for index, item in enumerate(moved) if not isinstance(item, str) or item not in moved[:index]]


def _list(value: Any) -> list[Any]:
    return value if isinstance(value, list) else []


def _str_id(item: Any) -> str | None:
    identifier = item.get('id') if isinstance(item, dict) else None
    return identifier if isinstance(identifier, str) else None


def _redepend(item: Any, renamed: Mapping[str, str]) -> Any:
    """A required command that depended on a retired check depends on its replacement instead."""
    if not isinstance(item, dict) or not isinstance(depends := item.get('depends_on'), list) or item.get('required') is False:
        return item
    return {**item, 'depends_on': _renamed_ids(renamed, depends)}


def retirement_renames(base: Mapping[str, Any], candidate: Mapping[str, Any]) -> dict[str, str]:
    """Global checks the candidate retired (required in ``base``, not in ``candidate``) and the required ``-rN``
    replacement retire_edited minted for each."""
    before = {item['id']: item for item in base.get('checks') or [] if isinstance(item, dict)}
    after = {item['id']: item for item in candidate.get('checks') or [] if isinstance(item, dict)}
    renames: dict[str, str] = {}
    for identifier, old in before.items():
        new = after.get(identifier)
        if new is None or not old.get('required', True) or new.get('required', True):
            continue
        pattern = re.compile(re.escape(identifier) + r'-r\d+')
        if replacement := next((other for other in sorted(after) if pattern.fullmatch(other)
                                and after[other].get('required', True)), None):
            renames[identifier] = replacement
    return renames


def renamed_part(part: Mapping[str, Any], renames: Mapping[str, str]) -> dict[str, Any]:
    """A check group's part with every mapping and dependency on a retired global check moved to its replacement.

    nare-native-036: the global delta author retired check-replay and check-pytest-sample by rewriting them; the c00-
    and c01- criteria still mapped the old ids, the global author may not write mappings and c01- was not touched, so
    nobody could move them and the attempt held on criterion_mapping_invalid."""
    if not renames:
        return dict(part)
    mapping = {criterion: list(dict.fromkeys(renames.get(identifier, identifier) for identifier in ids))
               for criterion, ids in (part.get('criterion_checks') or {}).items()}
    return {**part, 'criterion_checks': mapping, 'checks': [_redepend(item, renames) for item in part.get('checks') or []]}


def proposal_of(manifest: EnvironmentManifest) -> dict[str, Any]:
    """The model-owned proposal fields of a manifest, as the authors and the admission rules see them.

    A manifest keeps its forwards under runtime.endpoints, where construction compiled the proposal's runtime_endpoints;
    they are put back here. Dettmore e2e-65: a delta repair built from this base silently dropped the postgres forward,
    and the next execution's carrier-side health probe found nothing listening.
    """
    data = manifest.model_dump(mode="json", include={*_PROPOSAL_FIELDS, "runtime"})
    runtime = data.pop("runtime", None)
    data["runtime_endpoints"] = list(runtime.get("endpoints") or []) if isinstance(runtime, dict) else []
    return dict(data)


def _ids_of(records: Any) -> frozenset[str]:
    return frozenset({item['id'] for item in records or [] if isinstance(item, dict) and isinstance(item.get('id'), str)})


def _record_dump(item: Any) -> dict[str, Any]:
    return dict(item.model_dump(mode="json"))


def _lifecycle(service: Any) -> set[str]:
    return {command.id for command in (service.init, service.start, service.health, service.stop) if command is not None}


@dataclass(frozen=True)
class RetiredRewrites:
    """What retire_rewrites made of a candidate: the candidate itself, each failed check it retired mapped to the
    required check that replaces it, and the retirements it put back as they ran (keep_retirements)."""

    candidate: dict[str, Any]
    renamed: dict[str, str] = field(default_factory=dict)
    restored: tuple[str, ...] = ()


def retire_rewrites(originals: Mapping[str, Mapping[str, Any]], candidate: dict[str, Any], *,
                    keep_retirements: bool = False) -> RetiredRewrites:
    """The candidate with each failed check it rewrote in place retired as it ran and replaced by the rewrite.

    ``originals`` are the executed records of the checks that may be converted: fixed by an execution and retirable
    (failed in one and passed in none). A delta passes those inside its closure as its base has them; the full repair
    passes every one, as fixed_commands records them.

    nare-native-024: five checks failed because they were wrong, and the delta author rewrote one in place ten
    times though each correction said to retire it (keep it exactly as it ran, required false) and add a new
    check; the attempt ran out of schema corrections. A rewrite of a check that failed and never passed can only
    be that retirement, so it is made here: the executed record stays, not required, and the rewrite becomes a
    new required check under a derived id that takes over the old one's mappings and dependents. Review still
    judges the replacement. nare-review-002: the full repair's author did the same with two failed checks until its
    sixteen corrections ran out, so the full repair converts the same way.

    With ``keep_retirements``, a check the candidate already keeps with required false, and no longer maps any
    criterion or requirement to, is a retirement the author made: only its content is put back as it ran, and no
    replacement is minted, since the author maps its own (nare-review-002: ten of its thirteen replies retired
    check-uv-build with its env dropped, beside a replacement the author had already mapped; a derived -r2 would have
    run the edited command, unmapped). The merge's restore_execution_commands treats such a retirement the same way.
    Both the delta and the full repair pass it (maintainer ruling 2026-11-29).

    A retirement beside the author's own replacement, a required check it named ``<id>-rN`` as the retirement
    guidance suggests, is a retirement the author made whatever it still holds: its content is put back as it ran and
    that replacement takes over every criterion, requirement and dependent still naming it, so nothing is minted.
    Dettmore resume-012j: the delta author retired five failed checks with their argv edited, beside replacements it
    named -r1, but left them in two criteria, two carried requirements and the carried dependents. Each was converted
    as a rewrite, so a required -r2 ran the edited retirement (``ruby -e 'modules ...'``, a NameError). The revision
    was then held to the -r1 and the -r2 of each check, one a near copy of the other, and spent its sixteen
    corrections between obligation_removed and duplicate_command_content.
    """
    if not originals or not isinstance(candidate.get('checks'), list):
        return RetiredRewrites(candidate)
    # The global author's own phase converts its reply before admission parses it (Dettmore resume-012c), so every id
    # read here may be anything: what is not an id is left as written, for admission to report.
    taken = {_str_id(item) for key in ('install', 'checks') for item in _list(candidate.get(key))}
    taken |= {_str_id(command) for service in _list(candidate.get('services')) if isinstance(service, dict)
              for command in (service.get(phase) for phase in ('init', 'start', 'health', 'stop'))}
    # nare-native-026: the author both rewrote a check in place and added its own replacement with the same
    # command; a second copy under a derived id was refused as duplicate content. That replacement takes over.
    existing = {key: item['id'] for item in candidate['checks'] if (identifier := _str_id(item)) is not None
                and identifier not in originals and (key := _content(item)) is not None}
    # Ids the candidate still maps a criterion or requirement to: a retirement left holding them is no retirement the
    # author finished, and its rewrite is converted as before (nare-native-024's author marked the check retired and
    # kept every mapping on it).
    mapped = _mapped_ids(candidate)
    own = _own_replacements(originals, candidate['checks']) if keep_retirements else {}
    # The replacements minted here, which a later rewrite of the same command reuses (_absorb).
    minted: set[str] = set()
    renamed: dict[str, str] = {}
    restored: list[str] = []
    checks: list[Any] = []
    lengthened = False
    for item in candidate['checks']:
        identifier = _str_id(item)
        original = originals.get(identifier) if identifier is not None else None
        # The author's own replacement for a check it retired (required false), when it wrote one.
        replacement = own.get(identifier) if identifier is not None and item.get('required') is False else None
        if original is None or _same_command(item, original):
            kept = item if original is None else _as_ran(item, original)
            lengthened |= kept is not item
            checks.append(kept)
            if replacement is not None:
                renamed[str(identifier)] = replacement
            continue
        timeout = item.get('timeout_seconds')
        retired = {**original, 'required': False}
        if type(timeout) in {int, float} and timeout > original.get('timeout_seconds', 0):
            retired['timeout_seconds'] = timeout
        if replacement is not None or (keep_retirements and item.get('required') is False and original['id'] not in mapped):
            restored.append(str(original['id']))
            checks.append(retired)
            if replacement is not None:
                renamed[original['id']] = replacement
            continue
        key = _content(item) or ''
        if (kept := existing.get(key)) is not None:
            renamed[original['id']] = kept
            checks.append(retired)
            _absorb(checks, minted, kept, item)
            continue
        new_id = next(f"{original['id']}-r{n}" for n in range(1, len(taken) + 2) if f"{original['id']}-r{n}" not in taken)
        taken.add(new_id)
        renamed[original['id']] = new_id
        checks += [retired, {**item, 'id': new_id, 'required': True}]
        # Dettmore resume-012k: a later rewrite running the same command reuses this replacement.
        if key:
            existing[key] = new_id
            minted.add(new_id)
    # Each replacement carries its retired check's obligations, so it is required.
    replacements = set(renamed.values())
    checks = [{**item, 'required': True} if _str_id(item) in replacements else item for item in checks]
    if not renamed:
        changed = lengthened or bool(restored)
        return RetiredRewrites({**candidate, 'checks': checks} if changed else candidate, restored=tuple(restored))
    return RetiredRewrites(_with_renames(candidate, checks, renamed), renamed, tuple(restored))


def _mapped_ids(candidate: Mapping[str, Any]) -> set[str]:
    """Every id the candidate's criterion_checks and requirements list."""
    criterion_checks = candidate.get('criterion_checks')
    mapped = {identifier for ids in (criterion_checks.values() if isinstance(criterion_checks, dict) else [])
              if isinstance(ids, list) for identifier in ids if isinstance(identifier, str)}
    return mapped | {identifier for requirement in _list(candidate.get('requirements')) if isinstance(requirement, dict)
                     and isinstance(requirement.get('checks'), list) for identifier in requirement['checks']
                     if isinstance(identifier, str)}


def _absorb(checks: list[Any], minted: Collection[str], kept: str, item: Mapping[str, Any]) -> None:
    """A minted replacement a second rewrite of the same command reuses takes that rewrite's dependencies and longer
    timeout too, as duplicate_command_content asks of a merged pair. A replacement the author wrote is left as written.

    Dettmore resume-012k: the delta author rewrote env-check-bundle and c00-bundle-check in place to the same command;
    each was minted its own replacement, and the first correction refused env-check-bundle-r1 and c00-bundle-check-r1 as
    duplicate content, naming two ids the author never wrote. It kept one and left c00-bundle-check with no replacement,
    still mapped and depended on, for twelve more corrections."""
    if kept not in minted:
        return
    for index, record in enumerate(checks):
        if isinstance(record, dict) and record.get('id') == kept:
            depends = [*_list(record.get('depends_on')), *_list(item.get('depends_on'))]
            timeouts = [float(value) for value in (record.get('timeout_seconds'), item.get('timeout_seconds'))
                        if isinstance(value, int | float) and not isinstance(value, bool)]
            checks[index] = {**record, 'depends_on': list(dict.fromkeys(depends)),
                             **({'timeout_seconds': max(timeouts)} if timeouts else {})}
            return


def _own_replacements(originals: Mapping[str, Mapping[str, Any]], checks: list[Any]) -> dict[str, str]:
    """Each convertible check mapped to the replacement its author wrote for it: the first required check, by id, that
    the author named ``<id>-rN`` (as retirement_guidance suggests) and that is not itself a convertible check."""
    authored = sorted(identifier for item in checks if (identifier := _str_id(item)) is not None
                      and identifier not in originals and item.get('required', True) is True)
    own: dict[str, str] = {}
    for identifier in originals:
        pattern = re.compile(re.escape(identifier) + r'-r\d+')
        if (replacement := next((other for other in authored if pattern.fullmatch(other)), None)) is not None:
            own[identifier] = replacement
    return own


def _with_renames(candidate: dict[str, Any], checks: list[Any], renamed: Mapping[str, str]) -> dict[str, Any]:
    """The candidate with ``checks`` and every mapping, requirement and required dependency on a retired check moved
    to its replacement."""
    result = {**candidate, 'checks': checks}
    if isinstance(mapping := candidate.get('criterion_checks'), dict):
        result['criterion_checks'] = {criterion: _renamed_ids(renamed, ids) if isinstance(ids, list) else ids
                                      for criterion, ids in mapping.items()}
    if isinstance(requirements := candidate.get('requirements'), list):
        result['requirements'] = [{**requirement, 'checks': _renamed_ids(renamed, requirement['checks'])}
                                  if isinstance(requirement, dict) and isinstance(requirement.get('checks'), list)
                                  else requirement for requirement in requirements]
    for key in ('install', 'checks'):
        if isinstance(result.get(key), list):
            result[key] = [_redepend(item, renamed) for item in result[key]]
    if isinstance(services := candidate.get('services'), list):
        result['services'] = [{**service, **{phase: _redepend(service[phase], renamed)
                                             for phase in ('init', 'start', 'health', 'stop')
                                             if isinstance(service.get(phase), dict)}}
                              if isinstance(service, dict) else service for service in services]
    return result


@dataclass(frozen=True)
class DeltaPlan:
    """The failed accepted manifest and the closure a repair may change, fixed before any author is called."""

    base: EnvironmentManifest
    triage: RepairTriage
    # Commands an earlier execution fixed (fixed_command_ids): a closure record among them keeps all but its timeout.
    fixed: frozenset[str] = frozenset()
    # Checks that failed in an execution, or stopped at the check ceiling, and never passed (budget.retirable_checks):
    # one may be retired and replaced.
    retirable: frozenset[str] = frozenset()
    # Frozen records an author changed or dropped that restore_frozen put back, for review to see (nare-native-045: a
    # revision's rewrite of c-guards, outside the closure, was undone silently and review read it as unanswered).
    restored: set[str] = field(default_factory=set, compare=False, hash=False)
    # The attempt's validation codes (the budget's own list), where a retirement put back as it ran is recorded.
    validation_codes: list[str] = field(default_factory=list, compare=False, hash=False)
    # Each failed check retire_edited retired, mapped to the check that replaced it (the budget's retired_in_place), so
    # review and a revision see the daemon's retirements as the full repair's are seen (Dettmore resume-012j).
    retired: dict[str, str] = field(default_factory=dict, compare=False, hash=False)
    # Records that failed the same way in the last two executions (budget.repeated_failures): guard_part refuses a
    # part that leaves one as it ran or still runs its failing statement.
    repeated: tuple[RepeatedFailure, ...] = ()
    # Parts added to repair_parts during this repair, each for a reason the attempt records (environment_narrow_repair):
    # a carried group the new global part no longer admits, or one whose records an open review finding names.
    expanded: frozenset[str] = frozenset()

    @property
    def closure(self) -> frozenset[str]:
        return frozenset(self.triage.closure_ids)

    @property
    def parts(self) -> frozenset[str]:
        """The parts this repair re-authors (maintainer ruling 2026-12-06): the owners of its failed records, the global
        part when a failure's cause is global (repair_parts), and the recorded expansions. Every other part is carried
        exactly as the failed accepted manifest has it."""
        return frozenset(repair_parts(self.triage)) | self.expanded

    @property
    def touched(self) -> frozenset[str]:
        return self.parts

    @property
    def global_touched(self) -> bool:
        return GLOBAL in self.parts

    @property
    def digest(self) -> str:
        return self.triage.digest

    def group_touched(self, group: CheckGroup) -> bool:
        """A group is touched when it owns a failed record (a root), including a split remainder under its prefix, or
        when a recorded expansion added it (a remainder of an expanded group is touched with it).

        Until the 2026-12-06 ruling a group was touched when it owned any closure check, so a group whose checks only
        depended on a failed global check (consequences that never ran) was re-authored though nothing in it failed."""
        return (any(owns(group.prefix, identifier) for identifier in self.triage.roots)
                or base_prefix(group.prefix) in self.expanded)

    def brief(self, *, divided: bool) -> dict[str, Any]:
        """What a repair author is shown: the failure's roots and consequences, and the closure records and criteria."""
        return {'rejected_manifest_digest': self.base.digest(), 'roots': self.triage.roots,
                'consequences': list(self.triage.consequences)[:64], 'touched_parts': sorted(self.parts),
                'criterion_ids': list(self.triage.criterion_ids), 'requirement_ids': list(self.triage.requirement_ids),
                'closure_records': self.closure_global() if divided else self.closure_records(),
                'closure_criteria': self.closure_criteria(),
                **({'fixed_ids': fixed} if (fixed := sorted(self.closure & self.fixed)) else {}),
                **({'editable_ids': sorted(self.editable)} if is_admission(self.triage) else {})}

    def restore_frozen(self, base: Mapping[str, Any], candidate: dict[str, Any]) -> dict[str, Any]:
        """The candidate part with every frozen install or check record it changed or dropped put back as it was.

        Dettmore e2e-13: execution feedback named c00-gh-cli and c00-repo-env, outside the closure; the delta author,
        never shown their records, rewrote them, and three corrections asking it to restore them exactly as they were
        went unanswered until the schema budget ran out. A delta may not change a frozen record, so restoring it is
        exactly the correction; the author's closure changes stand. Frozen activation is put back the same way, keeping
        the growth the guard allows. Service, requirement and mapping changes are still corrected by the guard. An
        unparsable part is returned unchanged for admission to report.

        An admission closure (issue 376) puts back every record, mapping and field outside it exactly and drops every
        addition (restore_admission).
        """
        if is_admission(self.triage):
            return self.restore_admission(base, candidate)
        try:
            before = part_records(base)
            frozen = frozen_records(before, part_records(candidate), self.triage)
        except ValidationError:
            return candidate
        restored = dict(candidate)
        if ACTIVATION in frozen and isinstance(base.get('activation'), dict):
            restored['activation'] = _restore_activation(base['activation'], candidate.get('activation'),
                                                         releasable_paths(before, self.triage.closure_ids))
        frozen &= set(before.commands)
        for key in ('install', 'checks'):
            originals = {item['id']: item for item in base.get(key) or [] if isinstance(item, dict) and item.get('id') in frozen}
            if not originals:
                continue
            items = [originals.get(item.get('id'), item) if isinstance(item, dict) else item for item in candidate.get(key) or []]
            present = {item.get('id') for item in items if isinstance(item, dict)}
            submitted = {item.get('id'): item for item in candidate.get(key) or [] if isinstance(item, dict)}
            self.restored.update(identifier for identifier, record in originals.items() if submitted.get(identifier) != record)
            restored[key] = [*items, *(record for identifier, record in originals.items() if identifier not in present)]
        return self.retire_edited(base, restored)

    @property
    def editable(self) -> frozenset[str]:
        """What an admission closure's authors may change: the refused records, the services whose lifecycle they
        belong to, and the requirements and criterion mappings that list them."""
        services = {service.id for service in self.base.services if self.closure.intersection(_lifecycle(service))}
        return self.closure | services | set(self.triage.requirement_ids) | set(self.triage.criterion_ids)

    def restore_admission(self, base: Mapping[str, Any], candidate: dict[str, Any]) -> dict[str, Any]:
        """The candidate part exactly as ``base`` outside the admission closure (maintainer ruling 2026-11-29).

        nare-review-001: the admission repair's author rewrote the saved manifest's installs into apt-get commands the
        carrier cannot run, added a dockerd service and an editable uv sync, undoing the reviewed manifest's working
        fixes. Only the refused records may change: each record, criterion mapping, activation and top-level field
        outside the closure is put back as the saved manifest has it, every added record or mapping is dropped, and
        each id put back or dropped is recorded in ``restored`` for review. A closure record the author omitted is kept
        as it was; nothing is removed. An unparsable record is left for admission to report.
        """
        editable = self.editable
        result = dict(candidate)
        for key, model in (('install', Command), ('checks', Command), ('services', Service), ('requirements', Requirement)):
            if key not in candidate and key not in base:
                continue
            submitted = {item['id']: item for item in candidate.get(key) or [] if isinstance(item, dict) and isinstance(item.get('id'), str)}
            kept: list[Any] = []
            for item in base.get(key) or []:
                identifier = item.get('id') if isinstance(item, dict) else None
                new = submitted.get(identifier) if isinstance(identifier, str) else None
                if new is not None and identifier in editable:
                    kept.append(new)
                    continue
                if new is not None and not _same_record(model, new, item):
                    self.restored.add(str(identifier))
                kept.append(item)
            originals = {item.get('id') for item in base.get(key) or [] if isinstance(item, dict)}
            self.restored.update(identifier for identifier in submitted if identifier not in originals)
            if key in candidate or kept:
                result[key] = kept
        if 'criterion_checks' in candidate or 'criterion_checks' in base:
            before, after = dict(base.get('criterion_checks') or {}), candidate.get('criterion_checks') or {}
            mapping: dict[str, Any] = {}
            for criterion, identifiers in before.items():
                if criterion in editable and isinstance(after.get(criterion), list):
                    mapping[criterion] = after[criterion]
                    continue
                if criterion in after and after[criterion] != identifiers:
                    self.restored.add(criterion)
                mapping[criterion] = identifiers
            self.restored.update(criterion for criterion in after if criterion not in before)
            result['criterion_checks'] = mapping
        for name in TOP_LEVEL:
            if name == ACTIVATION and ACTIVATION in self.closure:
                continue
            if name not in base and name not in candidate:
                continue
            original = base.get(name, TOP_LEVEL_DEFAULTS[name])
            if name in candidate and not _same_field(name, candidate[name], original):
                self.restored.add(name)
            result[name] = original
        return result

    def retire_edited(self, base: Mapping[str, Any], candidate: dict[str, Any]) -> dict[str, Any]:
        """The candidate with each failed closure check it rewrote in place retired as it ran and replaced by the
        rewrite, and each one it retired with its content changed put back as it ran (retire_rewrites, given the
        closure's fixed retirable checks as ``base`` has them)."""
        editable = self.closure & self.fixed & self.retirable
        originals = {item['id']: item for item in base.get('checks') or []
                     if isinstance(item, dict) and item.get('id') in editable}
        result = retire_rewrites(originals, candidate, keep_retirements=True)
        if result.restored:
            self.validation_codes.append('retirement_restored')
        if result.renamed:
            self.validation_codes.append('retired_in_place')
            self.retired.update(result.renamed)
        return result.candidate

    def guard_part(self, base: Mapping[str, Any], candidate: Mapping[str, Any]) -> None:
        """Inside an author's own phase, the merge guard's rules over the records this part owns, so the author can
        correct an out-of-closure edit, or a failed command left as it ran, before any merge. Ids only in the
        correction."""
        before, after = part_records(base), part_records(candidate)
        refuse_frozen(frozen_records(before, after, self.triage))
        # A check group's part holds no installs and cannot see the global part: its failed checks are judged only when
        # the repair leaves the global part pinned (parts), so nothing it relies on can change elsewhere.
        refuse_unrepaired_roots(before, after, self.triage, PartView(
            _ids_of(base.get('install')), _ids_of(candidate.get('install')),
            environment_changed='install' not in base and GLOBAL in self.touched, repeated=self.repairable_repeats))

    @property
    def repairable_repeats(self) -> tuple[RepeatedFailure, ...]:
        """The repeated failures this repair may change: a command an execution fixed (fixed_ids) may change only its
        timeout unless it is a failed check that can be retired, so it is never demanded."""
        locked = self.fixed - self.retirable
        return tuple(failure for failure in self.repeated if failure.id not in locked)

    def base_proposal(self) -> dict[str, Any]:
        return proposal_of(self.base)

    def base_global(self, groups: list[CheckGroup]) -> dict[str, Any]:
        """The global part's base: checks that no check group owns, and no criterion mappings."""
        return global_view(self.base_proposal(), groups)

    def base_group(self, group: CheckGroup) -> dict[str, Any] | None:
        return parts_from_manifest(self.base, [group]).get(group.prefix)

    def closure_records(self, owner: str | None = None) -> dict[str, Any]:
        """Closure records by id. ``owner`` selects one part (a check group prefix, or GLOBAL for everything else); None
        selects all. A service stands for its lifecycle commands: it is in the closure when one of them is."""
        def mine(identifier: str) -> bool:
            if owner is None:
                return True
            return part_of(identifier) == GLOBAL if owner == GLOBAL else owns(owner, identifier)

        records: dict[str, Any] = {}
        records.update({check.id: _record_dump(check) for check in self.base.checks if check.id in self.closure and mine(check.id)})
        if owner is None or owner == GLOBAL:
            records.update({item.id: _record_dump(item) for item in [*self.base.install, *self.base.requirements]
                            if item.id in self.closure or item.id in self.triage.requirement_ids})
            records.update({service.id: _record_dump(service) for service in self.base.services
                            if service.id in self.closure or self.closure.intersection(_lifecycle(service))})
            if ACTIVATION in self.closure:
                records[ACTIVATION] = _record_dump(self.base.activation)
        return records

    def closure_global(self) -> dict[str, Any]:
        return self.closure_records(GLOBAL)

    def closure_checks(self, group: CheckGroup) -> list[dict[str, Any]]:
        return list(self.closure_records(group.prefix).values())

    def closure_criteria(self, criteria: frozenset[str] | None = None) -> dict[str, list[str]]:
        wanted = set(self.triage.criterion_ids) if criteria is None else set(criteria)
        return {criterion: list(ids) for criterion, ids in sorted(self.base.criterion_checks.items()) if criterion in wanted}


TOP_LEVEL = ("activation", "runtime_endpoints", "local_credentials", "empty_reason")
TOP_LEVEL_DEFAULTS: dict[str, Any] = {"activation": {"path": [], "env": {}}, "runtime_endpoints": [],
                                     "local_credentials": [], "empty_reason": None}


def changed_ids(base: EnvironmentManifest, candidate: Mapping[str, Any]) -> dict[str, list[str]]:
    """Which records differ from the base: changed, added and removed by id, and changed top-level fields by name.

    Top-level fields (activation, runtime endpoints, local credentials, empty reason) are named in ``changed`` so the
    repair scope tells the reviewer about them as it does about records.
    """
    before = {item.id: _record_dump(item) for group in RECORD_GROUPS for item in getattr(base, group)}
    after = {item["id"]: item for group in RECORD_GROUPS for item in candidate.get(group) or [] if isinstance(item, dict)}
    changed = sorted(identifier for identifier in before if identifier in after and after[identifier] != before[identifier])
    base_fields = proposal_of(base)
    changed += [name for name in TOP_LEVEL if candidate.get(name) is not None
                and candidate[name] != base_fields.get(name, TOP_LEVEL_DEFAULTS[name])]
    return {"changed": sorted(changed), "added": sorted(set(after) - set(before)), "removed": sorted(set(before) - set(after))}


def dependency_digest(manifest: EnvironmentManifest, identifiers: Iterable[str]) -> str:
    """A digest of the full records of ``identifiers`` and of everything they transitively depend on.

    A part's standing depends on this: a changed prerequisite changes what its checks test, even when the checks are not.
    """
    records = depends_on_closure(manifest, identifiers)
    return hashlib.sha256(json.dumps(records, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode()).hexdigest()


def standing_view(shared: Mapping[str, Any]) -> dict[str, Any]:
    """The review context a part's standing depends on: no probe history, execution history or cache path.

    Reviewers see all install commands. Keep only their ids here so unrelated edits do not invalidate
    every group. Commands cited in an answer and their prerequisites are checked separately before reuse.
    """
    view = {key: value for key, value in shared.items() if key not in STANDING_EXCLUDED}
    if isinstance(global_part := view.get("global_part"), dict):
        view["global_part"] = {key: value for key, value in global_part.items() if key != "install"}
    return view
