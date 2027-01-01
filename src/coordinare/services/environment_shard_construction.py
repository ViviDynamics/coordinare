"""Divided executable construction and review for scopes too large for one author.

One global environment author, with probes, writes installation, activation, services, requirements and
environment-level checks. Parallel check authors each write the required checks and criterion mappings for a
deterministic group of criteria, under a daemon-assigned check-id prefix. The daemon merges the parts, and the merged
proposal passes the unchanged manifest admission. Native review can subdivide an author's criteria by evidence volume.
"""
from __future__ import annotations

import contextlib
import copy
import hashlib
import json
import re
from dataclasses import dataclass, field, replace
from typing import TYPE_CHECKING, Any, Self, cast

from coordinare_service_inference.environment.models import (
    Command,
    CoverageAssessmentProposal,
    EnvironmentManifestProposal,
    ShardChecks,
    ShardChecksEnvelope,
    content_key,
    validate_execution_graph,
)
from coordinare_service_inference.environment.scope import canonical
from coordinare_service_inference.environment.static_rules import (
    compose_down_force,
    dashed_ruby_symbols,
    masked_check_status,
    ruby_shell_quote,
    self_matching_process_pattern,
    unreachable_timeout_status,
    validate_static_rules,
)
from pydantic import BaseModel, ConfigDict, ValidationError, model_validator
from pydantic_core import PydanticCustomError

from coordinare.services.environment_admission import (
    GRAPH_GUIDANCE,
    kept_of_pairs,
    retirement_guidance,
)
from coordinare.services.environment_agent_pool import ShardOverflowError, run_pool
from coordinare.services.environment_attempt import EnvironmentDiscoveryError
from coordinare.services.environment_check_order import interleave_checks
from coordinare.services.environment_delta_schema import apply_group_delta
from coordinare.services.environment_discovery_prompts import (
    COMMAND_RULES,
    EXECUTION_RULES,
    source_navigation,
    source_tool_guidance,
)
from coordinare.services.environment_findings import (
    BARE_INDETERMINATE,
    MAX_FINDINGS,
    RELEASE_CATEGORIES,
    duplicate_finding_errors,
    release_target_errors,
)
from coordinare.services.environment_inspection import SourceInspection
from coordinare.services.environment_obligations import RETIRE_FAILED_CHECK
from coordinare.services.environment_repair_triage import is_admission
from coordinare.services.environment_repeated_failure import REPEATED_FAILURE_INSTRUCTION
from coordinare.services.environment_review_evidence import observation_count
from coordinare.services.environment_scope import _ResponseReferenceError, released_criteria
from coordinare.services.environment_scope_contest import ContestRules, contest_errors
from coordinare.services.environment_shard_scope import (
    MIN_SPLIT,
    AgentContext,
    AgentTask,
    finding_capacities,
    run_agent,
)
from coordinare.services.environment_url_check import missing_url_error, unnamed_missing_commands

if TYPE_CHECKING:
    from collections.abc import Callable, Collection, Iterable, Mapping, Sequence

    from coordinare_service_inference.environment.findings import FindingLedger, FindingRecord
    from coordinare_service_inference.environment.inventory import InventoryEntry
    from coordinare_service_inference.environment.models import EnvironmentManifest
    from coordinare_service_inference.environment.scope import ScopeContract, ScopeCriterion

    from coordinare.services.environment_attempt import AttemptBudget
    from coordinare.services.environment_delta import DeltaPlan
    from coordinare.services.environment_discovery import Fetch

CHECK_AUTHOR_THRESHOLD = 25  # more than one check group's share (the approved plan's gate)
CHECK_GROUP_SIZE = 25
# Leave room for finding decisions and their citations. Reviews with 24 or 25 observations
# repeatedly lost the closing verdict while rewriting the entire answer on correction.
REVIEW_OBSERVATIONS = 12
# A group's prefix, or a split remainder's (c00a-, c00ab-): every check-author id is reserved from the global author.
PREFIX = re.compile(r'^c[0-9]{2,3}[a-z]*-')


def owns(prefix: str, identifier: str) -> bool:
    """A group owns its own ids and those of every split remainder authored under it."""
    return re.match(re.escape(prefix[:-1]) + r'[a-z]*-', identifier) is not None


def base_prefix(prefix: str) -> str:
    return re.sub(r'[a-z]+-$', '-', prefix)
GLOBAL_OWNER = 'global'

GLOBAL_AUTHOR_INSTRUCTION = (
    'This scope is divided. You are the global environment author: declare requirements, installation, activation, '
    'services, runtime endpoints, local credentials and any environment-level checks (toolchain usability, service '
    'readiness). For every required item in scope_criteria_index, provide its runtime_needs and the prerequisites '
    'for its usability condition. Leave criterion_checks empty: check authors map every required criterion to checks under their own '
    'id prefixes, and the daemon merges their checks with your manifest. Never use a check id that starts with c '
    'followed by digits, optional letters and a hyphen, or a scope criterion id (S followed by 16 hex characters) as '
    'any record id. Requirements may reference only your own checks. '
)
# A full repair's global author is shown only the global part of the failed manifest (global_view).
GLOBAL_REPAIR_NOTE = (
    'previous_manifest shows only the global part of the failed manifest: the check groups own every c-prefixed check '
    'and re-author their own. Repair your part; never write or copy a group check, and keep each requirement naming '
    'only your own checks, as before. Keep previously retired global checks exactly as executed with required '
    'false, even when only their replacements appear in required_ids.')


def global_view(data: Mapping[str, Any], groups: Sequence[CheckGroup]) -> dict[str, Any]:
    """A manifest's global part: every check no check group owns, and no criterion mappings."""
    view = dict(data)
    view['checks'] = [check for check in data.get('checks') or []
                      if not (isinstance(check, dict) and any(owns(group.prefix, str(check.get('id'))) for group in groups))]
    view['criterion_checks'] = {}
    return view


# Dettmore e2e-60: told to "keep every id in keep_check_ids unchanged", the c00 author read it as keeping the check
# itself unchanged. Asked three reviews running to give c00-npm-build the offline npm cache, it left the bare `npm ci`
# and added corrected copies beside it (c00-npm-offline, c00-npm-build-cached, c00-npm-build-offline), so the
# uncorrected required check kept every finding open. Only a check that already ran (fixed_checks) is frozen.
KEEP_AND_CORRECT = (
    'Keep every id in keep_check_ids: never rename or drop one. When a finding or untrusted_feedback names one that is '
    'not in fixed_checks, correct that check itself (its argv, env, dependencies or timeout) under the same id. Never '
    'leave it as it was and add a corrected copy beside it: the uncorrected check stays required and its finding stays '
    'open. ')
# Dettmore e2e-14 review: a closure record a past execution fixed may change only its timeout, which the delta authors
# were never told; the fix belongs in installation, activation or a service instead. Admission refuses any other
# change (execution_command_changed) and a delta's frozen records are restored, so this states the limit once for
# every author that sees fixed ids.
FIXED_RECORDS = (
    'fixed_ids lists the commands an earlier execution fixed. The same rule applies to repair_delta.fixed_ids, '
    'fixed_checks and fixed_check_ids. Keep argv, cwd, env, dependencies and scope. Never shorten timeout_seconds. Keep required '
    'unchanged except for a permitted retirement in retirable_check_ids. If the check itself is defective, adding '
    'another check while leaving the broken one required still fails. For environment failures fix prerequisites.')
CHECK_OUTPUT = (
    'When supplied, global_part.diagnostic_check_ids identifies simple help and version queries. Map them only '
    'to obligations they prove. Nest both checks and criterion_checks inside shard_checks. '
    'Return {"shard_checks":{"checks":[...],"criterion_checks":{...}}}. ')
CHECK_AUTHOR_INSTRUCTIONS = (
    'You are a check author for one group of required source criteria in a divided environment manifest. The global '
    'environment author already declared installation, activation and services (global_part). For every criterion in '
    'assigned_criteria, write required, unscoped checks that prove its obligation and observable result in the clean '
    'consumer, and map it in criterion_checks to those checks or to global checks in global_part. Every new check id you '
    'write must start with check_id_prefix. ' + KEEP_AND_CORRECT + 'You may map or depend on '
    'sibling_check_ids, which another author keeps. Use fixed_checks as the executed baseline even if previous_part '
    'differs. ' + FIXED_RECORDS + ' You cannot declare installation, services or activation: '
    'leave what a fixed check needs to the global repair. ' + RETIRE_FAILED_CHECK + ' '
    'depends_on may name your checks, global checks, or service init, start and health ids. bound_inputs indexes '
    'verified repository files with the criteria citing each; read the files you need with read_files. '
    + COMMAND_RULES + ' ' + CHECK_OUTPUT
)
# A delta check author's system prompt is CHECK_AUTHOR_INSTRUCTIONS, so the keep, fixed and retirement rules apply
# from there; this brief adds only what a repair changes.
DELTA_CHECK_INSTRUCTION = (
    'This is a repair. A previous execution failed in the closure_checks, closure_criteria and untrusted_feedback shown, '
    'and only those checks may change. Return {"shard_checks":{"checks":[...],"criterion_checks":{...}}} listing ONLY '
    'the checks you change or add, and only the criterion_checks entries whose mapping you change. Omit every other check; '
    'they are kept unchanged. Add a new id only for a new obligation or a required replacement. '
    'fixed_check_ids are fixed and retirable_check_ids '
    'may be retired, as your instructions describe. '
)
# Issue 376 (maintainer ruling 2026-11-29): a reviewed resume's admission repair changes only the refused checks.
ADMISSION_CHECK_INSTRUCTION = (
    'This is an admission repair: nothing executed in this run. The daemon\'s current admission refused the '
    'closure_checks as untrusted_feedback.admission_refusal says, and only those checks and the closure_criteria '
    'mappings may change. Return {"shard_checks":{"checks":[...],"criterion_checks":{...}}} listing ONLY the checks you '
    'change, each under its own id, and only the criterion_checks entries whose mapping you change. Narrow each refused '
    'check to a sample of the project\'s own runner and lower its timeout_seconds as the guidance says, keeping its id, '
    'required status and scope. Every other check and mapping is frozen exactly as it is and nothing may be added: the '
    'daemon puts back any other change and drops any addition. '
)
REVIEW_PART_PREAMBLE = (
    'You independently review ONE part of a divided executable manifest: for a check group, its assigned criteria and '
    'the checks that map them; for the global part, installation, activation, services, requirements and global checks. '
    'part holds the records you review; global_part summarizes the merged candidate\'s installation, activation, '
    'services and requirements for reference. required_decision_ids are the retained findings '
    'assigned to you; decide exactly those, and report at most findings_capacity new findings. '
    'A new finding names at least one record of your part in affected_ids (or none, for an uncovered obligation): '
    'another part\'s records are its own reviewer\'s to judge. '
    'Only for a release request, the global reviewer may name mapped checks from any group. Copy the affected '
    'check IDs from criterion_mapping_facts.criterion_checks into affected_ids. '
)


class GlobalRules(BaseModel):
    """The global author's declaration leaves criterion mappings and check-author prefixes to check authors."""

    model_config = ConfigDict(extra='forbid')
    criterion_checks: dict[str, Any]
    check_ids: list[str]

    @model_validator(mode='after')
    def leaves_mapping_to_check_authors(self) -> Self:
        if self.criterion_checks:
            raise PydanticCustomError('global_part_invalid', 'criterion_checks belong to check authors; leave it empty')
        if any(PREFIX.match(identifier) for identifier in self.check_ids):
            raise PydanticCustomError('global_part_invalid', 'check ids of c, digits, optional letters and a hyphen are reserved')
        return self


def manifest_id_collisions(data: Mapping[str, Any]) -> dict[str, list[tuple[str | int, ...]]]:
    """Index repeated record IDs by field path, even when unrelated fields fail schema validation.

    Only declarations own IDs. Requirement check references and criterion mappings do not.
    """
    paths: dict[str, list[tuple[str | int, ...]]] = {}

    def record(item: object, *path: str | int) -> None:
        if isinstance(item, dict) and isinstance(identifier := item.get('id'), str):
            paths.setdefault(identifier, []).append((*path, 'id'))

    for key in ('requirements', 'install', 'checks', 'services'):
        items = data.get(key)
        if not isinstance(items, (list, tuple)):
            continue
        for index, item in enumerate(items):
            record(item, key, index)
            if key == 'services' and isinstance(item, dict):
                for phase in ('init', 'start', 'health', 'stop'):
                    record(item.get(phase), key, index, phase)
    return {identifier: locations for identifier, locations in paths.items() if len(locations) > 1}


def validate_global(data: dict[str, Any]) -> dict[str, Any]:
    """Full proposal validation, then the global author's own rules; both raise correctable validation errors.

    The global part never maps criteria (check authors map every one), so whatever it puts in criterion_checks is set
    aside here rather than corrected: v37's execution repair spent its last schema repairs on that field alone.
    """
    if isinstance(data, dict) and 'criterion_checks' in data:
        data['criterion_checks'] = {}
    proposal = EnvironmentManifestProposal.model_validate(data)
    try:
        validate_execution_graph(proposal.install, proposal.checks, proposal.services)
        validate_static_rules(proposal.install, proposal.activation)
    except PydanticCustomError as exc:
        raise ValidationError.from_exception_data('EnvironmentManifestProposal', [
            {'type': exc, 'loc': (), 'input': None}]) from exc
    GlobalRules.model_validate({'criterion_checks': dict(proposal.criterion_checks),
                                'check_ids': [check.id for check in proposal.checks]})
    return data


@dataclass(frozen=True)
class CheckGroup:
    prefix: str
    criteria: tuple[ScopeCriterion, ...]
    # Review subdivisions keep the author's namespace, including checks from overflow remainders.
    review_index: int = 0
    check_reviews: Mapping[str, int] = field(default_factory=dict)

    @property
    def ids(self) -> set[str]:
        return {criterion.id for criterion in self.criteria}

    @property
    def review_key(self) -> str:
        if self.prefix and not self.review_index:
            return self.prefix
        return f'{self.prefix}review-{self.review_index}'

    def author_owns(self, identifier: str) -> bool:
        """A single author has no reserved prefix. Its mapped checks go to the criteria reviewers."""
        return owns(self.prefix, identifier) if self.prefix else identifier in self.check_reviews

    def owns_record(self, identifier: str) -> bool:
        """Shared checks have one decision owner. Unmapped and retired checks stay with the first reviewer."""
        return self.author_owns(identifier) and self.check_reviews.get(identifier, 0) == self.review_index


def divided(scope: ScopeContract) -> bool:
    """One author when it can hold the scope; divided only when required criteria exceed one author's share."""
    required = sum(1 for criterion in scope.definition.criteria if criterion.applicability == 'required')
    return bool(required > CHECK_AUTHOR_THRESHOLD)


def _required_criteria(scope: ScopeContract) -> list[ScopeCriterion]:
    return sorted((c for c in scope.definition.criteria if c.applicability == 'required'),
                  key=lambda criterion: (sorted(criterion.sources)[0], criterion.id))


def check_groups(scope: ScopeContract) -> list[CheckGroup]:
    """Deterministic groups by first cited source, so related obligations share an author and prefixes are stable."""
    required = _required_criteria(scope)
    return [CheckGroup(prefix=f'c{index:02d}-', criteria=tuple(required[offset:offset + CHECK_GROUP_SIZE]))
            for index, offset in enumerate(range(0, len(required), CHECK_GROUP_SIZE))]


# A program and a single flag, such as tool --version.
DIAGNOSTIC_ARGV_WORDS = 2


def global_summary(data: Mapping[str, Any]) -> dict[str, Any]:
    """What a check author may reference: global check ids, service lifecycle ids and activation."""
    services = []
    readiness: list[str] = []
    for service in data.get('services', []) or []:
        lifecycle = {phase: (service.get(phase) or {}).get('id') for phase in ('init', 'start', 'health', 'stop')}
        services.append({'id': service.get('id'), **lifecycle})
        readiness.extend(identifier for phase, identifier in lifecycle.items() if identifier and phase != 'stop')
    checks = [check for check in data.get('checks', []) or [] if isinstance(check, dict)]
    # Advisory only. A criterion may legitimately require a particular version.
    diagnostics = sorted(check['id'] for check in checks if check.get('id')
                         and isinstance(argv := check.get('argv'), list)
                         and len(argv) == DIAGNOSTIC_ARGV_WORDS and argv[1] in ('--version', '--help'))
    return {'services': services, 'readiness_ids': sorted(readiness), 'activation': data.get('activation', {}),
            'diagnostic_check_ids': diagnostics,
            'install_ids': [item.get('id') for item in data.get('install', []) or [] if isinstance(item, dict)],
            'checks': [{'id': check.get('id'), 'argv': check.get('argv'), 'required': check.get('required', True),
                        'scope': check.get('scope', [])} for check in checks],
            'local_credentials': [item.get('name') for item in data.get('local_credentials', []) or [] if isinstance(item, dict)],
            'runtime_endpoints': data.get('runtime_endpoints', [])}


@dataclass(frozen=True)
class Inheritance:
    """What a group's author starts from: its previous part, and for a split remainder the ids it keeps."""

    part: dict[str, Any] | None = None
    own: frozenset[str] = frozenset()
    # Previously required own ids the remainder must keep, and sibling ids it may depend on or (if usable) map to.
    required: frozenset[str] = frozenset()
    siblings: frozenset[str] = frozenset()
    usable_siblings: frozenset[str] = frozenset()
    # Per assigned criterion, the checks a reviewed manifest mapped to it: obligations a revision keeps.
    mapped: Mapping[str, frozenset[str]] = field(default_factory=dict)
    # Checks that failed and never passed (retirable_check_ids): a retired one may leave the criteria it mapped.
    retirable: frozenset[str] = frozenset()


def inherit(previous: Mapping[str, dict[str, Any]], group: CheckGroup, parent: CheckGroup | None) -> Inheritance:
    """An unsplit group keeps its previous part and its required checks. A split remainder keeps the previous checks
    its criteria owned.

    A check mapped by several criteria, or by none, belongs to the remainder holding the first such criterion in the
    parent's order, so exactly one remainder keeps each previous id and the others may map to it.
    """
    own_part = previous.get(group.prefix)
    base = previous.get(base_prefix(group.prefix))
    if base_prefix(group.prefix) == group.prefix or base is None or parent is None:
        # An unsplit group keeps its previously required checks, as the attempt's obligation ledger already does;
        # v22's c00 author dropped one in a revision and the merge could only report it afterwards.
        kept = [check for check in (own_part or {}).get('checks', []) if isinstance(check, dict) and 'id' in check]
        return Inheritance(own_part, frozenset(check['id'] for check in kept),
                           frozenset(check['id'] for check in kept if check.get('required', True)))
    mapping: dict[str, list[str]] = base.get('criterion_checks', {})
    declared = [check['id'] for check in base.get('checks', []) if isinstance(check, dict) and 'id' in check]
    owner: dict[str, str] = {}
    for criterion in parent.criteria:
        for identifier in mapping.get(criterion.id, []):
            if identifier in declared:
                owner.setdefault(identifier, criterion.id)
    for identifier in declared:
        owner.setdefault(identifier, parent.criteria[0].id)
    own = frozenset(identifier for identifier, criterion in owner.items() if criterion in group.ids)
    checks = {check['id']: check for check in base.get('checks', []) if isinstance(check, dict) and 'id' in check}
    # A redone remainder starts from its own last part; what it keeps is always derived from the parent's.
    part = own_part or {'checks': [check for identifier, check in checks.items() if identifier in own],
                        'criterion_checks': {criterion: ids for criterion, ids in mapping.items() if criterion in group.ids}}
    siblings = frozenset(declared) - own
    return Inheritance(part, own, frozenset(identifier for identifier in own if checks[identifier].get('required', True)),
                       siblings, frozenset(identifier for identifier in siblings if checks[identifier].get('required', True)
                                           and not checks[identifier].get('scope')))


def shown_fixed(fixed: Mapping[str, dict[str, Any]], inherited: Inheritance,
                retirable: Collection[str]) -> list[dict[str, Any]]:
    """The group's fixed checks as its author must return them: each as it ran, and a retirable one that previous_part
    already retired with required false.

    Dettmore resume-012c: the reviewed part retired a failed executed c00 check, but fixed_checks gave it required true,
    to be returned "exactly as fixed_checks gives it, whatever previous_part shows". In two of three merge rounds the c00
    author returned it required again; the second time a duplicate correction then led it to drop the check, and the
    last merge round refused the removal."""
    retired = {check['id'] for check in (inherited.part or {}).get('checks') or []
               if isinstance(check, dict) and check.get('id') in retirable and check.get('required') is False}
    return [{**fixed[identifier], 'required': False} if identifier in retired else fixed[identifier]
            for identifier in sorted(inherited.own) if identifier in fixed]


def restore_kept(data: Any, *, inherited: Inheritance, fixed: Mapping[str, dict[str, Any]],
                 retirable: Collection[str], summary: Mapping[str, Any]) -> list[str]:
    """Put back, unchanged, each check an author was told to keep but left out, and each criterion mapping the
    reviewed manifest made to a check that is still usable. Returns the restored check ids.

    Dettmore native-008: a c01 author revising its part after review dropped checks it was told to keep, and its two
    corrections (inherited_check_missing, inherited_mapping_missing) ran out the attempt. Leaving a kept check out is
    never allowed (revise it in place or retire it), so the daemon restores what a compliant answer would have kept:
    a fixed check as fixed_checks gives it, any other as previous_part had it. A check the author retired stays retired,
    and a retired check is never mapped back."""
    part = data.get('shard_checks') if isinstance(data, dict) else None
    if not isinstance(part, dict) or not isinstance(part.get('checks'), list):
        return []
    present: set[str] = {check['id'] for check in part['checks'] if isinstance(check, dict) and 'id' in check}
    previous = {check['id']: check for check in (inherited.part or {}).get('checks') or []
                if isinstance(check, dict) and 'id' in check}
    shown = {check['id']: check for check in shown_fixed(fixed, inherited, retirable)}
    restored: list[str] = []
    for identifier in sorted((inherited.required | (inherited.own & set(fixed))) - present):
        if (source := shown.get(identifier) or previous.get(identifier)) is not None:
            part['checks'].append(copy.deepcopy(source))
            restored.append(identifier)
    mapping = part.get('criterion_checks')
    if isinstance(mapping, dict):
        checks = {check.get('id'): check for check in part['checks'] if isinstance(check, dict)}
        usable_global = {item['id'] for item in summary.get('checks', [])
                         if item.get('id') and item.get('required', True) and not item.get('scope')}
        for criterion, identifiers in inherited.mapped.items():
            # Only a criterion the author answered: leaving one out is still criterion_mapping_incomplete.
            if not isinstance(current := mapping.get(criterion), list):
                continue
            for identifier in sorted(identifiers - set(current)):
                check = checks.get(identifier)
                if (isinstance(check, dict) and check.get('required', True) is not False and not check.get('scope')) or (
                        check is None and (identifier in usable_global or identifier in inherited.usable_siblings)):
                    current.append(identifier)
    return restored


def naming_kept(exc: ValidationError, fixed: Collection[str]) -> ValidationError | None:
    """A part's duplicate_command_content refusal with each pair's fixed check named in ``keep``, or None when no pair
    has exactly one. The part's model reports a duplicate alone, after every field parsed.

    Dettmore resume-012c: the c00 author, told to keep one of a duplicate pair, dropped the executed check."""
    errors = exc.errors(include_url=False)
    if len(errors) != 1 or errors[0]['type'] != 'duplicate_command_content':
        return None
    context = dict(errors[0].get('ctx') or {})
    if not (keep := kept_of_pairs(context.get('pairs') or [], fixed)):
        return None
    return ValidationError.from_exception_data(exc.title, [{
        'type': PydanticCustomError('duplicate_command_content', 'identical commands repeat an earlier command',
                                    {**context, 'keep': keep}),
        'loc': errors[0]['loc'], 'input': errors[0].get('input')}])


def _retire_option(identifiers: Iterable[str], inherited: Inheritance, instead: str) -> str:
    """The retirement a group correction offers for its own listed checks that may be retired, or nothing.

    Dettmore resume-012d: a c00 author dropped a failed executed check and was told only to keep it as fixed_checks
    gives it (required) and to keep its criteria mapping it. It put the check back required beside its replacement,
    and the revision that later retired it held the merge."""
    retire = sorted({identifier for identifier in identifiers if identifier in inherited.own & inherited.retirable})
    return f' {retirement_guidance(retire, instead)}.' if retire else ''


def _parsed_part(data: dict[str, Any], frozen: Collection[str]) -> ShardChecks:
    try:
        return ShardChecksEnvelope.model_validate(data).shard_checks
    except ValidationError as exc:
        if (named := naming_kept(exc, frozen)) is None:
            raise
        raise named from exc


def validate_group(data: dict[str, Any], *, group: CheckGroup, summary: Mapping[str, Any],
                   inherited: Inheritance | None = None, frozen: Collection[str] = ()) -> ShardChecks:
    """Own prefix, known dependencies, and exactly the assigned criteria mapped to required unscoped checks."""
    inherited = inherited or Inheritance()
    part = _parsed_part(data, frozen)
    errors: list[dict[str, Any]] = []
    own = {check.id: check for check in part.checks}
    global_checks = {item['id']: item for item in summary['checks'] if item.get('id')}
    known = set(own) | set(global_checks) | set(summary['readiness_ids']) | inherited.siblings
    for index, check in enumerate(part.checks):
        if not check.id.startswith(group.prefix) and check.id not in inherited.own:
            errors.append({'code': 'check_prefix_invalid', 'location': ['shard_checks', 'checks', str(index), 'id'],
                           'guidance': f'Every check id must start with {group.prefix}.'})
        # Each rule in the author's own phase, so a correction never waits for a merge round: Dettmore e2e-38's
        # masked check reached the merge twice and its last rounds ran out. An executed check is frozen, so exempt.
        # Dettmore resume-012s: c01-maxio-mock-rack's puts :maxio-mock-rack-ok failed with NameError once it ran.
        editable = check.required and check.id not in frozen
        symbols = [] if check.id in frozen else dashed_ruby_symbols(check)
        for code, applies in (('self_matching_process_pattern', self_matching_process_pattern(check)),
                              ('masked_check_status', editable and masked_check_status(check)),
                              ('ruby_shell_quote', editable and ruby_shell_quote(check)),
                              ('compose_down_force', editable and compose_down_force(check)),
                              ('unreachable_timeout_status', editable and unreachable_timeout_status(check)),
                              ('ruby_dashed_symbol', bool(symbols))):
            if applies:
                errors.append({'code': code, 'location': ['shard_checks', 'checks', str(index), 'argv'],
                               'command_id': check.id, 'guidance': GRAPH_GUIDANCE[code]}
                              | ({'unavailable': sorted(set(symbols))[:8]} if code == 'ruby_dashed_symbol' else {}))
        unknown = [dependency for dependency in check.depends_on if dependency not in known]
        if unknown:
            errors.append({'code': 'check_dependency_unknown', 'location': ['shard_checks', 'checks', str(index), 'depends_on'],
                           'unknown': unknown[:8],
                           'guidance': 'depends_on may name your checks, global checks or service init/start/health ids.'})
    mapped = set(part.criterion_checks)
    if mapped != group.ids:
        errors.append({'code': 'criterion_mapping_incomplete', 'location': ['shard_checks', 'criterion_checks'],
                       'missing': sorted(group.ids - mapped)[:32], 'unexpected': sorted(mapped - group.ids)[:32],
                       'guidance': 'Map exactly every assigned criterion id, and no other.'})

    # A fixed check is kept even when previous_part retired it: every later rule refuses its removal, and Dettmore
    # resume-012c's c00 author, told to keep one of a duplicate pair, dropped a retired executed check that the merge
    # then refused on its last round.
    missing = sorted((inherited.required | (inherited.own & set(frozen))) - set(own))
    if missing:
        errors.append({'code': 'inherited_check_missing', 'location': ['shard_checks', 'checks'], 'missing': missing[:32],
                       'guidance': 'Keep every keep_check_ids check that was required and every fixed_checks check; '
                                   'revise it in place (a fixed_checks check exactly as fixed_checks gives it), never '
                                   'drop it.' + _retire_option(missing, inherited, 'retire each instead of removing it')})
    # A retired check leaves its criteria to new checks; admission judges that the replacements are there. So does one
    # the global part retired: nare-native-029's global author retired check-nare-imports, and the c00-
    # author was told both to keep it mapped and that it was unusable, until its corrections ran out.
    retired = {identifier for identifier, check in own.items() if identifier in inherited.retirable and not check.required}
    retired |= {identifier for identifier, item in global_checks.items()
                if identifier in inherited.retirable and not item.get('required', True)}
    unmapped = {criterion: sorted(ids - set(part.criterion_checks.get(criterion, [])) - retired)
                for criterion, ids in sorted(inherited.mapped.items())
                if ids - set(part.criterion_checks.get(criterion, [])) - retired}
    if unmapped:
        errors.append({'code': 'inherited_mapping_missing', 'location': ['shard_checks', 'criterion_checks'],
                       'missing': dict(list(unmapped.items())[:32]),
                       'guidance': ('Each listed criterion must still map every listed check, as the reviewed manifest '
                                    'did: add checks to a criterion, never remove one.' + _retire_option(
                                        [item for ids in unmapped.values() for item in ids], inherited,
                                        'instead of mapping it back, each may be retired'))})

    def unusable_reason(identifier: str) -> str | None:
        """Why a mapped check cannot carry a criterion, or None when it can."""
        if identifier in inherited.siblings:
            return None if identifier in inherited.usable_siblings else 'another group retired or scoped it'
        item: Mapping[str, Any] | None = own[identifier].model_dump() if identifier in own else global_checks.get(identifier)
        if item is None:
            return 'no check has this id'
        if not item.get('required', True):
            return 'retired: required is false'
        if scope := item.get('scope'):
            return f'scoped: scope is {json.dumps(scope)[:80]}; a check every run needs has scope []'
        return None

    for criterion, identifiers in part.criterion_checks.items():
        reasons = {identifier: reason for identifier in identifiers if (reason := unusable_reason(identifier))}
        if not identifiers or reasons:
            # nare-native-036: the correction named no check, and the author kept a retired one mapped for four rounds.
            # dettmore-native-013: it named them but not why. The c00 author had written scope ["],"] on 15 checks,
            # never saw it, and spent its corrections remapping the same ids.
            errors.append({'code': 'criterion_mapping_invalid', 'location': ['shard_checks', 'criterion_checks', criterion],
                           **({'unusable': list(reasons)[:16],
                               'unusable_reasons': dict(list(reasons.items())[:16])} if identifiers else {}),
                           'guidance': 'Map each criterion to one or more required, unscoped checks that exist. The ids in '
                                       'unusable are not, for the reason unusable_reasons gives: a check retired (required '
                                       'false) is never mapped, so map its required replacement; a check of yours with a '
                                       'stray scope is fixed by setting its scope to [].'})
    if errors:
        raise _ResponseReferenceError(errors)
    return part


@dataclass(frozen=True)
class FoldPolicy:
    """What a fold must respect: executed checks, the obligation ledger's retained records, and every prior version
    of each check a repair's preservation judges the candidate against."""

    executed: Collection[str] = frozenset()
    retained: Mapping[str, Command] = field(default_factory=dict)
    prior: Mapping[str, Sequence[Command]] = field(default_factory=dict)


def merge_parts(global_data: Mapping[str, Any], parts: Sequence[ShardChecks], *,
                policy: FoldPolicy | None = None, folded: dict[str, str] | None = None, fold: bool = True,
                ) -> dict[str, Any]:
    """Global declaration plus every part's checks and mappings; a collision is an error, never a choice.

    A merge never removes nor rewrites (beyond a longer timeout) a ``policy.executed`` check. Each group copy it folds
    into an identical global check is reported in ``folded`` (dropped id to kept id), so the caller can carry a
    required id's obligation over to the kept command. A copy that changes its ``policy.retained`` record in scope or
    required status is not folded, so the obligation rule still corrects its own author. In a repair, a copy that
    ``policy.prior`` versions exist for folds only when the kept command still replaces every one of them (the alias
    repair preservation accepts against each prior manifest); otherwise every round would fold it and fail again.
    """
    merged = copy.deepcopy(dict(global_data))
    checks = list(merged.get('checks', []) or [])
    mapping: dict[str, list[str]] = {}
    seen = {check.get('id') for check in checks if isinstance(check, dict)}
    global_ids = {str(identifier) for identifier in seen}
    health = {service['health']['id'] for service in merged.get('services') or [] if service.get('health')}
    for check in interleave_checks(parts, health):
        if check.id in seen:
            message = f'check id {check.id} is declared twice'
            raise EnvironmentDiscoveryError(message, code='executable_merge_collision')
        seen.add(check.id)
        checks.append(check.model_dump(mode='json'))
    for part in parts:
        for criterion, identifiers in part.criterion_checks.items():
            if criterion in mapping:
                message = f'criterion {criterion} is mapped by two parts'
                raise EnvironmentDiscoveryError(message, code='executable_merge_collision')
            mapping[criterion] = list(identifiers)
    merged['checks'] = checks
    merged['criterion_checks'] = mapping
    if not fold:
        return merged
    aliases = _merge_group_copies_of_global_checks(merged, global_ids, {str(identifier) for identifier in seen} - global_ids,
                                                   policy or FoldPolicy())
    if folded is not None:
        folded.update(aliases)
    return merged


def _merge_group_copies_of_global_checks(merged: dict[str, Any], global_ids: set[str], group_ids: set[str],
                                         policy: FoldPolicy) -> dict[str, str]:
    """A check group's identical copy of a global check becomes the global one, keeping every obligation of both.

    No check author sees another part's checks, so it cannot correct a copy (e2e-03 spent every merge round on
    check-maxio-health and c00-maxio-health). The global check takes the copy's dependencies, the larger timeout and
    required if either was, and the copy's references move to it. Every part may name a global check, so the merged
    manifest still splits into valid parts for a later repair. Left to the authors: a copy depending on a group's
    check, which the global part could not declare, or one whose dependencies would reach the global check (a cycle);
    copies between two groups, which neither group could reference; duplicates inside one part; an executed copy,
    which must survive execution preservation; and a fold that would change an executed check beyond a longer timeout,
    whether the global check it lands in or a check depending on the copy. A required (pinned) copy may fold: its
    obligation is the identical command, kept under the global id (e2e-07 deadlocked on two pinned copies).
    """
    graph = {str(record['id']): list(record.get('depends_on') or []) for record in _commands(merged)}
    authored = set(global_ids)
    global_ids = global_ids | _promote_shared_group_copies(merged, global_ids, group_ids, graph, policy)
    checks = [check for check in merged['checks'] if isinstance(check, dict)]
    globals_by_key: dict[str, tuple[dict[str, Any], Command]] = {}
    alias: dict[str, str] = {}
    for check in checks:
        try:
            command = Command.model_validate(check)
        except ValidationError:
            continue
        key = content_key(command)
        if command.id in global_ids:
            globals_by_key.setdefault(key, (check, command))
            continue
        if key not in globals_by_key or command.id not in group_ids:
            continue
        kept, model = globals_by_key[key]
        merged_model = _fold_result(command, model, group_ids, graph, policy)
        if merged_model is None:
            continue
        alias[command.id] = model.id
        model = merged_model
        kept.update(depends_on=model.depends_on, timeout_seconds=model.timeout_seconds, required=model.required)
        graph[model.id] = list(model.depends_on)
        globals_by_key[key] = (kept, model)
    alias.update(_drop_global_copies_of_executed_checks(merged, authored, group_ids, policy, alias))
    if not alias:
        return alias

    def remap(identifiers: list[str], *, exclude: str | None = None) -> list[str]:
        """A dropped copy's id becomes the kept one. Only the duplicate or self-reference that this creates is
        removed: an unrelated list stays byte for byte (an executed check may not change), and an existing
        self-reference stays for validation to reject."""
        if not alias.keys() & set(identifiers):
            return identifiers
        result: list[str] = []
        for identifier in identifiers:
            kept = alias.get(identifier, identifier)
            if identifier in alias and (kept in result or kept in identifiers or kept == exclude):
                continue
            result.append(kept)
        return result

    merged['checks'] = [check for check in checks if check['id'] not in alias]
    for check in merged['checks']:
        if check.get('depends_on'):
            check['depends_on'] = remap(check['depends_on'], exclude=check['id'])
    merged['criterion_checks'] = {criterion: remap(ids) for criterion, ids in merged['criterion_checks'].items()}
    for requirement in merged.get('requirements') or []:
        if isinstance(requirement, dict) and requirement.get('checks'):
            requirement['checks'] = remap(requirement['checks'])
    return alias


def _drop_global_copies_of_executed_checks(merged: dict[str, Any], authored: set[str], group_ids: set[str],
                                           policy: FoldPolicy, alias: Mapping[str, str]) -> dict[str, str]:
    """A new global check identical to an executed group check is dropped for it: the executed id must survive.

    Dettmore e2e-12: in a full repair the global author copied every group check it was shown, and the correction for
    reserved ids led it to rename all 25 copies. The fold into a global check refuses an executed copy, and the groups,
    told to keep their executed ids, wrote them again each round until the merge rounds ran out. The copy goes only
    when nothing could miss it: no requirement, command or criterion mapping names it (a mapping belongs to a group
    that may not name another group's check), it is new (never executed, retained or a prior version), it keeps no
    group copy, and the executed check takes it whole with at most a longer timeout. The last global check always
    stays: a global part needs one to validate on its own.
    """
    # A requirement, a dependent or a criterion mapping that names a global copy keeps it.
    named = {str(identifier) for requirement in merged.get('requirements') or [] if isinstance(requirement, dict)
             for identifier in requirement.get('checks') or []}
    named |= {str(dependency) for record in _commands(merged) for dependency in record.get('depends_on') or []}
    named |= {str(identifier) for identifiers in (merged.get('criterion_checks') or {}).values()
              for identifier in identifiers}
    remaining = sum(1 for check in merged['checks'] if isinstance(check, dict) and check.get('id') not in group_ids)
    executed: dict[str, tuple[dict[str, Any], Command]] = {}
    copies: list[Command] = []
    for check in (check for check in merged['checks'] if isinstance(check, dict)):
        try:
            command = Command.model_validate(check)
        except ValidationError:
            continue
        if command.id in group_ids and command.id in policy.executed and command.id not in alias:
            executed.setdefault(content_key(command), (check, command))
        elif (command.id in authored and command.id not in named and command.id not in alias.values()
              and command.id not in policy.executed and command.id not in policy.retained and command.id not in policy.prior):
            copies.append(command)
    dropped: dict[str, str] = {}
    for command in copies:
        found = executed.get(content_key(command))
        if found is None:
            continue
        kept, model = found
        if (not set(command.depends_on) <= set(model.depends_on) or (command.required and not model.required)
                or remaining - len(dropped) <= 1):
            continue
        kept['timeout_seconds'] = max(model.timeout_seconds, command.timeout_seconds)
        dropped[command.id] = model.id
    return dropped


def global_copies_dropped(folded: Mapping[str, str]) -> set[str]:
    """The global copies a merge dropped for executed group checks, from its reported folds."""
    return {dropped for dropped, kept in folded.items() if PREFIX.match(kept) and not PREFIX.match(dropped)}


_GROUP_BASE = re.compile(r'^(c[0-9]{2,3})[a-z]*-')
# A copy is shared, and promoted, only when distinct groups wrote it; one group's copies are its own correction.
MIN_SHARING_GROUPS = 2
MAX_COMMAND_ID_CHARS = 128


def _promote_shared_group_copies(merged: dict[str, Any], global_ids: set[str], group_ids: set[str],
                                 graph: dict[str, list[str]], policy: FoldPolicy) -> set[str]:
    """Identical checks written by two or more groups, with no identical global check, become one new global check.

    Dettmore e2e-10: c00 and c01 each wrote the full cucumber suite for their own criteria; neither group may name the
    other's check, so every merge round rejected the pair. The new check takes the shared name without its group
    prefix (cucumber-full), placed where the first copy was, and the ordinary fold then merges every copy into it with
    all its rules. It is made only when every copy can fold; otherwise the authors are corrected as before.
    """
    taken = {str(record.get('id')) for key in ('install', 'checks', 'requirements', 'services')
             for record in merged.get(key) or [] if isinstance(record, dict)} | set(graph) | set(merged.get('criterion_checks') or {})
    by_key: dict[str, list[Command]] = {}
    global_keys: set[str] = set()
    for check in merged['checks']:
        try:
            command = Command.model_validate(check)
        except ValidationError:
            continue
        if command.id in global_ids:
            global_keys.add(content_key(command))
        elif command.id in group_ids:
            by_key.setdefault(content_key(command), []).append(command)
    promoted: set[str] = set()
    for key, copies in by_key.items():
        owners = {match[1] for command in copies if (match := _GROUP_BASE.match(command.id))}
        if key in global_keys or len(owners) < MIN_SHARING_GROUPS:
            continue
        identifier = _promoted_id(copies[0].id, taken)
        if identifier is None:
            continue
        model: Command | None = copies[0].model_copy(update={'id': identifier, 'depends_on': [], 'timeout_seconds': 1.0,
                                                              'required': False})
        graph[identifier] = []
        for command in copies:
            model = _fold_result(command, model, group_ids, graph, policy) if model is not None else None
        if model is None:
            del graph[identifier]
            continue
        # The ordinary fold merges every copy into the new check, so it starts with no obligations of its own.
        start = Command.model_validate({**copies[0].model_dump(mode='json'), 'id': identifier, 'depends_on': [],
                                        'timeout_seconds': 1.0, 'required': False})
        position = next(index for index, check in enumerate(merged['checks'])
                        if isinstance(check, dict) and check.get('id') == copies[0].id)
        merged['checks'].insert(position, start.model_dump(mode='json'))
        taken.add(identifier)
        promoted.add(identifier)
    return promoted


# The daemon's scope criterion id shape; a record may never take one, mapped or not.
_CRITERION_ID = re.compile(r'S[0-9a-f]{16}')
MAX_PROMOTED_CANDIDATES = 100


def _promoted_id(source: str, taken: set[str]) -> str | None:
    """A valid command id for a promoted check: the copy's name without any group prefix, made unique, never shaped
    like a group check or a scope criterion, and within the id length; None when no candidate is valid."""
    name = source
    while (match := _GROUP_BASE.match(name)) is not None:
        name = name[match.end():]
    name = name or 'shared-check'
    for index in range(MAX_PROMOTED_CANDIDATES):
        suffix = f'-shared-{index}' if index else ''
        candidate = name[:MAX_COMMAND_ID_CHARS - len(suffix)] + suffix
        if candidate in taken or _GROUP_BASE.match(candidate) or _CRITERION_ID.fullmatch(candidate):
            continue
        try:
            Command.model_validate({'id': candidate, 'argv': ['true']})
        except ValidationError:
            continue
        return candidate
    return None


def _fold_result(command: Command, model: Command, group_ids: set[str], graph: Mapping[str, list[str]],
                 policy: FoldPolicy) -> Command | None:
    """The global check ``model`` after absorbing the identical group ``command``, or None when the fold is unsafe."""
    kept_before = policy.retained.get(command.id)
    # A copy ordered after the very check it duplicates becomes that check: the dependency is met by being it, not a
    # cycle. Dettmore e2e-55's c00 wrote c00-node-toolchain depending on check-node-toolchain (and three more such
    # copies); refused as cycles, removing them broke their pinned ids, and every merge round alternated between the two.
    added = [dependency for dependency in command.depends_on
             if dependency not in model.depends_on and dependency != model.id]
    unsafe = (command.id in policy.executed
              # It would change its retained obligation record's scope or required status.
              or (kept_before is not None
                  and (kept_before.scope != command.scope or (kept_before.required and not command.required)))
              # The global part could not declare a group's check, and a cycle would close.
              or any(dependency in group_ids or _reaches(graph, dependency, model.id) for dependency in added)
              # An executed check may change beyond a longer timeout neither where it lands nor where it is named.
              or (model.id in policy.executed and bool(added or (command.required and not model.required)))
              or any(command.id in graph.get(identifier, []) for identifier in policy.executed))
    if unsafe:
        return None
    merged = model.model_copy(update={'depends_on': [*model.depends_on, *added],
                                      'timeout_seconds': max(model.timeout_seconds, command.timeout_seconds),
                                      'required': model.required or command.required})
    key = content_key(command)
    if any(not (content_key(before) == key and (merged.required or not before.required)
                and set(before.depends_on) <= set(merged.depends_on) and merged.timeout_seconds >= before.timeout_seconds)
           for before in policy.prior.get(command.id, ())):
        return None
    return merged


def _commands(data: Mapping[str, Any]) -> list[dict[str, Any]]:
    """Every install, check and service lifecycle command record with an id, as raw data."""
    services = [service.get(phase) for service in data.get('services') or [] if isinstance(service, dict)
                for phase in ('init', 'start', 'health', 'stop')]
    return [record for record in [*(data.get('install') or []), *(data.get('checks') or []), *services]
            if isinstance(record, dict) and record.get('id')]


def _reaches(graph: Mapping[str, list[str]], start: str, target: str) -> bool:
    """Whether ``target`` is ``start`` or one of its transitive dependencies."""
    pending, visited = [start], set()
    while pending:
        node = pending.pop()
        if node == target:
            return True
        if node not in visited:
            visited.add(node)
            pending.extend(graph.get(node, []))
    return False


def parts_from_manifest(manifest: EnvironmentManifest | None, groups: Sequence[CheckGroup]) -> dict[str, dict[str, Any]]:
    """A previous manifest's checks and mappings per group, so repairs start from what was executed."""
    if manifest is None:
        return {}
    previous: dict[str, dict[str, Any]] = {}
    for group in groups:
        checks = [check.model_dump(mode='json') for check in manifest.checks if owns(group.prefix, check.id)]
        mapping = {criterion: ids for criterion, ids in manifest.criterion_checks.items() if criterion in group.ids}
        if checks or mapping:
            previous[group.prefix] = {'checks': checks, 'criterion_checks': mapping}
    return previous


@dataclass
class DividedConstruction:
    """Check authors for one attempt, sharing the attempt budget and the global author's discovery inspection."""

    context: AgentContext
    entries: Mapping[str, InventoryEntry] | Sequence[str]
    fetch: Fetch
    scope: ScopeContract
    concurrency: int
    feedback: dict[str, Any] = field(default_factory=dict)
    previous: dict[str, dict[str, Any]] = field(default_factory=dict)
    # The last reviewed manifest's parts: unlike ``previous``, never replaced by a part the merge rejected.
    obligations: dict[str, dict[str, Any]] = field(default_factory=dict)
    group_inputs: dict[str, str] = field(default_factory=dict)
    # The contents the check authors read, by path: the merge's unused image build rule reads compose files from them.
    group_sources: dict[str, str] = field(default_factory=dict)
    # The global author's last admitted part: the base of its coverage revisions, never the merged manifest.
    global_part: dict[str, Any] | None = None
    # Delta repair: the failed accepted manifest's closure. A touched group is authored as changed and added checks.
    delta: DeltaPlan | None = None
    # Commands an earlier execution fixed, as executed (fixed_commands); check authors are given theirs.
    fixed: dict[str, dict[str, Any]] = field(default_factory=dict)
    # Checks that failed and never passed (retirable_check_ids): an author may retire its own.
    retirable: frozenset[str] = frozenset()
    carrier_process_policy: dict[str, Any] | None = None
    # Set by a coverage revision: its next build carries the groups no finding or feedback names (see ``untouched``).
    revising: bool = False
    # A full execution repair (maintainer ruling 2026-12-06): the parts it re-authors, by group prefix or 'global'
    # (repair_parts, plus each recorded expansion). Every other part is carried as reviewed. None outside one: every part
    # is authored, as before. A delta repair reads the same set from its plan (DeltaPlan.parts).
    narrow: frozenset[str] | None = None
    # A delta repair's refusal of reads outside the reviewed scope, which the global author already met. nare-native-031:
    # a check author read a test file outside it, and the read reopened scope review on the attempt's last coverage
    # revision.
    scope_refusal: Callable[[str], dict[str, str] | None] | None = None

    @property
    def groups(self) -> list[CheckGroup]:
        return check_groups(self.scope)

    def untouched(self) -> list[CheckGroup]:
        """Groups with a reviewed part that no routed finding or feedback names, under their own or a split prefix.

        nare-native-028: each of three coverage revisions re-ran every check author for about 30 minutes, though the
        findings named only some groups. A carried part still has to pass its group admission under the new global
        part, and the whole merged manifest is reviewed again.
        """
        return [group for group in self.groups if group.prefix in self.obligations
                and base_prefix(group.prefix) not in self.feedback
                and not any(owns(group.prefix, prefix) for prefix in self.feedback)]

    def pinned_checks(self, groups: Iterable[CheckGroup]) -> frozenset[str]:
        """The checks each group's author was told to keep (its previously required keep_check_ids): it may not drop
        one (inherited_check_missing), so only another author can resolve a conflict with it.

        nare-native-038: the global author rewrote check-replay-done into c00-replay-done-jsonl's exact command; the
        duplicate went only to c00, which may neither drop its kept check nor edit a global one, and every merge round
        repeated it.
        """
        pinned: set[str] = set()
        for group in groups:
            parent = next((candidate for candidate in self.groups if candidate.prefix == base_prefix(group.prefix)), None)
            pinned |= inherit(self.previous, group, parent).required
        return frozenset(pinned)

    def _citations(self, group: CheckGroup) -> dict[str, str]:
        cited = {path for criterion in group.criteria for path in criterion.sources}
        return {path: digest for path, digest in self.scope.all_inputs.items() if path in cited}

    def _inheritance(self, group: CheckGroup) -> Inheritance:
        """Reviewed mappings follow the criterion when scope changes move it across a group boundary.

        The original author still owns the check. The receiving author may reference that check as a
        sibling, and the merged manifest must still prove the mapping against the current declaration.
        """
        prefix = base_prefix(group.prefix)
        parent = next((candidate for candidate in self.groups if candidate.prefix == prefix), None)
        inherited = replace(inherit(self.previous, group, parent), retirable=self.retirable)
        if not self.obligations:
            return inherited
        active = group.ids - released_criteria(self.scope.finding_ledger)
        reviewed = {key: ids for part in self.obligations.values()
                    for key, ids in part.get('criterion_checks', {}).items() if key in active and ids}
        cited = {identifier for ids in reviewed.values() for identifier in ids}
        siblings = frozenset(check['id'] for owner, part in self.obligations.items() if base_prefix(owner) != prefix
                             for check in part.get('checks', []) if check['id'] in cited
                             and check.get('required', True) and not check.get('scope'))
        # Keep the author's latest corrections, but show only mappings it is now responsible for.
        previous = inherited.part
        if previous or reviewed:
            previous = previous or {'checks': []}
            current = {key: ids for key, ids in previous.get('criterion_checks', {}).items() if key in group.ids}
            previous = {**previous, 'criterion_checks': {**reviewed, **current}}
        return replace(inherited, part=previous, mapped={key: frozenset(ids) for key, ids in reviewed.items()},
                       siblings=inherited.siblings | siblings, usable_siblings=inherited.usable_siblings | siblings)

    async def author_delta(self, group: CheckGroup, *, summary: Mapping[str, Any], probes: Sequence[Any]) -> ShardChecks:
        """A touched group's author sees only its closure: changed and added checks, returned as a patch and applied to
        the failed accepted part. The saved patch is keyed by the triage digest, so a restart reuses it."""
        plan = cast('DeltaPlan', self.delta)
        inspection = SourceInspection(self.entries, self.fetch, self.context.limits, self.context.budget)
        inspection.name = 'executable_checks'
        inspection.scope_refusal = self.scope_refusal
        assigned = [criterion for criterion in group.criteria if criterion.id in plan.triage.criterion_ids]
        cited_by: dict[str, list[str]] = {}
        for criterion in assigned:
            for path in criterion.sources:
                cited_by.setdefault(path, []).append(criterion.id)
        index = await inspection.bind_verified({path: digest for path, digest in self._citations(group).items()
                                                if path in cited_by}, phase='construction', cited_by=cited_by)
        inherited = self._inheritance(group)
        brief = canonical({
            'check_id_prefix': group.prefix,
            # Check authors were never told where checks run (read-only {cache}, writes under {scratch}).
            'execution_rules': EXECUTION_RULES,
            'delta_instruction': source_tool_guidance(self.context.budget, ADMISSION_CHECK_INSTRUCTION
                                                      if is_admission(plan.triage) else DELTA_CHECK_INSTRUCTION),
            **({'carrier_process_policy': self.carrier_process_policy} if self.carrier_process_policy is not None else {}),
            'closure_checks': plan.closure_checks(group), 'closure_criteria': plan.closure_criteria(frozenset(group.ids)),
            **({'fixed_check_ids': fixed} if (fixed := sorted(identifier for identifier in plan.closure & plan.fixed
                                                            if owns(group.prefix, identifier))) else {}),
            **({'retirable_check_ids': retirable} if (retirable := sorted(identifier for identifier in self.retirable
                                                                       if owns(group.prefix, identifier))) else {}),
            'assigned_criteria': [criterion.model_dump(mode='json') for criterion in assigned],
            'global_part': dict(summary), 'probe_evidence': list(probes), 'bound_inputs': index,
            **repeat_pointer(self.feedback.get(group.prefix, self.feedback.get(base_prefix(group.prefix)))),
            'untrusted_feedback': self.feedback.get(group.prefix, self.feedback.get(base_prefix(group.prefix)))}).decode()
        captured: dict[str, Any] = {}

        def validate(reply: dict[str, Any]) -> ShardChecks:
            patch = ShardChecksEnvelope.model_validate(reply).shard_checks.model_dump(mode='json')
            captured['patch'] = patch
            applied = {'shard_checks': plan.restore_frozen(plan.base_group(group) or {},
                                                           apply_group_delta(plan.base_group(group), patch))}
            admitted = validate_group(applied, group=group, summary=summary, inherited=inherited, frozen=self.fixed)
            plan.guard_part(plan.base_group(group) or {}, applied['shard_checks'])
            return admitted

        key = delta_part_key(plan.digest, self.carrier_process_policy, self.context.budget.delta_revisions,
                             self.context.budget.delta_merge_corrections.get(group.prefix, 0))
        saved = saved_part(self.context.budget, 'delta', group.prefix, key)
        if saved is not None:
            await inspection.bind_verified(saved['inputs'], phase='construction')
            # nare-native-036: a part authored under an earlier global summary was replayed after the global part
            # changed, failed admission with no model call, and held the attempt. A stale part is authored again.
            with contextlib.suppress(_ResponseReferenceError):
                reused = validate(saved['data'])
                self._absorb(inspection)
                return reused
        messages = [{'role': 'system', 'content': source_navigation(self.context.budget)
                     + source_tool_guidance(self.context.budget, CHECK_AUTHOR_INSTRUCTIONS)},
                    {'role': 'user', 'content': brief}]
        part: ShardChecks = await run_agent(self.context, inspection, messages, AgentTask('shard_checks', validate,
                                                                                    read_key=f'executable_checks:{group.prefix}'))
        self._absorb(inspection)
        save_part(self.context.budget, 'delta', group.prefix, key, data={'shard_checks': captured['patch']},
                  inputs=dict(inspection.inputs))
        await self.context.budget.flush()
        return part

    def _absorb(self, inspection: SourceInspection) -> None:
        """A check author's reads: their digests join the attempt's inputs, their contents the merge's sources."""
        self.group_inputs.update(inspection.inputs)
        self.group_sources.update(getattr(inspection, 'source_files', {}))

    async def author(self, group: CheckGroup, *, summary: Mapping[str, Any], probes: Sequence[Any]) -> ShardChecks:
        if self.delta is not None and self.delta.group_touched(group):
            return await self.author_delta(group, summary=summary, probes=probes)
        inspection = SourceInspection(self.entries, self.fetch, self.context.limits, self.context.budget)
        inspection.name = 'executable_checks'
        inspection.scope_refusal = self.scope_refusal
        cited_by: dict[str, list[str]] = {}
        for criterion in group.criteria:
            for path in criterion.sources:
                cited_by.setdefault(path, []).append(criterion.id)
        index = await inspection.bind_verified(self._citations(group), phase='construction', cited_by=cited_by)
        inherited = self._inheritance(group)
        brief = canonical({
            'check_id_prefix': group.prefix,
            # Check authors were never told where checks run (read-only {cache}, writes under {scratch}).
            'execution_rules': EXECUTION_RULES,
            **({'carrier_process_policy': self.carrier_process_policy} if self.carrier_process_policy is not None else {}),
            'assigned_criteria': [criterion.model_dump(mode='json') for criterion in group.criteria],
            'global_part': dict(summary), 'probe_evidence': list(probes), 'bound_inputs': index,
            'previous_part': inherited.part, 'keep_check_ids': sorted(inherited.own),
            **({'fixed_checks': fixed} if (fixed := shown_fixed(self.fixed, inherited, self.retirable)) else {}),
            **({'retirable_check_ids': retirable} if (retirable := sorted(inherited.own & self.retirable)) else {}),
            'sibling_check_ids': sorted(inherited.siblings),
            **repeat_pointer(self.feedback.get(group.prefix, self.feedback.get(base_prefix(group.prefix)))),
            'untrusted_feedback': self.feedback.get(group.prefix, self.feedback.get(base_prefix(group.prefix)))}).decode()
        def validate(reply: dict[str, Any]) -> ShardChecks:
            restored = copy.deepcopy(reply)
            restore_kept(restored, inherited=inherited, fixed=self.fixed, retirable=self.retirable, summary=summary)
            return validate_group(restored, group=group, summary=summary, inherited=inherited, frozen=self.fixed)

        key = hashlib.sha256(brief.encode()).hexdigest()
        saved = saved_part(self.context.budget, 'groups', group.prefix, key)
        if saved is not None:
            # A restart reuses the part its author already returned for this exact brief; inputs are verified again.
            await inspection.bind_verified(saved['inputs'], phase='construction')
            reused = validate(saved['data'])
            self._absorb(inspection)
            return reused
        messages = [{'role': 'system', 'content': source_navigation(self.context.budget)
                     + source_tool_guidance(self.context.budget, CHECK_AUTHOR_INSTRUCTIONS)},
                    {'role': 'user', 'content': brief}]
        part: ShardChecks = await run_agent(self.context, inspection, messages, AgentTask('shard_checks', validate,
                                                                                    read_key=f'executable_checks:{group.prefix}'))
        self._absorb(inspection)
        save_part(self.context.budget, 'groups', group.prefix, key,
                  data={'shard_checks': part.model_dump(mode='json')}, inputs=dict(inspection.inputs))
        await self.context.budget.flush()
        return part

    def admits(self, group: CheckGroup, part: ShardChecks, *, summary: Mapping[str, Any]) -> bool:
        """Whether a part authored from an earlier global summary passes the same admission under the final one."""
        inherited = self._inheritance(group)
        try:
            validate_group({'shard_checks': part.model_dump(mode='json')}, group=group, summary=summary, inherited=inherited,
                           frozen=self.fixed)
        except _ResponseReferenceError:
            return False
        return True

    async def author_all(self, *, summary: Mapping[str, Any], probes: Sequence[Any],
                         groups: Sequence[CheckGroup] | None = None,
                         concurrency: int | None = None) -> dict[str, tuple[CheckGroup, ShardChecks]]:
        """Author every group (or only the named ones); keyed by the prefix each part was authored under."""
        async def one(group: CheckGroup) -> tuple[CheckGroup, ShardChecks]:
            return group, await self.author(group, summary=summary, probes=probes)

        def unsplittable(group: CheckGroup, _overflow: ShardOverflowError) -> list[CheckGroup]:
            if len(group.criteria) < MIN_SPLIT:
                return [group]
            # A group too large for one conversation splits under suffixed prefixes; ids stay unambiguous.
            middle = len(group.criteria) // 2
            return [CheckGroup(prefix=f'{group.prefix[:-1]}{suffix}-', criteria=part)
                    for suffix, part in (('a', group.criteria[:middle]), ('b', group.criteria[middle:]))]

        authored = await run_pool(list(self.groups if groups is None else groups), one, budget=self.context.budget,
                                  split=unsplittable, concurrency=self.concurrency if concurrency is None else concurrency)
        return {group.prefix: (group, part) for group, part in authored}

    def route_findings(self, ledger: FindingLedger) -> None:
        """Open coverage findings go to the check group whose ids they name; others stay with the global author."""
        routed: dict[str, list[dict[str, Any]]] = {}
        for record in ledger.records:
            if record.id not in ledger.open_ids():
                continue
            for owner in finding_parts(record.proposal.affected_ids, self.groups):
                routed.setdefault(owner, []).append(record.model_dump(mode='json'))
        # Each round's open findings replace the last round's; execution failures stay until the next execution.
        kept = {prefix: {key: value for key, value in entry.items() if key in EXECUTION_FEEDBACK_KEYS}
                for prefix, entry in self.feedback.items()}
        for prefix, records in routed.items():
            if prefix != GLOBAL_OWNER:
                kept[prefix] = {**kept.get(prefix, {}), 'open_findings': records}
        self.feedback = {prefix: entry for prefix, entry in kept.items() if entry}


# Bumped whenever what a delta author is shown changes, so a part saved under an earlier brief is never replayed:
# 2 = repair feedback lists failures first and per owner (e2e-06's authors saw only consequences).
# 3 = closure records a past execution fixed are named (fixed_ids, fixed_check_ids).
# 4 = touched_parts names only the parts the repair re-authors (repair_parts, maintainer ruling 2026-12-06).
# 5 = Python import failures pair the successful pip target with the failing command's PYTHONPATH.
DELTA_BRIEF_VERSION = 5


def delta_part_key(triage_digest: str, process_policy: Mapping[str, Any] | None, revision: int = 0,
                   correction: int = 0) -> str:
    """Every key depends on the brief version, so a part saved under an earlier brief is never replayed; private parts
    also depend on the delivered carrier policy. (Native keys were the bare triage digest until version 3, when a part
    saved without the fixed-record rule would otherwise replay and fail preservation at merge.) A delta revision round
    keys its parts apart, so the part review rejected is never replayed as its revision, and so does each merge
    correction of the part, so the part the merge refused is never replayed as its correction."""
    if process_policy is None:
        return (f'{triage_digest}-v{DELTA_BRIEF_VERSION}' + (f'-r{revision}' if revision else '')
                + (f'-c{correction}' if correction else ''))
    return hashlib.sha256(canonical({'triage_digest': triage_digest, 'carrier_process_policy': process_policy,
                                     'brief_version': DELTA_BRIEF_VERSION,
                                     **({'revision': revision} if revision else {}),
                                     **({'correction': correction} if correction else {})})).hexdigest()


def saved_part(budget: AttemptBudget, kind: str, name: str, key: str) -> dict[str, Any] | None:
    """A persisted part, only when its author was given exactly this brief."""
    saved = ((budget.executable_parts or {}).get(kind) or {}).get(name)
    return saved if isinstance(saved, dict) and saved.get('key') == key else None


def save_part(budget: AttemptBudget, kind: str, name: str, key: str, **record: Any) -> None:
    parts = dict(budget.executable_parts or {})
    parts[kind] = {**(parts.get(kind) or {}), name: {'key': key, **record}}
    budget.executable_parts = parts


# Feedback a part keeps until the next execution, whatever the review rounds route: an execution's failures, and the
# admission refusal of a saved manifest a gating resume repairs (issue 376), which no review round answers.
EXECUTION_FEEDBACK_KEYS = frozenset({'untrusted_execution_failures', 'rejected_manifest_digest', 'admission_refusal'})


def _named_ids(error: Mapping[str, Any]) -> list[str]:
    named = error.get('command_ids') or ([error['command_id']] if isinstance(error.get('command_id'), str) else [])
    return [identifier for identifier in named if isinstance(identifier, str)]


def admission_feedback_by_group(feedback: Mapping[str, Any], groups: Sequence[CheckGroup]) -> dict[str, Any]:
    """An admission refusal of a saved manifest (issue 376) reaches each check group owning a record it names, with
    only that group's ids; the global author is shown the whole refusal."""
    routed: dict[str, Any] = {}
    for group in groups:
        errors = [{**error, 'command_ids': own, 'command_id': own[0]} for error in feedback.get('errors') or []
                  if isinstance(error, dict) and (own := [identifier for identifier in _named_ids(error)
                                                          if owns(group.prefix, identifier)])]
        if errors:
            routed[group.prefix] = {'admission_refusal': {**feedback, 'errors': errors}}
    return routed


def execution_feedback_by_group(feedback: Mapping[str, Any], groups: Sequence[CheckGroup]) -> dict[str, Any]:
    """A failed check reaches the group that owns it; installation and service failures stay with the global author.
    So does a repeated failure (environment_repeated_failure) of a check the group owns."""
    results = feedback.get('results') or []
    repeated = feedback.get('repeated_failures')
    routed: dict[str, Any] = {}
    for group in groups:
        failed = [result for result in results if isinstance(result, dict) and isinstance(result.get('id'), str)
                  and owns(group.prefix, result['id']) and result.get('status') != 'pass']
        if failed:
            routed[group.prefix] = {'untrusted_execution_failures': failed,
                                    'rejected_manifest_digest': feedback.get('rejected_manifest_digest')}
            if isinstance(repeated, dict) and (records := [record for record in repeated.get('records') or []
                                                           if owns(group.prefix, str(record.get('id')))]):
                routed[group.prefix]['repeated_failures'] = {**repeated, 'records': records}
    return routed


def repeat_pointer(feedback: Any) -> dict[str, str]:
    """The trusted instruction a part's brief carries beside feedback that names repeated failures."""
    return ({'repeated_failure_instruction': REPEATED_FAILURE_INSTRUCTION}
            if isinstance(feedback, dict) and feedback.get('repeated_failures') else {})


def finding_parts(affected_ids: Sequence[str], groups: Sequence[CheckGroup]) -> list[str]:
    """Every part whose records a finding names: each check group owning a named id, and the global part for an id no
    group owns. A finding about two groups reaches both, so neither keeps a part the finding still concerns."""
    parts: list[str] = []
    for identifier in affected_ids:
        owner = next((group.prefix for group in groups if group.author_owns(identifier) or identifier in group.ids), GLOBAL_OWNER)
        if owner not in parts:
            parts.append(owner)
    return parts or [GLOBAL_OWNER]


def manifest_digest(data: Mapping[str, Any]) -> str:
    return hashlib.sha256(canonical(dict(data))).hexdigest()


# ----- divided review -----

def single_author_review(scope: ScopeContract) -> CheckGroup | None:
    """Split dense reviews even below the author threshold. Keep the whole review for a single criterion."""
    required = _required_criteria(scope)
    if len(required) > 1 and sum(map(observation_count, required)) > REVIEW_OBSERVATIONS:
        return CheckGroup('', tuple(required))
    return None


def review_groups(authors: Sequence[CheckGroup], mapping: Mapping[str, Sequence[str]]) -> list[CheckGroup]:
    """Pack whole criteria in stable source order. An oversized criterion gets a reviewer to itself."""
    groups: list[CheckGroup] = []
    for author in authors:
        batches: list[list[ScopeCriterion]] = []
        weight = 0
        for criterion in author.criteria:
            count = observation_count(criterion)
            if not batches or weight + count > REVIEW_OBSERVATIONS:
                batches.append([])
                weight = 0
            batches[-1].append(criterion)
            weight += count
        if len(batches) <= 1:
            groups.append(author)
            continue
        assigned: dict[str, int] = {}
        for index, batch in enumerate(batches):
            for criterion in batch:
                for identifier in mapping.get(criterion.id, ()):
                    assigned.setdefault(identifier, index)
        groups.extend(CheckGroup(author.prefix, tuple(batch), index, assigned) for index, batch in enumerate(batches))
    return groups


def _finding_reference_errors(proposal: CoverageAssessmentProposal, *, inspection: SourceInspection,
                              obligation_ids: Collection[str]) -> list[dict[str, Any]]:
    """The full assessment's finding rules, applied per part so a reviewer can still correct them."""
    errors: list[dict[str, Any]] = []
    known = set(obligation_ids)
    for index, finding in enumerate(proposal.findings):
        if known and not set(finding.affected_ids) <= known:
            errors.append({'code': 'review_findings_invalid', 'location': ['assessment', 'findings', str(index), 'affected_ids'],
                           'obligation_ids': sorted(known)[:300],
                           'guidance': 'affected_ids must name manifest obligations (requirement, install, check or '
                                       'service ids) from obligation_ids, never scope criterion ids. Name the check '
                                       'or requirement that should cover a criterion, or leave affected_ids empty.'})
        if not set(finding.sources) <= inspection.inputs.keys():
            errors.append({'code': 'review_citations_invalid', 'location': ['assessment', 'findings', str(index), 'sources'],
                           'guidance': 'Cite only files indexed in mandatory_evidence or read with tools.'})
    return errors


def _foreign_finding_errors(proposal: CoverageAssessmentProposal, known: ReviewIds) -> list[dict[str, Any]]:
    """A part reviewer's new finding must concern its own part. nare-native-043's c00 reviewer raised F0023 about a c01
    check the c01 reviewer had just accepted (and that was already optional), and it stayed open to the end."""
    if known.owner is None or not known.groups:
        return []
    errors: list[dict[str, Any]] = []
    for index, finding in enumerate(proposal.findings):
        if (known.owner == GLOBAL_OWNER and finding.category in RELEASE_CATEGORIES
                and known.release_checks is not None and known.release_checks.issuperset(finding.affected_ids)):
            continue
        owners = finding_parts(finding.affected_ids, known.groups)
        visible = known.visible_checks is None or not known.visible_checks.isdisjoint(finding.affected_ids)
        if finding.affected_ids and (known.owner not in owners or not visible):
            errors.append({'code': 'review_findings_invalid', 'location': ['assessment', 'findings', str(index), 'affected_ids'],
                           'owners': owners,
                           'guidance': 'This finding names only records another part owns; that part\'s reviewer judges '
                                       'them. Name a record of your own part that the problem affects, or drop it.'})
    return errors


def _decision_errors(proposal: CoverageAssessmentProposal, *, inspection: SourceInspection,
                     retained_ids: Collection[str]) -> list[dict[str, Any]]:
    """The combined review's decision rules, per part: v33 held when a part's duplicate decision stayed open and only
    the combined assessment, which no reviewer can correct, rejected it."""
    errors: list[dict[str, Any]] = []
    retained = set(retained_ids)
    for index, decision in enumerate(proposal.decisions):
        location = ['assessment', 'decisions', str(index)]
        if decision.duplicate_of is not None and decision.status != 'resolved':
            errors.append({'code': 'review_findings_invalid', 'location': [*location, 'status'],
                           'guidance': 'A duplicate entry must use status resolved; its original finding remains '
                                       'independently blocking.'})
        if decision.duplicate_of is not None and (decision.duplicate_of not in retained
                                                  or decision.duplicate_of == decision.finding_id):
            errors.append({'code': 'review_findings_invalid', 'location': [*location, 'duplicate_of'],
                           'guidance': 'duplicate_of must name another retained finding ID, never itself or a new finding.'})
        if not set(decision.sources) <= inspection.inputs.keys():
            errors.append({'code': 'review_citations_invalid', 'location': [*location, 'sources'],
                           'guidance': 'Cite only files indexed in mandatory_evidence or read with tools.'})
    return errors


@dataclass(frozen=True)
class ReviewIds:
    """What a review part may name: the manifest's obligation ids, the ledger's retained finding ids, and, for a repair, the
    criteria whose part needs one ruling each (``rulings`` is None when the part is not a repair's). ``missing_urls``
    are the install URLs the daemon found missing, which the part must name in findings (the ledger's ``records``
    say which commands an open decision keeps named)."""

    obligations: Collection[str] = ()
    retained: Collection[str] = ()
    rulings: Sequence[str] | None = None
    missing_urls: Sequence[Mapping[str, Any]] = ()
    records: Sequence[FindingRecord] = ()
    owner: str | None = None
    groups: Sequence[CheckGroup] = ()
    visible_checks: frozenset[str] | None = None
    release_checks: frozenset[str] | None = None
    # The scope exclusions this part may contest; None when it was shown none.
    contests: ContestRules | None = None


NO_REVIEW_IDS = ReviewIds()


def validate_review_part(data: dict[str, Any], *, inspection: SourceInspection, owned: Sequence[str],
                         capacity: int, known: ReviewIds = NO_REVIEW_IDS) -> tuple[CoverageAssessmentProposal, dict[str, str]]:
    proposal = CoverageAssessmentProposal.model_validate(data.get('assessment') if isinstance(data, dict) else data)
    errors: list[dict[str, Any]] = []
    # A part with no finding capacity left cannot report one, so the daemon fact is evidence only there.
    if capacity > 0 and (unnamed := unnamed_missing_commands(proposal, known.missing_urls, known.records)):
        errors.append(missing_url_error(unnamed, known.missing_urls))
    decided = [decision.finding_id for decision in proposal.decisions]
    if len(decided) != len(set(decided)) or set(decided) != set(owned):
        errors.append({'code': 'review_findings_invalid', 'location': ['assessment', 'decisions'],
                       'required_decision_ids': list(owned),
                       'guidance': 'Decide exactly every required_decision_ids entry and no others.'})
    if known.rulings is not None:
        ruled = [ruling.criterion_id for ruling in proposal.criterion_rulings]
        if len(ruled) != len(set(ruled)) or set(ruled) != set(known.rulings):
            errors.append({'code': 'review_rulings_invalid', 'location': ['assessment', 'criterion_rulings'],
                           'required_criterion_ids': list(known.rulings),
                           'guidance': 'Give exactly one criterion_rulings entry per required_criterion_ids id and no others.'})
    if len(proposal.findings) > capacity:
        errors.append({'code': 'review_findings_limit', 'location': ['assessment', 'findings'], 'findings_capacity': capacity,
                       'guidance': 'Report at most findings_capacity new findings; return indeterminate if more must block.'})
    unread = [path for path in proposal.sources if path not in inspection.inputs]
    if unread:
        errors.append({'code': 'review_citations_invalid', 'location': ['assessment', 'sources'],
                       'guidance': 'Cite only files indexed in mandatory_evidence or read with tools.'})
    errors.extend(release_target_errors(proposal, known.release_checks))
    errors.extend(contest_errors(proposal.scope_contests, known.contests))
    errors.extend(_finding_reference_errors(proposal, inspection=inspection, obligation_ids=known.obligations))
    errors.extend(_foreign_finding_errors(proposal, known))
    errors.extend(duplicate_finding_errors(proposal, known.records))
    errors.extend(_decision_errors(proposal, inspection=inspection, retained_ids=known.retained))
    opened = any(decision.status == 'open' for decision in proposal.decisions)
    if (proposal.verdict == 'accept' and (proposal.findings or opened)) or (
            proposal.verdict == 'revise' and not proposal.findings and not opened):
        errors.append({'code': 'review_findings_invalid', 'location': ['assessment', 'verdict'],
                       'guidance': 'accept requires no new or open findings; revise requires at least one.'})
    elif proposal.verdict == 'indeterminate' and not proposal.findings and not opened:
        errors.append({'code': 'review_findings_invalid', 'location': ['assessment', 'verdict'],
                       'guidance': BARE_INDETERMINATE})
    if errors:
        raise _ResponseReferenceError(errors)
    return proposal, dict(inspection.inputs)


def combine_review(parts: Sequence[tuple[str, CoverageAssessmentProposal]], ledger: FindingLedger) -> dict[str, Any]:
    """One assessment: accept only when every part accepts; any capability gap carries.

    Maintainer ruling 2026-10-31: a part asking for revision outranks an indeterminate one (Dettmore e2e-36 held on
    c01's indeterminate while c00 and the global part named fixes). The revised candidate is reviewed by every part
    again; indeterminate holds only when no part asks for revision.
    """
    verdicts = [proposal.verdict for _owner, proposal in parts]
    verdict = 'accept' if set(verdicts) == {'accept'} else 'revise' if 'revise' in verdicts else 'indeterminate'
    order = {record.id: index for index, record in enumerate(ledger.records)}
    # A finding several parts decide is open while any of them keeps it open; otherwise its first resolution stands.
    chosen: dict[str, dict[str, Any]] = {}
    for _owner, proposal in parts:
        for decision in proposal.decisions:
            data = decision.model_dump(mode='json')
            if data['finding_id'] not in chosen or (data['status'] == 'open' and chosen[data['finding_id']]['status'] != 'open'):
                chosen[data['finding_id']] = data
    decisions = sorted(chosen.values(), key=lambda decision: order.get(decision['finding_id'], 0))
    findings = [finding.model_dump(mode='json') for _owner, proposal in parts for finding in proposal.findings]
    sources = sorted({path for _owner, proposal in parts for path in proposal.sources})
    summary = 'Divided executable review: ' + '; '.join(f'{owner} {proposal.verdict}' for owner, proposal in parts)
    return {'verdict': verdict, 'rationale': summary.encode()[:2000].decode(errors='ignore'), 'sources': sources,
            'findings': findings, 'decisions': decisions,
            'capability_unavailable': any(proposal.capability_unavailable for _owner, proposal in parts)}


def review_owners(ledger: FindingLedger, groups: Sequence[CheckGroup]) -> dict[str, list[str]]:
    """One decision per affected author, even when several of its review batches share the finding."""
    owned: dict[str, list[str]] = {}
    for record in ledger.records:
        affected = record.proposal.affected_ids
        for prefix in finding_parts(affected, groups):
            owner = next((group.review_key for group in groups if group.prefix == prefix
                          and any(group.owns_record(key) or key in group.ids for key in affected)), GLOBAL_OWNER)
            owned.setdefault(owner, []).append(record.id)
    return owned


def review_capacities(ledger: FindingLedger, owners: Sequence[str]) -> dict[str, int]:
    return dict(zip(owners, finding_capacities(MAX_FINDINGS - len(ledger.records), len(owners)), strict=True))


def part_manifest_view(manifest: EnvironmentManifest, group: CheckGroup | None,
                       *, groups: Sequence[CheckGroup] = (), affected: Collection[str] = ()) -> dict[str, Any]:
    """A group's checks, or the global declaration and checks no group covers in full."""
    data = manifest.model_dump(mode='json')
    if group is None:
        covered = {identifier for owner in groups for criterion in owner.ids
                   for identifier in manifest.criterion_checks.get(criterion, [])}
        covered.update(check['id'] for check in data['checks'] if any(owner.author_owns(check['id']) for owner in groups))
        prefixed = any(owner.prefix for owner in groups)
        return {key: data.get(key) for key in ('requirements', 'install', 'activation', 'services', 'runtime',
                                                 'local_credentials', 'empty_reason')} | {
            'checks': [check for check in data['checks'] if check['id'] not in covered or (prefixed and not PREFIX.match(check['id']))]}
    mapped = {identifier for criterion in group.ids for identifier in manifest.criterion_checks.get(criterion, [])}
    # Include every check of this author named in the reviewer's assigned decisions, even across batches.
    mapped.update(identifier for identifier in affected if group.author_owns(identifier))
    return {'criterion_checks': {criterion: manifest.criterion_checks.get(criterion, []) for criterion in sorted(group.ids)},
            'checks': [check for check in data['checks'] if check['id'] in mapped or group.owns_record(check['id'])],
            'criteria': [criterion.model_dump(mode='json') for criterion in group.criteria]}


CRITERION_MAPPING_FACTS_NOTE = (
    'criterion_mapping_facts is computed by the daemon from the whole candidate, every part included, not from any '
    'author: criterion_checks maps each criterion to its checks, and unmapped_required_criteria lists the required '
    'criteria no required, unscoped check covers. Your part shows only its own criteria; a criterion another part '
    'owns is mapped there. A statement that a criterion is unmapped or mapped to given checks must agree with these '
    'fields.')


def criterion_mapping_facts(manifest: EnvironmentManifest, required: Iterable[str]) -> dict[str, Any]:
    """Every criterion's mapped checks in the whole candidate, and the required criteria none usable covers.

    Dettmore native-011: F0001 named six c01 criteria but was routed by its affected ids to the c00 review part, whose
    view holds only c00's mappings. Its reviewer reported them absent from criterion_checks, reopened the finding the
    three rounds before had resolved, and a coverage revision went to re-author a part that already mapped them."""
    usable = {check['id'] for check in manifest.model_dump(mode='json')['checks']
              if check.get('required', True) and not check.get('scope')}
    mapping = {criterion: sorted(ids) for criterion, ids in sorted(manifest.criterion_checks.items())}
    unmapped = sorted(criterion for criterion in required if not usable & set(manifest.criterion_checks.get(criterion, [])))
    return {'criterion_mapping_facts': {'criterion_checks': mapping, 'unmapped_required_criteria': unmapped},
            'criterion_mapping_facts_note': CRITERION_MAPPING_FACTS_NOTE}


__all__ = [
    'CHECK_AUTHOR_THRESHOLD',
    'CHECK_GROUP_SIZE',
    'CRITERION_MAPPING_FACTS_NOTE',
    'GLOBAL_AUTHOR_INSTRUCTION',
    'GLOBAL_OWNER',
    'REVIEW_PART_PREAMBLE',
    'CheckGroup',
    'DividedConstruction',
    'GlobalRules',
    'Inheritance',
    'ReviewIds',
    'admission_feedback_by_group',
    'base_prefix',
    'check_groups',
    'combine_review',
    'criterion_mapping_facts',
    'divided',
    'execution_feedback_by_group',
    'finding_parts',
    'global_summary',
    'inherit',
    'manifest_digest',
    'manifest_id_collisions',
    'merge_parts',
    'owns',
    'part_manifest_view',
    'parts_from_manifest',
    'review_capacities',
    'review_groups',
    'review_owners',
    'save_part',
    'saved_part',
    'single_author_review',
    'validate_global',
    'validate_group',
    'validate_review_part',
]
