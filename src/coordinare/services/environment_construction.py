"""Bind executable proposals to reviewed source scope and configured facilities."""
from __future__ import annotations

import re
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from coordinare_service_inference.environment.models import (
    EnvironmentManifest,
    EnvironmentManifestProposal,
)
from coordinare_service_inference.environment.runtime import RuntimeSpec

from coordinare.services.environment_attempt import EnvironmentDiscoveryError
from coordinare.services.environment_scope_reuse import SCOPE_POLICY_VERSION
from coordinare.services.environment_shard_scope import discover_source_scope

if TYPE_CHECKING:
    from collections.abc import Mapping, Sequence

    from coordinare_service_inference.environment.inventory import InventoryEntry
    from coordinare_service_inference.environment.models import ExecutionCapabilities
    from coordinare_service_inference.environment.scope import ScopeContract

    from coordinare.services.environment_attempt import AttemptBudget
    from coordinare.services.environment_discovery import ChatJson, DiscoveryLimits, Fetch


class ScopeReopenedError(EnvironmentDiscoveryError):
    """The executable proposal must be reconstructed against a newly reviewed scope."""

    def __init__(self) -> None:
        super().__init__('source evidence reopened independent scope review', code='scope_review_reopened')


@dataclass
class ReviewedConstruction:
    source_identity: tuple[str, str]
    paths: Sequence[str]
    fetch: Fetch
    chat: ChatJson
    limits: DiscoveryLimits
    budget: AttemptBudget
    capabilities: ExecutionCapabilities
    entries: Mapping[str, InventoryEntry] | None = None

    def retain_inputs(self, inputs: dict[str, str]) -> None:
        if any(path not in self.paths or self.budget.scope_inputs.get(path, digest) != digest for path, digest in inputs.items()):
            message = 'source evidence differs from the retained scope snapshot'
            raise EnvironmentDiscoveryError(message, code='source_identity')
        self.budget.scope_inputs.update(inputs)

    async def prepare(self, inputs: dict[str, str] | None = None) -> ScopeContract:
        if inputs is not None:
            self.retain_inputs(inputs)
        return await discover_source_scope(paths=self.paths, fetch=self.fetch, chat=self.chat, commit=self.source_identity[1],
            limits=self.limits, budget=self.budget, entries=self.entries)

    def require_scope(self) -> ScopeContract:
        scope = self.budget.scope_contract
        if scope is None:
            message = 'independently reviewed source scope is required'
            raise EnvironmentDiscoveryError(message, code='scope_review_required')
        return scope

    def context(self) -> dict[str, Any]:
        scope = self.require_scope()
        return {'scope_contract': scope.model_dump(mode='json'), 'scope_contract_digest': scope.digest(),
                'scope_mapping_instruction': 'Map exactly every required source criterion ID to one or more required, '
                    'unscoped checks[].id in criterion_checks. Do not change criteria or requiredness. '
                    'Install-only, optional, invented or role-scoped checks cannot satisfy whole-environment obligations. '
                    'A version check cannot replace operational usability. Declare runtime_endpoints only within '
                    'the explicitly configured private-service policy; runtime identity, resources and privileges '
                    'are daemon-owned. Supply one complete executable manifest.'}

    def delta_scope_refusal(self, path: str) -> dict[str, str] | None:
        """A delta repair reads only the reviewed scope. When this was written a source outside it reopened scope
        review, which a delta cannot survive (nare-native-017's delta read one test file outside scope, was rejected,
        and the full repair it fell back to spent the rest of the attempt). Such a read no longer reopens the scope,
        but a delta still repairs failed commands from the sources already reviewed: the read is answered, the delta
        goes on in scope, and a repair that needs the source fails as a delta so the full repair takes over."""
        scope = self.budget.scope_contract
        if not self.budget.repair_delta or scope is None or path in scope.all_inputs:
            return None
        return {'path': path, 'error': 'outside_reviewed_scope',
                'guidance': 'This delta repair reads only sources in the reviewed scope. Repair the failed commands '
                            'from the scope sources and execution feedback you have.'}

    async def observe_sources(self, inputs: dict[str, str]) -> None:
        """Sources an author or the manifest reviewer has read: each must agree with the reviewed scope's snapshot."""
        scope = self.budget.scope_contract
        if scope is None:
            self.context()
            return
        if any(scope.all_inputs.get(path, digest) != digest for path, digest in inputs.items()):
            message = 'source evidence differs from reviewed scope'
            raise EnvironmentDiscoveryError(message, code='source_identity')
        additional = {path: digest for path, digest in inputs.items() if path not in scope.all_inputs}
        if not additional or additional.items() <= self.budget.scope_inputs.items():
            return
        # Maintainer ruling 2027-01-01 (Dettmore native-055): a source read outside the reviewed scope no longer
        # reopens the scope review. Each such read cost a coverage revision, a fresh scope review and every author
        # starting over: five of that run's eight revisions went to it and the manifest was reviewed four times. The
        # file becomes a manifest input, which the manifest's independent reviewer must read (it is no input the scope
        # review read for it), and the accepted scope stands. A release is still the scope reviewer's to grant.
        self.retain_inputs(additional)
        await self.budget.flush()

    def admit(self, candidate: dict[str, Any], inspected: dict[str, str]) -> EnvironmentManifest:
        proposal = EnvironmentManifestProposal.model_validate(candidate)
        scope = self.require_scope()
        if not inspected:
            message = 'discovery requirement cites unread source'
            raise EnvironmentDiscoveryError(message, code='source_identity')
        if unread := [requirement for requirement in proposal.requirements if requirement.source not in inspected]:
            # Dettmore resume-012s: the full repair's author added req-estimator-design citing
            # docs/design/estimator-editor/app.mjs, named in a criterion's description but never read, and the attempt
            # held as source_identity with a review converging. The author's citation is corrected, as a reviewer's is.
            named = '; '.join(f'{_safe(requirement.id)} cites {_safe(requirement.source)}' for requirement in unread[:8])
            message = f'requirements cite sources not read in this attempt: {named}'
            raise EnvironmentDiscoveryError(message, code=REQUIREMENT_SOURCE_UNREAD,
                                            ids=[requirement.id for requirement in unread])
        return assemble_manifest(proposal, scope=scope, capabilities=self.capabilities,
                                 source_identity=self.source_identity, inspected=inspected)


REQUIREMENT_SOURCE_UNREAD = 'requirement_source_unread'
_SAFE_NAME = re.compile(r'[A-Za-z0-9_.:/@+-]{1,160}')


def _safe(value: str) -> str:
    """A model-chosen id or path, echoed only when it is a plain name."""
    return value if _SAFE_NAME.fullmatch(value) else '(unnamed)'


def assemble_manifest(proposal: EnvironmentManifestProposal, *, scope: ScopeContract,
                      capabilities: ExecutionCapabilities, source_identity: tuple[str, str],
                      inspected: Mapping[str, str]) -> EnvironmentManifest:
    """The daemon-owned binding of a model-owned proposal: reviewed scope, source identity, inputs and the runtime and
    capabilities this run executes on. A gating resume (issue 376) binds a saved manifest's proposal the same way."""
    runtime = None
    if capabilities.runtime is not None:
        runtime = RuntimeSpec(schema_version=1, policy=capabilities.runtime, endpoints=proposal.runtime_endpoints)
    elif proposal.runtime_endpoints:
        message = 'private runtime endpoints require a configured platform policy'
        raise EnvironmentDiscoveryError(message, code='required_capability_unavailable')
    return EnvironmentManifest.model_validate({**proposal.model_dump(exclude={'runtime_endpoints'}),
        'schema_version': 3, 'policy_version': SCOPE_POLICY_VERSION,
        'scope_contract': scope.model_dump(mode='json'), 'scope_contract_digest': scope.digest(),
        'symphony_name': source_identity[0], 'source_commit': source_identity[1],
        'inventory_digest': scope.definition.inventory_digest, 'inputs': dict(inspected),
        'capabilities_digest': capabilities.digest(), 'runtime': runtime.model_dump(mode='json') if runtime else None})
