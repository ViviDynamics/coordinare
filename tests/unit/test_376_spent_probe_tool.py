"""Dettmore native-022: a redo author started after both probe batches were spent.

It was still told to probe and offered the tool, every probe came back as a bare limit error, and it sent 350 identical
refused probes over 35 minutes. Earlier probe results reach a later author as probe_evidence, so the tool is withdrawn
once no batch remains, and an author that keeps probing after a mid-session refusal holds the phase.
"""
from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest
from nare import ToolError

from coordinare.services.agent_runtime.effects import EffectJournal
from coordinare.services.environment_agent import ObservationTools
from coordinare.services.environment_attempt import (
    MAX_PROBE_BATCHES,
    AttemptBudget,
    EnvironmentDiscoveryError,
)
from coordinare.services.environment_discovery import MAX_REFUSED_PROBES, native_probe_tool
from coordinare.services.environment_discovery_prompts import (
    NO_PROBES_LEFT_INSTRUCTION,
    native_discovery_system,
)


async def refuse(arguments: Any) -> Any:
    message = "environment probe batch limit exceeded"
    raise EnvironmentDiscoveryError(message, code="attempt_probe_limit")


def inspection(*, preflight: bool = True) -> Any:
    return SimpleNamespace(probe_enabled=True, require_preflight=preflight, probe=refuse)


def spent_budget(*, reports: bool = True) -> AttemptBudget:
    budget = AttemptBudget()
    budget.probe_batches = MAX_PROBE_BATCHES
    budget.probe_reports = [{"results": []}] if reports else []
    return budget


def tool(target: Any, budget: AttemptBudget, effects: EffectJournal | None = None) -> Any:
    return native_probe_tool(target, budget, effects or EffectJournal(), ObservationTools())


def test_an_author_starting_with_no_probe_batch_left_is_not_offered_the_tool() -> None:
    assert tool(inspection(), spent_budget()) is None


def test_the_tool_is_offered_while_a_batch_remains_or_preflight_still_needs_one() -> None:
    assert tool(inspection(), AttemptBudget()) is not None
    # An execution repair brings one more batch.
    repaired = spent_budget()
    repaired.execution_repairs = 1
    assert tool(inspection(), repaired) is not None
    # A required preflight with no result keeps the tool, so the author is not left unable to satisfy it.
    assert tool(inspection(), spent_budget(reports=False)) is not None


def test_the_instructions_say_no_probe_remains_instead_of_asking_for_one() -> None:
    spent = native_discovery_system(delta=False, preflight=True, trial=False, probes_spent=True)
    assert NO_PROBES_LEFT_INSTRUCTION in spent
    assert "use the native probe tool" not in spent
    assert NO_PROBES_LEFT_INSTRUCTION not in native_discovery_system(delta=False, preflight=True, trial=False)


@pytest.mark.asyncio
async def test_a_refused_probe_tells_the_author_why_and_repeated_refusals_hold_the_phase() -> None:
    effects = EffectJournal()
    probe = tool(inspection(), spent_budget(reports=False), effects)
    arguments = {"commands": [{"id": "p3", "argv": ["true"], "question": "Probe."}], "citations": {}}
    for _ in range(MAX_REFUSED_PROBES):
        with pytest.raises(ToolError) as refused:
            await probe.call(arguments)
        assert str(refused.value) == NO_PROBES_LEFT_INSTRUCTION
        await effects.ensure_settled()
    with pytest.raises(ToolError):
        await probe.call(arguments)
    # The runtime settles effects before asking the model again (before_send), so the next turn holds.
    with pytest.raises(EnvironmentDiscoveryError) as held:
        await effects.ensure_settled()
    assert held.value.code == "probe_limit_ignored"
