"""Sharded source scope: parallel shard authors and independent shard reviewers feeding one definition and one ledger.

Each agent conversation holds only its own share of the pinned repository. The daemon merges shard
summaries into one ScopeDefinition and shard judgments into one review, so the decision protocol,
finding ledger, journal and acceptance gates are exactly those of the single-conversation path.
"""
from __future__ import annotations

import asyncio
import contextlib
import fnmatch
import hashlib
import time
from dataclasses import dataclass, field, replace
from functools import partial
from typing import TYPE_CHECKING, Any, Literal, NamedTuple, Unpack

from coordinare_service_inference.environment.findings import FindingLedger
from coordinare_service_inference.environment.inventory import InventoryEntry
from coordinare_service_inference.environment.models import MAX_SCOPE_CONTESTS
from coordinare_service_inference.environment.scope import (
    DECLARED_OPERATIONS_SCOPE,
    MAX_OPERATION_REFERENCES,
    MAX_SCOPE_CRITERIA,
    WHOLE_ENVIRONMENT_SCOPE,
    ConsolidationGroup,
    ConsolidationRecord,
    DeclaredOperation,
    OperationInventoryEnvelope,
    ScopeAssessmentEnvelope,
    ScopeAssessmentProposal,
    ScopeConsolidationEnvelope,
    ScopeCriterion,
    ScopeCriterionProposal,
    ScopeDefinition,
    ScopeExclusion,
    ShardSummary,
    ShardSummaryEnvelope,
    TriageVerdict,
    canonical,
    criterion_id,
    normalize_source_assessment,
    operation_id,
)
from coordinare_service_inference.environment.scope_revision import (
    ScopeRevisionEnvelope,
    apply_scope_revision,
)
from pydantic import ValidationError
from pydantic_core import PydanticCustomError

from coordinare.services.environment_admission import (
    CorrectionContext,
    _checked_inventory,
    _decode_reply,
    _validation_feedback,
    explain_rejection,
)
from coordinare.services.environment_agent import SourcePhase, run_source_phase
from coordinare.services.environment_agent_pool import ShardOverflowError, run_pool
from coordinare.services.environment_attempt import EnvironmentDiscoveryError
from coordinare.services.environment_discovery_prompts import (
    source_navigation,
    source_tool_guidance,
)
from coordinare.services.environment_evidence import (
    check_evidence_context,
    prepare_mandatory_evidence,
    source_evidence_refs,
)
from coordinare.services.environment_findings import (
    MAX_FINDINGS,
    RELEASE_CATEGORIES,
    FindingValidationError,
)
from coordinare.services.environment_inspection import SourceInspection
from coordinare.services.environment_obligations import REPAIR_CORRECTABLE
from coordinare.services.environment_response_schema import (
    constrain_scope_contests,
    constrain_source_criteria,
    final_response_schema,
    invoke_recorded,
    response_schema,
)
from coordinare.services.environment_review_memory import (
    carry_digest,
    loop_state,
    note_carried,
    reopen_refused,
)
from coordinare.services.environment_scope import (
    ACCEPTED_SCOPE_NOTE,
    GRANULARITY_GUIDANCE,
    PHASE_CONTRACT,
    REVIEW_INSTRUCTIONS,
    REVISION_INSTRUCTIONS,
    _criterion_citation_errors,
    _current_investigations,
    _decision_reference_errors,
    _fail,
    _reassessment_target_errors,
    _Request,
    _request_rule_errors,
    _ResponseReferenceError,
    _validate_responses,
    _validate_review,
    accepted_scope_review,
    conclude_review,
    discover_scope,
    preserve_scope,
    released_criteria,
    run_scope,
    scope_identity,
    scope_view,
    ungrounded_finding_errors,
    uninspected_sources_errors,
    unknown_applicability_errors,
)
from coordinare.services.environment_scope_contest import CONTEST_REVIEW_NOTE, contested
from coordinare.services.environment_scope_investigation import (
    ScopeInvestigationResponseError,
    investigate_scope_requests,
    investigation_evidence,
    validate_investigation_responses,
)
from coordinare.services.environment_scope_reopening import (
    correctable_criteria,
    criterion_amendments,
    current_source_conflicts,
    source_conflict_reopenings,
)
from coordinare.services.environment_scope_reuse import (
    REUSED_REVIEWER_INPUTS,
    adopt_reused_scope,
    require_authored_plan,
)
from coordinare.services.environment_shard_triage import (
    LISTING_OVERHEAD,
    TRIAGE_INSTRUCTIONS,
    TRIAGE_SIDES,
    entry_point_files,
    exclusions,
    listing_payload,
    listing_shards,
    merge_side,
    named_files,
    operation_files,
    unread_unsure,
    validate_triage,
)
from coordinare.services.environment_shards import (
    Shard,
    plan_shards,
    readable,
    shard_weight,
    share_bytes,
    spine_paths,
    split_by_bytes,
)
from coordinare.services.model_output_cap import REPETITION_FINISH

if TYPE_CHECKING:
    from collections.abc import Callable, Collection, Mapping, Sequence

    from coordinare_service_inference.environment.findings import FindingRecord, FindingResponse
    from coordinare_service_inference.environment.scope import ScopeContract
    from coordinare_service_inference.environment.scope_investigation import ScopeInspectionBinding
    from coordinare_service_inference.environment.scope_revision import ScopeRevision

    from coordinare.services.environment_attempt import AttemptBudget
    from coordinare.services.environment_discovery import ChatJson, DiscoveryLimits, Fetch
    from coordinare.services.environment_review_evidence import ReviewRequirements
    from coordinare.services.environment_scope import ScopeRunOptions

SHARD_SCHEMA_REPAIRS = 2
# Replies stopped for repetition per conversation, and fresh conversations after one is exhausted.
AGENT_REPETITION_STOPS = 2
AGENT_RESTARTS = 1
# Holds a native author is started again for, once, as a new session with its own allowances. nare-native-046: one scope
# shard author's first reply spent its invalid-evidence allowance and held the run with 6.6 hours left. Dettmore
# native-057: a check group author did the same, and only shard authors were started again. Every author is now; a
# second hold stands. A reviewer is not: its independence is one session's.
AUTHOR_RESTARTABLE = frozenset({'agent_evidence_call_limit'})
AUTHOR_RESTART = 'restart:'
SPINE_FRACTION = 4
MAX_FOLLOW_UP_ROUNDS = 2
MERGE_OWNER = 'merge'
MIN_SPLIT = 2
MAX_CRITERION_SOURCES = 32

_SHARD_CRITERION_RULES = (
    'Each criterion needs exact '
    'inspected source paths, description, applicability (required, not_applicable or unknown), cited rationale, '
    'observable usability and generic runtime_needs. Do not generate commands or choose a runtime implementation. '
    'Daemon assigns criterion IDs; do not supply them. When your files depend on files outside your shard, list their '
    'exact repository paths in cross_references; never guess paths. Put genuine open questions in questions. '
    'An empty criteria list is valid when your shard establishes no environment obligations. '
    'Return {"shard_summary":{"criteria":[...],"cross_references":[...],"questions":[...]}}. '
    + GRANULARITY_GUIDANCE
)
# A large-monorepo run: every shard agent was told to report what "your shard or the spine" establishes, so 32 shards each
# restated the root files' obligations (222 of 668 criteria cited only root files). The root files are now authored
# once, by their own agent, and are context only for every other shard.
SHARD_AUTHOR_INSTRUCTIONS = (
    'You author source-defined obligations for ONE shard of a repository too large for one conversation. '
    'Your shard is exactly the files in shard_files (paths and sizes); other agents handle the rest of the repository, '
    'and spine_evidence holds shared root-level files. shard_evidence already holds the content of every shard file: '
    'judge it directly, without reading it again. Report every obligation of the whole documented '
    'development/test environment that evidence in your shard establishes. spine_evidence is context for '
    'understanding your files: another agent authors what the root-level files establish on their own, so every '
    'criterion you report must cite at least one source that is not in spine_evidence. '
    + _SHARD_CRITERION_RULES
)
SPINE_SHARD_ID = 'spine'


def is_spine_shard(shard_id: str) -> bool:
    """The root-level files' own shard, or a part of it after an overflow split."""
    return shard_id == SPINE_SHARD_ID or shard_id.startswith(SPINE_SHARD_ID + '.')


SPINE_AUTHOR_INSTRUCTIONS = (
    'You author source-defined obligations from the shared root-level files of a repository too large for one '
    'conversation. Your files are exactly those in shard_files, whose content spine_evidence already holds: judge '
    'it directly, without reading it again. Other agents author what files in subdirectories establish and see your '
    'files only as context. Report every obligation of the whole documented development/test environment that the '
    'root-level files establish. '
    + _SHARD_CRITERION_RULES
)
INVENTORY_INSTRUCTIONS = (
    'You list the development and test operations ONE entry-point file of a repository declares: each CI job, each '
    'task-runner target, each setup, build or test command its documentation tells people to run. file_evidence '
    'holds the file (its content, or content_ref source pages to read through review_evidence); spine_evidence holds '
    'shared root-level files as context. For each operation give its name exactly as the file writes it, where it is '
    'declared (location), what it runs (runs), the repository files or directories it invokes or reads (references, '
    'exact paths only, never guessed, never outputs it creates; a referenced path the repository lacks is corrected), '
    'and a decision. in_scope means a developer or CI runs it to install, build, '
    'test or serve the project locally. excluded needs one reason: hardware_or_operating_system (needs hardware or '
    'an operating system other than a Linux container host), remote_service_or_secret (needs a remote service, '
    'account or secret), publish_or_deploy (publishes, releases or deploys), or scheduled_maintenance (housekeeping '
    'on a schedule, not a development or test operation), or contradicted_by_repository (the repository\'s own '
    'sources contradict the declaration: a script, target, command or file it names does not exist; read those '
    'sources and list them in contradicted_by). An in-scope operation has no reason. Give a short cited '
    'rationale for each decision. An empty list is valid when the file declares no operations. '
    'Return {"operation_inventory":{"operations":[{"name":...,"location":...,"runs":...,"decision":...,"reason":...,'
    '"rationale":...,"references":[...],"contradicted_by":[...]}]}} (contradicted_by only for that reason). '
)
DECLARED_AUTHOR_NOTE = (
    ' declared_operations lists what the repository\'s entry points declare a person or CI runs, each in_scope or '
    'excluded with a reason. Author the obligations the in_scope operations need (tools, dependency sets, services '
    'and the operations themselves with their observable results); author none for excluded operations. ')
DECLARED_REVIEW_NOTE = (
    ' Scope is the declared development and test operations: declared_operations lists every operation the '
    'repository\'s entry points declare, in_scope or excluded with a reason. Judge coverage operation by operation. '
    'An in_scope operation no criterion serves is a coverage finding (gap_kind missing_obligation) that names the '
    'operation and cites its entry-point file. An excluded operation whose reason does not hold is a coverage finding '
    'too; a contradicted_by_repository exclusion holds only when its contradicted_by files show the declaration '
    'cannot run as written. Do not ask for obligations of excluded operations. ')
SHARD_DECLARED_NOTE = (
    ' declared_operations is context: the merge reviewer judges coverage operation by operation. Judge your shard\'s '
    'criteria as usual, and ask for no obligations of excluded operations. ')
SPINE_ONLY_GUIDANCE = (
    'This criterion cites only shared root-level files from spine_evidence, which another agent authors. Cite at '
    'least one file of your own shard that establishes it, or remove it; keep your other criteria unchanged.')
CONSOLIDATION_THRESHOLD = 40
CONSOLIDATION_CHUNK = 25
EVIDENCE_FIRST_ERROR: dict[str, Any] = {
    'code': 'evidence_required', 'location': [],
    'guidance': 'Read the source files you will rely on with read_files before returning the envelope; a judgment '
                'must rest on evidence you hold.'}
# Canonical JSON sorts keys, and this one sorts first: every agent of a role sends a byte-identical prefix of its
# context message, which servers that cache prompt prefixes reuse across agents.
SHARED_CONTEXT = '_shared_context'
SHARED_CONTEXT_NOTE = (' Context shared by every agent in your role (for example spine_evidence, criterion_index and '
                       'scope_digest) is under _shared_context; the rest is yours alone. ')


# Dettmore e2e-59: the merge reviewer resolved the stale "Flow canvas bundle" row (F0001, F0002 its duplicate), but
# each shard reviewer sees only the findings it owns, so a shard citing the same files raised it again as F0003 and
# the scope spent another revision. A shard reviewer is shown what was already resolved about its files.
RESOLVED_ELSEWHERE = (' resolved_findings lists findings another reviewer already resolved that cite this shard\'s '
                      'files, each with its resolution. Do not raise one again unless you cite evidence its resolution '
                      'did not consider; a new finding repeating one is a duplicate. ')
MAX_RESOLVED_SHOWN = 16


def resolved_elsewhere(ledger: FindingLedger | None, owned: Collection[str], paths: Collection[str]) -> list[dict[str, Any]]:
    """Resolved findings this reviewer does not own that cite one of ``paths``, each with its latest resolution."""
    if ledger is None:
        return []
    latest = {decision.finding_id: decision for review in ledger.reviews for decision in review.decisions}
    cited = set(paths)
    return [{'id': record.id, 'issue': record.proposal.issue[:1024], 'sources': record.proposal.sources,
             'resolution': latest[record.id].rationale[:1024]}
            for record in ledger.records
            if record.id not in owned and record.id in latest and latest[record.id].status == 'resolved'
            and cited & set(record.proposal.sources)][:MAX_RESOLVED_SHOWN]


def compact_operations(operations: Mapping[str, Sequence[DeclaredOperation]]) -> list[dict[str, Any]]:
    """What an author needs of each declared operation: which file declares it, its name and the decision."""
    return [{'id': operation.id, 'source': operation.source, 'name': operation.name, 'decision': operation.decision,
             **({'reason': operation.reason} if operation.reason else {})}
            for items in operations.values() for operation in items]


def agent_context(shared: Mapping[str, Any], own: Mapping[str, Any]) -> str:
    return str(canonical({SHARED_CONTEXT: dict(shared), **own}).decode())


LISTING_ONLY_ERROR: dict[str, Any] = {'code': 'unsupported_envelope', 'location': [],
                                      'guidance': 'Source tools are unavailable to this agent; return only the requested envelope.'}
# Failures of the consolidation conversation itself; the scope then proceeds as authored.
CONSOLIDATION_SKIPPABLE = frozenset({'attempt_schema_limit', 'scope_phase_deadline', 'scope_phase_call_limit',
                                     'shard_context_limit'})
APPLICABILITY_RANK = {'required': 2, 'unknown': 1, 'not_applicable': 0}
CONSOLIDATION_INSTRUCTIONS = (
    'You consolidate a source-defined scope assembled from many per-shard authors, so it states environment '
    'obligations at the right level. You see criteria only, never file contents. Group criteria that describe the same '
    'environment obligation, or steps and internals of one documented operation, and give each group one criterion '
    'that states the obligation and its observable result. A group criterion cites exactly the union of its members\' '
    'sources and runtime_needs: cite at least one member source, and the daemon adds any member source or runtime need '
    'you leave out, so never retype long lists. Keep the strongest member applicability (required over unknown over '
    'not_applicable), and keep '
    'every member\'s substance; never drop an obligation to make the scope smaller. Leave distinct obligations out of '
    'any group. Groups need at least two member ids. Independent reviewers judge the result and can restore anything '
    'lost. Return {"scope_consolidation":{"groups":[{"member_ids":[...],"criterion":{...}}]}} with no other keys; '
    'return an empty groups list when nothing should be consolidated. '
)
SHARD_REVIEW_PREAMBLE = (
    'You independently review ONE shard of a repository too large for one conversation. shard_files lists every file '
    'in your shard and cited_files every file your criteria and findings cite: read from those lists first; use '
    'list_files to resolve references that are not listed or to look for omissions, not to browse. mandatory_evidence holds your '
    'shard\'s inspected files and the shared root-level files; root_directory navigates the whole repository so you can '
    'follow references, but read only what judging your shard requires: your reads are limited. scope_criteria are the '
    'current criteria citing your shard and criterion_index names every current criterion. Judge omissions, conflicts '
    'and applicability for obligations your shard establishes; other reviewers judge the rest. required_decision_ids '
    'are the retained findings assigned to you. '
)
MERGE_REVIEW_PREAMBLE = (
    'You independently review the repository-wide consistency of a scope assembled from per-shard work. '
    'cited_files lists every file your criteria and findings cite: read from it first; use list_files to resolve '
    'references that are not listed or to look for omissions, not to browse. consolidated lists criteria folded into '
    'one obligation with the descriptions they replaced: raise a missing_obligation finding if a fold lost one. '
    'exclusions lists areas left unread because two independent listing triages judged them unrelated to the '
    'environment, and unread_unsure lists areas nobody named as environment and nobody judged unrelated. If any '
    'could define environment obligations, raise an unread_source finding requesting the relevant files. '
    'criterion_index summarizes every current criterion. The evidence catalog includes a bounded selection of '
    'files referenced by in-scope operations. If a needed file is missing from the catalog, use read_file to '
    'inspect its repository path before reporting an evidence gap. Judge cross-shard omissions, conflicts and '
    'applicability that no single shard can see, reading any repository file you need. required_decision_ids are the '
    'retained findings assigned to you. '
)
SHARD_REVISION_PREAMBLE = (
    'You revise source-defined obligations for the open findings assigned to you (required_response_ids). '
    'scope_criteria are the criteria those findings concern; criterion_index names every current criterion. '
    'Other agents revise other findings. Respond to exactly your assigned finding IDs. '
)


@dataclass(frozen=True)
class ShardPlan:
    shards: tuple[Shard, ...]
    spine: tuple[str, ...]
    share: int
    owners: Mapping[str, str]

    def digest(self) -> str:
        return hashlib.sha256(canonical({'share': self.share, 'spine': list(self.spine),
            'shards': [[shard.id, list(shard.paths)] for shard in self.shards]})).hexdigest()


def build_plan(entries: Mapping[str, InventoryEntry], *, context_tokens: int, max_file_bytes: int,
               max_reads: int | None = None) -> ShardPlan:
    """Each shard fits half an agent's context and half its per-conversation reads (the rest is for navigation)."""
    share = share_bytes(context_tokens)
    spine = spine_paths(entries, limit_bytes=share // SPINE_FRACTION, max_file_bytes=max_file_bytes)
    max_files = max(1, max_reads // 2 - len(spine)) if max_reads is not None else None
    shards = plan_shards(entries, share=share, spine=spine, max_file_bytes=max_file_bytes, max_files=max_files)
    owners = {path: shard.id for shard in shards for path in shard.paths}
    return ShardPlan(tuple(shards), tuple(spine), share, owners)


def needs_sharding(entries: Mapping[str, InventoryEntry], *, context_tokens: int, max_file_bytes: int) -> bool:
    """One conversation suffices when every readable file fits one share."""
    total = sum(shard_weight(entry) for entry in entries.values() if readable(entry, max_file_bytes=max_file_bytes))
    return total > share_bytes(context_tokens)


def merge_summaries(summaries: Sequence[ShardSummary]) -> list[ScopeCriterionProposal]:
    """Deterministic union by criterion identity: exact duplicates collapse, distinct obligations never fold.

    Identity covers description, sources, applicability, usability and runtime needs, so no citation is lost and
    no applicability is downgraded; reviewers adjudicate near-duplicates as findings.
    """
    merged: dict[str, ScopeCriterionProposal] = {}
    for summary in summaries:
        for criterion in summary.criteria:
            merged.setdefault(criterion_id(criterion), criterion)
    if len(merged) > MAX_SCOPE_CRITERIA:
        _fail('scope_size_limit')  # Obligations are never dropped or folded to fit.
    return list(merged.values())


def route_cross_references(summaries: Sequence[ShardSummary], plan: ShardPlan, *, read: Collection[str],
                           assigned: set[str], generation: int) -> list[Shard]:
    """Unread referenced paths go once to follow-up work of their owning shard; a cycle cannot requeue."""
    groups: dict[str, list[str]] = {}
    for summary in summaries:
        for path in summary.cross_references:
            owner = plan.owners.get(path)
            if owner is None or path in read or path in assigned:
                continue
            assigned.add(path)
            groups.setdefault(owner, []).append(path)
    order = {shard.id: index for index, shard in enumerate(plan.shards)}
    return [Shard(id=f'{owner}.r{generation}', paths=tuple(sorted(paths)), readable_bytes=0, depth=0)
            for owner, paths in sorted(groups.items(), key=lambda item: order[item[0]])]


def criterion_owner(criterion: ScopeCriterion, plan: ShardPlan) -> str:
    for path in sorted(criterion.sources):
        if path in plan.owners:
            return plan.owners[path]
    return MERGE_OWNER


def finding_owner(record: FindingRecord, definition: ScopeDefinition, plan: ShardPlan) -> str:
    for path in sorted(record.proposal.sources):
        if path in plan.owners:
            return plan.owners[path]
    by_id = {criterion.id: criterion for criterion in definition.criteria}
    for identifier in record.proposal.affected_ids:
        if identifier in by_id and (owner := criterion_owner(by_id[identifier], plan)) != MERGE_OWNER:
            return owner
    return MERGE_OWNER


Envelope = Literal['shard_summary', 'scope_assessment', 'scope_revision', 'listing_triage', 'scope_consolidation',
                   'shard_checks', 'assessment', 'operation_inventory']
_CORRECTABLE = frozenset({'invalid_json_envelope', 'duplicate_json_key', 'unsupported_envelope',
                          'invalid_tool_arguments', 'scope_citations_invalid'})


class ReviewMaterial(NamedTuple):
    criteria: Sequence[ScopeCriterion]
    owned: Sequence[str]
    evidence: list[dict[str, str]]
    capacity: int
    paths: Sequence[str] = ()


class Assignment(NamedTuple):
    owner: str
    ids: Sequence[str]
    bindings: Sequence[ScopeInspectionBinding]


class RevisionBatch(NamedTuple):
    """Findings that share a writable target must stay together even on context overflow."""

    owner: str
    units: tuple[tuple[str, ...], ...]

    def split(self, _overflow: ShardOverflowError) -> list[RevisionBatch]:
        if len(self.units) < MIN_SPLIT:
            return [self]
        middle = len(self.units) // 2
        return [RevisionBatch(self.owner, self.units[:middle]), RevisionBatch(self.owner, self.units[middle:])]


def _linked_findings(targets: Mapping[str, set[str]]) -> list[tuple[str, ...]]:
    """Connect overlapping target sets transitively, preserving the ledger order."""
    components: dict[str, frozenset[str]] = {}
    by_target: dict[str, str] = {}
    for key, editable in targets.items():
        linked = {by_target[target] for target in editable if target in by_target}
        unit = frozenset({key}).union(*(components[other] for other in linked))
        for member in unit:
            components[member] = unit
        for target in editable:
            by_target[target] = key
    return [tuple(k for k in targets if k in unit) for unit in dict.fromkeys(components.values())]


@dataclass(frozen=True)
class AgentTask:
    envelope: Envelope
    validate: Callable[[dict[str, Any]], Any]
    decision_ids: Sequence[str] | None = None
    criterion_ids: Sequence[str] | None = None
    listing_only: bool = False  # Triage judges a listing; it never reads source.
    instance_id: str = ''
    # An author's identity across this attempt's passes; a later pass is not made to re-read what it already read.
    read_key: str | None = None
    review_requirements: ReviewRequirements | None = None
    # The scope exclusions an executable review part may contest; None when it may contest none.
    contest_ids: Sequence[str] | None = None

    def schema(self, *, final: bool) -> dict[str, Any]:
        """Source tools only until the agent holds evidence, as in the single-conversation path."""
        if not final:
            return response_schema('source_tool')
        schema = response_schema(self.envelope, review_decision_ids=self.decision_ids)
        if self.listing_only:
            # No tool alternatives: some providers merge every alternative's fields into one reply.
            return {'type': 'object', 'anyOf': [schema['anyOf'][-1]], '$defs': schema.get('$defs', {})}
        if self.envelope == 'scope_assessment' and self.criterion_ids is not None:
            constrain_source_criteria(schema, list(self.criterion_ids))
        if self.envelope == 'assessment' and self.contest_ids:
            constrain_scope_contests(schema, self.contest_ids, limit=MAX_SCOPE_CONTESTS)
        return schema


def _rejection_errors(exc: Exception, envelope: str) -> list[dict[str, Any]]:
    """Correctable rejections become feedback; anything else ends the attempt."""
    if isinstance(exc, ValidationError):
        return _validation_feedback(exc)
    if isinstance(exc, PydanticCustomError):
        return [{'location': [envelope], 'code': exc.type}]
    if isinstance(exc, (_ResponseReferenceError, ScopeInvestigationResponseError)):
        return list(exc.errors)
    if isinstance(exc, FindingValidationError):
        return [{'location': list(exc.location), 'code': exc.code, 'guidance': str(exc)}]
    if isinstance(exc, EnvironmentDiscoveryError) and exc.code in _CORRECTABLE:
        return [{'location': [], 'code': exc.code}]
    if isinstance(exc, EnvironmentDiscoveryError) and exc.code in REPAIR_CORRECTABLE:
        # A delta group author's out-of-closure edit; the guard's message names only safe ids.
        return [{'location': [], 'code': exc.code, 'guidance': str(exc)}]
    raise exc


@dataclass(frozen=True)
class AgentContext:
    budget: AttemptBudget
    limits: DiscoveryLimits
    chat: ChatJson


async def _author_restarted_once(inspection: SourceInspection, messages: list[dict[str, str]], phase: SourcePhase,
                                budget: AttemptBudget) -> Any:
    """A native phase; an author held on AUTHOR_RESTARTABLE starts once more from the same opening messages."""
    try:
        return await run_source_phase(inspection, messages, phase)
    except EnvironmentDiscoveryError as exc:
        if phase.role != 'author' or exc.code not in AUTHOR_RESTARTABLE or phase.instance_id.startswith(AUTHOR_RESTART):
            raise
    budget.validation_codes.append('author_restarted')
    return await run_source_phase(inspection, messages, replace(phase, instance_id=AUTHOR_RESTART + phase.instance_id))


async def run_agent(context: AgentContext, inspection: SourceInspection, messages: list[dict[str, str]],
                    task: AgentTask) -> Any:
    """One bounded agent conversation; its own correction allowance, the shared call and read budget."""
    budget, limits = context.budget, context.limits
    budget.shard_agents += 1
    if budget.agent_context is not None:
        ledger = budget.scope_findings or budget.finding_ledger
        if ledger is None:
            _fail('scope_source_identity')
        schema = final_response_schema(task.envelope, review_decision_ids=task.decision_ids)
        if task.envelope == 'scope_assessment' and task.criterion_ids is not None:
            constrain_source_criteria(schema, list(task.criterion_ids))
        if task.envelope == 'assessment' and task.contest_ids:
            constrain_scope_contests(schema, task.contest_ids, limit=MAX_SCOPE_CONTESTS)
        phase = SourcePhase(envelope=task.envelope, schema=schema,
            source_commit=ledger.source_commit, validate=task.validate,
            role='reviewer' if task.envelope in {'assessment', 'scope_assessment', 'listing_triage'} else 'author',
            listing_only=task.listing_only, shard_corrections=SHARD_SCHEMA_REPAIRS * (AGENT_RESTARTS + 1),
            instance_id=task.instance_id, rejection_errors=lambda exc: _rejection_errors(exc, task.envelope),
            read_key=task.read_key, review_requirements=task.review_requirements)
        try:
            return await _author_restarted_once(inspection, messages, phase, budget)
        except EnvironmentDiscoveryError as exc:
            if exc.code.endswith('_context_limit'):
                raise ShardOverflowError(None) from None
            raise
    # One system message for the whole conversation, so a server that caches prompt prefixes keeps reusing it.
    # The final schema already offers the source tools; answering before holding evidence is corrected instead.
    schema = task.schema(final=True)
    messages[0] = {'role': 'system', 'content': messages[0]['content'] +
        '\nReturn one complete envelope matching this schema: ' + canonical(schema).decode()}
    opening = [dict(message) for message in messages]
    try:
        async with asyncio.timeout_at(min(budget.deadline, time.monotonic() + limits.phase_timeout_seconds)):
            for restart in range(AGENT_RESTARTS + 1):
                if restart:
                    # A degraded conversation (v31: a verdict of "revise}" wrapped in noise) is not corrected further;
                    # the agent starts again from its opening messages, keeping the evidence it already read.
                    messages[:] = [dict(message) for message in opening]
                    budget.validation_codes.append('agent_restarted')
                with contextlib.suppress(_AgentExhaustedError):
                    return await _converse(context, inspection, messages, task, schema)
            message = 'shard agent exhausted its schema corrections'
            raise EnvironmentDiscoveryError(message, code='attempt_schema_limit')
    except TimeoutError:
        budget.check()
        _fail('scope_phase_deadline')


class _AgentExhaustedError(Exception):
    """One conversation used its corrections; the agent may start once more."""


async def _converse(context: AgentContext, inspection: SourceInspection, messages: list[dict[str, str]],
                    task: AgentTask, schema: dict[str, Any]) -> Any:
    """One conversation: schema corrections and repetition stops are each bounded separately.

    A correction that leaves fewer distinct errors than any earlier reply did is progress and is not charged;
    each uncharged correction needs a new low, so the free ones are bounded by the first reply's error count.
    """
    budget, limits = context.budget, context.limits
    corrections = repetitions = 0
    fewest: int | None = None
    seen: dict[tuple[str, str], dict[str, Any]] = {}
    decided: dict[str, dict[str, Any]] = {}
    for _ in range(limits.max_model_calls):
        raw = await _ask(context, inspection, messages, schema)
        # Read before any other await: the shared budget's last finish reason is still this call's.
        finish_reason = budget.last_finish_reason
        stopped = finish_reason == REPETITION_FINISH
        try:
            reply = _decode_reply(raw, inspection.name, limits)
            if 'tool' in reply and not task.listing_only:
                result = await _bounded_tool_result(inspection, reply)
                messages.extend([{'role': 'assistant', 'content': raw},
                                 {'role': 'user', 'content': canonical({'tool_result': result}).decode()}])
                continue
            # A listing-only agent judges what it was given; a tool request is corrected, never executed.
            errors = ([dict(LISTING_ONLY_ERROR)] if 'tool' in reply
                      else [dict(EVIDENCE_FIRST_ERROR)] if not task.listing_only and not inspection.inputs else [])
            if not errors and task.decision_ids is not None and _carry_decisions(reply, task, decided):
                budget.validation_codes.append('decision_carried')
            if not errors:
                return task.validate(reply)
        except (ValidationError, PydanticCustomError, FindingValidationError, EnvironmentDiscoveryError) as exc:
            errors = _rejection_errors(exc, task.envelope)
        current = {_error_key(error): error for error in errors}
        progress = fewest is not None and len(current) < fewest
        fewest = len(current) if fewest is None else min(fewest, len(current))
        # A reply the transport stopped for repetition is not a schema mistake: it has its own small allowance.
        if stopped and repetitions < AGENT_REPETITION_STOPS:
            repetitions += 1
        elif progress:
            budget.validation_codes.append('correction_progress')
        elif corrections >= SHARD_SCHEMA_REPAIRS:
            budget.validation_codes.extend(error['code'] for error in errors)
            raise _AgentExhaustedError
        else:
            corrections += 1
            budget.shard_schema_repairs += 1
        earlier = tuple(error for key, error in seen.items() if key not in current)
        seen.update(current)
        explain_rejection(messages, raw, errors, budget, context=CorrectionContext(
            task.envelope, finish_reason=finish_reason, earlier_errors=earlier))
    return _fail('scope_phase_call_limit')

def _carry_decisions(reply: dict[str, Any], task: AgentTask, decided: dict[str, dict[str, Any]]) -> bool:
    """Keep each decision a review has already given, per finding: a later reply that drops one, or its status,
    gets that decision back, and only what the correction names is redone. Returns whether any was carried.

    Dettmore e2e-52: correcting one decision's missing status, the reviewer dropped the status from others, 39 times in
    one generation (1, 5, 1, 7, 1, 6 errors), until the schema budget ran out before anything was installed.
    """
    payload = reply.get(task.envelope)
    if task.envelope != 'assessment' or not isinstance(payload, dict) or not isinstance(payload.get('decisions'), list):
        return False
    wanted = set(task.decision_ids or ())
    carried = False
    decisions: list[Any] = []
    for item in payload['decisions']:
        identifier = item.get('finding_id') if isinstance(item, dict) else None
        if isinstance(identifier, str) and 'status' not in item and identifier in decided:
            item, carried = dict(decided[identifier]), True
        decisions.append(item)
    present = {item.get('finding_id') for item in decisions if isinstance(item, dict)}
    for identifier in sorted(wanted - present):
        if identifier in decided:
            decisions.append(dict(decided[identifier]))
            carried = True
    payload['decisions'] = decisions
    for item in decisions:
        if isinstance(item, dict) and item.get('finding_id') in wanted and 'status' in item:
            decided[item['finding_id']] = dict(item)
    return carried


def _error_key(error: dict[str, Any]) -> tuple[str, str]:
    return str(error.get('code')), canonical(error.get('location', [])).decode()


async def _ask(context: AgentContext, inspection: SourceInspection, messages: list[dict[str, str]],
               schema: dict[str, Any]) -> str:
    """Charge one call; a conversation outgrowing its context returns its work to the pool for splitting."""
    budget, limits = context.budget, context.limits
    budget.reserve_call()
    await budget.flush()
    try:
        budget.context_bytes += check_evidence_context(messages, max_bytes=limits.max_review_context_bytes,
                                                       phase=inspection.name)
        return await invoke_recorded(budget, context.chat, messages, schema=schema,
            max_context_bytes=limits.max_review_context_bytes, context_phase=inspection.name)
    except EnvironmentDiscoveryError as exc:
        if exc.code.endswith('_context_limit'):
            raise ShardOverflowError(None) from None
        raise


def _restricted(entries: Mapping[str, InventoryEntry], paths: Collection[str]) -> dict[str, InventoryEntry]:
    return {path: entries[path] for path in sorted(paths) if path in entries}


COMPACT_DESCRIPTION_CHARS = 160


def _compact(criterion: ScopeCriterion) -> dict[str, Any]:
    """Index entry: enough to name a criterion; full text travels only to agents that judge or revise it."""
    return {'id': criterion.id, 'description': criterion.description[:COMPACT_DESCRIPTION_CHARS],
            'applicability': criterion.applicability}


def _fingerprints(criteria: Sequence[ScopeCriterion]) -> list[str]:
    """Complete criterion content, including rationale that criterion IDs omit."""
    return sorted(hashlib.sha256(canonical(c.model_dump(mode='json'))).hexdigest() for c in criteria)


@dataclass
class ShardedScope:
    """One attempt's sharded scope work over the shared budget."""

    request: _Request
    entries: Mapping[str, InventoryEntry]
    plan: ShardPlan
    concurrency: int
    spine_files: dict[str, str] = field(default_factory=dict)
    _work: ShardPlan | None = None
    _operations: dict[str, list[DeclaredOperation]] = field(default_factory=dict)

    @property
    def budget(self) -> AttemptBudget:
        return self.request.budget

    def view(self, paths: Collection[str] | None = None, *, name: str) -> SourceInspection:
        entries = self.entries if paths is None else _restricted(self.entries, {*paths, *self.plan.spine})
        inspection = SourceInspection(entries, self.request.fetch, self.request.limits, self.budget,
                                      retained_inputs=self.budget.scope_inputs)
        inspection.name = name
        return inspection

    async def load_spine(self) -> None:
        missing = [path for path in self.plan.spine if path not in self.spine_files]
        reader = self.view(name='scope_spine')
        for offset in range(0, len(missing), 8):
            for item in (await reader.read_files(missing[offset:offset + 8], verification=True))['files']:
                self.spine_files[item['path']] = item['content']

    def file_list(self, paths: Sequence[str]) -> list[dict[str, Any]]:
        """The shard's complete file list, so an agent reads directly instead of walking directories."""
        return [{'path': path, 'bytes': self.entries[path].size} for path in paths if path in self.entries]

    def admit_spine(self, inspection: SourceInspection) -> list[dict[str, str]]:
        return [inspection.admit_content(path, self.spine_files[path], fetched=False) for path in self.plan.spine]

    def _persist(self, **state: Any) -> None:
        saved = dict(self.budget.scope_shards or {})
        if saved.get('plan_digest') != self.plan.digest():
            saved = {'plan_digest': self.plan.digest()}
        saved.update(state)
        self.budget.scope_shards = saved

    def _split(self, shard: Shard, _overflow: ShardOverflowError) -> list[Shard]:
        return split_by_bytes(shard, self.entries)

    async def agent_phase(self, inspection: SourceInspection, messages: list[dict[str, str]], task: AgentTask) -> Any:
        return await run_agent(AgentContext(self.budget, self.request.limits, self.request.chat), inspection, messages, task)

    # ----- triage -----

    async def triage(self) -> list[dict[str, TriageVerdict]]:
        """Two independent listing-only triages over the same listing shards, persisted per listing shard."""
        listing = listing_shards(self.entries, share=self.plan.share, max_file_bytes=self.request.limits.max_file_bytes)
        saved = (self.budget.scope_shards or {}).get('triage', {})
        work = [(side, shard) for side in TRIAGE_SIDES for shard in listing
                if shard.id not in saved.get(side, {})]
        weights = {path: InventoryEntry(path, len(path) + LISTING_OVERHEAD, '100644') for shard in listing for path in shard.paths}

        def halves(item: tuple[str, Shard], _overflow: ShardOverflowError) -> list[tuple[str, Shard]]:
            side, shard = item
            return [(side, part) for part in split_by_bytes(shard, weights)]

        await run_pool(work, self.triage_listing, budget=self.budget, split=halves, concurrency=self.concurrency)
        return self.recorded_sides()

    def recorded_sides(self) -> list[dict[str, TriageVerdict]]:
        recorded = (self.budget.scope_shards or {}).get('triage', {})
        return [merge_side({path: TriageVerdict.model_validate(value) for path, value in verdicts.items()}
                           for _shard, verdicts in sorted(recorded.get(side, {}).items())) for side in TRIAGE_SIDES]

    def current_exclusions(self, inputs: Collection[str]) -> list[ScopeExclusion]:
        """Exclusions over what is still unread: a file read by reference or investigation is no longer excluded."""
        return self.unread_records(inputs)[0]

    def unread_records(self, inputs: Collection[str]) -> tuple[list[ScopeExclusion], list[ScopeExclusion]]:
        """What stayed unread: areas both triages judged unrelated, and the remaining unsure areas."""
        if not (self.budget.scope_shards or {}).get('triage'):
            return [], []
        sides = self.recorded_sides()
        unread = set(self.plan.owners) - set(inputs)
        excluded, records = exclusions(unread, spine=self.plan.spine, sides=sides)
        return records, unread_unsure(unread, read=set(inputs), excluded=excluded, sides=sides)

    def plan_work(self, sides: Sequence[Mapping[str, TriageVerdict]],
                  operations: Mapping[str, Sequence[DeclaredOperation]] | None = None) -> ShardPlan:
        """Shards over the named files only, so authoring and review scale with what defines the environment.

        With declared operations (issue 376 entry-point scope), only the entry points and what their in-scope
        operations reference are authored; other named files stay unread for reviewers.
        """
        named = named_files(self.plan.owners, spine=self.plan.spine, sides=sides)
        if operations:
            named = operation_files(named, entry_points=operations, spine=self.plan.spine)
        entries = {path: self.entries[path] for path in named if path in self.entries}
        max_files = max(1, self.request.limits.max_reads // 2 - len(self.plan.spine))
        shards = plan_shards(entries, share=self.plan.share, spine=self.plan.spine,
                             max_file_bytes=self.request.limits.max_file_bytes, max_files=max_files)
        self._work = ShardPlan(tuple(shards), self.plan.spine, self.plan.share,
                               {path: shard.id for shard in shards for path in shard.paths})
        return self._work

    @property
    def work(self) -> ShardPlan:
        """The authored plan, rebuilt from recorded triage after a restart; the full plan before triage."""
        if self._work is not None:
            return self._work
        if not (self.budget.scope_shards or {}).get('triage'):
            return self.plan
        return self.plan_work(self.recorded_sides(), self.plan_operations())

    def plan_operations(self) -> dict[str, list[DeclaredOperation]]:
        """The declared operations the plan was built from: recorded during authoring, then held by the definition."""
        recorded = self.recorded_operations()
        if recorded or self.budget.scope_definition is None:
            return recorded
        grouped: dict[str, list[DeclaredOperation]] = {}
        for operation in self.budget.scope_definition.operations:
            grouped.setdefault(operation.source, []).append(operation)
        return grouped

    async def triage_listing(self, item: tuple[str, Shard]) -> None:
        side, shard = item
        inspection = SourceInspection({}, self.request.fetch, self.request.limits, self.budget)
        inspection.name = 'scope_triage'
        messages = [{'role': 'system', 'content': TRIAGE_INSTRUCTIONS},
                    {'role': 'user', 'content': canonical(listing_payload(shard, self.entries)).decode()}]
        try:
            verdicts: dict[str, TriageVerdict] = await self.agent_phase(inspection, messages, AgentTask(
                'listing_triage', partial(validate_triage, shard=shard, entries=self.entries), listing_only=True,
                instance_id=f'{side}:{shard.id}'))
        except EnvironmentDiscoveryError as exc:
            if exc.code != 'attempt_schema_limit':
                raise
            # Triage only decides what may be skipped: an unusable triage names every listed file, so all are read.
            verdicts = {path: TriageVerdict(path=path, verdict='environment', rationale='triage reply unusable; read in full')
                        for path in shard.paths}
        triage = dict((self.budget.scope_shards or {}).get('triage', {}))
        side_record = dict(triage.get(side, {}))
        side_record[shard.id] = {path: verdict.model_dump(mode='json') for path, verdict in verdicts.items()}
        triage[side] = side_record
        self._persist(triage=triage)
        await self.budget.flush()

    # ----- declared operations (issue 376 entry-point scope) -----

    def requested_scope(self) -> str:
        return str(DECLARED_OPERATIONS_SCOPE if self._operations else WHOLE_ENVIRONMENT_SCOPE)

    def entry_points(self, sides: Sequence[Mapping[str, TriageVerdict]]) -> list[str]:
        return entry_point_files({*self.plan.owners, *self.plan.spine}, sides=sides)

    def recorded_operations(self) -> dict[str, list[DeclaredOperation]]:
        saved = (self.budget.scope_shards or {}).get('operations', {})
        return {path: [DeclaredOperation.model_validate(item) for item in items] for path, items in sorted(saved.items())}

    async def inventory(self, sides: Sequence[Mapping[str, TriageVerdict]]) -> dict[str, list[DeclaredOperation]]:
        """Each entry-point file's declared operations, one agent per file, persisted per file."""
        saved = (self.budget.scope_shards or {}).get('operations', {})
        work = [path for path in self.entry_points(sides) if path not in saved]

        def whole(path: str, _overflow: ShardOverflowError) -> list[str]:
            return [path]  # One file cannot be divided; an overflow ends the attempt as shard_context_limit.

        await run_pool(work, self.inventory_file, budget=self.budget, split=whole, concurrency=self.concurrency)
        return self.recorded_operations()

    def _known_reference(self, path: str) -> str | None:
        cleaned = path.strip().removeprefix('./').rstrip('/')
        if not cleaned:
            return None
        if cleaned in self.entries or any(entry.startswith(cleaned + '/') for entry in self.entries):
            return cleaned
        return None

    def _validate_inventory(self, data: dict[str, Any], *, path: str, inspection: SourceInspection) -> list[DeclaredOperation]:
        proposal = OperationInventoryEnvelope.model_validate(data).operation_inventory
        operations: list[DeclaredOperation] = []
        errors: list[dict[str, Any]] = []
        seen: set[str] = set()
        for index, item in enumerate(proposal.operations):
            if item.contradicted_by and (not set(item.contradicted_by) <= inspection.inputs.keys()
                                         or set(item.contradicted_by) <= {path}):
                # dettmore-scope-002: a stale declaration is excluded only on sources the agent read, beyond the
                # declaring file itself (maintainer ruling 2026-12-03).
                errors.append({'code': 'operation_contradiction_unread',
                               'location': ['operation_inventory', 'operations', str(index), 'contradicted_by'],
                               'guidance': 'contradicted_by lists the repository files you read that contradict the '
                                           'declaration (for example the file that would define the named script or '
                                           'target), not only the declaring file. Read them with read_files first, or '
                                           'keep the operation in_scope.'})
                continue
            identifier = operation_id(path, item)
            if identifier in seen:
                errors.append({'code': 'operation_repeated', 'location': ['operation_inventory', 'operations', str(index)],
                               'guidance': 'Each operation appears once; two entries share a name and location. '
                                           'Merge them or give each its exact distinct location.'})
                continue
            seen.add(identifier)
            # dettmore-scope-003: an in-scope operation named a vendored file and a source directory the repository
            # does not have (a stale declaration); the unknown paths were dropped silently and reviewers raised the
            # operation until the scope revision limit. A file the operation invokes or reads must exist.
            missing = [reference for reference in item.references if not self._known_reference(reference)
                       and not any(fnmatch.fnmatchcase(entry, reference.strip().removeprefix('./')) for entry in self.entries)]
            if item.decision == 'in_scope' and missing:
                errors.append({'code': 'operation_reference_missing',
                               'location': ['operation_inventory', 'operations', str(index), 'references'],
                               'missing_paths': missing[:MAX_OPERATION_REFERENCES],
                               'guidance': 'These referenced paths do not exist in the repository. If the declaration '
                                           'names a file, script source or directory the repository lacks, it is stale: '
                                           'mark the operation excluded with reason contradicted_by_repository and list '
                                           'in contradicted_by the declaring file and the file you read that shows it '
                                           '(for example the one that would define the named script or target). If a '
                                           'path is only mistyped, correct it; if it is something the operation itself '
                                           'creates, remove it from references.'})
                continue
            references = sorted({known for reference in item.references if (known := self._known_reference(reference))})
            operations.append(DeclaredOperation(**item.model_dump(exclude={'references'}), references=references,
                                                id=identifier, source=path))
        if errors:
            raise _ResponseReferenceError(errors)
        return operations

    async def inventory_file(self, path: str) -> None:
        # The whole repository is readable: a contradiction is shown by reading the file the declaration names.
        inspection = self.view(None, name='scope_operation_inventory')
        spine = self.admit_spine(inspection)
        evidence: list[dict[str, str]] = []
        if path not in inspection.inputs:
            batch = await inspection.read_files([path], navigation=True, verification=True)
            evidence.extend(item for item in batch['files'] if 'error' not in item)
        else:
            evidence.extend(item for item in spine if item.get('path') == path)
        messages = [{'role': 'system', 'content': source_navigation(inspection.budget) + INVENTORY_INSTRUCTIONS
                     + source_tool_guidance(inspection.budget, PHASE_CONTRACT) + SHARED_CONTEXT_NOTE},
                    {'role': 'user', 'content': agent_context(
                        {'requested_scope': DECLARED_OPERATIONS_SCOPE,
                         'spine_evidence': source_evidence_refs(inspection, spine)},
                        {'entry_point': path, 'file_evidence': source_evidence_refs(inspection, evidence)})}]
        operations: list[DeclaredOperation] = await self.agent_phase(inspection, messages, AgentTask(
            'operation_inventory', partial(self._validate_inventory, path=path, inspection=inspection),
            instance_id=f'inventory:{path}'))
        saved = dict((self.budget.scope_shards or {}).get('operations', {}))
        saved[path] = [operation.model_dump(mode='json') for operation in operations]
        self._persist(operations=saved)
        await self.budget.flush()

    # ----- consolidation -----

    async def consolidate(self, criteria: list[ScopeCriterionProposal]) -> tuple[list[ScopeCriterionProposal],
                                                                                  list[ConsolidationRecord]]:
        """Fold over-fine criteria into environment obligations; an unusable consolidation leaves the scope as authored."""
        if len(criteria) <= CONSOLIDATION_THRESHOLD:
            return criteria, []
        chunks: list[tuple[ScopeCriterionProposal, ...]] = [()]
        for criterion in criteria:
            size = sum(len(canonical(item.model_dump(mode='json'))) for item in chunks[-1]) + len(canonical(criterion.model_dump(mode='json')))
            # Bounded by count as well as bytes: a reply restates each group, so it must stay within any model's output cap.
            if chunks[-1] and (size > self.plan.share // 2 or len(chunks[-1]) >= CONSOLIDATION_CHUNK):
                chunks.append(())
            chunks[-1] = (*chunks[-1], criterion)

        def halves(chunk: tuple[ScopeCriterionProposal, ...], _overflow: ShardOverflowError) -> list[tuple[ScopeCriterionProposal, ...]]:
            return [chunk] if len(chunk) < MIN_SPLIT else [chunk[:len(chunk) // 2], chunk[len(chunk) // 2:]]

        try:
            results = await run_pool(chunks, self.consolidate_chunk, budget=self.budget, split=halves,
                                     concurrency=self.concurrency)
        except EnvironmentDiscoveryError as exc:
            if exc.code not in CONSOLIDATION_SKIPPABLE:
                raise
            return criteria, []
        groups = [group for chunk_groups in results for group in chunk_groups]
        return apply_consolidation(criteria, groups)

    async def consolidate_chunk(self, chunk: tuple[ScopeCriterionProposal, ...]) -> list[ConsolidationGroup]:
        inspection = SourceInspection({}, self.request.fetch, self.request.limits, self.budget)
        inspection.name = 'scope_consolidation'
        messages = [{'role': 'system', 'content': CONSOLIDATION_INSTRUCTIONS + GRANULARITY_GUIDANCE},
                    {'role': 'user', 'content': canonical({'criteria': [{'id': criterion_id(c), **c.model_dump(mode='json')}
                                                                        for c in chunk]}).decode()}]
        try:
            groups: list[ConsolidationGroup] = await self.agent_phase(inspection, messages, AgentTask(
                'scope_consolidation', partial(validate_consolidation, criteria=chunk), listing_only=True))
        except EnvironmentDiscoveryError as exc:
            if exc.code not in CONSOLIDATION_SKIPPABLE:
                raise  # The attempt's own budget or deadline, which ends any phase.
            return []  # Consolidation can only shrink a scope, never block it.
        return groups

    # ----- authoring -----

    async def author_shard(self, shard: Shard) -> ShardSummary:
        inspection = self.view(shard.paths, name='scope_shard_author')
        spine = self.admit_spine(inspection)
        instructions = SPINE_AUTHOR_INSTRUCTIONS if is_spine_shard(shard.id) else SHARD_AUTHOR_INSTRUCTIONS
        if self._operations:
            instructions += DECLARED_AUTHOR_NOTE
        if inspection.budget is not None and inspection.budget.agent_context is not None:
            instructions = instructions.replace(
                'shard_evidence already holds the content of every shard file: judge it directly, without reading it again.',
                'shard_evidence indexes every shard file; read its content_ref source pages through review_evidence.',
            ).replace('whose content spine_evidence already holds: judge it directly, without reading it again.',
                      'which spine_evidence indexes; read their content_ref source pages through review_evidence.')
        # Every named file is read by the daemon for the author: none can be skipped, and no call is spent reading it.
        # Daemon-selected, so counted with verification rather than against the model's read cap or allowance.
        evidence: list[dict[str, str]] = []
        unread = [path for path in shard.paths if path not in inspection.inputs]
        for offset in range(0, len(unread), 8):
            batch = await inspection.read_files(unread[offset:offset + 8], navigation=True, verification=True)
            evidence.extend(item for item in batch['files'] if 'error' not in item)
        messages = [{'role': 'system', 'content': source_navigation(inspection.budget) + instructions
                     + source_tool_guidance(inspection.budget, PHASE_CONTRACT)
                     + SHARED_CONTEXT_NOTE},
                    {'role': 'user', 'content': agent_context(
                        {'requested_scope': self.requested_scope(),
                         'phase_contract': {'subject': 'source_obligations',
                                            'runtime_evidence': 'required_after_scope_acceptance',
                                            'readiness_authority': False},
                         'spine_evidence': source_evidence_refs(inspection, spine),
                         **({'declared_operations': compact_operations(self._operations)} if self._operations else {})},
                        # The root listing is this agent's view, so it is not shared.
                        {'root_directory': inspection.list_directory(),
                         'shard': {'id': shard.id, 'files': len(shard.paths)}, 'shard_files': self.file_list(shard.paths),
                         'shard_evidence': source_evidence_refs(inspection, evidence)})}]
        task = AgentTask('shard_summary', partial(self._validate_summary, inspection=inspection, shard=shard))
        summary: ShardSummary = await self.agent_phase(inspection, messages, task)
        completed = dict((self.budget.scope_shards or {}).get('summaries', {}))
        completed[shard.id] = summary.model_dump(mode='json')
        self._persist(summaries=completed)
        await self.budget.flush()
        return summary

    def _validate_summary(self, data: dict[str, Any], *, inspection: SourceInspection, shard: Shard) -> ShardSummary:
        proposal = ShardSummaryEnvelope.model_validate(data).shard_summary
        errors = []
        spine = set(self.plan.spine)
        for index, criterion in enumerate(proposal.criteria):
            location = ('shard_summary', 'criteria', str(index), 'sources')
            errors.extend(_criterion_citation_errors(criterion.sources, inspection.inputs, location,
                                                     budget=inspection.budget))
            if not is_spine_shard(shard.id) and criterion.sources and set(criterion.sources) <= spine:
                errors.append({'code': 'shard_criterion_spine_only', 'location': list(location),
                               'guidance': SPINE_ONLY_GUIDANCE})
        if errors:
            raise _ResponseReferenceError(errors)
        # Cross references are navigation hints: a path outside the pinned inventory is dropped, not corrected.
        known = [path for path in proposal.cross_references if path in self.entries]
        return ShardSummary(**proposal.model_dump(exclude={'cross_references'}), cross_references=known,
                            shard_id=shard.id, inputs=dict(inspection.inputs))

    async def author_round(self) -> ScopeDefinition:
        budget = self.budget
        await self.load_spine()
        saved = (budget.scope_shards or {}) if (budget.scope_shards or {}).get('plan_digest') == self.plan.digest() else {}
        done = {key: ShardSummary.model_validate(value) for key, value in saved.get('summaries', {}).items()}
        sides = await self.triage()
        # Entry points found: scope is the declared operations (issue 376 entry-point scope design).
        self._operations = await self.inventory(sides) if self.entry_points(sides) else {}
        authored = list(self.plan_work(sides, self._operations).shards)
        if self.plan.spine:
            # The root-level files' own obligations, authored once (see SHARD_AUTHOR_INSTRUCTIONS).
            authored.insert(0, Shard(id=SPINE_SHARD_ID, paths=self.plan.spine, readable_bytes=0, depth=0))
        self._persist(authored=sorted(shard.id for shard in authored))
        unfinished = [shard for shard in authored if shard.id not in done]
        summaries = [*done.values(), *await run_pool(unfinished, self.author_shard, budget=budget,
                                                      split=self._split, concurrency=self.concurrency)]
        assigned: set[str] = set(saved.get('assigned', []))
        generation = int(saved.get('generation', 0))
        # Each path is routed once, so following references always terminates. A large-monorepo run followed references
        # for three rounds (100 shards) and ran out its attempt; what is left after the bound stays unread, listed
        # to reviewers, who may require it read.
        while generation < MAX_FOLLOW_UP_ROUNDS:
            read = {path for summary in summaries for path in summary.inputs}
            routed = set(assigned)
            follow = [shard for shard in route_cross_references(summaries, self.plan, read=read, assigned=routed,
                                                                generation=generation + 1) if shard.id not in done]
            if not follow:
                break
            summaries.extend(await run_pool(follow, self.author_shard, budget=budget, split=self._split,
                                            concurrency=self.concurrency))
            generation += 1
            assigned = routed
            self._persist(assigned=sorted(assigned), generation=generation)
            await budget.flush()
        summaries.sort(key=lambda summary: summary.shard_id)
        criteria = merge_summaries(summaries)
        if not criteria:
            _fail('scope_no_obligations')
        criteria, consolidated = await self.consolidate(criteria)
        inputs = {path: budget.scope_inputs[path] for summary in summaries for path in summary.inputs}
        # A file read through a reference is no longer excluded, whatever triage said.
        try:
            excluded_areas, unsure_areas = self.unread_records(inputs)
            declared = [operation for items in self._operations.values() for operation in items]
            definition = ScopeDefinition(source_commit=self.request.commit, inventory_digest=self.view(name='scope').inventory_digest,
                inputs=inputs, criteria=[ScopeCriterion(**c.model_dump(), id=criterion_id(c)) for c in criteria],
                exclusions=excluded_areas, unread_unsure=unsure_areas, consolidated=consolidated,
                operations=declared,
                requested_scope=DECLARED_OPERATIONS_SCOPE if self._operations else WHOLE_ENVIRONMENT_SCOPE)
        except ValidationError:
            _fail('scope_size_limit')  # Never trimmed to fit: the definition, criteria and exclusions stay whole.
        budget.scope_definition = definition
        budget.scope_responses = []
        self._persist(summaries={}, assigned=[], generation=0)
        budget.scope_phase = 'review'
        budget.scope_revision_base_digest = None
        await budget.flush()
        return definition

    # ----- review -----

    def _owned(self, definition: ScopeDefinition, ledger: FindingLedger) -> dict[str, list[str]]:
        owned: dict[str, list[str]] = {}
        for record in ledger.records:
            owned.setdefault(finding_owner(record, definition, self.work), []).append(record.id)
        return owned

    def _review_messages(self, inspection: SourceInspection, *, preamble: str, definition: ScopeDefinition,
                         material: ReviewMaterial) -> list[dict[str, str]]:
        criteria, owned, evidence, capacity, _paths = material
        ledger = self.budget.scope_findings
        bindings = [binding for binding in _current_investigations(self.budget) if binding.finding_id in owned]
        records = [record.model_dump(mode='json') for record in ledger.records if record.id in owned] if ledger else []
        responses = [response for response in self.budget.scope_responses if response.get('finding_id') in owned]
        released = [c.id for c in criteria if c.id in self.budget.release_requests]
        cited = sorted({path for c in criteria for path in c.sources}
                       | {path for record in records for path in record['proposal']['sources']})
        resolved = resolved_elsewhere(ledger, owned, {*cited, *material.paths})
        focus = accepted_scope_review(self.budget, definition)
        # The merge reviewer judges scope operation by operation, so a contested exclusion is its to rule on.
        contests = contested(definition, self.budget) if preamble == MERGE_REVIEW_PREAMBLE else []
        return [{'role': 'system', 'content': source_navigation(inspection.budget)
                 + source_tool_guidance(inspection.budget, preamble) + REVIEW_INSTRUCTIONS
                 + source_tool_guidance(inspection.budget, PHASE_CONTRACT)
                 + SHARED_CONTEXT_NOTE + (RESOLVED_ELSEWHERE if resolved else '') + (ACCEPTED_SCOPE_NOTE if focus else '')
                 + ((DECLARED_REVIEW_NOTE if preamble == MERGE_REVIEW_PREAMBLE else SHARD_DECLARED_NOTE)
                    if definition.operations else '') + (CONTEST_REVIEW_NOTE if contests else '')},
                {'role': 'user', 'content': agent_context(
                    {'requested_scope': definition.requested_scope,
                     **({'declared_operations': [operation.model_dump(mode='json') for operation in definition.operations]}
                        if definition.operations else {}),
                     'phase_contract': {'subject': 'source_obligations', 'runtime_evidence': 'required_after_scope_acceptance',
                                        'readiness_authority': False},
                     'scope_digest': definition.digest(),
                     'criterion_index': [_compact(c) for c in definition.criteria]}, {
                    'root_directory': inspection.list_directory(), 'shard_files': self.file_list(material.paths),
                    'scope_criteria': [c.model_dump(mode='json') for c in criteria],
                    'mandatory_evidence': source_evidence_refs(inspection, evidence), 'assigned_findings': records,
                    'cited_files': cited,
                    **({'resolved_findings': resolved} if resolved else {}),
                    **({'accepted_scope_review': focus} if focus else {}),
                    'required_decision_ids': list(owned), 'finding_responses': responses, 'findings_capacity': capacity,
                    'release_requests': released,
                    **({'exclusion_contests': contests} if contests else {}),
                    **({'exclusions': [item.model_dump(mode='json') for item in definition.exclusions],
                        'unread_unsure': [item.model_dump(mode='json') for item in definition.unread_unsure],
                        'consolidated': [item.model_dump(mode='json') for item in definition.consolidated]}
                       if preamble == MERGE_REVIEW_PREAMBLE else {}),
                    'investigation_evidence': source_evidence_refs(inspection, investigation_evidence(inspection=inspection,
                        bindings=bindings, results=self.budget.scope_investigation_results)),
                    'review_resolution': {'unread_available_source': 'inspect', 'actionable_findings': 'revise',
                                          'unable_to_judge': 'indeterminate'}})}]

    def _validate_part(self, data: dict[str, Any], *, inspection: SourceInspection, definition: ScopeDefinition,
                       material: ReviewMaterial) -> tuple[ScopeAssessmentProposal, dict[str, str]]:
        owned = material.owned
        assessment = ScopeAssessmentEnvelope.model_validate(normalize_source_assessment(data)).scope_assessment
        if len(assessment.findings) > material.capacity:
            raise _ResponseReferenceError([{'code': 'review_findings_limit', 'location': ['scope_assessment', 'findings'],
                'findings_capacity': material.capacity,
                'guidance': 'Report at most findings_capacity new findings; adjudicate retained findings in decisions. '
                            'If more blocking objections remain, return indeterminate rather than omitting them.'}])
        decided = [decision.finding_id for decision in assessment.decisions]
        if len(decided) != len(set(decided)) or set(decided) != set(owned):
            raise _ResponseReferenceError([{'code': 'review_findings_invalid', 'location': ['scope_assessment', 'decisions'],
                'required_decision_ids': list(owned),
                'guidance': 'Supply exactly one decision for every required_decision_ids entry and no others.'}])
        errors = [*unknown_applicability_errors(assessment, material.criteria),
                  *uninspected_sources_errors(assessment.sources, inspection.inputs, budget=inspection.budget)]
        for field_name in ('findings', 'decisions'):
            for index, item in enumerate(getattr(assessment, field_name)):
                errors.extend(uninspected_sources_errors(item.sources, inspection.inputs,
                    location=('scope_assessment', field_name, str(index), 'sources'), budget=inspection.budget))
        errors.extend(_decision_reference_errors(assessment, definition=definition))
        errors.extend(_request_rule_errors(assessment, reviewer=self.view(name='scope_review')))
        errors.extend(ungrounded_finding_errors(assessment, budget=self.budget, definition=definition,
                                                inputs=inspection.inputs))
        gaps = any(decision.disposition == 'source_gap' for decision in assessment.decisions)
        if (assessment.verdict == 'accept' and (assessment.findings or gaps)) or (
                assessment.verdict == 'revise' and not assessment.findings and not gaps):
            errors.append({'code': 'review_findings_invalid', 'location': ['scope_assessment', 'verdict'],
                'guidance': 'accept requires no new findings and no source_gap decisions; revise requires at least one.'})
        if errors:
            raise _ResponseReferenceError(errors)
        return assessment, dict(inspection.inputs)

    async def _review_evidence(self, inspection: SourceInspection, definition: ScopeDefinition, *,
                               paths: Collection[str], owned: Sequence[str]) -> list[dict[str, str]]:
        """Reviewers read their own evidence: their shard's inputs, the spine and their findings' investigations."""
        wanted = set(paths) | set(self.plan.spine)
        wanted.update(binding.request.path for binding in _current_investigations(self.budget)
                      if binding.finding_id in owned and binding.request.operation == 'read_file')
        expected = {path: digest for path, digest in self.budget.scope_inputs.items()
                    if path in wanted}
        expected.update({path: digest for path, digest in definition.inputs.items() if path in paths})
        return await prepare_mandatory_evidence(inspection, dict(sorted(expected.items())), phase='scope_review')

    async def review_shard(self, shard: Shard, *, definition: ScopeDefinition,
                           material: ReviewMaterial) -> tuple[ScopeAssessmentProposal, dict[str, str]]:
        inspection = self.view(name='scope_shard_review')
        evidence = await self._review_evidence(inspection, definition, paths=shard.paths, owned=material.owned)
        criteria = [c for c in definition.criteria if any(self.work.owners.get(path) == shard.id for path in c.sources)]
        material = material._replace(criteria=criteria, evidence=evidence, paths=shard.paths)
        messages = self._review_messages(inspection, preamble=SHARD_REVIEW_PREAMBLE, definition=definition, material=material)
        return await self._judge(inspection, messages, definition=definition, material=material)

    def _merge_references(self, definition: ScopeDefinition) -> list[str]:
        """Pair shared lockfiles with small scripts and configuration that determine an operation's behavior.

        Only supplement the merge review with pinned inputs. Leave room for navigation and keep each
        shard's independent review of the complete files.
        """
        paths = {path for op in definition.operations if op.decision == 'in_scope' for path in op.references
                 if path in definition.inputs and path not in self.plan.spine}
        limits = self.request.limits
        candidates = [self.entries[path] for path in paths if path in self.entries
                      and readable(self.entries[path], max_file_bytes=limits.max_file_bytes)]
        remaining = self.plan.share // SPINE_FRACTION
        count = limits.max_reads // 2 - len(self.plan.spine)
        selected: list[str] = []
        for entry in sorted(candidates, key=lambda item: (shard_weight(item), item.path)):
            remaining -= shard_weight(entry)
            if remaining < 0 or len(selected) >= count:
                break
            selected.append(entry.path)
        return selected

    async def review_merge(self, *, definition: ScopeDefinition,
                           material: ReviewMaterial) -> tuple[ScopeAssessmentProposal, dict[str, str]]:
        """Repository-wide consistency, and full judgment of criteria no shard owns (root-level obligations)."""
        inspection = self.view(name='scope_merge_review')
        evidence = await self._review_evidence(inspection, definition, paths=self._merge_references(definition),
                                               owned=material.owned)
        criteria = [c for c in definition.criteria if criterion_owner(c, self.work) == MERGE_OWNER]
        material = material._replace(criteria=criteria, evidence=evidence)
        messages = self._review_messages(inspection, preamble=MERGE_REVIEW_PREAMBLE, definition=definition, material=material)
        return await self._judge(inspection, messages, definition=definition, material=material)

    async def _judge(self, inspection: SourceInspection, messages: list[dict[str, str]], *, definition: ScopeDefinition,
                     material: ReviewMaterial) -> tuple[ScopeAssessmentProposal, dict[str, str]]:
        part: tuple[ScopeAssessmentProposal, dict[str, str]] = await self.agent_phase(inspection, messages, AgentTask(
            'scope_assessment', partial(self._validate_part, inspection=inspection, definition=definition, material=material),
            decision_ids=list(material.owned), criterion_ids=[c.id for c in definition.criteria]))
        return part

    def _review_targets(self, definition: ScopeDefinition, owned: Mapping[str, list[str]],
                        carried: Mapping[str, str]) -> list[Shard]:
        """Shards owning a retained finding, changed criteria or an input no reviewer has read; others carry forward."""
        reviewed = (self.budget.scope_shards or {}).get('reviewed_criteria', {})
        authored = set((self.budget.scope_shards or {}).get('authored', []))
        # Construction and repair can retain evidence after the definition was authored.
        inputs = {**definition.inputs, **self.budget.scope_inputs}
        unread = {self.work.owners.get(path) for path, digest in inputs.items() if carried.get(path) != digest}
        # A release request is judged by the reviewer of the shard that owns the criterion.
        requested = {criterion_owner(c, self.work) for c in definition.criteria if c.id in self.budget.release_requests}
        targets = []
        for shard in self.work.shards:
            current = _fingerprints([c for c in definition.criteria if criterion_owner(c, self.work) == shard.id])
            first = shard.id in authored and shard.id not in reviewed
            if first or shard.id in owned or shard.id in unread or shard.id in requested or reviewed.get(shard.id, []) != current:
                targets.append(shard)
        return targets

    def _carryable(self, definition: ScopeDefinition, ledger: FindingLedger) -> dict[str, dict[str, Any]]:
        """The last review's resolved decisions whose findings' cited criteria are unchanged, by finding id."""
        record = self.budget.scope_assessment
        if record is None or not ledger.reviews or record.review_sequence != len(ledger.reviews):
            return {}
        state = loop_state(self.budget, 'scope', scope_identity(self.budget, definition))
        view = scope_view(definition)
        decisions = {decision.finding_id: decision.model_dump(mode='json') for decision in record.assessment.decisions}
        return {finding_id: decision for finding_id, decision in decisions.items()
                if decision.get('disposition') != 'source_gap' and reopen_refused(state, ledger, finding_id, view)}

    def _carry_decisions(self, data: dict[str, Any], definition: ScopeDefinition, ledger: FindingLedger, *,
                         owned: Mapping[str, list[str]],
                         carryable: Mapping[str, dict[str, Any]]) -> tuple[dict[str, Any], set[str]]:
        """The round's assessment with the carried shards' resolved decisions, and the sources those decisions cite;
        each carried shard is recorded."""
        carried = {owner: ids for owner, ids in owned.items() if ids and set(ids) <= carryable.keys()}
        sources: set[str] = set()
        if not carried:
            return data, sources
        state = loop_state(self.budget, 'scope', scope_identity(self.budget, definition))
        assessment = data['scope_assessment']
        decisions = {item['finding_id']: item for item in assessment['decisions']}
        for owner, ids in sorted(carried.items()):
            for finding_id in ids:
                decision = carryable[finding_id]
                decisions.setdefault(finding_id, decision)
                sources.update(decision.get('sources', []))
            note_carried(self.budget, 'scope', owner, carry_digest(state['identity'], {
                'owner': owner, 'findings': {finding_id: state['resolved'][finding_id]['digest'] for finding_id in ids}}))
        order = {record.id: index for index, record in enumerate(ledger.records)}
        ordered = sorted(decisions.values(), key=lambda item: order.get(item['finding_id'], 0))
        return {**data, 'scope_assessment': {**assessment, 'decisions': ordered}}, sources

    async def review_round(self, definition: ScopeDefinition) -> ScopeContract | None:
        budget = self.budget
        ledger = budget.scope_findings
        if ledger is None:
            _fail('scope_source_identity')
        await self.load_spine()
        owned = self._owned(definition, ledger)
        # Maintainer ruling 2026-12-04: a shard whose findings are all resolved, with the criteria each was decided on
        # unchanged, is not reviewed again for them; their resolved decisions are carried (and recorded as carried).
        carryable = self._carryable(definition, ledger)
        pending = {owner: ids for owner, ids in owned.items()
                   if owner == MERGE_OWNER or not set(ids) <= carryable.keys()}
        # Earlier independent reads stand for unchanged shards: the pinned bytes are identical. A reused contract
        # brings its accepting reviewer's reads (environment_scope_reuse); a read stands only for the digest it saw,
        # and shard ids carry a hash of their paths, so progress from another shard plan matches no shard here.
        previous = (budget.scope_assessment.reviewer_inputs if budget.scope_assessment is not None
                    else dict((budget.scope_shards or {}).get(REUSED_REVIEWER_INPUTS) or {}))
        targets = self._review_targets(definition, pending, previous)
        # Inputs no authored shard owns (files read through references) get their own reviewers, never one merge reviewer.
        inputs = {**definition.inputs, **budget.scope_inputs}
        unowned = {path: self.entries[path] for path in inputs
                   if path not in self.work.owners and path not in self.plan.spine and path in self.entries}
        referenced = [Shard(id=f'{shard.id}.x', paths=shard.paths, readable_bytes=shard.readable_bytes, depth=shard.depth)
                      for shard in plan_shards(unowned, share=self.plan.share, spine=(), max_file_bytes=self.request.limits.max_file_bytes,
                                               max_files=max(1, self.request.limits.max_reads // 2 - len(self.plan.spine)))
                      if any(previous.get(path) != inputs[path] for path in shard.paths)]
        targets = [*targets, *referenced]
        target_paths = {path for shard in targets for path in shard.paths}
        carried = {path: digest for path, digest in previous.items() if path not in target_paths}
        work: list[Shard | None] = [*targets, None]
        # Each part's share of the ledger's remaining capacity, so the combined round always fits.
        capacities = finding_capacities(MAX_FINDINGS - len(ledger.records), len(work))
        slots = {MERGE_OWNER if target is None else target.id: capacity for target, capacity in zip(work, capacities, strict=True)}

        async def review(target: Shard | None) -> tuple[str, ScopeAssessmentProposal, dict[str, str]]:
            owner = MERGE_OWNER if target is None else target.id
            material = ReviewMaterial([], owned.get(owner, []), [], slots[owner])
            if target is None:
                assessment, inputs = await self.review_merge(definition=definition, material=material)
            else:
                assessment, inputs = await self.review_shard(target, definition=definition, material=material)
            return owner, assessment, inputs

        def unsplittable(item: Shard | None, overflow: ShardOverflowError) -> list[Shard | None]:
            return [item]  # A review covers its whole share; overflow holds.

        parts = await run_pool(work, review, budget=budget, split=unsplittable, concurrency=self.concurrency)
        data = combine_round(parts, ledger=ledger)
        reviewer = self.view(name='scope_review')
        reviewer.inputs.update(carried)
        data, carried_sources = self._carry_decisions(data, definition, ledger, owned={
            owner: ids for owner, ids in owned.items()
            if owner != MERGE_OWNER and owner not in {target.id for target in targets}}, carryable=carryable)
        reviewer.inputs.update({path: previous[path] for path in carried_sources if path in previous})
        for _owner, _assessment, inputs in parts:
            reviewer.inputs.update(inputs)
        try:
            assessment, updated, record = _validate_review(data, reviewer=reviewer, definition=definition,
                                                           ledger=ledger, commit=self.request.commit)
        except (ValidationError, FindingValidationError, _ResponseReferenceError, PydanticCustomError):
            _fail('scope_shard_review_invalid')
        reviewed = dict((budget.scope_shards or {}).get('reviewed_criteria', {}))
        for shard in targets:
            reviewed[shard.id] = _fingerprints([c for c in definition.criteria if criterion_owner(c, self.work) == shard.id])
        self._persist(reviewed_criteria=reviewed)
        return await conclude_review(budget, (assessment, updated, record), definition=definition, reviewer=reviewer)

    # ----- revision -----

    def revision_criteria(self, records: Sequence[FindingRecord], base: ScopeDefinition) -> list[ScopeCriterion]:
        """Include the editable side of typed conflicts, even when only the frozen side was named."""
        named = {identifier for record in records for identifier in record.proposal.affected_ids}
        conflicts = current_source_conflicts(self.budget, base, finding_ids=[record.id for record in records])
        named.update(identifier for conflict in conflicts.values() for identifier in conflict.affected_ids)
        paths = {path for conflict in conflicts.values() for path in conflict.sources}
        return [criterion for criterion in base.criteria if criterion.id in named
                or (criterion.applicability != 'required' and paths.intersection(criterion.sources))]

    def revision_batches(self, base: ScopeDefinition, ledger: FindingLedger) -> list[RevisionBatch]:
        open_ids = set(ledger.open_ids())
        editable = released_criteria(ledger, finding_ids=open_ids) | correctable_criteria(self.budget, base)
        owners = {c.id: criterion_owner(c, self.work) for c in base.criteria
                  if c.applicability != 'required' or c.id in editable}
        records = {r.id: r for r in ledger.records if r.id in open_ids}
        targets = {key: {c.id for c in self.revision_criteria([record], base) if c.id in owners}
                   for key, record in records.items()}
        groups: dict[str, list[tuple[str, ...]]] = {}
        for unit in _linked_findings(targets):
            authors = {finding_owner(records[key], base, self.work) for key in unit}
            authors.update(owners[target] for key in unit for target in targets[key])
            owner = next(iter(authors)) if len(authors) == 1 else MERGE_OWNER
            groups.setdefault(owner, []).append(unit)
        order = [shard.id for shard in self.work.shards] + [MERGE_OWNER]
        return [RevisionBatch(owner, tuple(groups[owner])) for owner in order if owner in groups]

    async def revise_group(self, item: RevisionBatch, *, base: ScopeDefinition,
                           investigator: SourceInspection) -> tuple[ScopeRevision, list[FindingResponse]]:
        owner = item.owner
        budget = self.budget
        ledger = budget.scope_findings
        if ledger is None:
            _fail('scope_source_identity')
        assigned = {key for unit in item.units for key in unit}
        records = [record for record in ledger.records if record.id in assigned]
        ids = [record.id for record in records]
        inspection = self.view(name='scope_revision')
        spine = self.admit_spine(inspection)
        bindings = [binding for binding in _current_investigations(budget) if binding.finding_id in ids]
        for binding in bindings:
            path = binding.request.path
            if binding.request.operation == 'read_file' and path in investigator.source_files:
                inspection.admit_content(path, investigator.source_files[path], fetched=False)
        conflicts = current_source_conflicts(budget, base, finding_ids=ids)
        concerned = self.revision_criteria(records, base)
        releases = released_criteria(ledger, finding_ids=ids)
        needed = {path for record in records for path in record.proposal.sources}
        needed.update(path for conflict in conflicts.values() for path in conflict.sources)
        needed.update(path for criterion in concerned for path in criterion.sources)
        expected = {path: budget.scope_inputs[path] for path in sorted(needed)
                    if path in budget.scope_inputs and path not in inspection.inputs}
        evidence = await prepare_mandatory_evidence(inspection, expected, phase='scope_revision')
        messages = [{'role': 'system', 'content': source_navigation(inspection.budget) + SHARD_REVISION_PREAMBLE + REVISION_INSTRUCTIONS
                     + source_tool_guidance(inspection.budget, PHASE_CONTRACT) + SHARED_CONTEXT_NOTE},
                    {'role': 'user', 'content': agent_context(
                        {'requested_scope': base.requested_scope,
                         **({'declared_operations': [operation.model_dump(mode='json') for operation in base.operations]}
                            if base.operations else {}),
                         'inventory_digest': inspection.inventory_digest,
                         'scope_base_digest': base.digest(), 'criterion_index': [_compact(c) for c in base.criteria],
                         'spine_evidence': source_evidence_refs(inspection, spine)}, {'root_directory': inspection.list_directory(),
                        'scope_criteria': [c.model_dump(mode='json') for c in concerned],
                        'releasable_criterion_ids': sorted(c.id for c in concerned if c.applicability == 'required' and c.id in releases),
                        'reopened_criterion_ids': sorted(source_conflict_reopenings(budget, base, finding_ids=ids)),
                        'amendable_criterion_ids': sorted(criterion_amendments(budget, base, finding_ids=ids)),
                        'current_source_conflicts': {identifier: conflict.model_dump(mode='json')
                                                     for identifier, conflict in conflicts.items()},
                        'mandatory_evidence': source_evidence_refs(inspection, evidence),
                        'assigned_findings': [r.model_dump(mode='json') for r in records],
                        'required_response_ids': list(ids),
                        'investigation_evidence': source_evidence_refs(inspection, investigation_evidence(inspection=inspection,
                            bindings=bindings, results=budget.scope_investigation_results))})}]
        result: tuple[ScopeRevision, list[FindingResponse]] = await self.agent_phase(inspection, messages, AgentTask(
            'scope_revision', partial(self._validate_group, inspection=inspection, base=base,
                                      assignment=Assignment(owner, ids, bindings))))
        return result

    def _validate_group(self, data: dict[str, Any], *, inspection: SourceInspection, base: ScopeDefinition,
                        assignment: Assignment) -> tuple[ScopeRevision, list[FindingResponse]]:
        owner, ids, bindings = assignment
        envelope = ScopeRevisionEnvelope.model_validate(data)
        revision = envelope.scope_revision
        if len(base.criteria) + len(revision.add) > MAX_SCOPE_CRITERIA:
            _fail('scope_size_limit')  # Obligations are never dropped or folded to fit.
        errors = self._operation_errors(revision, inspection=inspection, base=base, owner=owner)
        if errors:
            raise _ResponseReferenceError(errors)
        reopenings = source_conflict_reopenings(self.budget, base, finding_ids=ids)
        amendments = criterion_amendments(self.budget, base, finding_ids=ids)
        releases = released_criteria(self.budget.scope_findings, finding_ids=ids)
        try:
            definition = apply_scope_revision(base, revision, inspected_inputs=dict(self.budget.scope_inputs),
                                              releasable=releases, reassessable=reopenings, amendable=amendments)
        except PydanticCustomError as exc:
            if exc.type == 'scope_revision_target' and (target_errors := _reassessment_target_errors(
                    base, revision, reassessable=reopenings, releasable=releases, amendable=amendments)):
                raise _ResponseReferenceError(target_errors) from None
            raise
        errors.extend(_release_not_applied(revision, base=base, definition=definition, ledger=self.budget.scope_findings,
                                           finding_ids=ids))
        responses = envelope.finding_responses
        answered = [response.finding_id for response in responses]
        if len(answered) != len(set(answered)) or set(answered) != set(ids):
            errors.append({'code': 'scope_response_ids_invalid', 'location': ['finding_responses'],
                'required_finding_ids': list(ids),
                'guidance': 'Respond exactly once to every required_response_ids entry and to no other finding. '
                            'Keep the proposed scope_revision operations while correcting responses.'})
        current = {criterion.id for criterion in definition.criteria}
        for index, response in enumerate(responses):
            errors.extend(uninspected_sources_errors(response.sources, inspection.inputs,
                                                     location=('finding_responses', str(index), 'sources'),
                                                     code='scope_response_ids_invalid', budget=inspection.budget))
            if not set(response.affected_ids) <= current:
                errors.append({'code': 'scope_response_ids_invalid', 'location': ['finding_responses', str(index), 'affected_ids'],
                               'guidance': 'Keep the valid scope_revision. Use "affected_ids":[] for new or reassessed '
                                           'criteria. Remove replaced IDs from the response, keeping them in reassess.'})
        if errors:
            raise _ResponseReferenceError(errors)
        validate_investigation_responses(bindings=bindings, results=self.budget.scope_investigation_results,
                                         responses=responses, inputs=inspection.inputs)
        return revision, list(responses)

    def _operation_errors(self, revision: ScopeRevision, *, inspection: SourceInspection, base: ScopeDefinition,
                          owner: str) -> list[dict[str, Any]]:
        """Citations from this agent's reads; reassessment only of criteria its assignment owns."""
        errors: list[dict[str, Any]] = []
        if revision.base_digest != base.digest():
            errors.append({'code': 'scope_revision_base', 'location': ['scope_revision', 'base_digest'],
                           'guidance': 'Use the exact scope_base_digest.'})
        for index, criterion in enumerate(revision.add):
            errors.extend(_criterion_citation_errors(criterion.sources, inspection.inputs,
                                                     ('scope_revision', 'add', str(index), 'sources'), budget=inspection.budget))
        by_id = {criterion.id: criterion for criterion in base.criteria}
        for index, change in enumerate(revision.reassess):
            errors.extend(_criterion_citation_errors(change.criterion.sources, inspection.inputs,
                                                     ('scope_revision', 'reassess', str(index), 'criterion', 'sources'),
                                                     budget=inspection.budget))
            target = by_id.get(change.criterion_id)
            if owner != MERGE_OWNER and target is not None and criterion_owner(target, self.work) != owner:
                errors.append({'code': 'scope_revision_target', 'location': ['scope_revision', 'reassess', str(index), 'criterion_id'],
                    'guidance': 'Reassess only criteria in scope_criteria owned by your assigned findings; add a criterion instead.'})
        return errors

    async def revision_round(self, base: ScopeDefinition) -> ScopeDefinition:
        budget = self.budget
        ledger = budget.scope_findings
        if ledger is None or base.digest() != budget.scope_revision_base_digest:
            _fail('scope_source_identity')
        await self.load_spine()
        # Investigation is daemon work over every requested file, not a conversation's read allowance.
        investigator = self.view(name='scope_revision')
        investigator.limits = replace(investigator.limits, max_reads=max(investigator.limits.max_reads,
                                      len(_current_investigations(budget)) + 1))
        completed = {result.binding_id for result in budget.scope_investigation_results}
        await investigate_scope_requests(investigator, [binding for binding in _current_investigations(budget)
                                                        if binding.id not in completed])
        for binding in _current_investigations(budget):
            path = binding.request.path
            if binding.request.operation == 'read_file' and path in budget.scope_inputs and path not in investigator.source_files:
                await investigator.read_files([path])
        if budget.scope_phase == 'investigation':
            budget.scope_phase = 'revision'
            await budget.flush()
        reopenings, amendments = source_conflict_reopenings(budget, base), criterion_amendments(budget, base)
        work = self.revision_batches(base, ledger)
        results = await run_pool(work, partial(self.revise_group, base=base, investigator=investigator),
                                 budget=budget, split=RevisionBatch.split, concurrency=self.concurrency)
        definition, responses = combine_revisions(base, results, inputs=budget.scope_inputs, grants=RevisionGrants(
            releasable=released_criteria(budget.scope_findings), reassessable=reopenings, amendable=amendments))
        if definition.consolidated:
            # A folded criterion replaced by a revision no longer has a consolidation record.
            live = {criterion.id for criterion in definition.criteria}
            definition = ScopeDefinition.model_validate({**definition.model_dump(mode='json'), 'consolidated': [
                record.model_dump(mode='json') for record in definition.consolidated if record.criterion_id in live]})
        if definition.exclusions or definition.unread_unsure:
            excluded_areas, unsure_areas = self.unread_records(definition.inputs)
            definition = ScopeDefinition.model_validate({**definition.model_dump(mode='json'),
                'exclusions': [item.model_dump(mode='json') for item in excluded_areas],
                'unread_unsure': [item.model_dump(mode='json') for item in unsure_areas]})
        preserve_scope(base, definition, released=released_criteria(budget.scope_findings) | reopenings | amendments)
        try:
            budget.scope_responses = _validate_responses(responses, ledger=ledger, inputs=dict(budget.scope_inputs),
                                                         definition=definition)
        except _ResponseReferenceError:
            _fail('scope_revision_conflict')
        budget.scope_definition = definition
        budget.scope_phase = 'review'
        budget.scope_revision_base_digest = None
        await budget.flush()
        return definition


def _release_not_applied(revision: ScopeRevision, *, base: ScopeDefinition, definition: ScopeDefinition,
                         ledger: FindingLedger | None, finding_ids: Collection[str]) -> list[dict[str, Any]]:
    """dettmore-scope-003: asked eight times to release a required criterion that needs network on every run, the
    reviser added seven not_applicable copies of it instead and left the required one in place, so every review raised
    it again until the scope revision limit. Adding a non-required criterion beside a release finding's still-required
    target is that mistake; the correction names the in-place reassessment instead.

    Beside means citing one of the target's sources. dettmore-scope-008: the reviser kept the target required, as the
    guidance allows, and added not_applicable criteria for a coverage finding about unrelated CI jobs; every reply was
    refused for those additions until the schema allowance ran out."""
    if ledger is None:
        return []
    added = [criterion for criterion in revision.add if criterion.applicability != 'required']
    if not added:
        return []
    still = {criterion.id for criterion in definition.criteria if criterion.applicability == 'required'}
    required = {criterion.id: criterion for criterion in base.criteria if criterion.applicability == 'required'}
    candidates = {identifier for record in ledger.records if record.id in finding_ids
                  and record.proposal.category in RELEASE_CATEGORIES
                  for identifier in record.proposal.affected_ids if identifier in required and identifier in still}
    targets = sorted(identifier for identifier in candidates
                     if any(set(criterion.sources) & set(required[identifier].sources) for criterion in added))
    if not targets:
        return []
    return [{'code': 'scope_release_not_applied', 'location': ['scope_revision', 'add'], 'criterion_ids': targets,
             'guidance': 'A release finding names these required criteria, and this revision adds a not_applicable '
                         'criterion citing their sources beside them. To release one, reassess it in place: add an '
                         'entry to scope_revision.reassess with its criterion_id and the same criterion with '
                         'applicability not_applicable and the cited reason. To keep part of it required, release it '
                         'that way and add a new required criterion for the part that runs offline. Do not add a new '
                         'not_applicable criterion beside it; the required one would stay. If you keep it required '
                         'instead, add nothing for it and explain why in your finding response.'}]


def finding_capacities(remaining: int, parts: int) -> list[int]:
    """Split the ledger's remaining capacity exactly; earlier parts take the remainder."""
    base, extra = divmod(max(0, remaining), parts)
    return [base + (index < extra) for index in range(parts)]


async def _bounded_tool_result(inspection: SourceInspection, reply: dict[str, Any]) -> dict[str, Any]:
    """A conversation whose read allowance is spent is told so and must conclude; the attempt continues."""
    requested = reply.get('paths') if reply.get('tool') == 'read_files' else [reply.get('path')] if reply.get('tool') == 'read_file' else []
    if isinstance(requested, list) and inspection.reads + len(requested) > inspection.limits.max_reads:
        return {'errors': [{'code': 'read_allowance_exhausted', 'remaining_reads': inspection.limits.max_reads - inspection.reads}],
                'guidance': 'This conversation has no read allowance left for that request. Conclude from the evidence you '
                            'hold; report unread relevant files as findings or open questions rather than guessing.'}
    return await inspection.tool_result(reply)


def settle_consolidation_unions(data: Any, *, criteria: Sequence[ScopeCriterionProposal]) -> Any:
    """Place the member union the daemon already computes. A group criterion that omits sources or runtime_needs, or
    names only some of its members' values, gets exactly the union. A value outside the union is left in place, so it is
    still rejected. Groups with unknown or repeated members are left for the member check."""
    by_id = {criterion_id(criterion): criterion for criterion in criteria}
    groups = data.get('scope_consolidation', {}).get('groups') if isinstance(data, dict) else None
    if not isinstance(groups, list):
        return data
    settled = []
    for group in groups:
        member_ids = group.get('member_ids') if isinstance(group, dict) else None
        criterion = group.get('criterion') if isinstance(group, dict) else None
        if (not isinstance(member_ids, list) or not isinstance(criterion, dict)
                or len(set(map(str, member_ids))) != len(member_ids) or any(member not in by_id for member in member_ids)):
            settled.append(group)
            continue
        members = [by_id[member] for member in member_ids]
        criterion = dict(criterion)
        for key in ('sources', 'runtime_needs'):
            union = sorted({value for member in members for value in getattr(member, key)})
            given = criterion.get(key) or []
            # nare-native-042: each consolidation spent a correction copying the members' runtime needs word for word
            # after rewording one. The union is the daemon's to state: a group's runtime_needs are always exactly its
            # members'. A source outside the union is still refused, since a citation must name a file read.
            if (isinstance(given, list) and all(isinstance(value, str) for value in given)
                    and (key == 'runtime_needs' or set(given) <= set(union)) and len(union) <= MAX_CRITERION_SOURCES):
                criterion[key] = union
        settled.append({**group, 'criterion': criterion})
    return {**data, 'scope_consolidation': {**data['scope_consolidation'], 'groups': settled}}


def validate_consolidation(data: dict[str, Any], *, criteria: Sequence[ScopeCriterionProposal]) -> list[ConsolidationGroup]:
    """Groups keep every member citation and the strongest applicability; each criterion joins at most one group."""
    by_id = {criterion_id(criterion): criterion for criterion in criteria}
    data = settle_consolidation_unions(data, criteria=criteria)
    groups = ScopeConsolidationEnvelope.model_validate(data).scope_consolidation.groups
    errors: list[dict[str, Any]] = []
    seen: set[str] = set()
    for index, group in enumerate(groups):
        location = ['scope_consolidation', 'groups', str(index)]
        unknown = [member for member in group.member_ids if member not in by_id]
        repeated = [member for member in group.member_ids if member in seen]
        seen.update(group.member_ids)
        if unknown or repeated or len(set(group.member_ids)) != len(group.member_ids):
            errors.append({'code': 'consolidation_members_invalid', 'location': [*location, 'member_ids'],
                           'guidance': 'Use listed criterion ids, each in at most one group and once per group.'})
            continue
        members = [by_id[member] for member in group.member_ids]
        union = sorted({path for member in members for path in member.sources})
        if len(union) > MAX_CRITERION_SOURCES:
            errors.append({'code': 'consolidation_group_too_large', 'location': [*location, 'member_ids'],
                           'guidance': f'A group may cite at most {MAX_CRITERION_SOURCES} sources; split it into smaller groups.'})
        elif sorted(group.criterion.sources) != union:
            errors.append({'code': 'consolidation_sources_invalid', 'location': [*location, 'criterion', 'sources'],
                           'required_sources': union,
                           'unexpected_sources': sorted(set(group.criterion.sources) - set(union)),
                           'guidance': 'Cite exactly the union of the members\' sources: remove each unexpected '
                                       'source, or return [] and the daemon fills in the union.'})
        needs = sorted({need for member in members for need in member.runtime_needs})
        if len(needs) > MAX_CRITERION_SOURCES:
            errors.append({'code': 'consolidation_group_too_large', 'location': [*location, 'criterion', 'runtime_needs'],
                           'guidance': 'The members need too many runtime needs for one criterion; split the group.'})
        elif sorted(group.criterion.runtime_needs) != needs:
            errors.append({'code': 'consolidation_runtime_needs_invalid', 'location': [*location, 'criterion', 'runtime_needs'],
                           'required_runtime_needs': needs,
                           # nare-native-041: eleven rejections never named the stray value, a need copied from a
                           # criterion outside the group, and the model kept it every time.
                           'unexpected_runtime_needs': sorted(set(group.criterion.runtime_needs) - set(needs)),
                           'guidance': 'A group criterion\'s runtime_needs are exactly its members\' runtime_needs, '
                                       'as written: remove each unexpected need (it belongs to no member), or return '
                                       '[] and the daemon fills in the union.'})
        strongest = max((member.applicability for member in members), key=APPLICABILITY_RANK.__getitem__)
        if group.criterion.applicability != strongest:
            errors.append({'code': 'consolidation_applicability_invalid', 'location': [*location, 'criterion', 'applicability'],
                           'guidance': f'Keep the strongest member applicability: {strongest}.'})
    if errors:
        raise _ResponseReferenceError(errors)
    return list(groups)


def apply_consolidation(criteria: Sequence[ScopeCriterionProposal], groups: Sequence[ConsolidationGroup],
                        ) -> tuple[list[ScopeCriterionProposal], list[ConsolidationRecord]]:
    """Each group replaces its members where the first member stood; ungrouped criteria are kept unchanged."""
    group_of = {member: index for index, group in enumerate(groups) for member in group.member_ids}
    result: dict[str, ScopeCriterionProposal] = {}
    members: dict[str, list[str]] = {}
    described: dict[str, list[str]] = {}
    for criterion in criteria:
        index = group_of.get(criterion_id(criterion))
        if index is None:
            result.setdefault(criterion_id(criterion), criterion)
            continue
        group = groups[index]
        replacement = criterion_id(group.criterion)
        result.setdefault(replacement, group.criterion)
        # Identical folded criteria (for example from two chunks) share one record listing every member.
        known = members.setdefault(replacement, [])
        if criterion_id(criterion) not in known:
            known.append(criterion_id(criterion))
            described.setdefault(replacement, []).append(criterion.description)
    records = [ConsolidationRecord(criterion_id=key, member_ids=value, member_descriptions=described[key])
               for key, value in members.items()]
    return list(result.values()), records


@dataclass(frozen=True)
class RevisionGrants:
    """The existing criteria a revision round may release, reassess or amend."""

    releasable: Collection[str] = ()
    reassessable: Collection[str] = ()
    amendable: Collection[str] = ()


NO_GRANTS = RevisionGrants()


def combine_revisions(base: ScopeDefinition, results: Sequence[tuple[ScopeRevision, list[FindingResponse]]], *,
                      inputs: Mapping[str, str],
                      grants: RevisionGrants = NO_GRANTS) -> tuple[ScopeDefinition, list[FindingResponse]]:
    """Apply every group's revision in order. Identical additions collapse; a response naming a criterion another
    group reassessed follows it to its replacement. Genuinely conflicting reassessments hold."""
    definition, responses, replaced = base, [], {}
    for revision, answered in results:
        current = {criterion.id for criterion in definition.criteria}
        additions = [criterion for criterion in revision.add if criterion_id(criterion) not in current]
        # An identical reassessment already applied by another group is the same change, not a conflict.
        reassess = [item for item in revision.reassess
                    if not (item.criterion_id in replaced and criterion_id(item.criterion) in current)]
        if len(definition.criteria) + len(additions) > MAX_SCOPE_CRITERIA:
            _fail('scope_size_limit')  # Obligations are never dropped or folded to fit.
        change = revision.model_copy(update={'base_digest': definition.digest(), 'add': additions, 'reassess': reassess})
        try:
            definition = apply_scope_revision(definition, change, inspected_inputs=dict(inputs),
                                              releasable=grants.releasable, reassessable=grants.reassessable,
                                              amendable=grants.amendable)
        except (PydanticCustomError, ValidationError):
            _fail('scope_revision_conflict')
        replaced.update({item.criterion_id: criterion_id(item.criterion) for item in revision.reassess})
        responses.extend(answered)
    final = [response.model_copy(update={'affected_ids': [replaced.get(identifier, identifier)
                                                          for identifier in response.affected_ids]})
             for response in responses]
    return definition, final


def combine_round(parts: Sequence[tuple[str, ScopeAssessmentProposal, Mapping[str, str]]], *,
                  ledger: FindingLedger) -> dict[str, Any]:
    """One review sequence from every part: accept only when every part accepts; merge-level decisions win."""
    verdicts = [assessment.verdict for _owner, assessment, _inputs in parts]
    verdict = 'indeterminate' if 'indeterminate' in verdicts else 'accept' if set(verdicts) == {'accept'} else 'revise'
    decisions: dict[str, Any] = {}
    findings: list[dict[str, Any]] = []
    sources: set[str] = set()
    for owner, assessment, _inputs in sorted(parts, key=lambda part: part[0] == MERGE_OWNER):
        findings.extend(item.model_dump(mode='json') for item in assessment.findings)
        sources.update(assessment.sources)
        for decision in assessment.decisions:
            if owner == MERGE_OWNER or decision.finding_id not in decisions:
                decisions[decision.finding_id] = decision.model_dump(mode='json')
    order = {record.id: index for index, record in enumerate(ledger.records)}
    summary = 'Sharded independent review: ' + '; '.join(f'{owner} {assessment.verdict}'
                                                          for owner, assessment, _inputs in parts)
    rationale = summary.encode()[:2000].decode(errors='ignore')
    return {'scope_assessment': {'verdict': verdict, 'rationale': rationale, 'sources': sorted(sources),
        'findings': findings, 'decisions': [decisions[key] for key in sorted(decisions, key=lambda key: order.get(key, 0))]}}


def _sharded(request: _Request) -> bool:
    limits, entries = request.limits, request.entries
    return bool(entries and limits.shard_context_tokens and request.budget.scope_contract is None and needs_sharding(
        entries, context_tokens=limits.shard_context_tokens, max_file_bytes=limits.max_file_bytes))


async def discover_source_scope(*, paths: Sequence[str], fetch: Fetch, chat: ChatJson, commit: str,
                                **options: Unpack[ScopeRunOptions]) -> ScopeContract:
    """One conversation when the repository fits one share; otherwise the same protocol divided into shards."""
    request = _Request(paths, fetch, chat, commit, options['limits'], options['budget'], entries=options.get('entries'))
    if adopt_reused_scope(request.budget, commit=commit, paths=paths):
        limits = request.limits
        planned = (build_plan(request.entries, context_tokens=limits.shard_context_tokens,
                              max_file_bytes=limits.max_file_bytes, max_reads=limits.max_reads).digest()
                   if request.entries and limits.shard_context_tokens and _sharded(request) else None)
        require_authored_plan(request.budget, planned)
    if not _sharded(request):
        return await discover_scope(paths=paths, fetch=fetch, chat=chat, commit=commit, **options)
    _checked_inventory(paths, request.limits)
    return await run_scope(request, discover_sharded_scope)


async def discover_sharded_scope(request: _Request) -> ScopeContract:
    """The single-conversation loop's states and verdict handling, with each phase divided into shards."""
    budget, limits, entries = request.budget, request.limits, request.entries
    if not entries or not limits.shard_context_tokens:
        _fail('scope_source_identity')
    plan = build_plan(entries, context_tokens=limits.shard_context_tokens, max_file_bytes=limits.max_file_bytes,
                      max_reads=limits.max_reads)
    saved = budget.scope_shards
    if saved is not None and saved.get('plan_digest') not in (None, plan.digest()):
        if budget.scope_reused_from is None or budget.scope_phase != 'review':
            _fail('scope_shard_identity')
        # A reused scope planned under other limits keeps its definition; only its shard progress is dropped.
        budget.scope_shards = None
    scope = ShardedScope(request, entries, plan, limits.agent_concurrency)
    if budget.scope_findings is None:
        budget.scope_findings = FindingLedger(source_commit=request.commit)
    elif budget.scope_findings.source_commit != request.commit:
        _fail('scope_source_identity')
    while True:
        if budget.scope_phase == 'initial':
            definition = await scope.author_round()
        elif budget.scope_phase in {'investigation', 'revision'}:
            if budget.scope_definition is None:
                _fail('scope_source_identity')
            definition = await scope.revision_round(budget.scope_definition)
        else:
            if budget.scope_definition is None:
                _fail('scope_source_identity')
            definition = budget.scope_definition
        contract = await scope.review_round(definition)
        if contract is not None:
            return contract


def shard_plan_summary(plan: ShardPlan) -> dict[str, Any]:
    return {'shards': len(plan.shards), 'spine': len(plan.spine), 'share': plan.share,
            'largest_shard_files': max((len(shard.paths) for shard in plan.shards), default=0)}


__all__ = [
    'RevisionGrants',
    'ShardPlan',
    'ShardedScope',
    'build_plan',
    'combine_revisions',
    'combine_round',
    'discover_sharded_scope',
    'discover_source_scope',
    'finding_owner',
    'merge_summaries',
    'needs_sharding',
    'route_cross_references',
    'shard_plan_summary',
]
