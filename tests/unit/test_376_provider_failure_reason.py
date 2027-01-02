"""Dettmore resume-056i: a run ended on provider_request_failed without saying what the provider had said.

The reviewer route's account reached its daily budget during the second repair review. Every review request after that
was answered 403 with a sentence naming the budget and the time it resets. The run recorded the status line only: two
resumes each made the author revise again and met the same refusal, and the cause was found in the gateway's own log.
The third failure was different. The gateway lost its connection to the model server two minutes into a streamed author
reply and ended the stream with an error frame. Unstreamed, that loss is an HTTP 500, which is resent; streamed, it had
no status, nothing resent it, and it ended the attempt.

A failed request now gives the hold what the provider said, and a stream the gateway ends with an error frame is
resent as a 500 is. The bodies below are synthetic.
"""
from __future__ import annotations

import json
from typing import Any

import pytest
from nare import Reply, Usage
from nare.transport import ProviderStatusError

from coordinare.services.agent_runtime.accounting import (
    PROVIDER_REASON_CHARS,
    SERVER_ERROR_RESENDS,
    provider_reason,
    stream_error,
)
from coordinare.services.environment_attempt import AttemptBudget
from tests.unit.test_376_agent_runtime import ScriptedTransport
from tests.unit.test_376_gateway_server_error_resend import _run

UPSTREAM = {"error": {"message": "Workspace daily budget of $5.00 exceeded. $5.02 of $5.00 used; resets "
                                 "2030-01-02T00:00:00.000Z. Manage at https://provider.example/workspaces/acme/settings.",
                      "code": 403, "metadata": {"limit_source": "workspace_budget"}}}
BUDGET_403 = json.dumps({"error": {"message": f"gateway.APIError: ProviderException - {json.dumps(UPSTREAM)}. "
                                              "Received Model Group=reviewer", "type": None, "code": "403"}})
SAID = ("Workspace daily budget of $5.00 exceeded. $5.02 of $5.00 used; resets 2030-01-02T00:00:00.000Z. "
        "Manage at <link>")
FRAME = ("stream provider error: {'message': 'gateway.APIConnectionError: Response payload is not completed: "
         "<TransferEncodingError: 400, message=\\'Not enough data to satisfy transfer length header.\\'>', "
         "'type': None, 'param': None, 'code': '500'}")


def _refused(status: int, body: str) -> ProviderStatusError:
    return ProviderStatusError(f"chat completion failed with HTTP {status}: {body}", status_code=status)


def test_the_reason_is_the_status_and_the_upstream_providers_own_sentence() -> None:
    assert provider_reason(_refused(403, BUDGET_403)) == f"HTTP 403: {SAID}"
    wrapped = RuntimeError("request failed")
    wrapped.__cause__ = _refused(403, BUDGET_403)
    assert provider_reason(wrapped) == f"HTTP 403: {SAID}"


def test_a_body_that_may_quote_the_request_is_never_carried() -> None:
    body = json.dumps({"error": {"message": "input rejected: the prompt said SECRET-PROMPT-TEXT", "code": "400"}})
    for status in (400, 413, 422):
        assert provider_reason(_refused(status, body)) == f"HTTP {status}"


def test_a_reason_is_one_bounded_line() -> None:
    long = json.dumps({"error": {"message": "overloaded\n\n" + "again " * 200}})
    reason = provider_reason(_refused(503, long))
    assert reason.startswith("HTTP 503: overloaded again again") and "\n" not in reason
    assert len(reason) <= len("HTTP 503: ") + PROVIDER_REASON_CHARS
    assert provider_reason(_refused(502, "<html>bad gateway</html>")) == "HTTP 502: <html>bad gateway</html>"
    assert provider_reason(TimeoutError()) == "TimeoutError before a reply"


def test_a_stream_the_gateway_ended_is_named_as_one() -> None:
    dropped = RuntimeError(FRAME)
    assert stream_error(dropped) == FRAME
    assert stream_error(RuntimeError("incomplete model stream: invalid final usage")) is None
    reason = provider_reason(dropped)
    assert reason.startswith("the stream ended with a provider error: gateway.APIConnectionError: Response payload")


class Dropping(ScriptedTransport):
    """The first ``failures`` requests fail with ``error``; then the model answers."""

    def __init__(self, failures: int, error: Any) -> None:
        super().__init__('{"accepted": true}')
        self.failures, self.error = failures, error

    async def turn(self, messages: Any, tools: Any, **kwargs: Any) -> Reply:
        self.requests.append({"messages": messages.copy()})
        if len(self.requests) <= self.failures:
            raise self.error()
        return Reply([{"type": "text", "text": self.text}], [], Usage(input=11, output=7), "end_turn")


@pytest.mark.asyncio
@pytest.mark.parametrize("failures", [1, SERVER_ERROR_RESENDS])
async def test_a_stream_the_gateway_dropped_is_resent_and_the_phase_goes_on(failures: int) -> None:
    budget = AttemptBudget(max_calls=8, max_schema_repairs=0)
    transport = Dropping(failures, lambda: RuntimeError(FRAME))
    result = await _run(transport, budget)

    assert result.status == "accepted" and result.hold_detail is None
    assert len(transport.requests) == failures + 1
    assert budget.agent_retries == failures and budget.agent_retry_statuses == {"stream_error": failures}


@pytest.mark.asyncio
async def test_a_stream_that_keeps_dropping_fails_and_the_hold_says_why() -> None:
    budget = AttemptBudget(max_calls=8, max_schema_repairs=0)
    transport = Dropping(SERVER_ERROR_RESENDS + 1, lambda: RuntimeError(FRAME))
    result = await _run(transport, budget)

    assert result.status == "held" and result.hold_code == "provider_request_failed"
    assert len(transport.requests) == SERVER_ERROR_RESENDS + 1
    assert result.hold_detail is not None
    assert result.hold_detail.startswith("the stream ended with a provider error: gateway.APIConnectionError")


@pytest.mark.asyncio
async def test_an_error_frame_that_refuses_the_request_itself_is_not_resent() -> None:
    frame = "stream provider error: {'message': 'invalid request', 'code': '400'}"
    budget = AttemptBudget(max_calls=8, max_schema_repairs=0)
    transport = Dropping(1, lambda: RuntimeError(frame))
    result = await _run(transport, budget)

    assert result.hold_code == "provider_request_failed" and len(transport.requests) == 1
    assert budget.agent_retries == 0 and not budget.agent_retry_statuses


@pytest.mark.asyncio
async def test_a_refusal_that_stands_gives_the_hold_the_providers_sentence() -> None:
    budget = AttemptBudget(max_calls=8, max_schema_repairs=0)
    transport = Dropping(8, lambda: _refused(403, BUDGET_403))
    result = await _run(transport, budget)

    assert result.status == "held" and result.hold_code == "provider_request_failed"
    assert result.hold_detail == f"HTTP 403: {SAID}"
    assert len(transport.requests) == 2 and budget.agent_retry_statuses == {"403": 1}


@pytest.mark.asyncio
async def test_a_failure_the_resend_cured_leaves_no_reason_behind() -> None:
    budget = AttemptBudget(max_calls=8, max_schema_repairs=0)
    transport = Dropping(1, lambda: _refused(403, BUDGET_403))
    result = await _run(transport, budget)

    assert result.status == "accepted" and result.hold_detail is None
