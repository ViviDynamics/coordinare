"""Dettmore resume-012l: three gateway HTTP 500s were each terminal for their phase, and the third held the attempt.

The repair had reached independent review when the OpenAI-compatible gateway answered three requests with
"500 Internal Server Error", each five to seven minutes in (successful requests in the same run took up to thirteen).
nare's shared rule resends 429, 502, 503, 504 and 529 only, so each 500 ended its phase at once (agent_retries 0)
as provider_request_failed; the harness resumed the phase twice and held on the third. The second of the three
requests, resent unchanged by the resume, succeeded: the 500 was the gateway's, not the request's.

The native transport seam now resends a gateway 500 at most twice in a row for one request, within nare's own retry
policy (its count and wait bound), and records each in agent_retries and agent_retry_statuses. A third 500 in a row,
or any status nare does not resend (a 400), still fails the request. The wrapper also stops hiding the inner
transport's own transient rule (the Anthropic rail's 500 and overloaded_error).
"""
from __future__ import annotations

from dataclasses import replace
from typing import Any

import pytest
from nare import Reply, Usage
from nare.loop import RetryPolicy
from nare.transport import ProviderStatusError, Transient

from coordinare.services.agent_runtime.accounting import SERVER_ERROR_RESENDS
from coordinare.services.agent_runtime.nare_runtime import NareRuntime
from coordinare.services.environment_attempt import AttemptBudget
from tests.unit.test_376_agent_runtime import ScriptedTransport, request

# The run recorded only the status line; the body here is a stand-in.
GATEWAY_500 = '{"error":{"message":"Internal Server Error","code":"500"}}'


class Failing(ScriptedTransport):
    """The gateway answers the first ``failures`` requests with ``status``, then the model answers."""

    def __init__(self, failures: int, status: int = 500) -> None:
        super().__init__('{"accepted": true}')
        self.failures, self.status = failures, status

    async def turn(self, messages: Any, tools: Any, **kwargs: Any) -> Reply:
        self.requests.append({'messages': messages.copy()})
        if len(self.requests) <= self.failures:
            raise ProviderStatusError(f'HTTP {self.status}: {GATEWAY_500}', status_code=self.status)
        return Reply([{'type': 'text', 'text': self.text}], [], Usage(input=11, output=7), 'end_turn')


async def _admit(answer: Any) -> list[Any]:
    return []


async def _run(transport: Any, budget: AttemptBudget) -> Any:
    waits: list[float] = []

    async def sleep(seconds: float) -> None:
        waits.append(seconds)

    runtime = NareRuntime(transport=transport, retry=RetryPolicy(sleep=sleep))
    return await runtime.run(replace(request(_admit), budget=budget))


@pytest.mark.asyncio
@pytest.mark.parametrize('failures', [1, SERVER_ERROR_RESENDS])
async def test_a_gateway_500_is_resent_and_the_phase_goes_on(failures: int) -> None:
    budget = AttemptBudget(max_calls=8, max_schema_repairs=0)
    transport = Failing(failures)
    result = await _run(transport, budget)

    assert result.status == 'accepted' and result.answer == {'accepted': True}
    assert len(transport.requests) == failures + 1
    assert budget.agent_retries == failures and budget.agent_retry_statuses == {'500': failures}
    assert budget.calls == failures + 1  # every resend is a physical request the budget reserves
    assert budget.summary()['agent_retry_statuses'] == {'500': failures}


@pytest.mark.asyncio
async def test_a_500_that_keeps_coming_still_fails_the_request() -> None:
    budget = AttemptBudget(max_calls=8, max_schema_repairs=0)
    transport = Failing(SERVER_ERROR_RESENDS + 1)
    result = await _run(transport, budget)

    assert result.status == 'held' and result.hold_code == 'provider_request_failed'
    assert len(transport.requests) == SERVER_ERROR_RESENDS + 1
    assert budget.agent_retry_statuses == {'500': SERVER_ERROR_RESENDS}


@pytest.mark.asyncio
async def test_a_status_nare_does_not_resend_is_not_resent() -> None:
    budget = AttemptBudget(max_calls=8, max_schema_repairs=0)
    transport = Failing(1, status=400)
    result = await _run(transport, budget)

    assert result.hold_code == 'provider_request_failed' and len(transport.requests) == 1
    assert budget.agent_retries == 0 and not budget.agent_retry_statuses


@pytest.mark.asyncio
async def test_the_inner_transports_own_rule_is_no_longer_hidden() -> None:
    """A transport that names its own transient failures (the Anthropic rail does) is honoured through the seam."""
    class OverloadedError(RuntimeError):
        pass

    class OwnRule(Failing):
        async def turn(self, messages: Any, tools: Any, **kwargs: Any) -> Reply:
            self.requests.append({'messages': messages.copy()})
            if len(self.requests) == 1:
                raise OverloadedError('overloaded_error')
            return Reply([{'type': 'text', 'text': self.text}], [], Usage(input=11, output=7), 'end_turn')

        def transient(self, exc: BaseException) -> Transient | None:
            return Transient('overloaded') if isinstance(exc, OverloadedError) else None

    budget = AttemptBudget(max_calls=8, max_schema_repairs=0)
    transport = OwnRule(0)
    result = await _run(transport, budget)

    assert result.status == 'accepted' and len(transport.requests) == 2
    assert budget.agent_retries == 1 and not budget.agent_retry_statuses
