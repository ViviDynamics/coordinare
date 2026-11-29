"""Gating resume (issue 376): a saved accepted manifest, rebound to this run and independently reviewed again here.

Maintainer ruling 2026-11-28: a resumed acceptance run may count toward the ship gate only when its contract was
accepted in that run. The saved manifest's model-owned records are kept exactly; everything the daemon binds is bound
again, as discovery binds an authored candidate: this run's capabilities and runtime policy, the source scope reviewed
afresh in this run, and the inputs that scope rests on. The rebound manifest then meets current admission (a saved
manifest that a current rule refuses, such as the 900 s check ceiling, holds before any model call) and a fresh,
independent coverage review. Nothing is authored: a scope or coverage review that does not accept holds.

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
from typing import TYPE_CHECKING, Unpack, cast

from coordinare_service_inference.environment.findings import FindingLedger
from coordinare_service_inference.environment.models import (
    EnvironmentManifest,
    EnvironmentManifestProposal,
    validate_current_coverage,
)
from coordinare_service_inference.environment.static_rules import validate_static_rules
from pydantic import ValidationError
from pydantic_core import PydanticCustomError

from coordinare.services.environment_admission import _checked_inventory
from coordinare.services.environment_attempt import HOLD_CODES, EnvironmentDiscoveryError
from coordinare.services.environment_construction import (
    ReviewedConstruction,
    ScopeReopenedError,
    assemble_manifest,
)
from coordinare.services.environment_discovery import (
    DiscoveryLimits,
    _Attempt,
    _carrier_rules,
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
from coordinare.services.environment_scope_reuse import adopt_reused_scope, without_reused_reviews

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
        raise EnvironmentDiscoveryError(message, code='resume_admission_refused', detail=detail) from None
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
def _no_revisions(budget: AttemptBudget) -> Iterator[None]:
    """No revision is authored: a review that asks for one finds none left. The journal keeps its own limits."""
    limits = budget.max_scope_revisions, budget.max_coverage_revisions
    budget.max_scope_revisions, budget.max_coverage_revisions = budget.scope_revisions, budget.coverage_revisions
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


def _require_reused_scope(budget: AttemptBudget, saved: EnvironmentManifest, *, commit: str,
                          paths: Sequence[str]) -> str:
    """The source run's accepted scope, offered for a fresh review; its definition digest. Never authored here."""
    if budget.scope_reuse is not None:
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
        # The source run's observations were made on its carrier image; they are never current here.
        budget.probe_reports = []
        if budget.finding_ledger is None:
            budget.finding_ledger = FindingLedger(source_commit=commit)
        # Admission first: a saved manifest a current rule refuses holds before any model call.
        if saved.scope_contract is None:
            message = 'the saved manifest carries no reviewed scope'
            raise _held(message, 'no reviewed scope', code='resume_scope_unavailable')
        admit_rebound(saved, scope=saved.scope_contract, capabilities=capabilities, budget=budget)
        definition = _require_reused_scope(budget, saved, commit=commit, paths=paths)
        bounds = configured.limits or DiscoveryLimits()
        inventory = _checked_inventory(paths, bounds)
        construction = _FixedScopeConstruction(source_identity, inventory, fetch, chat, bounds, budget,
                                               capabilities, entries=configured.entries)
        construction.saved_definition_digest = definition
        discovery = _Inspection('discovery', configured.entries or inventory, fetch, bounds, budget)
        attempt = _Attempt(configured, budget, bounds, chat, fetch, inventory, construction, discovery, {},
                           [{'role': 'system', 'content': ''}, {'role': 'user', 'content': '{}'}], [])
        try:
            result = await _fixed_review(attempt, saved)
        except (EnvironmentDiscoveryError, ValueError, TypeError, TimeoutError):
            raise
        except Exception:
            # As discovery maps them: a model or source request that failed outright, never its message.
            message = 'environment discovery/review model or source request failed'
            raise EnvironmentDiscoveryError(message, code='request_failed') from None
        budget.outcome = 'accepted'
    return result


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
