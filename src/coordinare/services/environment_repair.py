"""Durable finite bootstrap budgets and rejected executable repair evidence."""
from __future__ import annotations

import hashlib
import json
import math
import re
import time
import uuid
from collections import Counter
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal, NoReturn

from coordinare_service_inference.environment.evidence_safety import source_path
from coordinare_service_inference.environment.execution_source import ExecutionSourceIdentity
from coordinare_service_inference.environment.findings import (
    MAX_LEDGER_FINDINGS,
    Digest,
    FindingLedger,
    FindingResponse,
)
from coordinare_service_inference.environment.models import (
    EnvironmentManifest,
    ExecutionCapabilities,
    VerificationReport,
)
from coordinare_service_inference.environment.runner import (
    ACTIVATION_CONSEQUENCE,
    COMMAND_CUT_SHORT,
    COMMAND_TIMED_OUT,
    stopped_at_limit,
)
from coordinare_service_inference.environment.scope import (
    ScopeContract,
    ScopeDefinition,
    SourceAssessmentRecord,
    validate_source_assessment,
)
from coordinare_service_inference.environment.scope_investigation import (
    ScopeInspectionBinding,  # noqa: TC002 - pydantic resolves journal field types at runtime
    ScopeInspectionResult,  # noqa: TC002 - pydantic resolves journal field types at runtime
)
from pydantic import BaseModel, ConfigDict, Field, NonNegativeInt, ValidationError, model_validator

from coordinare.lib.redaction import redact_command_text, redact_state_value
from coordinare.services.agent_runtime.checkpoint import (
    CheckpointReference,  # noqa: TC001 - pydantic journal field
)
from coordinare.services.environment_acceptance import (
    accepted_environment,
    execution_report,
    failed_installer_report,
    saved_execution_accepted,
)
from coordinare.services.environment_attempt import (
    EVIDENCE_PROTOCOL,
    HOLD_CODES,
    MAX_ATTEMPT_SECONDS,
    MAX_PROBE_BATCHES,
    MAX_SHARDED_ATTEMPT_SECONDS,
    PROBE_BATCH_CEILING,
    REPAIR_COUNTERS,
    REPAIR_LIMITS,
    REVIEWER_SCHEMA_REPAIRS,
    SCHEMA_BACKSTOP_FACTOR,
    AttemptBudget,
    EnvironmentDiscoveryError,
)
from coordinare.services.environment_failure_class import (
    environment_failures,
    failed_commands,
    python_import_paths,
    timed_out_checks,
)
from coordinare.services.environment_narrow_repair import MAX_REPAIR_ROUNDS
from coordinare.services.environment_obligations import (
    MAX_REJECTED_EXECUTIONS,
    executed_manifests,
    fixed_commands,
    passed_command_ids,
    preserve_execution_obligations,
    preserve_obligations,
    retirable_check_ids,
    validate_retirements,
)
from coordinare.services.environment_probes import (
    ProbeAbandonment,
    ProbePlan,
    ProbeReport,
    bind_probe_report,
)
from coordinare.services.environment_repair_triage import (
    PROVENANCE,
    RepairTriage,
    install_only_failure,
    part_of,
    triage_failure,
)
from coordinare.services.environment_repair_trial import MAX_TRIALS_PER_REPAIR
from coordinare.services.environment_repeated_failure import (
    RepeatedFailure,
    error_line,
    repeated_failures,
    repeated_feedback,
)
from coordinare.services.environment_review_memory import reset_convergence
from coordinare.services.environment_scope import preserve_scope, released_criteria
from coordinare.services.environment_scope_investigation import validate_investigation_history
from coordinare.services.environment_scope_reopening import correctable_criteria
from coordinare.services.environment_scope_reuse import (
    SCOPE_POLICY_VERSION,
    SCOPE_RULES,
    scope_seed,
)

if TYPE_CHECKING:
    from collections.abc import Collection, Mapping, Sequence

    from coordinare_service_inference.environment.models import CheckResult

    from coordinare.models.env_cache import EnvCacheState
    from coordinare.services.environment_discovery import DiscoveryLimits

PRE_PROBE_JOURNAL_VERSION = 2
PRE_SOURCE_JOURNAL_VERSION = 3
JOURNAL_MAX_BYTES = 16 * 1024 * 1024
MAX_ARCHIVED_ATTEMPTS = 3
REPORT_MAX_BYTES = 256 * 1024
FEEDBACK_MAX_BYTES = 16 * 1024
# A discovery stopped by its model provider (after riding out the outage window) stays resumable: the journal keeps
# every checkpoint, so the next run of the same attempt continues it within the original deadline and budgets, instead
# of the hold discarding hours of accepted scope, review and execution history (Dettmore e2e-57, 2.6 hours).
RESUMABLE_ERRORS = frozenset({"provider_request_failed"})
# Dettmore e2e-54: 512 characters, cut from the end, removed the error excerpt and build-log tail the runner puts at
# the start of a failed command's output, so no repair author saw "OpenSSL library directory could not be found".
# A record keeps the runner's whole bounded output; only an oversized report shrinks it, from the middle.
OUTPUT_MAX_CHARS = 8192
OUTPUT_MIN_CHARS = 512
# The runner closes each excerpt it puts before a failed command's output tail with one of these markers.
_EXCERPT_END = re.compile(r'\n\[\.\.\. output(?: tail)?\]\n')
_OMITTED = '\n[... {count} characters omitted ...]\n'


def keep_ends(text: str, limit: int) -> tuple[str, bool]:
    """Bound text by cutting its middle, so the runner's leading error excerpts and the output's last lines survive.

    Returns the bounded text and whether anything was cut. With a leading excerpt, two thirds of the room keep it;
    plain output keeps its last lines mostly, where a failure usually ends.
    """
    if len(text) <= limit:
        return text, False
    marker = _OMITTED.format(count=len(text))
    room = limit - len(marker)
    if room <= 0:
        return text[len(text) - limit:], True
    lead = max((match.end() for match in _EXCERPT_END.finditer(text)), default=0)
    head = min(lead, room * 2 // 3) if lead else room // 4
    tail = room - head
    return text[:head] + _OMITTED.format(count=len(text) - head - tail) + text[len(text) - tail:], True


CURRENT_JOURNAL_VERSION = 9


class RepairJournal(BaseModel):
    """Daemon-owned state; a pending repair survives snapshot roundtrips."""

    model_config = ConfigDict(extra='forbid', allow_inf_nan=False)
    version: Literal[9] = 9
    agent_checkpoints: dict[str, CheckpointReference] = Field(default_factory=dict)
    agent_phase_calls: dict[str, NonNegativeInt] = Field(default_factory=dict)
    author_reads: dict[str, dict[str, str]] = Field(default_factory=dict)
    agent_usage_receipts: set[str] = Field(default_factory=set)
    agent_usage_unknown: int = Field(default=0, ge=0)
    agent_compactions: int = Field(default=0, ge=0)
    agent_retries: int = Field(default=0, ge=0)
    agent_evidence_protocol: int = Field(default=0, ge=0)
    agent_evidence_errors: int = Field(default=0, ge=0)
    agent_evidence_error_receipts: set[str] = Field(default_factory=set)
    agent_evidence_turn_receipts: set[str] = Field(default_factory=set)
    agent_evidence_phase_errors: dict[str, NonNegativeInt] = Field(default_factory=dict)
    trial_runs: int = Field(default=0, ge=0)
    trial_usage_unknown: bool = False
    agent_runtime: Literal['legacy', 'nare'] = 'legacy'
    shard_schema_repairs: int = Field(default=0, ge=0)
    usage: dict[str, int] = Field(default_factory=dict)
    calls_completed: int = Field(default=0, ge=0)
    call_stats: dict[str, dict[str, float]] = Field(default_factory=dict)
    finish_reasons: dict[str, int] = Field(default_factory=dict)
    metadata_available: bool = False

    @model_validator(mode='before')
    @classmethod
    def preserve_prior_accounting(cls, data: Any) -> Any:
        if isinstance(data, dict) and isinstance(data.get('diagnostics'), dict):
            data = dict(data)
            for name in ('usage', 'calls_completed', 'call_stats', 'finish_reasons', 'metadata_available',
                         'trial_runs', 'shard_schema_repairs'):
                if name not in data and name in data['diagnostics']:
                    data[name] = data['diagnostics'][name]
        if (isinstance(data, dict) and data.get('version') and 'trial_runs' not in data
                and isinstance(data.get('execution_repairs'), int) and data['execution_repairs'] > 0):

            # Old journals did not persist trial spending. Reserve all unprovable
            # past allowance; a later execution repair still earns its own trials.
            data = {**data, 'trial_runs': MAX_TRIALS_PER_REPAIR * data['execution_repairs'], 'trial_usage_unknown': True}
        return data


    @model_validator(mode='before')
    @classmethod
    def migrate_legacy_revisions(cls, data: Any) -> Any:
        """A journal from before the scope budget has one shared revision count and maximum. Both budgets start from that
        count, so no spent revision is forgotten. Both keep the legacy maximum, so a resumed legacy attempt can spend
        the old headroom under each budget; charging the count to one budget instead would forget the other's spend."""
        if isinstance(data, dict) and 'scope_revisions' not in data and 'coverage_revisions' in data:
            data = {**data, 'scope_revisions': data['coverage_revisions'],
                    'max_scope_revisions': data.get('max_coverage_revisions', 0)}
        return data
    scope_author_protocol: Literal[4]
    scope_phase: Literal["initial", "investigation", "revision", "review", "accepted"] = "initial"
    scope_revision_base_digest: Digest | None = None
    release_requests: list[str] = Field(default_factory=list, max_length=MAX_LEDGER_FINDINGS)
    exclusion_contests: list[str] = Field(default_factory=list, max_length=MAX_LEDGER_FINDINGS)
    exclusion_rulings: list[str] = Field(default_factory=list, max_length=MAX_LEDGER_FINDINGS)
    scope_investigations: list[ScopeInspectionBinding] = Field(default_factory=list, max_length=256)
    scope_investigation_results: list[ScopeInspectionResult] = Field(default_factory=list, max_length=256)
    scope_inputs: dict[str, Digest] = Field(default_factory=dict)
    scope_responses: list[FindingResponse] = Field(default_factory=list, max_length=MAX_LEDGER_FINDINGS)
    scope_definition: ScopeDefinition | None = None
    scope_contract: ScopeContract | None = None
    scope_findings: FindingLedger | None = None
    scope_assessment: SourceAssessmentRecord | None = None
    # Sharded discovery progress; validated against the recomputed shard plan when resumed.
    scope_shards: dict[str, Any] | None = None
    # Divided executable progress; a part is reused only when its author's complete input digest matches.
    executable_parts: dict[str, Any] | None = None
    # Issue 376 (2026-12-04): review loop convergence and sticky-review memory (environment_review_memory).
    review_memory: dict[str, Any] | None = None
    # An archived attempt's accepted scope offered for a fresh review, and the record once adopted.
    scope_reuse: dict[str, Any] | None = None
    scope_reused_from: dict[str, Any] | None = None
    # A debug resume's operator edit, shown to and judged by the coverage reviewer (environment_operator_edit).
    operator_edit: dict[str, Any] | None = None
    scope_policy_version: str = SCOPE_POLICY_VERSION
    # Journals written before rules 2 load as 1; a new journal records the rules its scope is authored under.
    scope_rules: int = 1
    finding_ledger: FindingLedger | None = None
    coverage_manifest: EnvironmentManifest | None = None
    source_owner: str | None = None
    execution_source: dict[str, Any] | None = None
    probe_batches: int = Field(default=0, ge=0, le=PROBE_BATCH_CEILING)
    probe_reports: list[dict[str, Any]] = Field(default_factory=list, max_length=PROBE_BATCH_CEILING)
    probe_abandonments: list[ProbeAbandonment] = Field(default_factory=list, max_length=PROBE_BATCH_CEILING)
    probe_owner: str | None = None
    probe_plan: dict[str, Any] | None = None
    source_commit: str = Field(pattern=r'^[0-9a-f]{40,64}$')
    base_slug: str = Field(pattern=r'^[a-z0-9][a-z0-9_-]{0,180}$')
    base_cache_dir: str
    origin_slug: str = Field(pattern=r'^[a-z0-9][a-z0-9_-]{0,180}$')
    generation_nonce: str | None = Field(default=None, pattern=r'^[0-9a-f]{12}$')
    started_at: float
    expires_at: float
    max_calls: int = Field(ge=1)
    max_reads: int = Field(ge=1)
    max_schema_repairs: int = Field(ge=0, le=REPAIR_LIMITS["schema"])
    max_coverage_revisions: int = Field(ge=0, le=REPAIR_LIMITS["coverage"])
    # Journals written before the scope budget existed carry one shared count; see migrate_legacy_revisions.
    max_scope_revisions: int = Field(default=0, ge=0, le=REPAIR_LIMITS["scope"])
    max_execution_repairs: int = Field(ge=0, le=REPAIR_LIMITS["execution"])
    calls: int = Field(default=0, ge=0)
    reads: int = Field(default=0, ge=0)
    verification_reads: int = Field(default=0, ge=0)
    schema_repairs: int = Field(default=0, ge=0, le=SCHEMA_BACKSTOP_FACTOR * REPAIR_LIMITS["schema"])
    agent_phase_schema_repairs: dict[str, NonNegativeInt] = Field(default_factory=dict)
    # Reviewer phases' schema corrections, against their own attempt-wide allowance (REVIEWER_SCHEMA_REPAIRS).
    reviewer_schema_repairs: int = Field(default=0, ge=0, le=REVIEWER_SCHEMA_REPAIRS)
    coverage_revisions: int = Field(default=0, ge=0, le=REPAIR_LIMITS["coverage"])
    scope_revisions: int = Field(default=0, ge=0, le=REPAIR_LIMITS["scope"])
    execution_repairs: int = Field(default=0, ge=0, le=REPAIR_LIMITS["execution"])
    generation: int = Field(default=0, ge=0, le=REPAIR_LIMITS["execution"])
    status: Literal['discovering', 'executing', 'repair_pending', 'held', 'ready'] = 'discovering'
    target: ExecutionCapabilities | None = None
    rejected: list[dict[str, Any]] = Field(default_factory=list, max_length=MAX_REJECTED_EXECUTIONS)
    # The pending repair's failure triage, stored before any author call; absent in journals written earlier.
    repair_triage: dict[str, Any] | None = None
    # A delta repair fell back to the full repair; an old journal has none, so it keeps the delta default.
    delta_fallback: bool = False
    # When (time.time()) this generation's delta fell back, so its timing splits the delta from the full repair.
    fallback_started_at: float | None = None
    # Revision rounds this generation's review-rejected delta has had.
    delta_revisions: int = Field(default=0, ge=0)
    # Maintainer ruling 2026-12-06: each repair round's re-authored and pinned parts (environment_narrow_repair), the
    # latest MAX_REPAIR_ROUNDS across generations. Absent in journals written earlier.
    repair_rounds: list[dict[str, Any]] = Field(default_factory=list, max_length=MAX_REPAIR_ROUNDS)
    # Triage was impossible (no failed result): the full repair runs for this generation.
    repair_triage_unavailable: bool = False
    # Issue 376 (maintainer ruling 2026-11-29): a reviewed resume spent an execution repair authoring a replacement for
    # a saved manifest current admission refused. Codes, record ids and the authors' correction only; never execution
    # evidence, which ``rejected`` alone holds. Absent in journals written earlier.
    admission_repair: dict[str, Any] | None = None
    last_error: str | None = None
    diagnostics: dict[str, Any] = Field(default_factory=dict)
    # Wall-clock marks for the time gate (2026-11-04): when this generation began discovering and began executing, and
    # whether its repair was install-only. Journals written earlier have none; the gate then has no measurement.
    generation_started_at: float | None = None
    executing_started_at: float | None = None
    generation_install_only: bool = False
    # Taken out of authoring time only. Restarting the repair must not give the reserve back to the model.
    execution_reserve_seconds: float = Field(default=0, ge=0, le=MAX_SHARDED_ATTEMPT_SECONDS)


def _refuse(message: str, *, code: str = 'execution_repair_held') -> NoReturn:
    raise EnvironmentDiscoveryError(message, code=code)


def _triage_or_none(entry: dict[str, Any]) -> RepairTriage | None:
    """The daemon's triage of one rejected execution; None when it has no failed result, so the full repair runs instead."""
    manifest = EnvironmentManifest.model_validate(entry['manifest'])
    data = dict(entry['report'])
    data.pop('passed', None)
    try:
        return triage_failure(manifest, VerificationReport.model_validate(data))
    except ValueError:
        return None


def repair_triage_for(journal: RepairJournal) -> RepairTriage | None:
    """The pending repair's stored triage, derived from the rejected execution when the journal predates storing it."""
    if journal.repair_triage_unavailable:
        return None
    if journal.repair_triage is not None:
        try:
            return RepairTriage.model_validate(journal.repair_triage)
        except ValidationError:
            _refuse('environment repair triage is invalid')
    if not journal.generation or not journal.rejected:
        return None
    return _triage_or_none(journal.rejected[-1])


def journal_for(cache: EnvCacheState) -> RepairJournal:
    """Parse only bounded, supported journal state, never repair unknown snapshots."""
    data = cache.environment_attempt
    if isinstance(data, dict) and type(data.get('version')) is int and 1 <= data['version'] < CURRENT_JOURNAL_VERSION:
        # Earlier source protocols lack a typed source assessment; their reviews and
        # contracts are retained for audit but never resumed or upgraded to accepted.
        _refuse('legacy environment review requires explicit restart after confirmed cleanup', code='legacy_attempt_requires_restart')
    if isinstance(data, dict) and data.get('version') == CURRENT_JOURNAL_VERSION and not {
            'scope_author_protocol', 'scope_phase', 'scope_revision_base_digest',
            'scope_investigations', 'scope_investigation_results', 'scope_assessment'} <= data.keys():
        _refuse('scope protocol checkpoint is incomplete', code='scope_protocol_invalid')
    try:
        if len(json.dumps(cache.environment_attempt).encode()) > JOURNAL_MAX_BYTES:
            _refuse('environment repair journal exceeds its bound')
        journal = RepairJournal.model_validate(data)
    except (TypeError, ValueError, ValidationError):
        _refuse('environment repair journal is invalid')
    if not 0 < journal.expires_at - journal.started_at <= MAX_SHARDED_ATTEMPT_SECONDS:
        _refuse('environment repair deadline is invalid')
    if journal.finding_ledger is not None and journal.finding_ledger.source_commit != journal.source_commit:
        _refuse('finding ledger source differs from attempt', code='source_identity')
    if (journal.finding_ledger is not None and journal.finding_ledger.reviews and journal.coverage_manifest is None):
        _refuse('coverage findings require their established candidate', code='review_findings_invalid')
    if journal.coverage_manifest is not None and journal.coverage_manifest.source_commit != journal.source_commit:
        _refuse('established candidate source differs', code='source_identity')
    if journal.coverage_manifest is not None:
        preserve_execution_obligations(journal.coverage_manifest, journal.rejected)
    _validate_scope_checkpoint(journal)
    _validate_probe_checkpoint(journal)
    return journal


def _validate_probe_checkpoint(journal: RepairJournal) -> None:
    """Abandoned plans remain distinct from usable observations and live ownership."""
    if journal.probe_batches > MAX_PROBE_BATCHES + journal.execution_repairs:
        _refuse('probe batches exceed the execution repairs allowance', code='probe_reservation_invalid')
    if not journal.probe_abandonments:
        return
    digests: set[str] = set()
    executions: set[str] = set()
    completed = {item.get('plan_digest') for item in journal.probe_reports}
    for item in journal.probe_abandonments:
        if (item.plan.source_commit != journal.source_commit or item.recorded_at < journal.started_at
                or item.plan_digest in digests or item.plan.execution_id in executions
                or item.plan_digest in completed or item.plan_digest == journal.probe_owner
                or (journal.scope_definition is not None
                    and item.plan.inventory_digest != journal.scope_definition.inventory_digest)):
            _refuse('abandoned probe history is invalid', code='probe_reservation_invalid')
        digests.add(item.plan_digest)
        executions.add(item.plan.execution_id)
    settled = len(journal.probe_reports) + len(journal.probe_abandonments)
    if (len(journal.probe_abandonments) > MAX_PROBE_BATCHES + journal.execution_repairs
            or journal.probe_batches not in {settled, settled + 1}
            or (journal.probe_owner is None) != (journal.probe_plan is None)):
        _refuse('abandoned probe accounting is invalid', code='probe_reservation_invalid')
    if journal.probe_plan is not None:
        try:
            pending = ProbePlan.model_validate(journal.probe_plan)
        except ValidationError:
            _refuse('pending probe identity is invalid', code='probe_reservation_invalid')
        if (journal.probe_batches != settled + 1 or pending.digest() != journal.probe_owner
                or pending.execution_id in executions):
            _refuse('pending probe overlaps abandoned history', code='probe_reservation_invalid')


def _validate_scope_checkpoint(journal: RepairJournal) -> None:
    definition, contract, findings = journal.scope_definition, journal.scope_contract, journal.scope_findings
    phase, base = journal.scope_phase, journal.scope_revision_base_digest
    if ((phase == 'initial' and (definition is not None or contract is not None or base is not None))
            or (phase == 'review' and (definition is None or contract is not None or base is not None))
            or (phase in {'investigation', 'revision'} and (definition is None or contract is not None
                or base != definition.digest() or findings is None or not findings.open_ids()))
            or (phase == 'accepted' and (contract is None or base is not None))):
        _refuse('scope phase differs from its retained definition', code='scope_protocol_invalid')
    _validate_source_assessment(journal)
    validate_investigation_history(bindings=journal.scope_investigations, results=journal.scope_investigation_results,
        ledger=findings, definition=definition, inputs=journal.scope_inputs)
    if phase in {'revision', 'review', 'accepted'} and findings is not None:
        completed = {result.binding_id for result in journal.scope_investigation_results}
        if any(binding.id not in completed for binding in journal.scope_investigations):
            _refuse('scope revision precedes required investigation', code='scope_investigation_identity')
    try:
        for path, digest in journal.scope_inputs.items():
            source_path(path)
            if not isinstance(digest, str) or re.fullmatch(r'[0-9a-f]{64}', digest) is None:
                _refuse('scope input history is invalid', code='scope_source_identity')
    except (ValueError, TypeError):
        _refuse('scope input history is invalid', code='scope_source_identity')
    if definition is not None and any(journal.scope_inputs.get(path) != digest for path, digest in definition.inputs.items()):
        _refuse('scope reads differ from their definition', code='scope_source_identity')
    if definition is not None and definition.source_commit != journal.source_commit:
        _refuse('scope source differs from attempt', code='scope_source_identity')
    if findings is not None and ((findings.reviews and definition is None) or findings.source_commit != journal.source_commit):
        _refuse('scope findings lack their source definition', code='scope_source_identity')
    if contract is not None and (definition is None or contract.definition != definition
            or findings is None or contract.finding_ledger != findings):
        _refuse('scope contract differs from its independent review', code='scope_source_identity')


def _validate_source_assessment(journal: RepairJournal) -> None:
    """The latest typed source assessment must reproduce the latest ledger review exactly."""
    findings, record, contract = journal.scope_findings, journal.scope_assessment, journal.scope_contract
    reviewed = findings is not None and bool(findings.reviews)
    if (record is None) == reviewed:
        _refuse('source assessment differs from its review history', code='scope_protocol_invalid')
    if record is None or findings is None:
        return
    definition = journal.scope_definition
    # Only a pending review of a newly revised definition follows an assessment of its predecessor.
    assessed = definition if definition is not None and record.scope_digest == definition.digest() else None
    if assessed is None and (journal.scope_phase != 'review' or definition is None
                             or record.inventory_digest != definition.inventory_digest):
        _refuse('source assessment differs from its reviewed definition', code='scope_protocol_invalid')
    try:
        validate_source_assessment(record, ledger=findings, definition=assessed)
    except ValueError:
        _refuse('source assessment differs from its review history', code='scope_protocol_invalid')
    if (record.review_sequence != len(findings.reviews) or record.source_commit != journal.source_commit
            or any(journal.scope_inputs.get(path) != digest for path, digest in record.reviewer_inputs.items())):
        _refuse('source assessment differs from its review history', code='scope_protocol_invalid')
    if journal.scope_phase == 'accepted' and (contract is None or not contract.current
                                              or contract.source_assessment != record):
        _refuse('accepted scope lacks its typed source assessment', code='scope_protocol_invalid')


def _save_scope_checkpoint(journal: RepairJournal, budget: AttemptBudget) -> None:

    if journal.scope_definition is not None:
        if budget.scope_definition is None:
            _refuse('established scope cannot be removed', code='scope_obligation_removed')
        old_required = {c.id for c in journal.scope_definition.criteria if c.applicability == 'required'}
        new_required = {c.id for c in budget.scope_definition.criteria if c.applicability == 'required'}
        reopenings = (correctable_criteria(budget, journal.scope_definition)
                      if old_required - new_required else set())
        if (reopenings & (old_required - new_required) and (
                journal.scope_phase not in {'investigation', 'revision'} or budget.scope_phase != 'review'
                or budget.scope_revision_base_digest is not None
                or journal.scope_assessment != budget.scope_assessment
                or journal.scope_findings != budget.scope_findings
                or len(budget.scope_definition.criteria) < len(journal.scope_definition.criteria))):
            _refuse('source correction must retain its reviewed revision transition', code='scope_obligation_removed')
        preserve_scope(journal.scope_definition, budget.scope_definition,
                       released=released_criteria(budget.scope_findings) | reopenings)
    if any(budget.scope_inputs.get(path) != digest for path, digest in journal.scope_inputs.items()):
        _refuse('scope read history cannot be replaced', code='scope_source_identity')
    if (budget.scope_investigations[:len(journal.scope_investigations)] != journal.scope_investigations
            or budget.scope_investigation_results[:len(journal.scope_investigation_results)] != journal.scope_investigation_results):
        _refuse('investigation history cannot be removed or replaced', code='scope_investigation_identity')
    journal.scope_investigations = list(budget.scope_investigations)
    journal.scope_investigation_results = list(budget.scope_investigation_results)
    journal.scope_author_protocol = budget.scope_author_protocol
    journal.scope_phase = budget.scope_phase
    journal.scope_revision_base_digest = budget.scope_revision_base_digest
    journal.release_requests, journal.exclusion_contests, journal.exclusion_rulings = (
        list(budget.release_requests), list(budget.exclusion_contests), list(budget.exclusion_rulings))
    journal.scope_inputs = dict(budget.scope_inputs)
    journal.scope_shards = json.loads(json.dumps(budget.scope_shards)) if budget.scope_shards is not None else None
    journal.executable_parts = (json.loads(json.dumps(budget.executable_parts))
                                if budget.executable_parts is not None else None)
    journal.review_memory = json.loads(json.dumps(budget.review_memory)) if budget.review_memory is not None else None
    journal.scope_reuse = budget.scope_reuse
    journal.scope_reused_from, journal.operator_edit = budget.scope_reused_from, budget.operator_edit
    try:
        journal.scope_responses = [FindingResponse.model_validate(value) for value in budget.scope_responses]
    except ValidationError:
        _refuse('scope responses are invalid', code='scope_response_ids_invalid')
    if journal.scope_assessment is not None and (budget.scope_assessment is None
            or budget.scope_assessment.review_sequence < journal.scope_assessment.review_sequence):
        _refuse('source assessment history cannot regress', code='scope_protocol_invalid')
    old, new = journal.scope_findings, budget.scope_findings
    if old is not None and (new is None or new.records[:len(old.records)] != old.records
                           or new.reviews[:len(old.reviews)] != old.reviews):
        _refuse('scope finding history cannot be replaced', code='review_findings_invalid')
    try:
        journal.scope_definition = ScopeDefinition.model_validate(budget.scope_definition.model_dump(mode='json')) if budget.scope_definition is not None else None
        journal.scope_contract = ScopeContract.model_validate(budget.scope_contract.model_dump(mode='json')) if budget.scope_contract is not None else None
        journal.scope_findings = FindingLedger.model_validate(budget.scope_findings.model_dump(mode='json')) if budget.scope_findings is not None else None
        journal.scope_assessment = (SourceAssessmentRecord.model_validate(budget.scope_assessment.model_dump(mode='json'))
                                    if budget.scope_assessment is not None else None)
    except ValidationError:
        _refuse('scope checkpoint is invalid', code='scope_source_identity')
    _validate_scope_checkpoint(journal)


def hold_uncertain_execution(cache: EnvCacheState) -> None:
    """Never admit another attempt while interrupted external work may survive."""
    journal = journal_for(cache)
    journal.status, journal.last_error = "held", "cleanup_unconfirmed"
    cache.cache_dir_ready = False
    _publish(cache, journal)


def execution_source_cleanup_confirmed(cache: EnvCacheState) -> bool:
    """Reconcile recorded local ownership by absence, never delete a persisted path."""
    data = cache.environment_attempt
    journal_owner = data.get("source_owner") if isinstance(data, dict) else None
    for owner in (cache.environment_source_owner, journal_owner):
        if owner is None:
            continue
        if not isinstance(owner, str) or not Path(owner).is_absolute():
            return False
        try:
            Path(owner).lstat()
        except FileNotFoundError:
            continue
        except OSError:
            return False
        return False
    return True


def restart_environment_attempt(cache: EnvCacheState, *, cleanup_confirmed: bool = False) -> None:
    """Explicit operator action, preserving bounded old proof in a new empty sibling."""
    data = cache.environment_attempt
    if (cache.environment_source_owner is not None or (isinstance(data, dict) and data.get("source_owner") is not None)) and (
        cleanup_confirmed is not True or not execution_source_cleanup_confirmed(cache)
    ):
        _refuse("source cleanup must be reconciled before restart", code="cleanup_unconfirmed")
    if data is None:
        cache.environment_source_owner = None
        return
    if not isinstance(data, dict) or data.get("version") not in range(1, CURRENT_JOURNAL_VERSION+1):
        _refuse("unknown environment journal cannot be reset without reconciliation")
    normalized = dict(data)
    if normalized["version"] == 1:
        used, maximum = normalized.pop("repairs", None), normalized.pop("max_repairs", None)
        normalized["version"] = 2
        for counter in ("schema_repairs", "coverage_revisions", "execution_repairs"):
            normalized[counter], normalized["max_" + counter] = used, maximum
        normalized["scope_revisions"], normalized["max_scope_revisions"] = used, maximum
    if data['version'] < CURRENT_JOURNAL_VERSION:
        if normalized.get('scope_author_protocol') not in (None, 2, 3, 4):
            _refuse('unknown legacy scope protocol requires reconciliation')
        # Validation for explicit archival only; the original data is retained.
        normalized['scope_author_protocol'] = 4
        # A legacy executable candidate is bound to a contract the current policy refuses;
        # it is archived unchanged and never revalidated as current evidence.
        normalized['coverage_manifest'] = None
    normalized['version'] = CURRENT_JOURNAL_VERSION
    normalized.setdefault('scope_author_protocol', 4)
    normalized.setdefault("finding_ledger", None)
    try:
        parsed = RepairJournal.model_validate(normalized)
    except ValidationError:
        _refuse("malformed environment journal requires reconciliation before reset")
    if not 0 < parsed.expires_at - parsed.started_at <= MAX_SHARDED_ATTEMPT_SECONDS:
        _refuse("invalid environment deadline requires reconciliation before reset")
    uncertain = (data.get("source_owner") is not None or data.get("probe_owner") is not None or data.get("probe_plan") is not None
        or data.get("status") == "executing" or data.get("last_error") == "cleanup_unconfirmed"
        or (data.get("target") is not None and data.get("status") not in {"ready", "repair_pending"}))
    if cache.bootstrap_in_flight or (uncertain and cleanup_confirmed is not True):
        _refuse("operator restart requires confirmed executor cleanup", code="cleanup_unconfirmed")
    archive = [*cache.environment_attempt_archive, data]
    if len(archive) > MAX_ARCHIVED_ATTEMPTS or len(json.dumps(archive).encode()) > JOURNAL_MAX_BYTES:
        _refuse("operator restart requires archiving prior environment evidence", code="attempt_archive_limit")
    # Copy through JSON so future mutations cannot rewrite the rejected audit record.
    name = cache.sanitised_name[:140] + "-reset-" + uuid.uuid4().hex[:12]
    new_path = cache.cache_dir.parent / name
    if new_path.exists() or new_path.is_symlink():
        _refuse("operator restart cache generation is not fresh")
    cache.environment_attempt_archive = json.loads(json.dumps(archive))
    cache.cache_dir, cache.sanitised_name = new_path, name
    cache.environment_attempt = None
    cache.environment_manifest = cache.environment_assessment = cache.environment_verification = None
    cache.environment_runtime_artifacts = None
    cache.environment_capabilities = None
    cache.environment_execution_source = None
    cache.environment_source_owner = None
    cache.rendered_activate_sh = cache.rendered_verify_sh = None
    cache.cache_dir_ready = False
    cache.provenance_digest = None
    cache.readme_sha = None


def _publish(cache: EnvCacheState, journal: RepairJournal) -> None:
    _validate_probe_checkpoint(journal)
    data = journal.model_dump(mode='json')
    if len(json.dumps(data).encode()) > JOURNAL_MAX_BYTES:
        _refuse('environment repair journal exceeds its bound')
    cache.environment_attempt = data


def mark_native_attempt(cache: EnvCacheState) -> bool:
    """Tag future native references; never reinterpret an older conversation."""
    journal = journal_for(cache)
    migrated = journal.agent_runtime == 'legacy' and journal.calls > 0
    journal.agent_runtime = 'nare'
    _publish(cache, journal)
    return migrated


def _restore_agent_accounting(budget: AttemptBudget, journal: RepairJournal) -> None:
    budget.agent_usage_receipts = set(journal.agent_usage_receipts)
    budget.agent_phase_calls = dict(journal.agent_phase_calls)
    budget.author_reads = {key: dict(value) for key, value in journal.author_reads.items()}
    budget.agent_usage_unknown = journal.agent_usage_unknown
    budget.agent_compactions = journal.agent_compactions
    budget.agent_retries = journal.agent_retries
    budget.agent_evidence_protocol = journal.agent_evidence_protocol if journal.calls else EVIDENCE_PROTOCOL
    budget.agent_evidence_errors = journal.agent_evidence_errors
    budget.agent_evidence_error_receipts = set(journal.agent_evidence_error_receipts)
    budget.agent_evidence_turn_receipts = set(journal.agent_evidence_turn_receipts)
    budget.agent_evidence_phase_errors = dict(journal.agent_evidence_phase_errors)
    budget.trial_runs = journal.trial_runs
    budget.shard_schema_repairs = journal.shard_schema_repairs
    budget.agent_checkpoints = {key: value.model_copy(deep=True) for key, value in journal.agent_checkpoints.items()}


def _save_agent_accounting(journal: RepairJournal, budget: AttemptBudget) -> None:
    journal.agent_usage_receipts = set(budget.agent_usage_receipts)
    journal.agent_phase_calls = dict(budget.agent_phase_calls)
    journal.author_reads = {key: dict(value) for key, value in budget.author_reads.items()}
    journal.agent_usage_unknown = budget.agent_usage_unknown
    journal.agent_compactions = budget.agent_compactions
    journal.agent_retries = budget.agent_retries
    journal.agent_evidence_protocol = budget.agent_evidence_protocol
    journal.agent_evidence_errors = max(journal.agent_evidence_errors, budget.agent_evidence_errors)
    journal.agent_evidence_error_receipts |= budget.agent_evidence_error_receipts
    journal.agent_evidence_turn_receipts |= budget.agent_evidence_turn_receipts
    journal.agent_evidence_phase_errors = {key: max(journal.agent_evidence_phase_errors.get(key, 0), value)
                                           for key, value in budget.agent_evidence_phase_errors.items()}
    journal.agent_phase_schema_repairs = {key: max(journal.agent_phase_schema_repairs.get(key, 0), value)
                                      for key, value in budget.agent_phase_schema_repairs.items()}
    journal.reviewer_schema_repairs = max(getattr(journal, 'reviewer_schema_repairs', 0),
                                          getattr(budget, 'reviewer_schema_repairs', 0))
    journal.trial_runs = max(journal.trial_runs, budget.trial_runs)
    journal.shard_schema_repairs = max(journal.shard_schema_repairs, budget.shard_schema_repairs)
    journal.agent_checkpoints = {key: value.model_copy(deep=True) for key, value in budget.agent_checkpoints.items()}


def _budget(journal: RepairJournal, now: float) -> AttemptBudget:
    if now < journal.started_at:
        _refuse('environment repair clock moved backwards')
    if now >= journal.expires_at:
        _refuse('environment bootstrap deadline exceeded', code='attempt_deadline')
    if journal.status == 'held':
        _refuse('environment executable repair is held or exhausted')
    budget = AttemptBudget(timeout_seconds=journal.expires_at-journal.started_at,
        started=time.monotonic()-(now-journal.started_at), max_calls=journal.max_calls,
        max_reads=journal.max_reads, max_schema_repairs=journal.max_schema_repairs,
        max_coverage_revisions=journal.max_coverage_revisions, max_scope_revisions=journal.max_scope_revisions,
        max_execution_repairs=journal.max_execution_repairs)
    budget.usage = dict(journal.usage)
    budget.calls_completed = journal.calls_completed
    budget.call_stats = {phase: dict(values) for phase, values in journal.call_stats.items()}
    budget.finish_reasons = dict(journal.finish_reasons)
    budget.metadata_available = journal.metadata_available
    _restore_agent_accounting(budget, journal)
    budget.scope_investigations = [item.model_copy(deep=True) for item in journal.scope_investigations]
    budget.scope_investigation_results = [item.model_copy(deep=True) for item in journal.scope_investigation_results]
    budget.scope_author_protocol = journal.scope_author_protocol
    budget.scope_phase = journal.scope_phase
    budget.scope_revision_base_digest = journal.scope_revision_base_digest
    budget.release_requests, budget.exclusion_contests, budget.exclusion_rulings = (
        list(journal.release_requests), list(journal.exclusion_contests), list(journal.exclusion_rulings))
    budget.scope_inputs = dict(journal.scope_inputs)
    budget.scope_shards = json.loads(json.dumps(journal.scope_shards)) if journal.scope_shards is not None else None
    budget.executable_parts = (json.loads(json.dumps(journal.executable_parts))
                               if journal.executable_parts is not None else None)
    budget.review_memory = json.loads(json.dumps(journal.review_memory)) if journal.review_memory is not None else None
    budget.scope_reuse = json.loads(json.dumps(journal.scope_reuse)) if journal.scope_reuse is not None else None
    budget.scope_reused_from, budget.operator_edit = journal.scope_reused_from, journal.operator_edit
    budget.scope_responses = [r.model_dump(mode="json") for r in journal.scope_responses]
    budget.scope_definition = journal.scope_definition.model_copy(deep=True) if journal.scope_definition is not None else None
    budget.scope_contract = journal.scope_contract.model_copy(deep=True) if journal.scope_contract is not None else None
    budget.scope_findings = journal.scope_findings.model_copy(deep=True) if journal.scope_findings is not None else None
    budget.scope_assessment = journal.scope_assessment.model_copy(deep=True) if journal.scope_assessment is not None else None
    budget.finding_ledger = journal.finding_ledger.model_copy(deep=True) if journal.finding_ledger is not None else None
    budget.coverage_manifest = journal.coverage_manifest.model_copy(deep=True) if journal.coverage_manifest is not None else None
    budget.executed_manifests = executed_manifests(journal.rejected, source_commit=journal.source_commit)
    budget.retirable_checks, budget.passed_commands = (
        retirable_check_ids(journal.rejected, source_commit=journal.source_commit),
        passed_command_ids(journal.rejected, source_commit=journal.source_commit))
    _restore_repair(budget, journal)
    budget.execution_review_evidence = execution_review_evidence(journal.rejected)
    budget.execution_attempt_history = repair_attempt_history(journal.rejected)
    budget.calls, budget.reads = journal.calls, journal.reads
    budget.verification_reads = journal.verification_reads
    budget.probe_batches = journal.probe_batches
    budget.probe_reports = list(journal.probe_reports)
    budget.probe_abandonments = [item.model_dump(mode='json') for item in journal.probe_abandonments]
    for kind, name in REPAIR_COUNTERS.items():
        # A generation's schema corrections may reach the backstop: each native session has its own allowance.
        limit = getattr(journal, "max_" + name) * (SCHEMA_BACKSTOP_FACTOR if kind == "schema" else 1)
        if getattr(journal, name) > limit:
            _refuse(f"environment {name} limit exceeded after configuration change", code=HOLD_CODES[kind])
    budget.schema_repairs = journal.schema_repairs
    budget.agent_phase_schema_repairs, budget.reviewer_schema_repairs = (dict(journal.agent_phase_schema_repairs),
                                                                         journal.reviewer_schema_repairs)
    budget.coverage_revisions = journal.coverage_revisions
    budget.scope_revisions = journal.scope_revisions
    budget.execution_repairs = journal.execution_repairs
    return budget


def _restore_repair(budget: AttemptBudget, journal: RepairJournal) -> None:
    """What the pending repair repairs: an execution's triage and delta state, the records that failed the same way in
    its last two executions, or the admission refusal a reviewed resume's admission repair began with (issue 376)."""
    budget.repair_triage = repair_triage_for(journal)
    budget.repeated_failures = repeated_failures(journal.rejected)
    budget.environment_failures = environment_failures(journal.rejected)
    budget.timed_out_checks = timed_out_checks(journal.rejected)
    budget.failed_commands = failed_commands(journal.rejected)
    budget.admission_repair = (json.loads(json.dumps(journal.admission_repair))
                               if journal.admission_repair is not None else None)
    _restore_delta(budget, journal)


def _save_repair(journal: RepairJournal, budget: AttemptBudget) -> None:
    """An admission repair's record is written once and kept: it is why an execution repair was spent."""
    if journal.admission_repair is not None and budget.admission_repair != journal.admission_repair:
        _refuse('an admission repair record cannot be removed or replaced', code='execution_history_invalid')
    journal.admission_repair = budget.admission_repair
    _save_delta(journal, budget)


def _restore_delta(budget: AttemptBudget, journal: RepairJournal) -> None:
    budget.delta_fallback = journal.delta_fallback
    budget.delta_fallback_at = journal.fallback_started_at
    budget.delta_revisions = journal.delta_revisions
    budget.repair_rounds = json.loads(json.dumps(journal.repair_rounds))
    budget.fallback_estimate_seconds = fallback_time_estimate(journal)


def _save_delta(journal: RepairJournal, budget: AttemptBudget) -> None:
    journal.delta_fallback = journal.delta_fallback or budget.delta_fallback
    journal.fallback_started_at = journal.fallback_started_at or budget.delta_fallback_at
    journal.delta_revisions = max(journal.delta_revisions, budget.delta_revisions)
    journal.repair_rounds = json.loads(json.dumps(budget.repair_rounds[-MAX_REPAIR_ROUNDS:]))


def begin_attempt(cache: EnvCacheState, limits: DiscoveryLimits, *, outer_seconds: float,
                  now: float | None = None) -> AttemptBudget:
    """Resume an existing finite budget; a new source gets a separate logical attempt."""
    now = time.time() if now is None else now
    if cache.environment_source_owner is not None:
        _refuse("execution source requires confirmed cleanup", code="cleanup_unconfirmed")
    previous = journal_for(cache) if cache.environment_attempt is not None else None
    if previous is not None and (previous.last_error == "cleanup_unconfirmed" or previous.status == "executing" or previous.probe_owner is not None or previous.source_owner is not None):
        _refuse("environment repair requires confirmed cleanup of interrupted execution")
    ceiling = MAX_SHARDED_ATTEMPT_SECONDS if limits.shard_context_tokens else MAX_ATTEMPT_SECONDS
    seconds = min(limits.attempt_timeout_seconds, outer_seconds if outer_seconds > 0 else ceiling, ceiling)
    if not isinstance(cache.bootstrap_commit_sha, str):
        _refuse("environment repair requires an immutable source commit")
    if previous is None or previous.source_commit != cache.bootstrap_commit_sha or previous.status == 'ready':
        journal = RepairJournal(source_commit=cache.bootstrap_commit_sha, scope_author_protocol=4, scope_rules=SCOPE_RULES,
            base_slug=cache.sanitised_name, base_cache_dir=str(cache.cache_dir),
            origin_slug=previous.origin_slug if previous else cache.sanitised_name,
            started_at=now, expires_at=now+seconds, max_calls=limits.max_model_calls,
            max_reads=limits.max_total_reads, max_schema_repairs=limits.max_schema_repairs,
            max_coverage_revisions=limits.max_coverage_revisions, max_scope_revisions=limits.max_scope_revisions,
            max_execution_repairs=limits.max_execution_repairs)
        if previous is None:
            # After an operator restart, an archived attempt's accepted scope is offered for a fresh review (or an
            # operator-prepared authored seed, for a full fresh review).
            journal.scope_reuse = scope_seed(cache.environment_attempt_archive, cache.bootstrap_commit_sha)
    else:
        journal = previous
        if journal.last_error in RESUMABLE_ERRORS:
            journal.last_error = None
        journal.expires_at = min(journal.expires_at, journal.started_at+seconds)
        journal.max_calls = min(journal.max_calls, limits.max_model_calls)
        journal.max_reads = min(journal.max_reads, limits.max_total_reads)
        journal.max_schema_repairs = min(journal.max_schema_repairs, limits.max_schema_repairs)
        journal.max_coverage_revisions = min(journal.max_coverage_revisions, limits.max_coverage_revisions)
        journal.max_scope_revisions = min(journal.max_scope_revisions, limits.max_scope_revisions)
        journal.max_execution_repairs = min(journal.max_execution_repairs, limits.max_execution_repairs)
    budget = _budget(journal, now)
    if journal.status == 'discovering' and journal.execution_reserve_seconds:
        if now >= journal.expires_at - journal.execution_reserve_seconds:
            _refuse('Only the reserved execution time remains.', code='attempt_time_insufficient')
        budget.timeout_seconds -= journal.execution_reserve_seconds
        if budget.fallback_estimate_seconds is not None:
            budget.fallback_estimate_seconds = max(0, budget.fallback_estimate_seconds - journal.execution_reserve_seconds)
    _publish(cache, journal)
    return budget


def _validate_established_candidate(journal: RepairJournal, candidate: EnvironmentManifest | None) -> None:
    if journal.coverage_manifest is not None:
        if candidate is None:
            _refuse('established candidate cannot be removed', code='obligation_removed')
        executed = executed_manifests(journal.rejected, source_commit=journal.source_commit)
        retired = validate_retirements(candidate, [journal.coverage_manifest],
                                       retirable_check_ids(journal.rejected, source_commit=journal.source_commit),
                                       fixed_commands(executed), executed)
        preserve_obligations(candidate, journal.coverage_manifest, retired)
        if any(candidate.inputs.get(path) != digest for path, digest in journal.coverage_manifest.inputs.items()):
            _refuse('established source evidence changed', code='source_identity')
    if candidate is not None and candidate.source_commit != journal.source_commit:
        _refuse('established candidate source changed', code='source_identity')
    if candidate is not None:
        preserve_execution_obligations(candidate, journal.rejected)


def save_attempt(cache: EnvCacheState, budget: AttemptBudget, *, executing: bool = False) -> None:
    """Save consumed reservations before external work; never move the original expiry."""
    journal = journal_for(cache)
    if budget.probe_abandonments != [item.model_dump(mode='json') for item in journal.probe_abandonments]:
        _refuse('abandoned probe history cannot be replaced', code='probe_reservation_invalid')
    journal.usage = dict(budget.usage)
    journal.calls_completed = budget.calls_completed
    journal.call_stats = {phase: dict(values) for phase, values in budget.call_stats.items()}
    journal.finish_reasons = dict(budget.finish_reasons)
    journal.metadata_available = budget.metadata_available
    _save_agent_accounting(journal, budget)
    _save_scope_checkpoint(journal, budget)
    previous, current = journal.finding_ledger, budget.finding_ledger
    if previous is not None and (current is None
            or current.records[:len(previous.records)] != previous.records
            or current.reviews[:len(previous.reviews)] != previous.reviews):
        _refuse('finding ledger history cannot be removed or replaced', code='review_findings_invalid')
    if current is not None:
        try:
            current = FindingLedger.model_validate(current.model_dump(mode='json'))
        except ValidationError:
            _refuse('finding ledger checkpoint is invalid', code='review_findings_invalid')
        if current.source_commit != journal.source_commit:
            _refuse('finding source changed during attempt', code='source_identity')
    candidate = budget.coverage_manifest
    _validate_established_candidate(journal, candidate)
    if current is not None and current.reviews and candidate is None:
        _refuse('coverage findings require established candidate', code='review_findings_invalid')
    journal.coverage_manifest = candidate
    journal.finding_ledger = current
    if budget.error_code in RESUMABLE_ERRORS and journal.status == 'discovering':
        journal.last_error = redact_state_value(budget.error_code)
    elif budget.error_code is not None:
        journal.status, journal.last_error = 'held', budget.error_code
    journal.diagnostics = budget.summary()
    journal.probe_batches = max(journal.probe_batches, budget.probe_batches)
    journal.calls = max(journal.calls, budget.calls)
    journal.reads = max(journal.reads, budget.reads)
    journal.verification_reads = max(journal.verification_reads, budget.verification_reads)
    journal.schema_repairs = max(journal.schema_repairs, budget.schema_repairs)
    journal.coverage_revisions = max(journal.coverage_revisions, budget.coverage_revisions)
    journal.scope_revisions = max(journal.scope_revisions, budget.scope_revisions)
    journal.execution_repairs = max(journal.execution_repairs, budget.execution_repairs)
    _save_repair(journal, budget)
    if executing:
        capabilities = ExecutionCapabilities.model_validate(cache.environment_capabilities)
        if journal.target is not None and (
            journal.target.model_dump(exclude={'cache_mount_path'}) != capabilities.model_dump(exclude={'cache_mount_path'})
        ):
            _refuse('environment repair runtime identity changed')
        journal.target = capabilities
        if journal.status != 'executing':
            journal.executing_started_at = time.time()
        journal.status = 'executing'
    _publish(cache, journal)


def reserve_probe(cache: EnvCacheState, plan: ProbePlan) -> None:
    """Claim an already-reserved batch before any external executor work."""
    journal = journal_for(cache)
    if (journal.probe_owner is not None or journal.status != "discovering"
            or journal.probe_batches != len(journal.probe_reports) + len(journal.probe_abandonments) + 1
            or journal.source_commit != plan.source_commit
            or any(item.plan.execution_id == plan.execution_id for item in journal.probe_abandonments)):
        _refuse("environment probe overlaps or lacks a durable reservation", code="probe_reservation_invalid")
    journal.probe_owner = plan.digest()
    journal.probe_plan = plan.model_dump(mode="json")
    _publish(cache, journal)


def abandon_probe(cache: EnvCacheState, budget: AttemptBudget, plan: ProbePlan, *,
                  reason: Literal['authorization_interrupted', 'cleanup_reconciled', 'observation_incomplete'],
                  cleanup_confirmed: bool) -> None:
    """Retain a cleaned reservation without refunding it or inventing a report. A batch that ran and saw nothing is
    recorded under its own code, whatever the attempt last held on."""
    journal = journal_for(cache)
    history = [item.model_dump(mode='json') for item in journal.probe_abandonments]
    if (cleanup_confirmed is not True or journal.probe_owner != plan.digest()
            or journal.probe_plan != plan.model_dump(mode='json')
            or journal.probe_batches != len(journal.probe_reports) + len(history) + 1
            or budget.probe_batches != journal.probe_batches or budget.probe_abandonments != history):
        _refuse('pending probe ownership differs', code='probe_reservation_invalid')
    record = ProbeAbandonment(plan=plan, plan_digest=plan.digest(), reason=reason,
                             error_code=('probe_observation_incomplete' if reason == 'observation_incomplete'
                                         else budget.error_code or 'probe_authorization_interrupted'),
                             recorded_at=time.time(), cleanup_confirmed=True)
    journal.probe_abandonments.append(record)
    journal.probe_owner = None
    journal.probe_plan = None
    _publish(cache, journal)
    budget.probe_abandonments = [*history, record.model_dump(mode='json')]


def recover_pending_probe(cache: EnvCacheState, *, expected_plan_digest: str,
                          cleanup_confirmed: bool, now: float | None = None) -> None:
    """Reopen only a cleaned pre-candidate attempt, keeping every consumed reservation."""
    journal = journal_for(cache)
    moment = time.time() if now is None else now
    if (cleanup_confirmed is not True or not math.isfinite(moment)
            or not journal.started_at <= moment < journal.expires_at
            or cache.bootstrap_in_flight or cache.cache_dir_ready
            or cache.environment_source_owner is not None or journal.source_owner is not None
            or cache.bootstrap_commit_sha != journal.source_commit
            or str(cache.cache_dir) != journal.base_cache_dir or cache.sanitised_name != journal.base_slug
            or cache.cache_dir.is_symlink() or journal.status != 'held'
            or journal.diagnostics.get('stage') not in {'probe_authorization', 'probe_execution', 'probe_preparation'}
            or journal.scope_phase != 'accepted' or journal.scope_contract is None
            or not journal.scope_contract.current or journal.scope_contract.finding_ledger.open_ids()
            or journal.probe_reports or journal.coverage_manifest is not None or journal.target is not None
            or journal.rejected or journal.generation or journal.execution_repairs or journal.executable_parts
            or (journal.finding_ledger is not None and (journal.finding_ledger.records or journal.finding_ledger.reviews))
            or journal.probe_batches >= MAX_PROBE_BATCHES
            or journal.calls >= journal.max_calls or journal.reads >= journal.max_reads
            or any(getattr(cache, key) is not None for key in
                   ('environment_manifest', 'environment_assessment', 'environment_verification',
                    'environment_capabilities', 'environment_runtime_artifacts'))):
        _refuse('pending probe recovery requires an unexpired cleaned pre-candidate attempt',
                code='probe_recovery_invalid')
    if journal.probe_owner is not None:
        try:
            plan = ProbePlan.model_validate(journal.probe_plan)
        except ValidationError:
            _refuse('pending probe plan is invalid', code='probe_recovery_invalid')
        if (plan.digest() != expected_plan_digest or journal.probe_owner != expected_plan_digest
                or plan.source_commit != journal.source_commit
                or plan.inventory_digest != journal.scope_contract.definition.inventory_digest
                or journal.probe_batches != len(journal.probe_abandonments) + 1):
            _refuse('pending probe identity differs', code='probe_recovery_invalid')
        journal.probe_abandonments.append(ProbeAbandonment(
            plan=plan, plan_digest=expected_plan_digest, reason='cleanup_reconciled',
            error_code=journal.last_error,
            recorded_at=moment, cleanup_confirmed=True))
        journal.probe_owner = None
        journal.probe_plan = None
    elif (journal.probe_plan is not None or not journal.probe_abandonments
          or journal.probe_abandonments[-1].plan_digest != expected_plan_digest
          or journal.probe_batches != len(journal.probe_abandonments)):
        _refuse('pending probe recovery has no matching abandoned reservation', code='probe_recovery_invalid')
    else:
        plan = journal.probe_abandonments[-1].plan
    # These additive identities may be absent in older checkpoints. Every retained
    # identity must still match the reserved complete source before any publication.
    for retained in (journal.execution_source, cache.environment_execution_source):
        if retained is None:
            continue
        try:
            identity = ExecutionSourceIdentity.model_validate(retained)
        except ValidationError:
            _refuse('pending probe complete source is invalid', code='probe_recovery_invalid')
        if identity.source_commit != journal.source_commit or identity.digest() != plan.execution_source_digest:
            _refuse('pending probe complete source differs', code='probe_recovery_invalid')
    journal.status = 'discovering'
    journal.last_error = None
    _publish(cache, journal)


def finish_probe(cache: EnvCacheState, report: ProbeReport) -> None:
    """Release ownership only after exact complete evidence and confirmed cleanup."""
    journal = journal_for(cache)
    if journal.probe_plan is None or journal.probe_owner != report.plan_digest:
        _refuse("environment probe ownership mismatch", code="probe_report_invalid")
    plan = ProbePlan.model_validate(journal.probe_plan)
    bound = bind_probe_report(plan, report)
    journal.probe_reports.append(bound.model_dump(mode="json"))
    journal.probe_owner = None
    journal.probe_plan = None
    _publish(cache, journal)


def _activation_failure(result: CheckResult, manifest: EnvironmentManifest) -> bool:
    """Recognize only the runner's bound missing-activation result, never success: a failure of its own, or the
    not_run consequence of a failed install (nare-native-020 held unrepaired when only the failure was known)."""
    return (bool(manifest.activation.path) and result.id == "activation" and result.required
        and (result.status == "fail" or (result.status == "not_run" and result.output.startswith(ACTIVATION_CONSEQUENCE)))
        and result.exit_code is None and result.manifest_digest == manifest.digest() and result.context == "")


PROVENANCE_REFUSED = "env-cache provenance refused"
REFUSAL_OUTPUT_CHARS = 4000


def _provenance_failure(result: CheckResult, manifest: EnvironmentManifest) -> bool:
    """Recognize only the daemon's own provenance refusal result (provenance_refusal_evidence), never success."""
    return (result.id == PROVENANCE and result.required and result.status == "fail" and result.exit_code is None
            and result.manifest_digest == manifest.digest() and (result.output or "").startswith(PROVENANCE_REFUSED))


def provenance_refusal_evidence(cache: EnvCacheState, reason: str) -> dict[str, Any] | None:
    """The passed clean execution plus one failed provenance result naming the refusal, so it can be repaired.

    Dettmore e2e-92 passed the installer and every clean check, then the provenance freeze refused a link out of the
    cache; with no failed result to admit, the attempt held as cleanup_unconfirmed although cleanup was confirmed.
    """
    evidence = cache.environment_verification
    if not isinstance(evidence, dict) or not reason.startswith(PROVENANCE_REFUSED):
        return None
    digest = evidence.get("manifest_digest")
    result = {"id": PROVENANCE, "status": "fail", "required": True, "exit_code": None, "duration_seconds": 0.0,
              "output": reason[:REFUSAL_OUTPUT_CHARS], "output_truncated": len(reason) > REFUSAL_OUTPUT_CHARS,
              "manifest_digest": digest,
              "context": evidence.get("scope", "")}
    data = {key: value for key, value in evidence.items() if key != "passed"}
    data["results"] = [*(item for item in evidence.get("results", []) if item.get("id") != PROVENANCE), result]
    if "image_ref" not in data and cache.environment_capabilities:
        data["image_ref"] = cache.environment_capabilities.get("image_ref")
    return data


def _rejected_evidence(cache: EnvCacheState, data: dict[str, Any]) -> dict[str, Any]:
    # Checked before the allowlist below drops the marker: an incomplete run holds and is never repaired.
    if data.get('runtime_incomplete') or data.get('runtime_cleanup') is False:
        _refuse('execution repair evidence is incomplete', code='execution_evidence_incomplete')
    manifest = accepted_environment(cache)
    if manifest is None:
        _refuse('execution repair requires independent acceptance', code='execution_unaccepted')
    evidence_text = json.dumps({key: data[key] for key in ('platform', 'manifest_digest', 'execution_source_digest', 'scope', 'results',
                                                                    'runtime_digest', 'runtime_phase', 'runtime_artifacts', 'runtime_cleanup',
                                                                    'reused_installs')
                                          if key in data})
    report = (failed_installer_report(evidence_text, cache) if data.get('runtime_phase') == 'installer'
              else execution_report(evidence_text, cache, publish=False))
    target = ExecutionCapabilities.model_validate(cache.environment_capabilities)
    if report.platform != target.platform or (data.get('image_ref') is not None and data['image_ref'] != target.image_ref):
        _refuse('execution repair evidence runtime identity differs', code='execution_identity_differs')
    if not any(result.required and (result.status == 'fail' or stopped_at_limit(result)) for result in report.results):
        _refuse('execution repair requires an actual failed action', code='execution_no_failure')
    known = {command.id for command in [*manifest.install, *manifest.checks]}
    known.update(command.id for service in manifest.services
                 for command in (service.init, service.start, service.health, service.stop) if command is not None)
    if any((result.id not in known and not _activation_failure(result, manifest)
            and not _provenance_failure(result, manifest))
           or (result.status == 'indeterminate' and not stopped_at_limit(result)) for result in report.results):
        _refuse('execution repair evidence is unknown or indeterminate', code='execution_evidence_indeterminate')
    original_digest = hashlib.sha256(report.model_dump_json().encode()).hexdigest()
    for result in report.results:
        result.output = redact_command_text(result.output)
    report = _bounded_report(report)
    if len(report.model_dump_json().encode()) > REPORT_MAX_BYTES:
        _refuse('execution repair report exceeds its bound', code='execution_report_too_large')
    return {'manifest_digest': manifest.digest(), 'manifest': manifest.model_dump(mode='json'),
            'assessment': cache.environment_assessment, 'report': report.model_dump(mode='json'),
            'original_report_digest': original_digest}


def _bounded_report(report: VerificationReport) -> VerificationReport:
    """Each output within the record bound, halved for every output only while the report exceeds its byte bound.

    output_truncated stays the runner's, and becomes true only where this cut something.
    """
    limit = OUTPUT_MAX_CHARS
    while True:
        bounded = report.model_copy(deep=True)
        for result in bounded.results:
            result.output, cut = keep_ends(result.output, limit)
            result.output_truncated = result.output_truncated or cut
        if limit <= OUTPUT_MIN_CHARS or len(bounded.model_dump_json().encode()) <= REPORT_MAX_BYTES:
            return bounded
        limit //= 2


def record_execution_failure(cache: EnvCacheState, report: dict[str, Any], *, cleanup_confirmed: bool,
                             now: float | None = None) -> bool:
    """Only complete failed parent evidence with confirmed cleanup can request repair."""
    journal = journal_for(cache)
    cache.cache_dir_ready = False
    try:
        if journal.target is None or journal.target.model_dump(mode="json") != cache.environment_capabilities:
            _refuse("execution repair target identity changed")
        if journal.status != "executing":
            _refuse("executable repair has no new execution to reject")
        if cleanup_confirmed is not True:
            _refuse('executable repair cleanup was not confirmed', code='cleanup_unconfirmed')
        evidence = _rejected_evidence(cache, report)
        evidence['timing'] = _generation_timing(journal, time.time() if now is None else now)
        journal.rejected.append(evidence)
        budget = _budget(journal, time.time() if now is None else now)
        budget.reserve_repair("execution")
        journal.execution_repairs = budget.execution_repairs
        journal.status = 'repair_pending'
    except (KeyError, TypeError, ValueError, EnvironmentDiscoveryError) as exc:
        journal.status = 'held'
        journal.last_error = redact_state_value(
            exc.code if isinstance(exc, EnvironmentDiscoveryError) else 'invalid_execution_evidence')
        journal.diagnostics = {**journal.diagnostics, 'hold_message': redact_state_value(str(exc)[:500])}
        _publish(cache, journal)
        return False
    else:
        _publish(cache, journal)
        return True


# What a reviewer compares in a rejected manifest: its records and results. Its nested scope contract (reviewers get
# the scope index) and input digests (they get mandatory_evidence) only bloat every review shard's shared prompt.
REVIEW_HISTORY_EXCLUDED = frozenset({"scope_contract", "inputs"})


def review_facts(result: Mapping[str, Any], command: Any) -> dict[str, Any]:
    """How a result ended and its timeout, computed by the daemon for reviewers (issue 376).

    Dettmore resume-012v: a reviewer described a rubycritic check that crashed in 9 s as a 900 s timeout; another
    check in the same execution had been indeterminate at 900 s, and nothing separated the two but the reviewer's
    reading of durations."""
    status, output = result.get("status"), str(result.get("output") or "")
    if status == "pass":
        ended = "passed"
    elif status == "not_run":
        ended = "not_run"
    elif COMMAND_TIMED_OUT in output:
        ended = "timed_out"
    elif COMMAND_CUT_SHORT in output:
        ended = "cut_short_by_deadline"
    elif status == "fail" and result.get("exit_code") is not None:
        ended = "exited_nonzero"
    else:
        ended = "indeterminate"
    facts: dict[str, Any] = {"ended": ended}
    if isinstance(command, dict) and isinstance(command.get("timeout_seconds"), (int, float)):
        facts["timeout_seconds"] = command["timeout_seconds"]
    return facts  # the error line is already in failure_output, from the same bounded excerpt


def execution_review_evidence(rejected: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
    """Each rejected manifest and its results for the review prompt; scope_contract_digest still binds the scope.

    Dettmore e2e-08: the whole rejected manifest (a 387 KB scope contract and 52 KB of input digests) made every
    review shard's prompt 638 KB, past the model's context, and the repaired candidate's review failed with HTTP 400.
    """
    return [{"manifest_digest": entry["manifest_digest"],
             "manifest": {key: value for key, value in entry["manifest"].items() if key not in REVIEW_HISTORY_EXCLUDED},
             "results": [{**{key: result.get(key) for key in ("id", "status", "required", "exit_code", "duration_seconds")},
                          **review_facts(result, _commands_by_id(entry["manifest"]).get(str(result.get("id"))))}
                         for result in entry["report"]["results"]],
             "failure_output": _review_failure_output(entry)}
            for entry in rejected]


HISTORY_MAX_BYTES = 48 * 1024
HISTORY_COMMAND_BYTES = 2048
HISTORY_ENTRY_COMMANDS_BYTES = 8 * 1024
_SUMMARY_IDS = 6


def _commands_by_id(manifest: Mapping[str, Any]) -> dict[str, Any]:
    commands: dict[str, Any] = {}
    for group in ('install', 'checks'):
        for command in manifest.get(group) or []:
            if isinstance(command, dict) and isinstance(command.get('id'), str):
                commands[command['id']] = command
    for service in manifest.get('services') or []:
        for stage in ('init', 'start', 'health', 'stop'):
            command = service.get(stage) if isinstance(service, dict) else None
            if isinstance(command, dict) and isinstance(command.get('id'), str):
                commands[command['id']] = command
    if isinstance(activation := manifest.get('activation'), dict):
        commands['activation'] = activation
    return commands


def _history_line(number: int, changed: list[str], previous_exists: bool, failed: list[Mapping[str, Any]]) -> str:
    if not previous_exists:
        change = 'first execution'
    elif changed:
        change = 'changed ' + ', '.join(changed[:_SUMMARY_IDS]) + (f' and {len(changed) - _SUMMARY_IDS} more'
                                                                   if len(changed) > _SUMMARY_IDS else '')
    else:
        change = 'no command changed'
    failure = (f'{len(failed)} required failed; first error {failed[0]["id"]}: '
               f'{error_line(str(failed[0].get("output") or "")) or "(no output)"}') if failed else 'no required failure'
    return f'attempt {number}: {change}; {failure}'


def repair_attempt_history(rejected: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
    """Every earlier execution of this attempt for a repair's authors: one summary line each, the commands it changed,
    and, for all but the latest (already the execution feedback), its bounded failure output.

    Dettmore e2e-54: reviewers saw every earlier execution, authors only the latest, so each repair started over;
    repair 4 could not see that repairs 2 and 3 had only fixed failures they introduced (a 404 URL, a pipefail abort).
    """
    history: list[dict[str, Any]] = []
    before: dict[str, Any] | None = None
    for number, entry in enumerate(rejected, 1):
        commands = _commands_by_id(entry['manifest'])
        changed = ([] if before is None else
                   sorted(identifier for identifier in commands if commands[identifier] != before.get(identifier)))
        removed = [] if before is None else sorted(set(before) - set(commands))
        results = list(entry['report']['results'])
        failed = [result for result in results if result.get('status') == 'fail' and result.get('required', True)]
        item: dict[str, Any] = {'attempt': number, 'manifest_digest': entry['manifest_digest'],
                                'summary': _history_line(number, changed + removed, before is not None, failed),
                                'failed_ids': [str(result['id']) for result in failed][:MAX_FEEDBACK_RESULTS]}
        if removed:
            item['removed_ids'] = removed[:MAX_FEEDBACK_RESULTS]
        shown: dict[str, Any] = {}
        for identifier in changed:
            text = json.dumps(commands[identifier])
            if len(text.encode()) <= HISTORY_COMMAND_BYTES and len(json.dumps(shown).encode()) + len(text) <= HISTORY_ENTRY_COMMANDS_BYTES:
                shown[identifier] = commands[identifier]
        if shown:
            item['changed_commands'] = shown
        if number < len(rejected):
            item['failure_output'] = _review_failure_output(entry)
        history.append(item)
        before = commands
    # Oldest detail goes first: summaries always stay, then the newest entries' outputs and commands.
    for key in ('failure_output', 'changed_commands'):
        for item in history:
            if len(json.dumps(history).encode()) <= HISTORY_MAX_BYTES:
                return history
            item.pop(key, None)
    return history


def _review_failure_output(entry: Mapping[str, Any]) -> list[dict[str, Any]]:
    """The failed commands' output, bounded exactly as the repair's authors receive it (repair_feedback).

    Dettmore e2e-46/47: given only statuses, a reviewer could not tell whether a repair answered the failure; the
    install-ruby rewrite was judged indeterminate cycle after cycle. The output is the runner's redacted excerpt and
    stays untrusted data, as the history's name says.
    """
    feedback = repair_feedback(entry["manifest_digest"], list(entry["report"]["results"]),
                               install_ids=_install_ids(entry["manifest"]))
    return [{"id": item["id"], "output": item["output"], "output_truncated": item["output_truncated"],
             **{key: item[key] for key in ("error_line", "blocked_by", "probable_cause") if key in item}}
            for item in feedback["results"] if item["status"] in _FEEDBACK_ORDER and item["output"]]


def _install_ids(manifest: Mapping[str, Any]) -> set[str]:
    return {str(command.get("id")) for command in manifest.get("install") or [] if isinstance(command, dict)}


MAX_FEEDBACK_RESULTS = 16
FEEDBACK_FIELD_CHARS = 256
FEEDBACK_ID_CHARS = 128
# Commands that ran and failed carry the reason; not_run results only say a prerequisite did not pass.
_FEEDBACK_ORDER = {'fail': 0, 'indeterminate': 1}
MAX_CAUSE_IDS = 8
MIN_ID_WORD = 3
# Words in an install's id that name an action, not what it installs.
_ACTION_WORDS = frozenset({'install', 'setup', 'build', 'fetch', 'download', 'deps', 'dependencies', 'tools', 'tool',
                           'toolchain', 'env', 'environment', 'cache', 'extract', 'unpack', 'configure', 'prepare',
                           'bootstrap', 'system', 'packages', 'package', 'global', 'local', 'dev', 'runtime', 'lib',
                           'libs', 'bin', 'compile', 'make', 'init', 'link', 'copy', 'write', 'create'})


def _id_words(identifier: str) -> set[str]:
    return {word for word in re.split(r'[^a-z0-9]+', identifier.lower()) if len(word) >= MIN_ID_WORD and word not in _ACTION_WORDS}


def _failure_causes(results: Sequence[Mapping[str, Any]], install_ids: Collection[str]) -> dict[str, dict[str, Any]]:
    """Failures that probably follow from an install that failed earlier in the same execution.

    Dettmore e2e-54: with install-ruby failed, start-maxio's "env: 'ruby': No such file or directory" and a missing
    activation path read as separate faults, and repairs spent effort on symptoms. blocked_by names the required
    installs that had already failed when a check, service or activation step failed; probable_cause names one whose
    id names what this output reports missing. Both are hints from ids and output words, never a verdict.
    """
    failed_installs: list[str] = []
    causes: dict[str, dict[str, Any]] = {}
    for result in results:
        identifier, status = str(result.get('id')), result.get('status')
        if status in _FEEDBACK_ORDER and failed_installs:
            words = set(re.findall(r'[a-z0-9]+', str(result.get('output') or '').lower()))
            named = [install for install in failed_installs if _id_words(install) & words]
            cause: dict[str, Any] = {}
            if identifier not in install_ids:
                cause['blocked_by'] = failed_installs[:MAX_CAUSE_IDS]
            if named:
                cause['probable_cause'] = (f'{named[0]} failed earlier in this execution and this output names what it '
                                           f'installs; repair {named[0]} first')[:FEEDBACK_FIELD_CHARS]
            if cause:
                causes[identifier] = cause
        if identifier in install_ids and status == 'fail' and result.get('required', True):
            failed_installs.append(identifier)
    return causes


def repair_feedback(rejected_digest: str, results: list[dict[str, Any]], *,
                    manifest: EnvironmentManifest | None = None,
                    install_ids: Collection[str] = (), repeated: Sequence[RepeatedFailure] = ()) -> dict[str, Any]:
    """The bounded failures a repair's authors see: failed first, then indeterminate, then not_run, shared fairly
    between the parts that own them, and within the serialized byte bound.

    Dettmore e2e-06: a template refusal left 44 commands not_run and 9 failed; the first 16 in report order were all
    consequences, so no author saw the nine failures or their reason, and the repair changed nothing that mattered.
    Each owner (a check group, or the global part) gets one result per round, its most informative first, so one
    part's many failures never starve another's. Each failed or indeterminate result names its error line, and
    ``repeated`` (repeated_failures) adds the records that failed the same way in the last two executions.
    """
    entries = [(_FEEDBACK_ORDER.get(result['status'], 2), index, result)
               for index, result in enumerate(item for item in results if item['status'] != 'pass')]
    owners = list(dict.fromkeys(part_of(entry[2]['id']) for entry in sorted(entries, key=lambda entry: entry[:2])))
    chosen: list[tuple[int, int, dict[str, Any]]] = []
    for tier in sorted({entry[0] for entry in entries}):
        # Within a tier, owners take turns in report order, so every part's failures arrive before any consequence.
        queues = {owner: [entry for entry in entries if entry[0] == tier and part_of(entry[2]['id']) == owner]
                  for owner in owners}
        for depth in range(max(map(len, queues.values()), default=0)):
            chosen.extend(queues[owner][depth] for owner in owners if depth < len(queues[owner]))
    chosen = sorted(chosen[:MAX_FEEDBACK_RESULTS], key=lambda entry: entry[:2])
    # Copies of a fixed projection, so the journal's rejected report is never altered and every field but the output
    # is bounded: the feedback already names the rejected manifest, so each result's digest is left out.
    if manifest is not None:
        install_ids = {command.id for command in manifest.install}
    causes = _failure_causes(results, install_ids)
    selected = [{**_feedback_projection(entry[2]), **causes.get(str(entry[2]['id']), {})} for entry in chosen]
    feedback: dict[str, Any] = {'rejected_manifest_digest': rejected_digest, 'results': selected}
    if (block := repeated_feedback(repeated)) is not None:
        feedback['repeated_failures'] = block

    def size() -> int:
        return len(json.dumps(feedback).encode())

    def halve_longest(floor: int) -> bool:
        at = max(range(len(selected)), key=lambda position: len(selected[position].get('output') or ''), default=None)
        if at is None or len(selected[at].get('output') or '') <= floor:
            return False
        # From the middle (e2e-54): the runner's leading error excerpt and the output's last lines both stay.
        output, _ = keep_ends(selected[at]['output'], max(floor, len(selected[at]['output']) // 2))
        selected[at] = {**selected[at], 'output': output, 'output_truncated': True}
        return True

    while size() > FEEDBACK_MAX_BYTES:
        # Shorten outputs before dropping anything: every owner keeps its failures and the start of their reasons.
        if halve_longest(FEEDBACK_FIELD_CHARS):
            continue
        counts = Counter(part_of(item['id']) for item in selected)
        owner, count = max(counts.items(), key=lambda pair: (pair[1], pair[0]))
        if count > 1:
            # The least informative result of the owner holding the most; never an owner's last one.
            selected.pop(max(position for position, item in enumerate(selected) if part_of(item['id']) == owner))
            continue
        if halve_longest(0):
            continue
        if (at := max(range(len(selected)), key=lambda position: len(selected[position]['context']), default=None)) is not None \
                and selected[at]['context']:
            selected[at] = {**selected[at], 'context': selected[at]['context'][:len(selected[at]['context']) // 2]}
            continue
        # Still over with every output and context empty: the least informative result goes, even an owner's last.
        selected.pop()
    if manifest is not None:
        _add_import_paths(feedback, manifest, results)
    return feedback


def _add_import_paths(feedback: dict[str, Any], manifest: EnvironmentManifest, results: list[dict[str, Any]]) -> None:
    """Supplementary path comparisons must never displace a failure or shorten its traceback."""
    paths = python_import_paths(manifest, results)
    for item in feedback['results']:
        if item['id'] in paths:
            item['python_import_paths'] = paths[item['id']]
            if len(json.dumps(feedback).encode()) > FEEDBACK_MAX_BYTES:
                del item['python_import_paths']


def _feedback_projection(result: Mapping[str, Any]) -> dict[str, Any]:
    """A result as authors see it. A failed one names its error line, taken before any halving cuts the output
    (Dettmore scope-012: the exception line was gone from the kept output, and only frames were left)."""
    exit_code = result.get('exit_code')
    output = str(result.get('output') or '')
    return {'id': str(result['id'])[:FEEDBACK_ID_CHARS], 'status': result['status'], 'required': bool(result.get('required', True)),
            'exit_code': exit_code if isinstance(exit_code, int) and -2**31 <= exit_code < 2**31 else None,
            'duration_seconds': result.get('duration_seconds', 0), 'output': output,
            'output_truncated': bool(result.get('output_truncated', False)),
            **({'error_line': error_line(output)} if result['status'] in _FEEDBACK_ORDER and output else {}),
            'context': str(result.get('context') or '')[:FEEDBACK_FIELD_CHARS]}


def _generation(journal: RepairJournal) -> str:
    if not journal.generation:
        return journal.base_slug
    if journal.generation > len(journal.rejected):
        _refuse('environment repair generation lacks rejected evidence')
    digest = journal.rejected[journal.generation-1].get('manifest_digest', '')
    if re.fullmatch(r'[0-9a-f]{64}', digest) is None:
        _refuse('environment repair generation identity is invalid')
    if journal.generation_nonce is None:
        _refuse('environment repair generation nonce is missing')
    owner = hashlib.sha256(journal.origin_slug.encode()).hexdigest()[:12]
    return f'{journal.origin_slug[:120]}-{owner}-r{journal.generation}-{journal.generation_nonce}'


def restore_attempt_generation(cache: EnvCacheState, *, interrupted: bool = False) -> None:
    """Restore only a derived cache sibling under the configured cache parent."""
    journal = journal_for(cache)
    name = _generation(journal)
    if (Path(journal.base_cache_dir).parent != cache.cache_dir.parent
            or cache.sanitised_name not in {journal.origin_slug, journal.base_slug, name}):
        _refuse('environment repair generation differs from configured cache parent')
    cache.sanitised_name = name
    cache.cache_dir = (cache.cache_dir.parent / name) if journal.generation else Path(journal.base_cache_dir)
    if interrupted and journal.status == 'executing':
        journal.status = 'held'
        journal.last_error = 'cleanup_unconfirmed'
        _publish(cache, journal)
        cache.cache_dir_ready = False
        cache.last_bootstrap_succeeded = False
        cache.last_bootstrap_error = 'interrupted environment execution requires confirmed cleanup'


# Maintainer ruling (2026-11-04): never start a repair generation the time left cannot carry through discovery, review
# and one execution. Dettmore e2e-54 spent its last 58 minutes on a fifth generation that never reached installation.
REPAIR_TIME_MARGIN_SECONDS = 600
REPAIR_TIME_MARGIN_FRACTION = 0.1
# Before any repair generation has been measured, the first generation's discovery (which includes the scope review)
# overstates a repair's; it is capped at this.
FIRST_REPAIR_DISCOVERY_SECONDS = 1800


def _generation_timing(journal: RepairJournal, now: float) -> dict[str, Any] | None:
    started = journal.generation_started_at if journal.generation else journal.started_at
    executing = journal.executing_started_at
    if started is None or executing is None or not started <= executing <= now:
        return None
    timing = {'generation': journal.generation, 'install_only': journal.generation_install_only,
              'discovery_seconds': round(executing - started, 1), 'execution_seconds': round(now - executing, 1)}
    # nare-native-028: a delta that fell back measured both repairs as one; each is kept apart for the next estimate.
    fallback = journal.fallback_started_at
    if fallback is not None and started <= fallback <= executing:
        timing |= {'delta_seconds': round(fallback - started, 1), 'fallback_seconds': round(executing - fallback, 1)}
    return timing


def _discovery_seconds(timing: Mapping[str, Any], *, delta: bool) -> float:
    """A repair's measured discovery: only its delta part when the next repair starts as a delta, only its full repair
    when it does not, and the whole when it never fell back."""
    split = timing.get('delta_seconds' if delta else 'fallback_seconds')
    return float(split if split is not None else timing['discovery_seconds'])


def _reused(entry: Mapping[str, Any]) -> bool:
    """Whether a rejected execution reused earlier installs (it then ran only the invalidated ones)."""
    report = entry.get('report')
    return bool(report.get('reused_installs')) if isinstance(report, dict) else False


def _consumer_estimate(entry: Mapping[str, Any]) -> float:
    """Estimate a clean verifier from the last run minus install commands, retaining guest startup and teardown."""
    report = entry.get('report') or {}
    if report.get('runtime_phase') != 'installer':
        return 0.0
    elapsed = float(entry['timing']['execution_seconds'])
    installs = {item['id'] for item in entry.get('manifest', {}).get('install', [])}
    install_seconds = sum(float(item.get('duration_seconds', 0)) for item in report.get('results', [])
                          if item['id'] in installs)
    return max(0.0, elapsed - install_seconds)


def repair_time_estimate(rejected: Sequence[Mapping[str, Any]], *, install_only: bool, delta: bool = False,
                         reuse_planned: bool | None = None, margin: float = REPAIR_TIME_MARGIN_SECONDS) -> dict[str, float] | None:
    """Seconds the next repair generation is expected to need, from this attempt's own measured generations.

    Discovery: the latest measured repair of the same kind (install-only or not), else the latest repair, else the
    first generation's, capped. A repair that fell back counts its delta when the next repair is a delta (the fallback
    is gated on its own when it happens) and its full repair otherwise. Execution: the latest execution that installed
    from an empty cache. A reusing execution ran only some installs, and a generation that passes that way still needs
    a clean full run (maintainer ruling 2026-12-05), so it is used only when no full execution was measured. None
    without any measurement.
    """
    measured = [entry for entry in rejected if isinstance(entry.get('timing'), dict)]
    if not measured:
        return None
    timings = [entry['timing'] for entry in measured]
    full = [entry['timing'] for entry in measured if not _reused(entry)]
    repairs = [timing for timing in timings if timing.get('generation')]
    same = [timing for timing in repairs if bool(timing.get('install_only')) == install_only]
    source = (same or repairs or [None])[-1]
    discovery = (_discovery_seconds(source, delta=delta) if source is not None
                 else min(float(timings[0]['discovery_seconds']), FIRST_REPAIR_DISCOVERY_SECONDS))
    execution = float((full or timings)[-1]['execution_seconds'])
    consumer = _consumer_estimate(measured[-1])
    reuse = 0.0
    if reuse_planned is None:
        reuse_planned = _reused(measured[-1])
    if reuse_planned:
        # Before the first reuse, services, checks and VM overhead are the best available lower bound.
        reuse = next((float(entry['timing']['execution_seconds']) for entry in reversed(measured)
                      if _reused(entry)), consumer)
    return {'discovery_seconds': discovery, 'execution_seconds': execution, 'margin_seconds': margin,
            'consumer_seconds': consumer, 'reuse_seconds': reuse,
            'total_seconds': discovery + execution + reuse + consumer + margin}


def _time_margin(journal: RepairJournal) -> float:
    """The margin is 10 minutes, or a tenth of a shorter attempt."""
    return min(REPAIR_TIME_MARGIN_SECONDS, REPAIR_TIME_MARGIN_FRACTION * (journal.expires_at - journal.started_at))


def fallback_time_estimate(journal: RepairJournal) -> float | None:
    """Seconds a full repair a rejected delta falls back to needs through one execution: the latest measured fallback,
    the latest execution and the margin. None until a fallback was measured, and the fallback then runs ungated."""
    timings = [entry['timing'] for entry in journal.rejected if isinstance(entry.get('timing'), dict)]
    fallbacks = [timing for timing in timings if timing.get('fallback_seconds') is not None]
    if not fallbacks:
        return None
    full = [entry['timing'] for entry in journal.rejected
            if isinstance(entry.get('timing'), dict) and not _reused(entry)]
    execution = float((full or timings)[-1]['execution_seconds'])
    reserved = getattr(journal, 'execution_reserve_seconds', 0)
    return float(fallbacks[-1]['fallback_seconds']) + max(reserved, execution) + _time_margin(journal)


@dataclass(frozen=True)
class _RepairKind:
    """What the next generation runs, as far as its time estimate depends on it."""

    install_only: bool
    delta: bool
    reuse_planned: bool | None


def _time_gate(cache: EnvCacheState, journal: RepairJournal, kind: _RepairKind, *, now: float) -> None:
    """Hold early, with the measurements, rather than start a generation that cannot finish.

    An install-only repair (no rediscovery, a smaller closure) is estimated from earlier install-only repairs, so it can
    still fit when a full repair would not.
    """
    install_only, delta = kind.install_only, kind.delta
    margin = _time_margin(journal)
    estimate = repair_time_estimate(journal.rejected, install_only=install_only, delta=delta, margin=margin,
                                    reuse_planned=kind.reuse_planned)
    remaining = journal.expires_at - now
    if estimate is None:
        journal.execution_reserve_seconds = 0
        return
    if remaining >= estimate['total_seconds']:
        journal.execution_reserve_seconds = sum(estimate[k] for k in ('execution_seconds', 'reuse_seconds', 'consumer_seconds'))
        return
    journal.status, journal.last_error = 'held', 'attempt_time_insufficient'
    journal.diagnostics = {**journal.diagnostics, 'time_gate': {**estimate, 'remaining_seconds': round(remaining, 1),
                                                                'install_only': install_only, 'delta': delta}}
    _publish(cache, journal)
    name = 'install-only repair' if install_only else 'repair'
    _refuse(f'stopped early: {round(remaining)} s remain, but the next {name} needs about '
            f'{round(estimate["discovery_seconds"])} s of discovery and review, {round(estimate["execution_seconds"])} s '
            f'for a clean install, {round(estimate["reuse_seconds"])} s for reuse, '
            f'{round(estimate["consumer_seconds"])} s for verification and a {round(margin)} s margin', code='attempt_time_insufficient')


def prepare_repair(cache: EnvCacheState, *, now: float | None = None,
                   reuse_planned: bool | None = None) -> tuple[EnvironmentManifest, dict[str, Any]]:
    """Move a pending repair to a never-used cache generation, retaining rejected proof."""
    journal = journal_for(cache)
    if journal.status != 'repair_pending' or not journal.rejected:
        _refuse('environment repair is not pending')
    if Path(journal.base_cache_dir).parent != cache.cache_dir.parent:
        _refuse('environment repair generation differs from configured cache parent')
    entry = journal.rejected[-1]
    previous = EnvironmentManifest.model_validate(entry['manifest'])
    triage = _triage_or_none(entry)
    install_only = triage is not None and install_only_failure(triage, previous)
    # A repair with a triage starts as a delta; one without runs the full repair.
    _time_gate(cache, journal, _RepairKind(install_only=install_only, delta=triage is not None, reuse_planned=reuse_planned),
               now=time.time() if now is None else now)
    journal.generation = len(journal.rejected)
    journal.generation_nonce = uuid.uuid4().hex[:12]
    journal.generation_started_at = time.time() if now is None else now
    journal.executing_started_at = None
    journal.generation_install_only = install_only
    # Persisted before any author call, so a restart resumes the same closure. Without one the full repair runs.
    journal.repair_triage = triage.model_dump(mode='json') if triage is not None else None
    journal.repair_triage_unavailable = triage is None
    # Each generation starts from delta repair again; a fallback applies to the generation that needed it.
    journal.delta_fallback = False
    journal.fallback_started_at = None
    journal.delta_revisions = 0
    # Maintainer ruling (2026-10-29): each execution repair gets its own schema-correction budget. Construction's review
    # rounds used six of e2e-11's eight, leaving its repair two.
    journal.schema_repairs = 0
    journal.agent_phase_schema_repairs = {}
    journal.reviewer_schema_repairs = 0
    # Maintainer ruling (2026-11-23): coverage revisions too. nare-native-031 held on attempt_coverage_limit in its
    # sixth generation: the first manifest's review used four of the attempt's eight, and five repairs the rest.
    journal.coverage_revisions = 0
    # Maintainer ruling 2026-12-04: the convergence streak is the review loop's, and each generation is a new one.
    journal.review_memory = reset_convergence(journal.review_memory, 'coverage')
    journal.status = 'discovering'
    new_path = cache.cache_dir.parent / _generation(journal)
    if new_path.exists() or new_path.is_symlink():
        _refuse('environment repair generation is not fresh')
    _publish(cache, journal)
    # The live entry may already name the preceding repaired generation.
    if cache.sanitised_name != journal.base_slug:
        cache.sanitised_name = journal.base_slug
    restore_attempt_generation(cache)
    cache.environment_manifest = cache.environment_assessment = cache.environment_verification = None
    cache.environment_runtime_artifacts = None
    cache.rendered_activate_sh = cache.rendered_verify_sh = None
    cache.provenance_digest = None
    cache.cache_dir_ready = False
    feedback = repair_feedback(previous.digest(), entry['report']['results'], manifest=previous,
                               repeated=repeated_failures(journal.rejected))
    if len(json.dumps(feedback).encode()) > FEEDBACK_MAX_BYTES:
        _refuse('environment repair feedback exceeds its bound')
    return previous, feedback


def mark_attempt_ready(cache: EnvCacheState, *, now: float | None = None) -> None:
    """A successful final readiness decision retains all earlier rejected evidence."""
    if cache.environment_attempt is not None:
        if not saved_execution_accepted(cache) or cache.provenance_digest is None:
            _refuse("environment readiness lacks required execution or frozen provenance")
        journal = journal_for(cache)
        _budget(journal, time.time() if now is None else now)
        journal.status = 'ready'
        _publish(cache, journal)


def remaining_seconds(cache: EnvCacheState, *, now: float | None = None) -> float:
    """Return the original deadline's remainder; unknown/held state cannot renew it."""
    journal = journal_for(cache)
    now = time.time() if now is None else now
    _budget(journal, now)
    return journal.expires_at-now


def repair_context(cache: EnvCacheState) -> tuple[EnvironmentManifest | None, dict[str, Any] | None]:
    """Return bounded feedback only after a fresh generation has been prepared."""
    journal = journal_for(cache)
    if not journal.generation or not journal.rejected:
        return None, None
    if journal.status != 'discovering':
        _refuse('environment repair requires a prepared fresh cache generation')
    entry = journal.rejected[-1]
    previous = EnvironmentManifest.model_validate(entry['manifest'])
    return previous, repair_feedback(previous.digest(), entry['report']['results'], manifest=previous,
                                     repeated=repeated_failures(journal.rejected))


def finish_attempt(cache: EnvCacheState, success: bool, evidence: dict[str, Any] | None,
                   *, cleanup_confirmed: bool) -> None:
    """Complete one execution without resetting its journal or rejected history."""
    if cache.environment_attempt is None:
        return
    if success:
        mark_attempt_ready(cache)
        return
    journal = journal_for(cache)
    if journal.status == 'executing':
        record_execution_failure(cache, evidence or {}, cleanup_confirmed=cleanup_confirmed)
    elif journal.status == 'discovering' and journal.last_error not in RESUMABLE_ERRORS:
        journal.status = 'held'
        journal.last_error = 'discovery_refused'
        _publish(cache, journal)


def resumable_attempt(cache: EnvCacheState) -> bool:
    """The attempt stopped for a reason its next run may continue past, with its checkpoints intact."""
    if cache.environment_attempt is None:
        return False
    journal = journal_for(cache)
    return journal.status == 'discovering' and journal.last_error in RESUMABLE_ERRORS


def dispatch_refusal(cache: EnvCacheState, commit: str) -> str | None:
    """Held execution cannot burn another dispatch budget or bypass unknown cleanup."""
    if cache.environment_attempt is None:
        return None
    try:
        journal = journal_for(cache)
    except (ValueError, RuntimeError):
        return "environment attempt journal is invalid; dispatch held"
    if (journal.probe_owner is not None or journal.probe_plan is not None or journal.status == "executing"
            or journal.last_error == "cleanup_unconfirmed" or (journal.status == "held" and journal.source_commit == commit)):
        return "environment attempt is held; confirmed cleanup and a valid repair budget are required"
    return None


def reserve_execution_source(cache: EnvCacheState, owner: str) -> None:
    """Persist temporary source ownership before acquisition can create content."""
    if cache.environment_source_owner is not None:
        _refuse('execution source ownership requires confirmed cleanup', code='cleanup_unconfirmed')
    if cache.environment_attempt is not None:
        journal = journal_for(cache)
        if journal.source_owner is not None:
            _refuse('execution source ownership requires confirmed cleanup', code='cleanup_unconfirmed')
        journal.source_owner = owner
        _publish(cache, journal)
    cache.environment_source_owner = owner


def release_execution_source(cache: EnvCacheState, *, identity: dict[str, Any] | None = None) -> None:
    """Release only after the caller removed its owned temporary source directory."""
    owner = cache.environment_source_owner
    if owner is not None and (Path(owner).exists() or Path(owner).is_symlink()):
        _refuse('execution source cleanup unconfirmed', code='cleanup_unconfirmed')
    if cache.environment_attempt is not None:
        journal = journal_for(cache)
        if journal.source_owner is not None and (Path(journal.source_owner).exists() or Path(journal.source_owner).is_symlink()):
            _refuse('execution source cleanup unconfirmed', code='cleanup_unconfirmed')
        if identity is not None:
            if journal.execution_source is not None and journal.execution_source != identity:
                _refuse('execution source changed within the pinned attempt', code='execution_source_identity')
            journal.execution_source = identity
        journal.source_owner = None
        _publish(cache, journal)
    cache.environment_source_owner = None
