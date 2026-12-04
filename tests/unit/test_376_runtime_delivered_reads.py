"""Required reads are delivered by the runtime, not by a forced model call (issue 376).

A required-read turn used to be a full model request whose only allowed output was ``continue_required_reads({})``.
The runtime now makes that call itself: nare receives a synthetic reply with the one call, runs the tool and appends
the same tool_use and tool_result, while no request is sent, no model call is reserved and none is logged.
"""
from __future__ import annotations

import json
from dataclasses import replace
from typing import Any

import pytest
from nare import Reply, Usage

from coordinare.services.agent_runtime import required_reads
from coordinare.services.agent_runtime.accounting import (
    BudgetBridge,
    BudgetTransport,
    TransportContext,
)
from coordinare.services.agent_runtime.request_stage import RUNTIME_CALL_ID_PREFIX, RequestSelection
from coordinare.services.agent_runtime.required_reads import (
    NAME,
    REQUIRED_READ_POLICY,
    RequiredReads,
)
from coordinare.services.environment_agent import run_environment_phase
from coordinare.services.environment_attempt import AttemptBudget, EnvironmentDiscoveryError
from tests.unit.test_376_required_reads import EagerProvider, experiment


class NeverCalled:
    required_tool_choice = 'required'
    streaming = False

    def __init__(self) -> None:
        self.sent: list[Any] = []

    async def turn(self, messages: Any, tools: Any, **kwargs: Any) -> Reply:
        self.sent.append((tools, kwargs))
        raise AssertionError('A runtime-delivered read must not reach the provider')

    async def stream_turn(self, messages: Any, tools: Any, **kwargs: Any) -> Any:
        self.sent.append((tools, kwargs))
        raise AssertionError('A runtime-delivered read must not reach the provider')
        yield  # pragma: no cover


class RuntimeStage:
    def select(self, tools: Any, schema: Any, mode: Any, choice: Any) -> RequestSelection:
        return RequestSelection([], runtime_call=NAME, allowed_calls=frozenset({NAME}))


def _transport(budget: AttemptBudget, provider: Any, *, calls: Any = None, saves: list[int] | None = None,
               phase_limit: int | None = None) -> BudgetTransport:
    async def before_send() -> None:
        if saves is not None:
            saves.append(1)
    bridge = BudgetBridge(budget, phase='review', phase_key='slot', phase_limit=phase_limit)
    return BudgetTransport(provider, bridge, TransportContext(session_id='fictional', before_send=before_send,
                                                              calls=calls, request_stage=RuntimeStage()))


def _assert_synthetic(reply: Reply) -> None:
    (call,) = reply.tool_calls
    assert call.name == NAME and call.args == {} and call.error is None
    assert call.id.startswith(RUNTIME_CALL_ID_PREFIX)
    assert len(call.id) <= 40 and call.id.replace('_', '').isalnum()
    assert reply.content == [{'type': 'tool_use', 'id': call.id, 'name': NAME, 'input': {}}]
    assert reply.usage == Usage()
    assert reply.stop_reason == 'tool_use'


@pytest.mark.asyncio
@pytest.mark.parametrize('streaming', [False, True])
async def test_runtime_call_sends_nothing_and_reserves_no_model_call(tmp_path: Any, streaming: bool) -> None:
    from coordinare.services.conductor_calls import ConductorCallLog
    from coordinare.services.run_transcript import TranscriptCollector
    collector = TranscriptCollector(tmp_path, enabled=True, max_bytes_per_run=1000000, retention_days=0)
    budget = AttemptBudget(max_calls=1)
    provider = NeverCalled()
    saves: list[int] = []
    transport = _transport(budget, provider, calls=ConductorCallLog(collector), saves=saves, phase_limit=1)
    replies = []
    for _ in range(3):  # More than the attempt's and the phase's call allowance.
        if streaming:
            items = [item async for item in transport.stream_turn([], [{'name': 'review_evidence'}])]
            assert len(items) == 1
            replies.append(items[0])
        else:
            replies.append(await transport.turn([], [{'name': 'review_evidence'}]))
    for reply in replies:
        _assert_synthetic(reply)
    assert len({reply.tool_calls[0].id for reply in replies}) == 3
    assert not provider.sent
    assert budget.calls == budget.calls_completed == 0
    assert budget.agent_phase_calls == {}
    assert budget.context_bytes == 0 and budget.usage == {} and budget.agent_usage_unknown == 0
    assert budget.agent_runtime_reads == 3
    assert budget.summary()['agent_runtime_reads'] == 3
    assert len(saves) == 3  # The checkpoint still advances per turn, as it did before a forced request.
    assert not list(tmp_path.rglob('*.jsonl'))  # No model call is logged.


@pytest.mark.asyncio
async def test_runtime_call_still_honours_the_attempt_deadline() -> None:
    budget = AttemptBudget()
    budget.started -= budget.timeout_seconds + 1
    provider = NeverCalled()
    with pytest.raises(EnvironmentDiscoveryError) as caught:
        await _transport(budget, provider).turn([], [])
    assert caught.value.code == 'attempt_deadline'
    assert budget.agent_runtime_reads == 0 and not provider.sent


def test_stage_marks_pending_reads_runtime_delivered_and_then_offers_the_real_tools() -> None:
    pending = [1, 1]

    async def read() -> str:
        return '{}'
    stage = RequiredReads(lambda: read if pending else None, lambda: None)
    stage.validate_transport(EagerProvider())
    tools = [{'name': NAME}, {'name': 'review_evidence'}]
    selected = stage.select(tools, {'type': 'object'}, 'json_schema', None)
    assert selected.runtime_call == NAME
    assert selected.tools == [] and selected.tool_choice is None
    pending.clear()
    final = stage.select(tools, {'type': 'object'}, 'json_schema', None)
    assert final.runtime_call is None
    assert final.tools == [{'name': 'review_evidence'}]
    assert final.response_schema == {'type': 'object'} and final.response_mode == 'json_schema'


def test_runtime_deliveries_are_bounded_per_invocation(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(required_reads, 'MAX_RUNTIME_READS', 3)

    async def read() -> str:
        return '{}'
    stage = RequiredReads(lambda: read, lambda: None)
    stage.validate_transport(EagerProvider())
    for _ in range(3):
        assert stage.select([], None, None, None).runtime_call == NAME
    with pytest.raises(EnvironmentDiscoveryError) as caught:
        stage.select([], None, None, None)
    assert caught.value.code == 'agent_required_read_limit'


def test_policy_names_runtime_delivery() -> None:
    assert REQUIRED_READ_POLICY.startswith('required-reads-v2:runtime-delivered')


def _runtime_calls(messages: Any) -> list[str]:
    return [block['id'] for message in messages if message.role == 'assistant'
            for block in message.content if block.get('type') == 'tool_use' and block['name'] == NAME]


class Recording(EagerProvider):
    """Records each request's messages; refuses any forced or read-only request."""

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self.requests: list[Any] = []

    async def turn(self, messages: Any, tools: Any, **kwargs: Any) -> Reply:
        self.requests.append(list(messages))
        return await super().turn(messages, tools, **kwargs)


@pytest.mark.asyncio
@pytest.mark.parametrize('streaming', [False, True])
async def test_first_model_call_follows_the_last_read_with_every_tool(tmp_path: Any, streaming: bool) -> None:
    provider = Recording(streaming=streaming)
    req, runtime = experiment(tmp_path, provider, large=True)
    result = await run_environment_phase(req)
    assert result.value.verdict == 'accept'
    assert len(provider.sent) == req.budget.calls == req.budget.calls_completed == 1
    first = provider.sent[0]
    assert first['choice'] is None
    names = {tool['name'] for tool in first['tools']}
    assert NAME not in names and {'review_evidence', 'reread_evidence', 'locate_evidence'} <= names
    # Every required page reached the model's first request through the runtime's own calls.
    delivered = _runtime_calls(provider.requests[0])
    assert len(delivered) == req.budget.agent_runtime_reads > 4
    assert all(identity.startswith(RUNTIME_CALL_ID_PREFIX) for identity in delivered)
    results = {block['tool_use_id']: block for message in provider.requests[0] if message.role == 'user'
               for block in message.content if block.get('type') == 'tool_result'}
    assert set(delivered) <= set(results) and not any(results[key].get('is_error') for key in delivered)
    assert json.loads(results[delivered[-1]]['content'])['unread_count'] == 0
    assert result.evidence.remaining_required == 0
    assert result.agent.usage['input_tokens'] == 100
    assert runtime.result.status == 'accepted'


@pytest.mark.asyncio
async def test_reads_that_outnumber_the_call_allowance_complete_on_one_call(tmp_path: Any) -> None:
    provider = EagerProvider()
    req, _ = experiment(tmp_path, provider, large=True)
    req = replace(req, max_model_calls=1)
    req.budget.max_calls = 1
    result = await run_environment_phase(req)
    assert result.value.verdict == 'accept'
    assert req.budget.agent_runtime_reads > 1
    assert req.budget.calls == len(provider.sent) == 1


@pytest.mark.asyncio
async def test_each_runtime_read_is_still_budget_checked(tmp_path: Any) -> None:
    provider = EagerProvider()
    req, _ = experiment(tmp_path, provider, large=True)
    original = req.budget.check

    def expiring() -> None:
        if req.budget.agent_runtime_reads >= 2:
            raise EnvironmentDiscoveryError('expired', code='attempt_deadline')
        original()
    req.budget.check = expiring
    with pytest.raises(EnvironmentDiscoveryError) as caught:
        await run_environment_phase(req)
    # The second turn's admission passed (it counted the turn); the read itself then checked the budget and refused,
    # which, as with a forced call before, holds the phase as a failed evidence tool.
    assert caught.value.code == 'agent_evidence_tool_failed'
    assert req.budget.agent_runtime_reads == 2
    assert not provider.sent  # Reads remained, so the model was never asked.
    assert req.budget.calls == 0


@pytest.mark.asyncio
async def test_a_requested_source_is_delivered_before_the_next_model_call(tmp_path: Any) -> None:
    provider = Recording(source=True)
    req, _ = experiment(tmp_path, provider, source=True)
    result = await run_environment_phase(req)
    assert result.value.verdict == 'accept'
    # The packet, then each requested source, drained without a model call between them.
    assert len(provider.sent) == req.budget.calls == 3
    store = req.source_tools.catalogs['guide']
    after_guide = provider.requests[2]
    assert len(store.delivered) == store.page_count
    assert len(_runtime_calls(after_guide)) == req.budget.agent_runtime_reads

