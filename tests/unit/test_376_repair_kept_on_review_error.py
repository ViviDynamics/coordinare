"""Dettmore resume-056b: one failed reviewer request cost the attempt its authored repair.

The delta repair's draft was under review by four concurrent reviewers when the gateway answered one of them 403, once.
The phase ended as provider_request_failed and the attempt resumed, as it should. The resumed attempt then took the
draft (saved as the established candidate when its review began) as the delta's base. The draft's digest is not the
triage's, so the delta was refused as repair_triage_stale and a full repair rewrote the whole manifest: the authored
delta and three finished review parts were thrown away.

A delta repair is now always measured against the manifest that failed, so a resumed attempt replays the saved delta
and asks only for the review that is missing. A 403 is also resent once before it ends its phase.
"""
from __future__ import annotations

import json

import pytest

from coordinare.services.agent_runtime.accounting import REFUSAL_RESENDS, REFUSAL_STATUS
from coordinare.services.environment_attempt import AttemptBudget, EnvironmentDiscoveryError
from tests.unit.test_353_delta_repair import delta_run
from tests.unit.test_376_gateway_server_error_resend import Failing, _run


def _delta(context: dict) -> str:
    mapping = {criterion["id"]: ["version"] for criterion in context["scope_contract"]["definition"]["criteria"]}
    return json.dumps({"manifest_delta": {"criterion_checks": mapping, "checks": [
        {"id": "version", "argv": ["zog", "--version"], "required": True, "timeout_seconds": 600}]},
        "finding_responses": []})


@pytest.mark.asyncio
async def test_a_resumed_delta_repair_keeps_its_authored_delta_and_only_reviews_again():
    from tests.unit.test_353_discovery_repair import assessment, candidate

    calls: list[str] = []
    review_fails = True

    async def chat(messages):
        context = json.loads(messages[1]["content"])
        if "manifest" in context:
            calls.append("review")
            if review_fails:
                message = "model request failed"
                raise EnvironmentDiscoveryError(message, code="provider_request_failed")
            return json.dumps(assessment(candidate()))
        calls.append("delta" if "repair_delta" in context else "full")
        return _delta(context) if "repair_delta" in context else json.dumps(
            {"manifest": candidate(), "finding_responses": []})

    budget = AttemptBudget()
    with pytest.raises(EnvironmentDiscoveryError) as held:
        await delta_run(chat, budget=budget)
    assert held.value.code == "provider_request_failed" and calls == ["delta", "review"]
    draft = budget.coverage_manifest
    assert draft is not None and draft.digest() != budget.repair_triage.manifest_digest

    # The resumed attempt: the same journal state, with the resumable error cleared as begin_attempt clears it.
    review_fails, budget.error_code = False, None
    manifest, _assessment = await delta_run(chat, budget=budget)

    assert calls == ["delta", "review", "review"]
    assert manifest.digest() == draft.digest()
    assert budget.repair_delta is True and budget.delta_fallback is False


@pytest.mark.asyncio
async def test_a_403_is_resent_once_and_the_phase_goes_on() -> None:
    budget = AttemptBudget(max_calls=8, max_schema_repairs=0)
    transport = Failing(REFUSAL_RESENDS, status=REFUSAL_STATUS)
    result = await _run(transport, budget)

    assert result.status == "accepted" and len(transport.requests) == REFUSAL_RESENDS + 1
    assert budget.agent_retries == REFUSAL_RESENDS and budget.agent_retry_statuses == {"403": REFUSAL_RESENDS}


@pytest.mark.asyncio
async def test_a_403_that_stands_still_fails_the_request() -> None:
    budget = AttemptBudget(max_calls=8, max_schema_repairs=0)
    transport = Failing(REFUSAL_RESENDS + 1, status=REFUSAL_STATUS)
    result = await _run(transport, budget)

    assert result.status == "held" and result.hold_code == "provider_request_failed"
    assert len(transport.requests) == REFUSAL_RESENDS + 1
