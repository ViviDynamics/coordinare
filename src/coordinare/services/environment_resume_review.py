"""Gating resume (issue 376): a saved accepted manifest, rebound to this run and independently reviewed again here.

Maintainer ruling 2026-11-28: a resumed acceptance run may count toward the ship gate only when its contract was
accepted in that run. The saved manifest's model-owned records are kept exactly; everything the daemon binds is bound
again, as discovery binds an authored candidate: this run's capabilities and runtime policy, the source scope reviewed
afresh in this run, and the inputs that scope rests on. The rebound manifest then meets current admission (a saved
manifest that a current rule refuses, such as the 900 s check ceiling, holds before any model call) and a fresh,
independent coverage review. Nothing is authored: a scope or coverage review that does not accept holds.

Admission repair (maintainer ruling 2026-11-29): when current admission refuses the saved manifest (nare-native-047
attempt-002 gave two checks 3600 s and 1800 s, over the 900 s ceiling) and the run allows an execution repair, the
resume spends one on repairing the refused records instead of holding. The repair is closure-limited (maintainer
ruling 2026-11-29, after nare-review-001's full repair rewrote the saved manifest's working installs, added a dockerd
service and was rejected): it is discovery's delta repair over the saved manifest, whose closure is the admission
closure (environment_repair_triage.admission_closure), the refused records and the criteria and requirements that
list them, never an execution triage. Every other install, check, service, activation entry and requirement stays
exactly as the saved, previously reviewed manifest has it: a change is put back (and shown to review as
daemon_restored_records), an addition dropped, and the closure guard refuses anything else. Its authors receive the
refusal as an admission correction (code, guidance, named ids); nothing executed in this run, so nothing is recorded
as executed and no command is fixed. The candidate then meets current admission and a fresh executable review, with
one delta revision round. A rejected closure-limited repair holds as resume_review_held: a reviewed resume never
falls back to the full repair. With no execution repair allowed, or a refusal that names no record of the saved
manifest, the resume holds as resume_admission_refused.

What the fresh reviewers do not see:
- the source run's finding ledger and review parts (this run's attempt starts with none), and
- the source run's probe reports. Each binds the capabilities its plan ran on, including the carrier image this run
  rebuilt; select_current_probe_reports refuses a report whose runtime differs, and rewriting its binding would claim
  observations no guest made on this run's image. They are dropped, so the reviewers judge without probe evidence.

The source run's scope definition is reused, never authored again, but its review is not: maintainer ruling 2026-11-28,
all scope gate evidence comes from the resumed run. The seed drops every earlier reviewer's reads and reviewed-criteria
record (environment_scope_reuse.without_reused_reviews), so every scope part and the merge review run afresh here.
An operator restart and --reuse-scope-from still carry them.
"""
from __future__ import annotations

import contextlib
import hashlib
import json
from dataclasses import replace
from typing import TYPE_CHECKING, Any, Unpack, cast

from coordinare_service_inference.environment.findings import FindingLedger
from coordinare_service_inference.environment.models import (
    EnvironmentManifest,
    EnvironmentManifestProposal,
    validate_current_coverage,
)
from coordinare_service_inference.environment.static_rules import validate_static_rules
from pydantic import ValidationError
from pydantic_core import PydanticCustomError

from coordinare.services.environment_admission import _checked_inventory, _validation_feedback
from coordinare.services.environment_attempt import HOLD_CODES, EnvironmentDiscoveryError
from coordinare.services.environment_construction import (
    ReviewedConstruction,
    ScopeReopenedError,
    assemble_manifest,
)
from coordinare.services.environment_delta import DELTA_FALLBACK
from coordinare.services.environment_discovery import (
    DiscoveryLimits,
    _Attempt,
    _carrier_rules,
    _discover_attempt,
    _DiscoveryOptionKeywords,
    _DiscoveryOptions,
    _divided_construction,
    _Inspection,
    _json,
    _missing_urls,
    _phase_chat,
    _review,
    _safe_id,
    _validated_assessment,
    attempt_identity,
    attempt_outcome,
)
from coordinare.services.environment_probes import select_current_probe_reports
from coordinare.services.environment_repair_triage import admission_closure
from coordinare.services.environment_scope_reuse import (
    UNREVIEWED_MODE,
    adopt_reused_scope,
    without_reused_reviews,
)

if TYPE_CHECKING:
    from collections.abc import Iterator, Mapping, Sequence

    from coordinare_service_inference.environment.models import (
        CoverageAssessment,
        ExecutionCapabilities,
    )
    from coordinare_service_inference.environment.scope import ScopeContract

    from coordinare.services.environment_attempt import AttemptBudget
    from coordinare.services.environment_discovery import ChatJson, Fetch

# The fields discovery binds to an authored candidate; a gating resume binds each again and keeps every other field.
REBOUND_FIELDS = frozenset({'runtime', 'capabilities_digest', 'scope_contract', 'scope_contract_digest', 'inputs'})
# A fresh reviewer that reads a source outside the reviewed scope reopens it; the unchanged manifest is bound to the
# scope reviewed again and reviewed afresh, at most this many times, before the resume holds.
MAX_SCOPE_REOPENINGS = 2


def _held(message: str, detail: str, code: str = 'resume_review_held') -> EnvironmentDiscoveryError:
    return EnvironmentDiscoveryError(message, code=code, detail=detail[:500])


def saved_proposal(manifest: EnvironmentManifest) -> EnvironmentManifestProposal:
    """The model-owned records of a saved manifest, as its authors proposed them."""
    fields = set(EnvironmentManifestProposal.model_fields) - {'runtime_endpoints'}
    data = manifest.model_dump(mode='json', include=fields)
    data['runtime_endpoints'] = ([endpoint.model_dump(mode='json') for endpoint in manifest.runtime.endpoints]
                                 if manifest.runtime is not None else [])
    return EnvironmentManifestProposal.model_validate(data)


def _admission_detail(exc: Exception) -> str:
    """The refused rule and the record ids it names; never model text."""
    if isinstance(exc, PydanticCustomError):
        context = exc.context or {}
        named = context.get('command_ids') or ([context['command_id']] if context.get('command_id') else [])
        ids = ','.join(_safe_id(str(identifier)) for identifier in named) if isinstance(named, list) else ''
        return exc.type + (': ' + ids if ids else '')
    if isinstance(exc, ValidationError):
        return ','.join(dict.fromkeys(str(error['type']) for error in exc.errors(include_url=False, include_input=False)))
    return getattr(exc, 'code', type(exc).__name__)


def _admission_corrections(exc: Exception) -> list[dict[str, Any]]:
    """The refusal as an admission correction reaches authors (code, guidance, named ids); never model text."""
    if isinstance(exc, PydanticCustomError):
        exc = ValidationError.from_exception_data('EnvironmentManifestProposal', [{'type': exc, 'loc': (), 'input': None}])
    if isinstance(exc, ValidationError):
        return _validation_feedback(exc)
    return [{'location': [], 'code': getattr(exc, 'code', 'invalid_contract_value')}]


def admission_repair_record(saved: EnvironmentManifest, refusal: EnvironmentDiscoveryError) -> dict[str, Any]:
    """What an admission repair records and its authors receive: the refused manifest, codes and named record ids.

    Daemon-composed only. It is not execution evidence: nothing in the refused manifest ran in this run.
    """
    errors = [dict(error) for error in refusal.extra_feedback]
    named = list(dict.fromkeys(_safe_id(str(identifier)) for error in errors
                               for identifier in (error.get('command_ids') or ([error['command_id']]
                                                                               if error.get('command_id') else []))))
    checks = {check.id for check in saved.checks}
    return {'refused_manifest_digest': saved.digest(), 'stage': 'current_admission', 'detail': refusal.detail,
            'codes': sorted({str(error['code']) for error in errors}), 'record_ids': named,
            'check_ids': [identifier for identifier in named if identifier in checks],
            'feedback': {'refused_manifest_digest': saved.digest(), 'stage': 'current_admission', 'errors': errors}}


def admit_rebound(saved: EnvironmentManifest, *, scope: ScopeContract, capabilities: ExecutionCapabilities,
                  budget: AttemptBudget) -> EnvironmentManifest:
    """Bind the saved manifest to ``scope`` and this run's capabilities, then apply current admission.

    The binding is discovery's own (assemble_manifest), over the saved records and every input the saved manifest and
    the reviewed scope read; the carrier's static rules (among them the 900 s check ceiling) follow. A refusal holds
    as resume_admission_refused, naming the rule and the ids it names. Anything but the bound fields changing holds as
    resume_rebind_refused.
    """
    if (saved.runtime is None) != (capabilities.runtime is None) or (
            saved.runtime is not None and capabilities.runtime is not None
            and saved.runtime.policy.identity.guest_platform != capabilities.runtime.identity.guest_platform):
        message = 'the saved manifest was accepted for a target of another kind or guest platform'
        raise EnvironmentDiscoveryError(message, code='resume_rebind_refused')
    inputs = dict(saved.inputs)
    for path, digest in scope.all_inputs.items():
        if inputs.setdefault(path, digest) != digest:
            message = 'the reviewed scope read a source the saved manifest read at another digest'
            raise EnvironmentDiscoveryError(message, code='source_identity')
    try:
        manifest = assemble_manifest(saved_proposal(saved), scope=scope, capabilities=capabilities,
                                     source_identity=(saved.symphony_name, saved.source_commit), inspected=inputs)
        validate_static_rules(manifest.install, manifest.activation, capabilities.platform,
                              **_carrier_rules(manifest, capabilities, budget))
    except (ValidationError, PydanticCustomError, EnvironmentDiscoveryError) as exc:
        detail = _admission_detail(exc)
        message = 'the rebound manifest fails current admission: ' + detail
        refused = EnvironmentDiscoveryError(message, code='resume_admission_refused', detail=detail)
        refused.extra_feedback = _admission_corrections(exc)
        raise refused from None
    kept = manifest.model_dump(mode='json', exclude=set(REBOUND_FIELDS))
    if (kept != saved.model_dump(mode='json', exclude=set(REBOUND_FIELDS))
            or (saved.runtime.endpoints if saved.runtime is not None else [])
               != (manifest.runtime.endpoints if manifest.runtime is not None else [])
            or manifest.scope_contract is None or saved.scope_contract is None
            or manifest.scope_contract.definition.digest() != saved.scope_contract.definition.digest()):
        message = 'rebinding changed a field other than the daemon-bound ones'
        raise EnvironmentDiscoveryError(message, code='resume_rebind_refused')
    return manifest


@contextlib.contextmanager
def _no_revisions(budget: AttemptBudget, *, coverage: bool = True) -> Iterator[None]:
    """No revision is authored: a review that asks for one finds none left. The journal keeps its own limits.

    An admission repair (``coverage=False``) authors its manifest and may revise it as discovery does; its scope is
    still reviewed, never authored.
    """
    limits = budget.max_scope_revisions, budget.max_coverage_revisions
    budget.max_scope_revisions = budget.scope_revisions
    if coverage:
        budget.max_coverage_revisions = budget.coverage_revisions
    try:
        yield
    except EnvironmentDiscoveryError as exc:
        if exc.code == HOLD_CODES['scope']:
            message = 'the fresh source scope review did not accept the reused scope'
            raise _held(message, 'scope review: revise') from None
        raise
    finally:
        budget.max_scope_revisions, budget.max_coverage_revisions = limits


class _FixedScopeConstruction(ReviewedConstruction):
    """Construction whose scope is reviewed but never authored, and whose manifest is never re-authored."""

    saved_definition_digest: str = ''

    async def prepare(self, inputs: dict[str, str] | None = None) -> ScopeContract:
        scope = await super().prepare(inputs)
        if scope.definition.digest() != self.saved_definition_digest:
            message = 'the fresh scope review produced another definition'
            raise _held(message, 'scope definition changed')
        return scope

    async def observe_sources(self, inputs: dict[str, str]) -> None:
        """As discovery's, without charging a coverage revision: no candidate is re-authored, the unchanged manifest
        is only bound to the scope reviewed again."""
        scope = self.require_scope()
        if any(scope.all_inputs.get(path, digest) != digest for path, digest in inputs.items()):
            message = 'source evidence differs from reviewed scope'
            raise EnvironmentDiscoveryError(message, code='source_identity')
        additional = {path: digest for path, digest in inputs.items() if path not in scope.all_inputs}
        if not additional:
            return
        self.retain_inputs(additional)
        self.budget.scope_contract = None
        self.budget.scope_phase = 'review'
        self.budget.scope_revision_base_digest = None
        await self.budget.flush()
        await self.prepare()
        raise ScopeReopenedError


class _AdmissionRepairConstruction(_FixedScopeConstruction):
    """An admission repair's construction: its scope is the reused one, reviewed afresh and never authored, but its
    manifest is authored, so a source read outside that scope is kept as discovery keeps it: an input of the manifest
    review, with the reviewed scope standing."""

    async def observe_sources(self, inputs: dict[str, str]) -> None:
        await ReviewedConstruction.observe_sources(self, inputs)


def _require_reused_scope(budget: AttemptBudget, saved: EnvironmentManifest, *, commit: str,
                          paths: Sequence[str]) -> str:
    """The source run's accepted scope, offered for a fresh review; its definition digest. Never authored here."""
    if budget.scope_reuse is not None:
        if budget.scope_reuse.get(UNREVIEWED_MODE):
            # Only a debug resume adopts a scope unreviewed; a reviewed resume's scope always meets a fresh review.
            message = 'a reviewed resume cannot adopt a scope without review'
            raise _held(message, 'unreviewed scope', code='resume_scope_unavailable')
        # Unconsumed, so not yet reviewed in this attempt: no earlier part review may stand for this run's.
        budget.scope_reuse = without_reused_reviews(budget.scope_reuse)
    adopt_reused_scope(budget, commit=commit, paths=paths)
    current = budget.scope_contract.definition if budget.scope_contract is not None else budget.scope_definition
    if saved.scope_contract is None or current is None:
        message = 'the source run offers no reusable accepted scope for a fresh review'
        raise _held(message, 'no reusable scope', code='resume_scope_unavailable')
    digest: str = saved.scope_contract.definition.digest()
    if current.digest() != digest:
        message = 'the reusable scope differs from the scope the saved manifest was accepted against'
        raise _held(message, 'scope definition differs', code='resume_scope_unavailable')
    return digest


async def _review_once(attempt: _Attempt, saved: EnvironmentManifest, scope: ScopeContract,
                       ) -> tuple[EnvironmentManifest, CoverageAssessment]:
    """Bind the saved manifest to the reviewed scope, admit it, and review it once, freshly and independently."""
    budget, capabilities = attempt.budget, attempt.construction.capabilities
    manifest = admit_rebound(saved, scope=scope, capabilities=capabilities, budget=budget)
    attempt.identity = attempt_identity(attempt.construction, attempt.discovery, attempt.construction.source_identity,
                                        attempt.inventory)
    attempt.messages[1:] = [{'role': 'user', 'content': _json(attempt.identity)}]
    build = _divided_construction(scope, attempt)
    attempt.missing_urls = await _missing_urls(attempt, manifest)
    data, reads = await _review(attempt, build, manifest)
    assessment = _validated_assessment(data, reads, manifest, require_accept=False, ledger=budget.finding_ledger)
    budget.finding_ledger = assessment.finding_ledger
    await budget.flush()
    if assessment.verdict == 'revise':
        ledger = cast('FindingLedger', assessment.finding_ledger)
        open_ids = ','.join(sorted(ledger.open_ids()))
        message = 'the fresh executable review did not accept the rebound manifest'
        raise _held(message, 'executable review: revise' + (f'; open {open_ids}' if open_ids else ''))
    if data.get('capability_unavailable'):
        message = 'required execution capability is unavailable'
        raise EnvironmentDiscoveryError(message, code='required_capability_unavailable')
    if assessment.verdict != 'accept':
        message = 'independent coverage judgment is indeterminate'
        raise EnvironmentDiscoveryError(message, code='review_indeterminate')
    try:
        validate_current_coverage(manifest, assessment)
    except ValueError:
        message = 'the fresh review does not accept the rebound manifest under the current policy'
        raise EnvironmentDiscoveryError(message, code='resume_rebind_refused') from None
    return manifest, assessment


async def review_rebound_manifest(
    *, saved: EnvironmentManifest, source_identity: tuple[str, str], paths: Sequence[str], fetch: Fetch,
    chat: ChatJson | None, **options: Unpack[_DiscoveryOptionKeywords],
) -> tuple[EnvironmentManifest, CoverageAssessment]:
    """Rebind a saved accepted manifest to this run and accept it only through a fresh independent review here.

    Order: current admission against the saved scope (no model call), a fresh review of the reused scope, binding to
    that scope with admission again, then a fresh executable review (divided as construction would be). Any refusal
    or non-accepting verdict raises ``EnvironmentDiscoveryError``; nothing is authored or revised.

    Except (maintainer ruling 2026-11-29): when current admission refuses the saved manifest and the attempt allows an
    execution repair, one is spent on an admission repair (_repair_admission) instead of holding as
    resume_admission_refused. With none allowed it holds as before.
    """
    chat = _phase_chat(chat, options.get('budget'))
    symphony_name, commit = source_identity
    configured = _DiscoveryOptions(**options)
    capabilities, budget = configured.capabilities, configured.budget
    if capabilities is None or budget is None or not symphony_name or not commit:
        message = 'a gating resume requires source identity, capabilities and an attempt budget'
        raise EnvironmentDiscoveryError(message)
    if (saved.symphony_name, saved.source_commit) != (symphony_name, commit):
        message = 'the saved manifest was accepted for another source'
        raise EnvironmentDiscoveryError(message, code='resume_source_mismatch')
    async with attempt_outcome(budget, configured.diagnostics):
        # The source run's observations were made on its carrier image; they are never current here. The attempt's
        # own are kept only for an admission repair resumed after a provider outage, whose authors ran them.
        history, budget.probe_reports = list(budget.probe_reports), []
        if budget.finding_ledger is None:
            budget.finding_ledger = FindingLedger(source_commit=commit)
        # Admission first: a saved manifest a current rule refuses holds before any model call, or starts an admission
        # repair when one is allowed.
        if saved.scope_contract is None:
            message = 'the saved manifest carries no reviewed scope'
            raise _held(message, 'no reviewed scope', code='resume_scope_unavailable')
        await _admit_or_begin_repair(saved, capabilities=capabilities, budget=budget)
        definition = _require_reused_scope(budget, saved, commit=commit, paths=paths)
        bounds = configured.limits or DiscoveryLimits()
        inventory = _checked_inventory(paths, bounds)
        repairing = budget.admission_repair is not None
        construction = (_AdmissionRepairConstruction if repairing else _FixedScopeConstruction)(
            source_identity, inventory, fetch, chat, bounds, budget, capabilities, entries=configured.entries)
        construction.saved_definition_digest = definition
        try:
            if repairing:
                budget.probe_reports = select_current_probe_reports(history, commit, capabilities)
                result = await _repair_admission(construction, replace(configured, budget=budget, limits=bounds),
                                                 saved, paths=paths)
            else:
                discovery = _Inspection('discovery', configured.entries or inventory, fetch, bounds, budget)
                attempt = _Attempt(configured, budget, bounds, chat, fetch, inventory, construction, discovery, {},
                                   [{'role': 'system', 'content': ''}, {'role': 'user', 'content': '{}'}], [])
                result = await _fixed_review(attempt, saved)
        except (EnvironmentDiscoveryError, ValueError, TypeError, TimeoutError):
            raise
        except Exception:
            # As discovery maps them: a model or source request that failed outright, never its message.
            message = 'environment discovery/review model or source request failed'
            raise EnvironmentDiscoveryError(message, code='request_failed') from None
        budget.outcome = 'accepted'
    return result


async def _admit_or_begin_repair(saved: EnvironmentManifest, *, capabilities: ExecutionCapabilities,
                                 budget: AttemptBudget) -> None:
    """Current admission of the saved manifest against its own scope, before any model call.

    A refusal holds as resume_admission_refused unless the attempt has an execution repair left: then one is spent and
    the refusal recorded (admission_repair_record) and checkpointed before any model call, so the authors who replace
    the manifest receive it and a provider resume of this attempt neither charges again nor admits again. Nothing is
    recorded as executed. A refusal that names no record of the saved manifest has no closure a closure-limited repair
    could change (admission_closure), so it holds as resume_admission_refused without spending one.
    """
    if budget.admission_repair is not None:
        if budget.admission_repair.get('refused_manifest_digest') != saved.digest():
            message = 'the attempt began an admission repair of another saved manifest'
            raise EnvironmentDiscoveryError(message, code='resume_source_mismatch')
        return
    try:
        admit_rebound(saved, scope=cast('ScopeContract', saved.scope_contract), capabilities=capabilities,
                      budget=budget)
    except EnvironmentDiscoveryError as exc:
        if exc.code != 'resume_admission_refused' or budget.execution_repairs >= budget.max_execution_repairs:
            raise
        record = admission_repair_record(saved, exc)
        try:
            admission_closure(saved, record)
        except ValueError:
            raise exc from None
        budget.reserve_repair('execution')
        budget.admission_repair = record
        await budget.flush()


async def _repair_admission(construction: _FixedScopeConstruction, options: _DiscoveryOptions,
                            saved: EnvironmentManifest, *, paths: Sequence[str],
                            ) -> tuple[EnvironmentManifest, CoverageAssessment]:
    """An admission repair (maintainer ruling 2026-11-29): discovery's delta repair of the saved manifest, limited to
    its admission closure, with the reused scope reviewed afresh and never authored.

    The closure is admission_closure(saved, record), recomputed from the persisted record on every entry (a provider
    resume included), never an execution triage: the refused records and the criteria and requirements that list them.
    Every other record stays exactly as saved (restore_frozen puts changes back, drops additions and reports both to
    review; guard_repair_diff refuses the rest). The authors receive current admission's refusal as daemon feedback
    (admission_refusal), never execution feedback: nothing executed, so no command is fixed and no check retirable.
    Every candidate meets current admission, then a fresh executable review, with the delta's revision rounds
    (DELTA_REVISION_ROUNDS, and to DELTA_REVISION_LIMIT while it can answer every open finding). A delta failure that
    discovery would hand to the full repair holds here instead.
    """
    budget = cast('AttemptBudget', options.budget)
    if budget.executed_manifests or budget.retirable_checks or budget.repair_triage is not None:
        message = 'an admission repair has no execution to repair'
        raise EnvironmentDiscoveryError(message, code='execution_history_invalid')
    record = cast('dict[str, Any]', budget.admission_repair)
    try:
        closure = admission_closure(saved, record)
    except ValueError:
        message = 'the admission refusal names no record a closure-limited repair may change'
        raise _held(message, 'admission repair: no closure', code='resume_admission_refused') from None
    repair = replace(options, previous_manifest=saved, execution_feedback=None, admission_feedback=record['feedback'],
                     construction=construction)
    budget.repair_triage, budget.repair_delta = closure, True
    try:
        with _no_revisions(budget, coverage=False):
            return await _discover_attempt(source_identity=construction.source_identity, paths=paths,
                                           fetch=construction.fetch, chat=construction.chat, options=repair)
    except EnvironmentDiscoveryError as exc:
        if exc.code not in DELTA_FALLBACK:
            raise
        message = 'the closure-limited admission repair was not accepted'
        raise _held(message, f'admission repair: {exc.code}' + (f'; {exc.detail}' if exc.detail else '')) from None
    finally:
        # Never persisted, and never an execution's: a later execution repair triages its own failure.
        budget.repair_triage, budget.repair_delta = None, False


async def _fixed_review(attempt: _Attempt, saved: EnvironmentManifest) -> tuple[EnvironmentManifest, CoverageAssessment]:
    """The fresh scope review, then the executable review of the rebound manifest, with no revision authored."""
    construction = cast('_FixedScopeConstruction', attempt.construction)
    with _no_revisions(attempt.budget):
        # As a repair binds its previous manifest's inputs: the scope reviewer reads every input it rests on.
        scope = await construction.prepare(dict(saved.inputs))
        for _reopening in range(MAX_SCOPE_REOPENINGS + 1):
            try:
                return await _review_once(attempt, saved, scope)
            except ScopeReopenedError:
                scope = construction.require_scope()
    message = 'fresh reviewers kept reading sources outside the reviewed scope'
    raise _held(message, f'scope reopened {MAX_SCOPE_REOPENINGS + 1} times', code='resume_scope_reopened')


def assessment_digest(assessment: CoverageAssessment) -> str:
    """A stable identity for a coverage assessment, as a manifest's digest is computed."""
    canonical = json.dumps(assessment.model_dump(mode='json'), sort_keys=True, separators=(',', ':'), ensure_ascii=False)
    return hashlib.sha256(canonical.encode()).hexdigest()


def rebound_fields(saved: EnvironmentManifest, rebound: EnvironmentManifest) -> list[str]:
    """The daemon-bound manifest fields whose values the gating resume changed."""
    return [name for name in sorted(REBOUND_FIELDS)
            if saved.model_dump(mode='json', include={name}) != rebound.model_dump(mode='json', include={name})]


def added_inputs(saved: EnvironmentManifest, rebound: EnvironmentManifest) -> Mapping[str, str]:
    """Inputs the freshly reviewed scope rests on that the saved manifest had not read."""
    return {path: digest for path, digest in rebound.inputs.items() if path not in saved.inputs}
