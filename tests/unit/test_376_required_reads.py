"""Only inference is scripted; production phase, nare, receipts and validators run."""
from __future__ import annotations

import asyncio
import hashlib
import json
from dataclasses import replace

import pytest
from nare import Reply, ToolCall, Usage

from coordinare.services.agent_runtime.evidence import EvidenceSource
from coordinare.services.agent_runtime.nare_runtime import NareRuntime
from coordinare.services.environment_agent import PinnedSourceTools, run_environment_phase
from coordinare.services.environment_attempt import EnvironmentDiscoveryError
from coordinare.services.environment_discovery import DiscoveryLimits
from coordinare.services.environment_inspection import SourceInspection
from tests.unit.test_351_environment_discovery import PATH, SOURCE
from tests.unit.test_353_review_findings_flow import finding, review
from tests.unit.test_376_environment_review import phase

NAME = 'continue_required_reads'

class ReadBarrierRuntime(NareRuntime):
    def __init__(self, transport):
        super().__init__(transport=transport)
        self.request = None
        self.result = None

    async def run(self, request):
        self.request = request
        self.result = await super().run(request)
        return self.result


def tool_reply(name, arguments, number):
    call = ToolCall(f'call-{number}', name, arguments)
    return Reply([{'type': 'tool_use', 'id': call.id, 'name': name, 'input': arguments}],
                 [call], Usage(input=100, output=10), 'tool_use')


class EagerProvider:
    required_tool_choice = 'required'
    """Wants to answer every turn it is asked. Required reads are delivered by the runtime, so it is never sent a
    forced continue_required_reads request; guard() runs on each request it does receive."""
    def __init__(self, answer=None, *, source=False, compact=False, cancel_at=None, streaming=False, guard=None):
        self.answer = answer or review()
        self.source = source
        self.compact = compact
        self.cancel_at = cancel_at
        self.streaming = streaming
        self.guard = guard
        self.sent = []
        self.received = {}
        self.source_paths = [PATH, "guide"] if source else []

    async def context_window(self):
        return 65536 if self.compact else 262144

    async def turn(self, messages, tools, *, response_schema=None, response_mode=None, tool_choice=None):
        assert tool_choice != 'required' and NAME not in {tool['name'] for tool in tools}
        if self.guard is not None:
            self.guard()
        self.sent.append({'tools': tools, 'choice': tool_choice, 'schema': response_schema, 'mode': response_mode})
        for message in messages:
            for block in message.content:
                if block.get('type') == 'tool_result' and isinstance(block.get('content'), str):
                    try:
                        payload = json.loads(block['content'])
                    except ValueError:
                        continue
                    for page in payload.get('pages', []):
                        assert hashlib.sha256(page['content'].encode()).hexdigest() == page['sha256']
                        assert len(block['content']) <= 30000
                        key = (page['source'], page['id'])
                        assert self.received.get(key, page) == page
                        self.received[key] = page
        if len(self.sent) == self.cancel_at:
            raise asyncio.CancelledError
        if self.source_paths:
            return tool_reply('read_source', {'path': self.source_paths.pop(0)}, len(self.sent))
        return Reply([{'type': 'text', 'text': json.dumps(self.answer)}], [], Usage(input=100, output=10), 'end_turn')

    async def stream_turn(self, messages, tools, **kwargs):
        yield await self.turn(messages, tools, **kwargs)


def experiment(tmp_path, provider, *, large=False, source=False, compact=False):
    runtime = ReadBarrierRuntime(provider)
    req = replace(phase(tmp_path, provider), runtime=runtime, phase_timeout_seconds=10)
    req.budget.max_schema_repairs = 0
    if large:
        text = ('arbitrary nested input 漢字 \\ "\n' * 6000)
        extra = EvidenceSource('nested/generic.input', text, hashlib.sha256(text.encode()).hexdigest())
        req = replace(req, sources=(*req.sources, extra), required=req.required | {extra.key})
    if source:
        async def fetch(path):
            return SOURCE if path == PATH else 'arbitrary nested source 漢字\n' * 6500
        req = replace(req, source_tools=PinnedSourceTools(SourceInspection([PATH, 'guide'], fetch, DiscoveryLimits())))
    return req, runtime


def cancel_during_reads(req, when):
    """Cancel between two runtime-delivered reads, which no longer pass through the provider."""
    original = req.budget.check

    def check():
        if when():
            raise asyncio.CancelledError
        original()
    req.budget.check = check


@pytest.mark.asyncio
@pytest.mark.parametrize('streaming', [False, True])
async def test_complete_packet_then_answer_with_zero_corrections(tmp_path, streaming):
    provider = EagerProvider(streaming=streaming)
    req, runtime = experiment(tmp_path, provider, large=True)
    result = await run_environment_phase(req)
    assert result.value.verdict == 'accept'
    assert result.evidence.remaining_required == 0
    assert req.budget.schema_repairs == req.budget.agent_evidence_errors == 0
    # Every batch was delivered by the runtime; the one model call is the answer.
    assert req.budget.calls == req.budget.calls_completed == len(provider.sent) == 1
    assert result.agent.usage['input_tokens'] == 100
    assert result.agent.usage['output_tokens'] == 10
    assert req.budget.agent_runtime_reads > 4
    for source in req.sources:
        returned = ''.join(page['content'] for (key, _), page in sorted(provider.received.items()) if key == source.key)
        assert returned == (source.content if source.key in req.required else '')
    assert provider.sent[-1]['choice'] is None
    assert runtime.request.check is not None


@pytest.mark.asyncio
async def test_requested_source_is_drained_before_eager_answer(tmp_path):
    provider = EagerProvider(source=True)
    req, _ = experiment(tmp_path, provider, source=True)
    result = await run_environment_phase(req)
    assert result.value.verdict == 'accept'
    assert not req.source_tools.issues()
    assert req.source_tools.inspection.reads == 2
    store = req.source_tools.catalogs['guide']
    assert len(store.delivered) == store.page_count > 30
    assert req.budget.schema_repairs == 0
    returned = ''.join(page['content'] for (key, _), page in sorted(provider.received.items()) if key == 'guide')
    assert returned == req.source_tools.inspection.source_files['guide']


@pytest.mark.asyncio
@pytest.mark.parametrize('source', [False, True])
async def test_eager_provider_is_never_asked_while_required_reads_remain(tmp_path, source):
    """A provider that would answer at once used to be able to skip a forced read and hit the read validator; it is
    now never given a turn while packet, requested-source or observation debt remains."""
    holder = {}

    def no_debt():
        assert holder['runtime'].request.evidence_catalog.remaining_required == 0
        if source:
            assert not req.source_tools.issues()
    provider = EagerProvider(source=source, guard=no_debt)
    req, runtime = experiment(tmp_path, provider, large=True, source=source)
    holder['runtime'] = runtime
    req.budget.max_schema_repairs = 0
    result = await run_environment_phase(req)
    assert result.value.verdict == 'accept'
    assert 'review_evidence_unread' not in req.budget.validation_codes
    assert len(provider.sent) == req.budget.calls == (3 if source else 1)


@pytest.mark.asyncio
@pytest.mark.parametrize('verdict', ['revise', 'indeterminate'])
async def test_complete_reads_do_not_change_genuine_verdict(tmp_path, verdict):
    provider = EagerProvider(review(verdict=verdict, findings=[finding()]))
    req, _ = experiment(tmp_path, provider)
    result = await run_environment_phase(req)
    assert result.value.verdict == verdict
    assert result.data == provider.answer['assessment']
    assert req.budget.schema_repairs == 0


@pytest.mark.asyncio
async def test_invalid_domain_answer_remains_rejected_after_reads(tmp_path):
    answer = review()
    answer['assessment']['sources'] = ['unread/fictional']
    provider = EagerProvider(answer)
    req, _ = experiment(tmp_path, provider)
    with pytest.raises(EnvironmentDiscoveryError):
        await run_environment_phase(req)
    assert provider.received
    assert len(provider.sent) == 1  # The answer, after every required page (max_schema_repairs is 0).


@pytest.mark.asyncio
async def test_call_exhaustion_still_stops_the_model_after_runtime_reads(tmp_path):
    """Runtime reads spend no model call, but the call allowance still bounds the model: the requested source is
    delivered without one, and the model is refused the call after it."""
    provider = EagerProvider(source=True)
    req, _ = experiment(tmp_path, provider, source=True)
    req.budget.max_calls = 1
    with pytest.raises(EnvironmentDiscoveryError) as caught:
        await run_environment_phase(req)
    assert caught.value.code == 'attempt_call_limit'
    assert len(provider.sent) == req.budget.calls == 1
    assert req.source_tools.catalogs[PATH].remaining_required == 0
    assert req.budget.agent_runtime_reads >= 1
    assert req.budget.schema_repairs == 0


@pytest.mark.asyncio
async def test_compaction_does_not_reset_receipts_or_lose_full_delivery(tmp_path):
    provider = EagerProvider(compact=True)
    req, _ = experiment(tmp_path, provider, large=True)
    result = await run_environment_phase(req)
    assert result.value.verdict == 'accept'
    assert req.budget.agent_compactions > 0
    assert result.evidence.remaining_required == 0
    # Compaction elided the earliest batches before the model's first request, as it elided them after a forced
    # turn before (a forced turn could not act on them); the receipts still record every delivered page once.
    assert 0 < len(provider.received) < len(result.evidence.delivered)
    assert {page for _, page in provider.received} <= set(result.evidence.delivered)
    assert len(provider.sent) == 1


@pytest.mark.asyncio
async def test_pending_observation_is_drained_without_creating_another_action(tmp_path):
    from coordinare.services.environment_agent import ObservationTools
    observations = ObservationTools()
    key = observations.register({'opaque_output': 'untrusted generic observation 漢字' * 5000})
    provider = EagerProvider()
    req, _ = experiment(tmp_path, provider)
    result = await run_environment_phase(replace(req, observations=observations))
    assert result.value.verdict == 'accept'
    assert not observations.issues()
    assert len(observations.catalogs) == 1
    assert observations.catalogs[key].remaining_required == 0
    assert req.budget.trial_runs == req.budget.probe_batches == 0


@pytest.mark.asyncio
async def test_verified_cancel_resume_preserves_receipts_and_absolute_deadline(tmp_path):
    provider = EagerProvider()
    req, runtime = experiment(tmp_path, provider, large=True)
    cancel_during_reads(req, lambda: req.budget.agent_runtime_reads == 3)
    with pytest.raises(asyncio.CancelledError):
        await run_environment_phase(req)
    saved = await req.checkpoint_store.load_verified(runtime.result.checkpoint_key, runtime.request.identity)
    assert saved.terminal_status == 'cancelled'
    assert 0 < len(saved.evidence.delivered) < runtime.request.evidence_catalog.page_count
    assert req.budget.calls == req.budget.calls_completed == 0 and not provider.sent
    assert req.budget.agent_usage_unknown == 0
    del req.budget.check  # The cancellation hook; the class method checks the deadline again.
    second = EagerProvider()
    resumed_runtime = ReadBarrierRuntime(second)
    resumed = await run_environment_phase(replace(req, runtime=resumed_runtime, checkpoint_key=runtime.result.checkpoint_key))
    final = await req.checkpoint_store.load_verified(resumed.agent.checkpoint_key, resumed_runtime.request.identity)
    assert final.phase_expires_at == saved.phase_expires_at
    assert set(saved.evidence.delivered) <= set(final.evidence.delivered)
    assert resumed.evidence.remaining_required == 0
    assert resumed.agent.usage['input_tokens'] == len(second.sent) * 100 == 100
    assert req.budget.calls == len(second.sent)
    assert req.budget.agent_usage_unknown == 0 and req.budget.schema_repairs == 0
    assert resumed.value.verdict == 'accept'


@pytest.mark.asyncio
async def test_policy_change_and_byte_tampering_refuse_checkpoint(tmp_path):
    provider = EagerProvider(cancel_at=1)
    req, runtime = experiment(tmp_path, provider, large=True)
    with pytest.raises(asyncio.CancelledError):
        await run_environment_phase(req)
    saved = await req.checkpoint_store.load_verified(runtime.result.checkpoint_key, runtime.request.identity)
    with pytest.raises(EnvironmentDiscoveryError):
        await req.checkpoint_store.load_verified(runtime.result.checkpoint_key,
            replace(saved.identity, policy_digest='0' * 64))
    path = tmp_path / runtime.result.checkpoint_key
    # Content-addressed object, not the native session's counters, is corrupted.
    path.write_bytes(path.read_bytes() + b' ')
    with pytest.raises(EnvironmentDiscoveryError):
        await req.checkpoint_store.load_verified(runtime.result.checkpoint_key, runtime.request.identity)


@pytest.mark.asyncio
async def test_expired_attempt_does_not_read_or_send(tmp_path):
    provider = EagerProvider()
    req, _ = experiment(tmp_path, provider)
    req.budget.started -= req.budget.timeout_seconds + 1
    with pytest.raises(EnvironmentDiscoveryError) as caught:
        await run_environment_phase(req)
    assert caught.value.code == 'attempt_deadline'
    assert not provider.sent and not provider.received


@pytest.mark.asyncio
async def test_unknown_required_tool_semantics_refuse_before_inference(tmp_path):
    provider = EagerProvider()
    provider.required_tool_choice = None
    req, _ = experiment(tmp_path, provider)
    with pytest.raises(EnvironmentDiscoveryError) as caught:
        await run_environment_phase(req)
    assert caught.value.code == 'agent_required_tools_unsupported'
    assert not provider.sent and req.budget.calls == 0


@pytest.mark.asyncio
async def test_dynamic_source_resume_uses_verified_partial_catalog_without_fetching_again(tmp_path):
    provider = EagerProvider(source=True)
    req, runtime = experiment(tmp_path, provider, source=True)

    def guide_partly_read():
        store = req.source_tools.catalogs.get('guide')
        return store is not None and len(store.delivered) >= 3
    cancel_during_reads(req, guide_partly_read)
    with pytest.raises(asyncio.CancelledError):
        await run_environment_phase(req)
    del req.budget.check
    store = req.source_tools.catalogs['guide']
    before = store.receipt()
    assert 0 < len(before.delivered) < store.page_count
    assert len(provider.sent) == 2  # read_source(PATH) and read_source(guide); the guide's pages were the runtime's.
    second = EagerProvider()
    async def must_not_fetch(path):
        raise AssertionError('Resume must use verified snapshot bytes')
    new_navigation = PinnedSourceTools(SourceInspection([PATH, 'guide'], must_not_fetch, DiscoveryLimits()))
    resumed_runtime = ReadBarrierRuntime(second)
    resumed = await run_environment_phase(replace(req, runtime=resumed_runtime,
        source_tools=new_navigation, checkpoint_key=runtime.result.checkpoint_key))
    assert resumed.value.verdict == 'accept'
    assert new_navigation.inspection.reads == req.source_tools.inspection.reads
    assert new_navigation.inspection.source_files['guide'] == req.source_tools.inspection.source_files['guide']
    assert not new_navigation.issues()
    assert before.catalog_digest == new_navigation.catalogs['guide'].receipt().catalog_digest
    assert len(new_navigation.catalogs['guide'].delivered) == store.page_count


@pytest.mark.asyncio
async def test_held_checkpoint_is_not_reopened_by_read_controller(tmp_path):
    answer = review()
    answer['assessment']['sources'] = ['unread/fictional']
    provider = EagerProvider(answer)
    req, runtime = experiment(tmp_path, provider)
    req.budget.max_schema_repairs = 0
    with pytest.raises(EnvironmentDiscoveryError):
        await run_environment_phase(req)
    second = EagerProvider()
    with pytest.raises(EnvironmentDiscoveryError) as caught:
        await run_environment_phase(replace(req, runtime=ReadBarrierRuntime(second),
            checkpoint_key=runtime.result.checkpoint_key))
    assert caught.value.code == 'attempt_schema_limit'
    assert not second.sent


@pytest.mark.asyncio
async def test_tool_name_collision_refuses_without_sending_or_reading(tmp_path):
    from nare import Tool
    provider = EagerProvider()
    req, _ = experiment(tmp_path, provider)
    async def must_not_run(arguments):
        raise AssertionError('Must never execute')
    collision = Tool(name=NAME, description='Conflicting tool', input_schema={'type': 'object'}, call=must_not_run)
    with pytest.raises(EnvironmentDiscoveryError) as caught:
        await run_environment_phase(replace(req, tools=(collision,)))
    assert caught.value.code == 'agent_prerequisite_tool_collision'
    assert not provider.sent


@pytest.mark.asyncio
async def test_automatic_resume_finds_policy_bound_checkpoint_without_reset(tmp_path):
    provider = EagerProvider(source=True, cancel_at=2)
    req, runtime = experiment(tmp_path, provider, source=True)
    with pytest.raises(asyncio.CancelledError):
        await run_environment_phase(req)
    assert req.budget.calls == 2 and req.budget.calls_completed == 1 and req.budget.agent_usage_unknown == 1
    key = runtime.result.checkpoint_key
    second = EagerProvider()
    continued = ReadBarrierRuntime(second)
    result = await run_environment_phase(replace(req, runtime=continued))
    assert continued.request.checkpoint_key == key
    assert result.agent.usage['input_tokens'] == (1 + len(second.sent)) * 100
    assert req.budget.calls_completed == 1 + len(second.sent)


@pytest.mark.asyncio
@pytest.mark.parametrize('mode', ['json_schema', 'json_object', 'tool_call'])
@pytest.mark.parametrize('streaming', [False, True])
async def test_actual_openai_wire_separates_read_and_selected_answer_encoding(mode, streaming):
    import httpx2
    from nare.session import Message
    from nare.transport.openai import OpenAITransport

    from coordinare.services.agent_runtime.accounting import (
        BudgetBridge,
        BudgetTransport,
        TransportContext,
    )
    from coordinare.services.agent_runtime.evidence import EvidenceRead, EvidenceStore
    from coordinare.services.agent_runtime.required_reads import RequiredReads
    from tests.unit.test_376_agent_runtime import request

    sent = []
    def provider(incoming):
        body = json.loads(incoming.content)
        sent.append(body)
        name = 'nare_final_answer'
        arguments = '{"accepted":true}'
        is_tool = mode == 'tool_call'
        message = ({'role': 'assistant', 'content': None, 'tool_calls': [{
            'id': f'wire-{len(sent)}', 'type': 'function',
            'function': {'name': name, 'arguments': arguments}}]} if is_tool else
            {'role': 'assistant', 'content': arguments})
        finish = 'tool_calls' if is_tool else 'stop'
        usage = {'prompt_tokens': 100, 'completion_tokens': 10}
        if not body.get('stream'):
            return httpx2.Response(200, json={'choices': [{'message': message, 'finish_reason': finish}], 'usage': usage})
        delta = dict(message)
        if is_tool:
            delta['tool_calls'] = [{'index': 0, **message['tool_calls'][0]}]
        chunks = [{'choices': [{'index': 0, 'delta': delta, 'finish_reason': None}]},
                  {'choices': [{'index': 0, 'delta': {}, 'finish_reason': finish}], 'usage': usage}]
        content = ''.join('data: ' + json.dumps(chunk) + '\n\n' for chunk in chunks) + 'data: [DONE]\n\n'
        return httpx2.Response(200, content=content, headers={'content-type': 'text/event-stream'})

    client = httpx2.AsyncClient(transport=httpx2.MockTransport(provider))
    inner = OpenAITransport(model='fixture/native', api_key='fixture-key', base_url='https://model.example/v1',
                            system='Read required facts and return the declared JSON answer.', http_client=client)
    content = 'required immutable input'
    catalog = EvidenceStore((EvidenceSource('nested/input', content, hashlib.sha256(content.encode()).hexdigest()),),
                            required=frozenset({'nested/input'}))
    async def check(answer):
        return []
    req = replace(request(check), evidence_catalog=catalog)
    async def read():
        return (await catalog.read(EvidenceRead())).serialized
    async def saved():
        pass
    barrier = RequiredReads(lambda: read if catalog.remaining_required else None, req.budget.check)
    barrier.validate_transport(inner)
    wrapped = BudgetTransport(inner, BudgetBridge(req.budget, phase='review'),
        TransportContext(session_id='wire', before_send=saved, request_stage=barrier))
    messages = [Message('user', [{'type': 'text', 'text': 'Assess the required input.'}])]
    async def call():
        options = {'response_schema': req.answer_schema, 'response_mode': mode}
        if streaming:
            events = [event async for event in wrapped.stream_turn(messages, [], **options)]
            assert len([event for event in events if isinstance(event, Reply)]) == 1
            return next(event for event in events if isinstance(event, Reply))
        return await wrapped.turn(messages, [], **options)
    try:
        first = await call()
        assert not sent  # The read is the runtime's: nothing reached the wire.
        (read_call,) = first.tool_calls
        assert read_call.name == NAME
        result = await barrier.tool.call(read_call.args)
        messages += [Message('assistant', first.content), Message('user', [
            {'type': 'tool_result', 'tool_use_id': read_call.id, 'content': result}])]
        final = await call()
    finally:
        await client.aclose()
    assert first.usage.input == 0 and final.usage.input == 100
    assert req.budget.calls == 1 and req.budget.agent_runtime_reads == 1
    (body,) = sent
    # The answer request carries the runtime's call as an ordinary assistant tool call and its result.
    assert body['messages'][-2]['tool_calls'] == [{'id': read_call.id, 'type': 'function',
                                                   'function': {'name': NAME, 'arguments': '{}'}}]
    assert body['messages'][-1] == {'role': 'tool', 'tool_call_id': read_call.id, 'content': result}
    assert NAME not in {tool['function']['name'] for tool in body.get('tools') or []}
    if mode == 'tool_call':
        assert body['tool_choice'] == {'type': 'function', 'function': {'name': 'nare_final_answer'}}
        assert body['parallel_tool_calls'] is False
    else:
        assert not body.get('tools')
        assert body['response_format']['type'] == mode
        if mode == 'json_schema':
            assert body['response_format']['json_schema']['schema'] == req.answer_schema
    assert catalog.remaining_required == 0


@pytest.mark.asyncio
async def test_anthropic_non_thinking_required_read_sends_no_forced_request():
    import httpx2
    from nare.transport.anthropic import AnthropicTransport

    from coordinare.services.agent_runtime.accounting import (
        BudgetBridge,
        BudgetTransport,
        TransportContext,
    )
    from coordinare.services.agent_runtime.required_reads import RequiredReads
    from coordinare.services.environment_attempt import AttemptBudget
    sent = []
    def provider(incoming):
        sent.append(json.loads(incoming.content))
        return httpx2.Response(200, json={'id': 'fixture-message', 'type': 'message', 'role': 'assistant',
            'model': 'fixture/native', 'content': [{'type': 'text', 'text': '{}'}],
            'stop_reason': 'end_turn', 'stop_sequence': None, 'usage': {'input_tokens': 30, 'output_tokens': 5}})
    client = httpx2.AsyncClient(transport=httpx2.MockTransport(provider))
    transport = AnthropicTransport(model='fixture/native', api_key='fixture-key',
                                  base_url='https://model.example', http_client=client)
    pending = [1]
    async def read():
        pending.clear()
        return '{}'
    async def saved():
        pass
    stage = RequiredReads(lambda: read if pending else None, lambda: None)
    budget = AttemptBudget()
    wrapped = BudgetTransport(transport, BudgetBridge(budget, phase='review'),
                              TransportContext(session_id='wire', before_send=saved, request_stage=stage))
    tools = [{'name': NAME, 'description': 'read', 'input_schema': {'type': 'object'}},
             {'name': 'review_evidence', 'description': 'review', 'input_schema': {'type': 'object'}}]
    try:
        stage.validate_transport(transport)
        delivered = await wrapped.turn([], tools)
        assert not sent
        await stage.tool.call(delivered.tool_calls[0].args)
        reply = await wrapped.turn([], tools)
    finally:
        await client.aclose()
    (body,) = sent
    assert 'tool_choice' not in body or body['tool_choice'] != {'type': 'any'}
    assert [tool['name'] for tool in body['tools']] == ['review_evidence']
    assert 'thinking' not in body
    assert reply.usage.input == 30 and budget.calls == 1 and budget.agent_runtime_reads == 1


@pytest.mark.parametrize('thinking,streaming', [(True, False), (False, True)])
def test_unverified_anthropic_modes_refuse_without_altering_configuration(thinking, streaming):
    from nare.transport.anthropic import AnthropicTransport

    from coordinare.services.agent_runtime.required_reads import RequiredReads
    transport = object.__new__(AnthropicTransport)
    transport.thinking = {'type': 'adaptive'} if thinking else None
    transport.streaming = streaming
    stage = RequiredReads(lambda: None, lambda: None)
    with pytest.raises(EnvironmentDiscoveryError) as caught:
        stage.validate_transport(transport)
    assert caught.value.code == 'agent_required_tools_unsupported'
    assert transport.thinking == ({'type': 'adaptive'} if thinking else None)
    assert transport.streaming is streaming
