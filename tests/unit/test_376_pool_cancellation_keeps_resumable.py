"""A provider failure in one pooled agent stays resumable while the pool cancels the others (a large-monorepo run)."""
from __future__ import annotations

import asyncio
from typing import Any

import pytest

from coordinare.services.agent_runtime.checkpoint import CheckpointStore
from coordinare.services.agent_runtime.nare_runtime import NareRuntime
from coordinare.services.environment_agent import EnvironmentPhaseRequest, run_environment_phase
from coordinare.services.environment_agent_pool import run_pool
from coordinare.services.environment_attempt import AttemptBudget, EnvironmentDiscoveryError
from tests.unit.test_376_bootstrap_phases import PhaseTransport


class FailingTransport(PhaseTransport):
    """Fails its second request the way an exhausted provider retry does."""

    async def turn(self, messages: Any, tools: Any, *, tool_choice: str | None = None) -> Any:
        if self.calls >= 1:
            await asyncio.sleep(0.05)
            raise EnvironmentDiscoveryError('provider request failed', code='provider_request_failed')
        return await super().turn(messages, tools, tool_choice=tool_choice)


class WaitingTransport(PhaseTransport):
    """Waits on its second request until the pool cancels it."""

    async def turn(self, messages: Any, tools: Any, *, tool_choice: str | None = None) -> Any:
        if self.calls >= 1:
            await asyncio.Event().wait()
        return await super().turn(messages, tools, tool_choice=tool_choice)


def phase(name: str, transport: PhaseTransport, budget: AttemptBudget, store: CheckpointStore) -> EnvironmentPhaseRequest:
    return EnvironmentPhaseRequest(
        attempt_id='pool', phase='scope_shard_author', role=name, source_commit='a' * 40,
        domain_digests=(), model_config_digest='a' * 64, instructions='Answer.',
        packet={}, sources=(), required=frozenset(), envelope='answer',
        schema={'type': 'object', 'properties': {'answer': {'type': 'object'}}, 'required': ['answer']},
        validate=lambda value: value, runtime=NareRuntime(transport=transport), budget=budget,
        phase_timeout_seconds=30, checkpoint_store=store)


@pytest.mark.asyncio
async def test_cancelled_siblings_never_checkpoint_a_cancellation_over_a_provider_failure(tmp_path: Any) -> None:
    budget = AttemptBudget()
    seen: list[str | None] = []

    async def checkpoint() -> None:
        seen.append(budget.error_code)

    budget.checkpoint = checkpoint
    store = CheckpointStore(tmp_path)
    agents = {'failing': FailingTransport({'answer': {}})} | {
        f'waiting-{index}': WaitingTransport({'answer': {}}) for index in range(4)}

    async def worker(name: str) -> object:
        return await run_environment_phase(phase(name, agents[name], budget, store))

    with pytest.raises(EnvironmentDiscoveryError) as raised:
        await run_pool(list(agents), worker, budget=budget, split=lambda item, overflow: [item], concurrency=5)
    assert raised.value.code == 'provider_request_failed'
    assert all(agent.calls >= 1 for agent in agents.values())
    # Every waiting sibling was cancelled and checkpointed after the failure; none recorded a cancellation.
    assert len(seen) > len(agents)
    assert 'agent_cancelled' not in seen
    assert budget.error_code != 'agent_cancelled'
