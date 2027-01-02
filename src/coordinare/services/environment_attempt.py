"""Trusted environment attempt failures, shared resource budgets and safe diagnostics."""
from __future__ import annotations

import re
import time
import traceback
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Literal

from coordinare_service_inference.environment.findings import finding_summary

from coordinare.services.conductor_calls import TRUNCATED_FINISH_REASONS
from coordinare.services.model_output_cap import REPETITION_FINISH, phase_output_cap

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable, Iterable, Mapping

    from coordinare_service_inference.environment.findings import FindingLedger
    from coordinare_service_inference.environment.models import EnvironmentManifest
    from coordinare_service_inference.environment.scope import (
        ScopeContract,
        ScopeDefinition,
        SourceAssessmentRecord,
    )
    from coordinare_service_inference.environment.scope_investigation import (
        ScopeInspectionBinding,
        ScopeInspectionResult,
    )

    from coordinare.services.agent_runtime.checkpoint import CheckpointReference
    from coordinare.services.environment_agent import EnvironmentAgentContext
    from coordinare.services.environment_repair_triage import RepairTriage
    from coordinare.services.environment_repeated_failure import RepeatedFailure


MAX_ATTEMPT_SECONDS = 3600
# Maintainer rulings (issue 353): sharded discovery on a self-hosted model may run up to six hours (raised from four
# on 2026-10-29: scope re-review, review rounds, install, a repair and the offline consumer ran past four). Maintainer
# ruling 2026-11-19 (issue 376, nare-native-017 to -019): the ceiling is eight hours, so an acceptance run may ask for
# more than the six the sharded defaults keep; scope and a reviewed manifest alone took up to five.
MAX_SHARDED_ATTEMPT_SECONDS = 8 * 3600
# One phase stays within four hours of an attempt (the config caps manifest_phase_timeout_seconds the same way).
MAX_PHASE_SECONDS = 4 * 3600
# Maintainer ruling 2026-10-31: four execution repairs (Dettmore e2e-33 held with every install but one passing).
# Maintainer decision 2026-11-12 (Dettmore e2e-86, e2e-87): both stopped at four execution repairs with three hours
# left. The attempt deadline and the repair time gate already refuse a repair that cannot finish, so time is the bound.
# Maintainer ruling 2026-11-19 (issue 376, nare-native-021): up to sixteen schema corrections an attempt; 021 passed every
# install and check, then held when its eighth correction ran out with over a thousand calls and three hours left.
REPAIR_LIMITS = {"schema": 16, "coverage": 8, "scope": 8, "execution": 8}
# A native agent session's schema corrections are its own allowance (max_schema_repairs each); the generation's total
# is held to this multiple of it. nare-native-045: reviewers' format slips and one full-repair author's eleven
# one-at-a-time corrections shared sixteen, and the attempt held with 1,489 calls and 3.9 hours left.
SCHEMA_BACKSTOP_FACTOR = 2
# Maintainer ruling 2026-12-07 (Dettmore resume-012p): reviewer phases' schema corrections have their own attempt-wide
# allowance and no longer count against the authors' backstop. In 012p the authors and earlier reviewers spent 31 of
# the 32, and the final reviewer was held on its first correction, before it judged the improved candidate.
REVIEWER_SCHEMA_REPAIRS = 16
# The invalid-evidence accounting version (agent_runtime.evidence_protocol). 2: a session is charged once per model reply
# that made invalid evidence calls, not once per call (nare-native-046: one first reply of 20 parallel calls held).
EVIDENCE_PROTOCOL = 2
MAX_PROBE_BATCHES = 2
# Each execution repair relocates its cache and brings one more probe batch (see reserve_probe_batch).
PROBE_BATCH_CEILING = MAX_PROBE_BATCHES + REPAIR_LIMITS["execution"]
RepairKind = Literal["schema", "coverage", "scope", "execution"]
# "coverage" is the executable review's revision budget (its name predates the split); "scope" is the source scope's.
REPAIR_COUNTERS = {"schema": "schema_repairs", "coverage": "coverage_revisions", "scope": "scope_revisions",
                   "execution": "execution_repairs"}
HOLD_CODES = {"schema": "attempt_schema_limit", "coverage": "attempt_coverage_limit",
              "scope": "attempt_scope_revision_limit", "execution": "attempt_execution_limit"}


class EnvironmentDiscoveryError(RuntimeError):
    """Discovery cannot establish an accepted, evidence-bound environment."""

    def __init__(self, message: str, *, code: str = "environment_discovery_held", global_owned: bool = False,
                 detail: str | None = None, ids: Iterable[str] = ()) -> None:
        super().__init__(message)
        self.code = code
        # The record or criterion ids the message names, for a hold's error_detail: Dettmore resume-012c and 012d held
        # on a bare obligation_removed, and which required records were removed took a transcript rebuild each time.
        # Readers keep only id-shaped values (merge_detail), so this never carries model text into a hold.
        self.ids = tuple(dict.fromkeys(ids))
        # Set when only the global author's records can fix it, even though the message names check ids.
        self.global_owned = global_owned
        # Daemon-composed text safe to journal as the hold's error_detail (never model or command output).
        self.detail = detail
        # Further correctable errors in the same refused reply, returned with this one in a single correction.
        self.extra_feedback: list[dict[str, Any]] = []


CALL_STAT_KEYS = ('calls', 'seconds', 'input_tokens', 'output_tokens', 'cached_tokens', 'length_stops', 'repetition_stops')


@dataclass(frozen=True)
class DiscoveryChatReply:
    text: str
    usage: Mapping[str, int] | None = None
    finish_reason: str | None = None
    error_code: str | None = None
    wire_text: str | None = None
    transport_fallback: str | None = None
    # Why the request returned no usable reply (a bounded name such as http_400 or ReadTimeout) and the output budget
    # it asked for, so a refused budget is reported as one (416).
    error: str | None = None
    max_tokens: int | None = None


_ERROR_NAME = re.compile(r'[A-Za-z0-9_]{1,64}')


def truncation_message(name: str, max_tokens: int) -> str:
    """A reply the output budget cut off is reported as that, never as malformed JSON (416).

    A phase with an output cap of its own was cut off there, so the configured budget is not the one to raise.
    """
    message = f"{name} output was truncated at {max_tokens} tokens"
    if phase_output_cap(name) == max_tokens:
        return message + ", the output cap of that phase"
    return message + "; raise conducting.discovery_max_tokens if the model allows more"


def request_failure_detail(error: str | None, max_tokens: int | None) -> str:
    """What to add to a failed request's message: its bounded name and, for a refused request, the budget (416).

    Only a name made of letters, digits and underscores is repeated, so no provider text reaches the message.
    """
    if error is None or _ERROR_NAME.fullmatch(error) is None:
        return ""
    detail = f": {error}"
    if error == "http_400" and max_tokens is not None:
        detail += (f"; a model whose output cap or context window is below the {max_tokens}-token "
                   "budget refuses it, so set conducting.discovery_max_tokens within them")
    return detail


def failure_detail(exc: BaseException) -> str:
    """Exception class, the innermost frame, and the innermost coordinare frame that called into it (file, function,
    line). Names the producer without echoing its message."""
    frames = traceback.extract_tb(exc.__traceback__)
    def where(frame: traceback.FrameSummary) -> str:
        return f"{frame.filename.rsplit('/', 1)[-1]}:{frame.name}:{frame.lineno}"
    owned = [frame for frame in frames if "/src/coordinare/" in frame.filename]
    return (f"{type(exc).__name__} at {where(frames[-1]) if frames else 'none'}"
            f"; in {where(owned[-1]) if owned else 'none'}")


@dataclass
class AttemptBudget:
    """One monotonic budget across inspection, malformed proposals and fresh reviews."""

    timeout_seconds: float = 600
    max_calls: int = 128
    max_reads: int = 512
    max_schema_repairs: int = 2
    max_coverage_revisions: int = 2
    max_scope_revisions: int = 8
    max_execution_repairs: int = REPAIR_LIMITS["execution"]
    started: float = field(default_factory=time.monotonic)
    calls: int = 0
    calls_completed: int = 0
    reads: int = 0
    # The daemon's own evidence verification (binding and delivering mandatory inputs), counted apart from the model's
    # capped reads. Maintainer ruling 2026-10-30: max_reads limits what the model asks for; verification stays
    # independent per role but is not charged to it (Dettmore e2e-22: 8,100 of 8,188 reads were verification).
    verification_reads: int = 0
    probe_batches: int = 0
    # Repair trials run on a failed generation's trial disk (repair-trial-amendment.md).
    trial_runs: int = 0
    probe_reports: list[dict[str, Any]] = field(default_factory=list, repr=False)
    probe_abandonments: list[dict[str, Any]] = field(default_factory=list, repr=False)
    schema_repairs: int = 0
    coverage_revisions: int = 0
    scope_revisions: int = 0
    execution_repairs: int = 0
    review_context_bytes: int = 0
    mandatory_inputs_required: int = 0
    mandatory_inputs_delivered: int = 0
    inspected_bytes: int = 0
    context_bytes: int = 0
    expected_envelope: Literal["source_tool", "probe", "manifest", "manifest_delta", "assessment", "scope", "scope_assessment",
                               "scope_revision", "shard_summary", "listing_triage", "scope_consolidation", "shard_checks"] = "manifest"
    stage: str = "inventory"
    outcome: str = "held"
    error_code: str | None = None
    # The class and innermost frame behind an invalid_contract hold: never the message, which can carry model text.
    error_detail: str | None = None
    usage: dict[str, int] = field(default_factory=dict)
    # The pre-discovery guest decision: required platforms, triggering paths, and the guest chosen for this environment.
    guest: dict[str, Any] | None = None
    finish_reasons: dict[str, int] = field(default_factory=dict)
    transport_fallbacks: int = 0
    # Diagnostics only: each shard agent has its own correction allowance.
    shard_agents: int = 0
    shard_schema_repairs: int = 0
    metadata_available: bool = False
    validation_codes: list[str] = field(default_factory=list)
    finding_ledger: FindingLedger | None = field(default=None, repr=False)
    scope_investigation_results: list[ScopeInspectionResult] = field(default_factory=list, repr=False)
    scope_investigations: list[ScopeInspectionBinding] = field(default_factory=list, repr=False)
    scope_inputs: dict[str, str] = field(default_factory=dict, repr=False)
    scope_responses: list[dict[str, Any]] = field(default_factory=list, repr=False)
    scope_author_protocol: Literal[4] = 4
    scope_phase: Literal["initial", "investigation", "revision", "review", "accepted"] = "initial"
    scope_revision_base_digest: str | None = None
    # Required criteria an executable review asked to release as a per-run network fetch, pending the scope review.
    release_requests: list[str] = field(default_factory=list, repr=False)
    # Scope exclusions an executable review contests, pending the scope review, and those a scope review has ruled on
    # in this attempt (environment_scope_contest).
    exclusion_contests: list[str] = field(default_factory=list, repr=False)
    exclusion_rulings: list[str] = field(default_factory=list, repr=False)
    scope_definition: ScopeDefinition | None = field(default=None, repr=False)
    # Sharded discovery: plan digest, completed shard summaries and reviewed shard criteria.
    scope_shards: dict[str, Any] | None = field(default=None, repr=False)
    # Per-phase call cost: calls, seconds, input/output/cached tokens and length stops.
    call_stats: dict[str, dict[str, float]] = field(default_factory=dict, repr=False)
    last_finish_reason: str | None = field(default=None, repr=False)
    # An earlier attempt's accepted scope offered for a fresh review, and the record of having adopted one.
    scope_reuse: dict[str, Any] | None = field(default=None, repr=False)
    scope_reused_from: dict[str, Any] | None = field(default=None, repr=False)
    # Divided executable construction: completed global and check-group parts, keyed by what each author was given.
    executable_parts: dict[str, Any] | None = field(default=None, repr=False)
    # Issue 376 (maintainer rulings 2026-12-04): each review loop's per-round open counts and flat streak, resolved
    # findings' input digests, and the parts and reopens a round carried or refused (environment_review_memory).
    review_memory: dict[str, Any] | None = field(default=None, repr=False)
    scope_contract: ScopeContract | None = field(default=None, repr=False)
    scope_findings: FindingLedger | None = field(default=None, repr=False)
    scope_assessment: SourceAssessmentRecord | None = field(default=None, repr=False)
    coverage_manifest: EnvironmentManifest | None = field(default=None, repr=False)
    executed_manifests: list[EnvironmentManifest] = field(default_factory=list, repr=False)
    # Required checks that failed after running, or stopped at the check ceiling, and never passed (retirable_check_ids):
    # only these may be retired.
    retirable_checks: frozenset[str] = frozenset()
    # Required checks and service commands that passed and never failed (passed_command_ids): a full repair puts any
    # its author changes back as they ran (maintainer ruling 2026-12-06), recording each in restored_commands.
    passed_commands: frozenset[str] = frozenset()
    restored_commands: set[str] = field(default_factory=set, repr=False)
    execution_review_evidence: list[dict[str, Any]] = field(default_factory=list, repr=False)
    execution_attempt_history: list[dict[str, Any]] = field(default_factory=list, repr=False)
    # Records that failed the same way in the last two executions (environment_repeated_failure): the delta guard
    # refuses a repair that leaves one as it ran or still runs its failing statement.
    repeated_failures: list[RepeatedFailure] = field(default_factory=list, repr=False)
    # This repair's trial results (environment_repair_trial), shown to its reviewers as untrusted observations.
    trial_observations: list[dict[str, Any]] = field(default_factory=list, repr=False)
    # Failed checks the full repair's author rewrote in place, each mapped to the required check the daemon made of
    # the rewrite (retire_rewrites), so review is told which retirements the daemon made.
    retired_in_place: dict[str, str] = field(default_factory=dict, repr=False)
    # The failed execution's triage while a repair is pending; its closure is the only part a repair may change.
    repair_triage: RepairTriage | None = field(default=None, repr=False)
    # Required checks of the last execution that failed on environment state (environment_failure_class).
    environment_failures: list[Any] = field(default_factory=list, repr=False)
    # Required checks the last execution stopped at their timeout (environment_failure_class.timed_out_checks).
    timed_out_checks: frozenset[str] = field(default_factory=frozenset, repr=False)
    # Required installs and checks the last execution ran that exited non-zero (environment_failure_class.failed_commands).
    failed_commands: list[Any] = field(default_factory=list, repr=False)
    # Whether this attempt authors a delta, and whether a delta already fell back to the full repair (persisted).
    repair_delta: bool = field(default=False, repr=False)
    delta_fallback: bool = False
    # The trusted code of the failure that made a delta repair fall back to the full repair, for the attempt summary.
    delta_fallback_code: str | None = None
    # nare-native-038: what the rejected delta's merge said (daemon-composed: codes and ids only), which the full
    # repair's own outcome would otherwise overwrite.
    delta_fallback_detail: str | None = None
    # nare-native-028: wall-clock time (time.time()) the delta fell back, so the repair timing splits delta from full
    # repair; and the seconds a full repair is measured to need, which gates the fallback itself (persisted).
    delta_fallback_at: float | None = None
    fallback_estimate_seconds: float | None = None
    # Revision rounds a review-rejected delta has had before the full repair takes over (persisted).
    delta_revisions: int = 0
    # Merge corrections each delta part has had, by part name (global or a group prefix): each keys the part's saved
    # reply apart, so the reply the merge refused is never replayed as its correction. Shown in the attempt summary.
    delta_merge_corrections: dict[str, int] = field(default_factory=dict)
    # Maintainer ruling 2026-12-06: per execution repair round, the parts re-authored and the parts carried pinned as
    # reviewed, with each recorded expansion (environment_narrow_repair). Persisted and shown in the attempt summary.
    repair_rounds: list[dict[str, Any]] = field(default_factory=list, repr=False)
    # Issue 376, maintainer ruling 2026-11-29: a reviewed resume whose saved manifest failed current admission and that
    # spent an execution repair on authoring a replacement. The refused codes and record ids and the correction its
    # authors receive; nothing executed. Persisted once and never removed, so a provider resume never charges twice.
    admission_repair: dict[str, Any] | None = field(default=None, repr=False)
    agent_usage_receipts: set[str] = field(default_factory=set, repr=False)
    agent_usage_unknown: int = 0
    agent_compactions: int = 0
    agent_retries: int = 0
    # Required-read turns the runtime delivered itself, without a model call (in-process diagnostics, not persisted).
    # A forced continue_required_reads request was 807 of 1,134 model calls in a 7.6h run and decided nothing.
    agent_runtime_reads: int = 0
    agent_evidence_protocol: int = EVIDENCE_PROTOCOL
    agent_evidence_errors: int = 0
    agent_evidence_error_receipts: set[str] = field(default_factory=set, repr=False)
    # Each (session, turn) already charged against its session's allowance.
    agent_evidence_turn_receipts: set[str] = field(default_factory=set, repr=False)
    # nare-native-042: per agent session (its phase key), the invalid evidence calls it made. The allowance is each
    # session's own: a fresh divided scope ran 35 sessions, and the merge reviewer's one slip, after shard agents had
    # spent seven, held the attempt.
    agent_evidence_phase_errors: dict[str, int] = field(default_factory=dict, repr=False)
    # Per native agent session (its phase key), the schema corrections it was charged this generation.
    agent_phase_schema_repairs: dict[str, int] = field(default_factory=dict, repr=False)
    # Reviewer phases' charged schema corrections across the attempt (REVIEWER_SCHEMA_REPAIRS), counted apart from
    # schema_repairs (the authors'), and the native session keys of reviewer phases, which charge it.
    reviewer_schema_repairs: int = 0
    reviewer_sessions: set[str] = field(default_factory=set, repr=False)
    # Native repair phases stopped early on the same refusal repeated (maintainer ruling 2026-12-06): phase, role,
    # codes and ids only.
    repeated_refusals: list[dict[str, Any]] = field(default_factory=list, repr=False)
    # A debug resume's operator edit (environment_operator_edit.operator_edit_record): the edited ids, the reason and
    # each record as edited. None in every fresh and reviewed run.
    operator_edit: dict[str, Any] | None = field(default=None, repr=False)
    # Operator-edited records a repair author changed and the daemon put back as edited (maintainer ruling 2026-12-08).
    operator_edit_restored: set[str] = field(default_factory=set, repr=False)
    # Native model requests resent for an HTTP status nare's shared rule does not resend (a gateway 500), by status.
    agent_retry_statuses: dict[str, int] = field(default_factory=dict, repr=False)
    agent_checkpoints: dict[str, CheckpointReference] = field(default_factory=dict, repr=False)
    agent_phase_calls: dict[str, int] = field(default_factory=dict, repr=False)
    # Per author (discovery, its global part, each check group): the source files, by digest, it read in full in an
    # earlier pass of this attempt. nare-native-028: authors re-read every bound file on every pass (8 passes, 23-51%
    # of wall time). A later pass is not made to read them again; they stay available on demand.
    author_reads: dict[str, dict[str, str]] = field(default_factory=dict, repr=False)
    agent_context: EnvironmentAgentContext | None = field(default=None, repr=False)
    checkpoint: Callable[[], Awaitable[None]] | None = field(default=None, repr=False)

    def __post_init__(self) -> None:
        if (not 0 < self.timeout_seconds <= MAX_SHARDED_ATTEMPT_SECONDS or self.max_calls < 1 or self.max_reads < 1
                or any(not 0 <= getattr(self, "max_" + counter) <= REPAIR_LIMITS[kind] for kind, counter in REPAIR_COUNTERS.items())):
            message = "environment discovery budget limits are invalid"
            raise ValueError(message)

    @property
    def deadline(self) -> float:
        return self.started + self.timeout_seconds

    def check(self) -> None:
        if time.monotonic() >= self.deadline:
            message = "environment discovery budget deadline exceeded"
            raise EnvironmentDiscoveryError(message, code="attempt_deadline")

    def reserve_call(self) -> None:
        self.check()
        if self.calls >= self.max_calls:
            message = "environment discovery budget model call limit exceeded"
            raise EnvironmentDiscoveryError(message, code="attempt_call_limit")
        self.calls += 1

    def admit_probe_batch(self) -> None:
        self.check()
        # An execution repair relocates its cache and must observe it with a fresh probe batch, so each repair
        # brings one: with a fixed two, v40's second permitted execution repair could never start.
        if self.probe_batches >= MAX_PROBE_BATCHES + self.execution_repairs:
            message = "environment probe batch limit exceeded"
            raise EnvironmentDiscoveryError(message, code="attempt_probe_limit")

    def reserve_probe_batch(self) -> None:
        self.admit_probe_batch()
        self.probe_batches += 1

    def reserve_reads(self, count: int, *, verification: bool = False) -> None:
        self.check()
        if verification:
            if type(count) is not int or count < 1:
                message = "environment discovery verification read count is invalid"
                raise EnvironmentDiscoveryError(message, code="attempt_read_limit")
            self.verification_reads += count
            return
        if type(count) is not int or count < 1 or self.reads + count > self.max_reads:
            message = "environment discovery budget file read limit exceeded"
            raise EnvironmentDiscoveryError(message, code="attempt_read_limit")
        self.reads += count

    @property
    def repairs(self) -> int:
        """Aggregate diagnostics only; authorization uses category-specific counters."""
        return self.schema_repairs + self.coverage_revisions + self.scope_revisions + self.execution_repairs

    def schema_repairs_left(self, session: str | None = None) -> int:
        """Corrections left: a native session's own allowance within the generation backstop, or, without a session,
        the generation's max_schema_repairs as before."""
        if session is None:
            return max(0, self.max_schema_repairs - self.schema_repairs)
        own = self.max_schema_repairs - self.agent_phase_schema_repairs.get(session, 0)
        if session in self.reviewer_sessions:
            return max(0, min(own, REVIEWER_SCHEMA_REPAIRS - self.reviewer_schema_repairs))
        return max(0, min(own, SCHEMA_BACKSTOP_FACTOR * self.max_schema_repairs - self.schema_repairs))

    def charge_schema(self, session: str | None = None) -> None:
        if session is not None and session in self.reviewer_sessions:
            self.reviewer_schema_repairs += 1
        else:
            self.schema_repairs += 1
        if session is not None:
            self.agent_phase_schema_repairs[session] = self.agent_phase_schema_repairs.get(session, 0) + 1

    def reserve_repair(self, kind: RepairKind, *, session: str | None = None) -> None:
        self.check()
        counter = REPAIR_COUNTERS[kind]
        exhausted = (self.schema_repairs_left(session) <= 0 if kind == "schema"
                     else getattr(self, counter) >= getattr(self, "max_" + counter))
        if exhausted:
            message = f"environment discovery {kind} repair limit exceeded"
            raise EnvironmentDiscoveryError(message, code=HOLD_CODES[kind])
        if kind == "schema":
            self.charge_schema(session)
        elif kind == "coverage":
            self.coverage_revisions += 1
        elif kind == "scope":
            self.scope_revisions += 1
        else:
            self.execution_repairs += 1

    async def flush(self) -> None:
        """Persist reservations before calling a model, source reader or executor."""
        self.check()
        if self.checkpoint is not None:
            await self.checkpoint()
        self.check()

    def record_reply(self, reply: str | DiscoveryChatReply, *, phase: str | None = None,
                     seconds: float | None = None) -> str:
        self.calls_completed += 1
        self.last_finish_reason = reply.finish_reason if isinstance(reply, DiscoveryChatReply) else None
        if phase is not None:
            self._record_call(phase, reply, seconds)
        if isinstance(reply, str):
            return reply
        if not isinstance(reply, DiscoveryChatReply):
            message = "model reply has unsupported metadata"
            raise EnvironmentDiscoveryError(message, code="model_reply_invalid")
        self.transport_fallbacks += reply.transport_fallback is not None
        if reply.error_code is not None:
            message = ("environment model provider rejected or failed the request"
                       + request_failure_detail(reply.error, reply.max_tokens))
            if reply.finish_reason in TRUNCATED_FINISH_REASONS and reply.max_tokens is not None:
                # A cut-off reply cannot be decoded either, and is reported as cut off (416).
                message = truncation_message(phase or "discovery", reply.max_tokens)
            raise EnvironmentDiscoveryError(message, code="provider_request_failed")
        self.metadata_available |= reply.usage is not None or reply.finish_reason is not None
        for key, value in (reply.usage or {}).items():
            if (key in {"input", "output", "input_tokens", "output_tokens", "cache_read", "cache_write"}
                    and type(value) is int and 0 <= value <= 10**12):
                self.usage[key] = self.usage.get(key, 0) + value
        if reply.finish_reason in {"stop", "length", "tool_calls", "content_filter", "function_call", REPETITION_FINISH}:
            self.finish_reasons[reply.finish_reason] = self.finish_reasons.get(reply.finish_reason, 0) + 1
        return reply.text

    def _record_call(self, phase: str, reply: str | DiscoveryChatReply, seconds: float | None) -> None:
        """Per-phase cost: where an attempt's time and tokens go, from trusted counters only."""
        stats = self.call_stats.setdefault(phase[:64], dict.fromkeys(CALL_STAT_KEYS, 0))
        stats['calls'] += 1
        stats['seconds'] = round(stats['seconds'] + max(0.0, seconds or 0.0), 3)
        if isinstance(reply, DiscoveryChatReply):
            usage = reply.usage or {}
            for key, names in (('input_tokens', ('input', 'input_tokens')), ('output_tokens', ('output', 'output_tokens')),
                               ('cached_tokens', ('cache_read',))):
                stats[key] += sum(value for name in names if type(value := usage.get(name)) is int and 0 <= value <= 10**12)
            stats['length_stops'] += reply.finish_reason == 'length'
            stats['repetition_stops'] = stats.get('repetition_stops', 0) + (reply.finish_reason == REPETITION_FINISH)

    def summary(self) -> dict[str, Any]:
        """Only trusted stages/codes, counters and allowlisted provider metadata escape."""
        from coordinare.services.environment_review_memory import (
            convergence_summary,
        )

        return {**finding_summary(self.finding_ledger),
                **{"scope_" + key: value for key, value in finding_summary(self.scope_findings).items()},
                "scope_criterion_count": len(self.scope_definition.criteria) if self.scope_definition is not None else 0,
                "scope_review_count": len(self.scope_findings.reviews) if self.scope_findings is not None else 0,
                "scope_contract_digest": self.scope_contract.digest() if self.scope_contract is not None else None, "stage": self.stage, "outcome": self.outcome, "error_code": self.error_code,
                "delta_fallback_code": self.delta_fallback_code, "delta_fallback_detail": self.delta_fallback_detail, "delta_revisions": self.delta_revisions, "delta_merge_corrections": dict(self.delta_merge_corrections), "repair_rounds": [dict(entry) for entry in self.repair_rounds], "error_detail": self.error_detail, "guest": self.guest,
                "elapsed_seconds": round(time.monotonic() - self.started, 3),
                "probe_batches": self.probe_batches, "abandoned_probe_batches": len(self.probe_abandonments),
                "max_probe_batches": MAX_PROBE_BATCHES, "calls": self.calls, "calls_completed": self.calls_completed, "reads": self.reads,
                "verification_reads": self.verification_reads,
                "repairs": self.repairs, **{name: getattr(self, name) for counter in REPAIR_COUNTERS.values()
                    for name in (counter, "max_" + counter)}, "inspected_bytes": self.inspected_bytes,
                "context_bytes": self.context_bytes, "review_context_bytes": self.review_context_bytes,
                "mandatory_inputs_required": self.mandatory_inputs_required,
                "mandatory_inputs_delivered": self.mandatory_inputs_delivered,
                "remaining_seconds": round(max(0, self.deadline - time.monotonic()), 3), "usage": dict(self.usage),
                "finish_reasons": dict(self.finish_reasons), "metadata_available": self.metadata_available,
                "transport_fallbacks": self.transport_fallbacks,
                "agent_usage_unknown": self.agent_usage_unknown, "agent_compactions": self.agent_compactions,
                "agent_retries": self.agent_retries, "agent_runtime_reads": self.agent_runtime_reads,
                "invalid_evidence_calls": self.agent_evidence_errors,
                "shard_agents": self.shard_agents, "shard_schema_repairs": self.shard_schema_repairs,
                "max_phase_schema_repairs": max(self.agent_phase_schema_repairs.values(), default=0),
                "reviewer_schema_repairs": self.reviewer_schema_repairs,
                "max_reviewer_schema_repairs": REVIEWER_SCHEMA_REPAIRS,
                "validation_codes": list(self.validation_codes),
                "call_stats": {phase: dict(stats) for phase, stats in self.call_stats.items()},
                "scope_reused_from": self.scope_reused_from, "repeated_refusals": [dict(entry) for entry in self.repeated_refusals],
                "restored_commands": sorted(self.restored_commands),
                "operator_edit_restored": sorted(self.operator_edit_restored),
                "agent_retry_statuses": dict(self.agent_retry_statuses),
                **convergence_summary(self.review_memory)}
