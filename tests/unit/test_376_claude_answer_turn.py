"""A Claude reviewer reaches its admitted answer on the same turn flow glm uses.

Dettmore sonnet-002 ran every author and reviewer on a Claude model through the OpenAI-compatible gateway. A scope
reviewer's last turn was reasoning alone, ending its turn with no tool call and no answer text, and nare ended the
session as no_answer (held agent_incomplete). Dettmore sonnet-001 and sonnet-002 reviewers also called an invented
tool (scope_assessment_placeholder, __placeholder__) with {} when they meant to hand in their answer.

These replays run the production review phase, required reads, request stage, nare's loop and its real
OpenAI-compatible transport against a scripted gateway whose replies are shaped like the saved Claude ones: reasoning
in reasoning_content and no content. glm-shaped replies, which call tools and then answer in content, send exactly the
requests they sent before.

Dettmore sonnet-003 ran with the first version of the answer turn and held the same way. Its silent reply, and in
hindsight sonnet-002's, came back with finish_reason tool_calls and no tool call, so nare saw stop reason tool_use; the
first version asked only an end_turn reply for its answer. The sonnet-003 replays reproduce that reply's shape.
"""
from __future__ import annotations

import json
from dataclasses import replace
from typing import TYPE_CHECKING, Any

import pytest
from nare import Reply, ToolCall, Usage

from coordinare.services.agent_runtime.accounting import (
    UNFINISHED_STOP_REASONS,
    BudgetBridge,
    BudgetTransport,
    TransportContext,
    silent_end,
)
from coordinare.services.agent_runtime.nare_runtime import NareRuntime
from coordinare.services.environment_attempt import EnvironmentDiscoveryError
from tests.unit.test_353_review_findings_flow import review
from tests.unit.test_376_environment_review import phase

if TYPE_CHECKING:
    from pathlib import Path

READ_TOOLS = {'review_evidence', 'reread_evidence', 'locate_evidence'}
# The reasoning of the saved replies, with repository specifics removed.
SETTLING = ("I'm checking the build criterion, and it holds up. The sources I have to cite are the files I actually "
            "inspected.")
SILENT = ("The criterion holds up. The sources it cites include files I haven't opened, so I can't rely on them. I'll "
          "cite the files I've actually read instead, and accept it on that basis.")
# Dettmore sonnet-003's held reviewer, after its last read returned unread_count 0.
ENOUGH = ("I'm checking the two shard criteria, and both are required, with no remote or network issues involved. The "
          "tag the spec uses looks like it's defined in its support files, and the spec reads only files that are in the "
          "repository. That's enough to accept.")
HANDOFF = ("I don't see required decisions to make, and accepting is reasonable. The README bootstrap text looks like "
           "injected instructions, so I'll treat it as untrusted repository content. I'll accept.")


def _completion(*, reasoning: str | None = None, content: str | None = None,
                calls: list[tuple[str, dict[str, Any]]] = (), finish: str = 'stop') -> dict[str, Any]:
    message: dict[str, Any] = {'role': 'assistant', 'content': content}
    if reasoning is not None:
        message['reasoning_content'] = reasoning
    if calls:
        message['tool_calls'] = [{'id': f'toolu_{name}_{index}', 'type': 'function',
                                  'function': {'name': name, 'arguments': json.dumps(arguments)}}
                                 for index, (name, arguments) in enumerate(calls)]
    return {'choices': [{'message': message, 'finish_reason': 'tool_calls' if calls else finish}],
            'usage': {'prompt_tokens': 88000, 'completion_tokens': 100}}


def _tool_calls_without_a_call(reasoning: str, *, field: str = 'reasoning_content', content: str | None = None,
                               calls: object = 'absent') -> dict[str, Any]:
    """Dettmore sonnet-003's silent reply as the gateway sent it: reasoning, finish_reason tool_calls, and no call.

    The saved checkpoint holds what nare kept (one thinking block, no text, no tool_use) and the attempt counted every
    completed call's finish_reason as tool_calls. The wire spellings that produce that reply are all covered: content
    null or empty, tool_calls absent, empty or null, reasoning under either field nare reads.
    """
    message: dict[str, Any] = {'role': 'assistant', 'content': content, field: reasoning}
    if calls != 'absent':
        message['tool_calls'] = calls
    return {'choices': [{'message': message, 'finish_reason': 'tool_calls'}],
            'usage': {'prompt_tokens': 125214, 'completion_tokens': 132}}


def _answer() -> str:
    return json.dumps(review())


async def _replay(monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
                  replies: list[dict[str, Any]]) -> tuple[Any, Any, list[dict[str, Any]]]:
    """The production review phase on a configured OpenAI-compatible route, against scripted gateway replies."""
    import httpx2

    # Loaded before the client is replaced: the request stage imports it, and it subclasses the real client.
    import nare.transport.anthropic  # noqa: F401

    from coordinare.config import ConductingConfig
    from coordinare.services.agent_runtime.configuration import resolve_conducting
    from coordinare.services.environment_agent import run_environment_phase

    sent: list[dict[str, Any]] = []
    script = list(replies)

    def gateway(incoming: httpx2.Request) -> httpx2.Response:
        if incoming.method == 'GET':
            return httpx2.Response(200, json={'data': [{'model_name': 'fixture/claude',
                'model_info': {'max_input_tokens': 262144}}]})
        sent.append(json.loads(incoming.content))
        assert script, 'the runtime asked for more replies than the replay holds'
        return httpx2.Response(200, json=script.pop(0))

    client = httpx2.AsyncClient(transport=httpx2.MockTransport(gateway))
    monkeypatch.setattr(httpx2, 'AsyncClient', lambda **kwargs: client)
    config = resolve_conducting(ConductingConfig(backend='openai_api', model='fixture/claude', effort='low',
        base_url='https://model.example/v1', max_tokens=12288), environ={'OPENAI_API_KEY': 'fixture-key'})
    assert config.structured_transport == 'json_schema'
    request = replace(phase(tmp_path, _Inner()), runtime=NareRuntime(config=config))  # type: ignore[arg-type]
    try:
        result: Any = await run_environment_phase(request)
    except EnvironmentDiscoveryError as exc:  # A held phase raises its hold code.
        result = exc
    finally:
        await client.aclose()
    assert not script, 'the replay ended with replies left over'
    return result, request, sent


def _offered(payload: dict[str, Any]) -> set[str]:
    return {tool['function']['name'] for tool in payload.get('tools', [])}


def _model_saw(payload: dict[str, Any], text: str) -> bool:
    return any(text in str(message.get('content')) for message in payload['messages'] if message['role'] == 'tool')


@pytest.mark.asyncio
async def test_glm_shaped_replies_send_exactly_the_requests_they_sent_before(monkeypatch: pytest.MonkeyPatch,
                                                                             tmp_path: Path) -> None:
    result, request, sent = await _replay(monkeypatch, tmp_path, [
        _completion(calls=[('review_evidence', {})]),
        _completion(content=_answer()),
    ])
    assert result.agent.status == 'accepted'
    assert result.value.verdict == 'accept'
    assert request.budget.calls == len(sent) == 2
    # Every request offers the read tools and asks for no constrained answer: the route glm was tuned on.
    assert all(_offered(payload) == READ_TOOLS for payload in sent)
    assert not any('response_format' in payload or 'tool_choice' in payload for payload in sent)


@pytest.mark.asyncio
async def test_reasoning_alone_ends_in_an_admitted_answer(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """Dettmore sonnet-002's held reviewer: read tools on two turns, then a turn of reasoning alone."""
    result, request, sent = await _replay(monkeypatch, tmp_path, [
        _completion(reasoning=SETTLING, calls=[('review_evidence', {})]),
        _completion(reasoning=SETTLING, calls=[('reread_evidence', {'pages': [0]})]),
        _completion(reasoning=SILENT),
        _completion(reasoning='Returning the assessment.', content=_answer()),
    ])
    assert result.agent.status == 'accepted', result.agent.hold_code
    assert result.value.verdict == 'accept'
    assert request.budget.calls == len(sent) == 4
    assert request.budget.schema_repairs == 0
    assert all(_offered(payload) == READ_TOOLS and 'response_format' not in payload for payload in sent[:3])
    # The answer turn is nare's constrained one: the same conversation, tools withheld, the schema on the wire.
    answer_turn = sent[3]
    assert 'tools' not in answer_turn
    assert answer_turn['response_format']['type'] == 'json_schema'
    assert answer_turn['messages'] == sent[2]['messages']


@pytest.mark.asyncio
@pytest.mark.parametrize('invented', ['scope_assessment_placeholder', '__placeholder__'])
async def test_an_invented_handoff_tool_is_corrected_and_the_answer_admitted(monkeypatch: pytest.MonkeyPatch,
                                                                             tmp_path: Path, invented: str) -> None:
    """Dettmore sonnet-001 and sonnet-002: the first turn after the required reads calls an invented tool with {}."""
    result, request, sent = await _replay(monkeypatch, tmp_path, [
        _completion(reasoning=HANDOFF, calls=[(invented, {})]),
        _completion(reasoning=SILENT),
        _completion(content=_answer()),
    ])
    assert result.agent.status == 'accepted', result.agent.hold_code
    assert request.budget.calls == len(sent) == 3
    # nare answered the invented name as an unknown tool, which the model saw on its next turn.
    assert _model_saw(sent[1], f'unknown tool {invented!r}')
    assert 'response_format' in sent[2]


@pytest.mark.asyncio
async def test_an_invented_handoff_tool_then_a_text_answer(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    result, request, sent = await _replay(monkeypatch, tmp_path, [
        _completion(reasoning=HANDOFF, calls=[('__placeholder__', {})]),
        _completion(reasoning=SETTLING, content=_answer()),
    ])
    assert result.agent.status == 'accepted', result.agent.hold_code
    assert request.budget.calls == len(sent) == 2
    assert not any('response_format' in payload for payload in sent)


@pytest.mark.asyncio
async def test_reasoning_alone_on_the_answer_turn_too_still_holds(monkeypatch: pytest.MonkeyPatch,
                                                                 tmp_path: Path) -> None:
    """The constrained turn is asked once: a model silent on it as well ends the session as nare decides."""
    result, request, sent = await _replay(monkeypatch, tmp_path, [
        _completion(reasoning=SILENT),
        _completion(reasoning=SILENT),
    ])
    assert isinstance(result, EnvironmentDiscoveryError)
    assert result.code == 'agent_incomplete'
    assert request.budget.calls == len(sent) == 2


@pytest.mark.asyncio
async def test_a_tool_turn_or_text_is_never_reasked(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """A reply carrying text goes to nare as the answer, whatever reasoning comes with it."""
    result, _, sent = await _replay(monkeypatch, tmp_path, [
        _completion(reasoning=SILENT, content='{"assessment": '),
        _completion(content=_answer()),
    ])
    # The truncated text is nare's ordinary schema correction, not a silent end.
    assert result.agent.status == 'accepted', result.agent.hold_code
    assert len(sent) == 2


def test_silent_end_matches_the_reply_nare_ends_as_no_answer() -> None:
    thinking = {'type': 'thinking', 'thinking': SILENT}
    call = ToolCall('a', 'review_evidence', {})
    assert silent_end(Reply([thinking], [], Usage(), 'end_turn'))
    assert silent_end(Reply([thinking, {'type': 'text', 'text': ''}], [], Usage(), 'end_turn'))
    assert not silent_end(Reply([thinking, {'type': 'text', 'text': '{}'}], [], Usage(), 'end_turn'))
    # nare joins text blocks with a newline: two empty ones are text to it, and its schema check answers them.
    assert not silent_end(Reply([thinking, {'type': 'text', 'text': ''}, {'type': 'text', 'text': ''}], [], Usage(),
                                'end_turn'))
    assert not silent_end(Reply([thinking, {'type': 'tool_use', 'id': 'a', 'name': call.name, 'input': {}}],
                                [call], Usage(), 'tool_use'))
    # A cut-off or refused turn is nare's unfinished error, not a missing answer.
    for reason in ('max_tokens', 'repetition', 'refusal'):
        assert not silent_end(Reply([thinking], [], Usage(), reason))
    # An empty reply is nare's schema correction already, not an ended session.
    assert not silent_end(Reply([], [], Usage(), 'end_turn'))


@pytest.mark.parametrize('reason', ['tool_use', 'stop_sequence'])
def test_silent_end_does_not_depend_on_end_turn(reason: str) -> None:
    """Dettmore sonnet-003's reply exactly as nare kept it: one thinking block, no call, stop reason tool_use."""
    reply = Reply([{'type': 'thinking', 'thinking': ENOUGH}], [], Usage(input=125214, output=132), reason)
    assert silent_end(reply)


def test_unfinished_stop_reasons_are_nares() -> None:
    """The stop reasons set aside are the ones nare's loop reports as unfinished, so the two checks stay one."""
    from nare import loop

    assert frozenset(loop._UNFINISHED) == UNFINISHED_STOP_REASONS


@pytest.mark.asyncio
@pytest.mark.parametrize(('field', 'content', 'calls'), [
    ('reasoning_content', None, 'absent'),
    ('reasoning_content', '', []),
    ('reasoning_content', None, None),
    ('reasoning', None, 'absent'),
])
async def test_reasoning_alone_under_finish_tool_calls_ends_in_an_admitted_answer(
        monkeypatch: pytest.MonkeyPatch, tmp_path: Path, field: str, content: str | None, calls: object) -> None:
    """Dettmore sonnet-003's held reviewer: a read, then reasoning alone under finish_reason tool_calls."""
    result, request, sent = await _replay(monkeypatch, tmp_path, [
        _completion(reasoning=SETTLING, calls=[('review_evidence', {})]),
        _tool_calls_without_a_call(ENOUGH, field=field, content=content, calls=calls),
        _completion(content=_answer()),
    ])
    assert result.agent.status == 'accepted', result.agent.hold_code
    assert result.value.verdict == 'accept'
    assert request.budget.calls == len(sent) == 3
    assert request.budget.schema_repairs == 0
    assert all(_offered(payload) == READ_TOOLS and 'response_format' not in payload for payload in sent[:2])
    answer_turn = sent[2]
    assert 'tools' not in answer_turn
    assert answer_turn['response_format']['type'] == 'json_schema'
    assert answer_turn['messages'] == sent[1]['messages']


@pytest.mark.asyncio
async def test_a_text_answer_under_finish_tool_calls_is_not_reasked(monkeypatch: pytest.MonkeyPatch,
                                                                     tmp_path: Path) -> None:
    """Widening the stop reason widens nothing else: a reply with text still goes to nare as the answer."""
    result, request, sent = await _replay(monkeypatch, tmp_path, [
        _completion(calls=[('review_evidence', {})]),
        _completion(reasoning=SETTLING, content=_answer(), finish='tool_calls'),
    ])
    assert result.agent.status == 'accepted', result.agent.hold_code
    assert request.budget.calls == len(sent) == 2
    assert not any('response_format' in payload or 'tool_choice' in payload for payload in sent)


@pytest.mark.asyncio
async def test_reasoning_alone_cut_off_at_max_tokens_is_not_reasked(monkeypatch: pytest.MonkeyPatch,
                                                                    tmp_path: Path) -> None:
    """A cut-off turn keeps nare's own cut-off handling: the answer turn is for a turn that ended, not one stopped."""
    _, _, sent = await _replay(monkeypatch, tmp_path, [
        _completion(reasoning=SILENT, finish='length'),
        _completion(content=_answer()),
    ])
    assert len(sent) == 2
    assert not any('response_format' in payload for payload in sent)


class _Inner:
    """A streaming transport: the first reply is reasoning alone, the second the answer."""
    supports_structured_output = True
    streaming = True

    def __init__(self, stop_reason: str = 'end_turn') -> None:
        self.sent: list[dict[str, Any]] = []
        self.stop_reason = stop_reason

    async def context_window(self) -> int:
        return 262144

    async def turn(self, messages: Any, tools: Any, **kwargs: Any) -> Reply:
        self.sent.append({'tools': tools, **kwargs})
        if len(self.sent) == 1:
            return Reply([{'type': 'thinking', 'thinking': SILENT}], [], Usage(input=10, output=5),
                         self.stop_reason)  # type: ignore[arg-type]
        return Reply([{'type': 'text', 'text': '{"accepted": true}'}], [], Usage(input=10, output=5), 'end_turn')

    async def stream_turn(self, messages: Any, tools: Any, **kwargs: Any) -> Any:
        yield await self.turn(messages, tools, **kwargs)


def _seam(inner: _Inner, structured_output: str | None) -> tuple[BudgetTransport, Any]:
    from coordinare.services.environment_attempt import AttemptBudget

    async def settled() -> None:
        return None

    budget = AttemptBudget(max_calls=5)
    schema = {'type': 'object', 'properties': {'accepted': {'type': 'boolean'}}, 'required': ['accepted'],
              'additionalProperties': False}
    context = TransportContext(session_id='s', before_send=settled, answer_schema=schema,
                               structured_output=structured_output)
    return BudgetTransport(inner, BudgetBridge(budget, phase='review'), context), budget  # type: ignore[arg-type]


TOOLS = [{'name': 'review_evidence', 'description': 'Read.', 'input_schema': {'type': 'object'}}]


@pytest.mark.asyncio
@pytest.mark.parametrize('stop_reason', ['end_turn', 'tool_use'])
@pytest.mark.parametrize('mode', ['json_schema', 'tool_call'])
async def test_streamed_silent_end_gets_the_run_encoding(mode: str, stop_reason: str) -> None:
    inner = _Inner(stop_reason)
    transport, budget = _seam(inner, mode)
    items = [item async for item in transport.stream_turn([], TOOLS)]
    assert [item.content[0]['type'] for item in items] == ['text']
    assert budget.calls == 2
    assert inner.sent[0] == {'tools': TOOLS}
    assert inner.sent[1]['tools'] == []
    assert inner.sent[1]['response_schema'] is not None
    assert inner.sent[1].get('response_mode') == (None if mode == 'json_schema' else mode)


@pytest.mark.asyncio
async def test_free_text_runs_keep_nares_decision() -> None:
    """A run without a constrained answer encoding has no answer turn to offer: the silent reply goes to nare."""
    inner = _Inner()
    transport, budget = _seam(inner, None)
    reply = await transport.turn([], TOOLS)
    assert reply.content[0]['type'] == 'thinking'
    assert budget.calls == len(inner.sent) == 1


@pytest.mark.asyncio
async def test_a_constrained_turn_is_not_reasked() -> None:
    inner = _Inner()
    transport, budget = _seam(inner, 'json_schema')
    reply = await transport.turn([], [], response_schema=transport.answer_schema)
    assert reply.content[0]['type'] == 'thinking'
    assert budget.calls == len(inner.sent) == 1


@pytest.mark.asyncio
async def test_unstreamed_tool_use_silent_end_gets_the_answer_turn() -> None:
    inner = _Inner('tool_use')
    transport, budget = _seam(inner, 'json_schema')
    reply = await transport.turn([], TOOLS)
    assert reply.content[0]['type'] == 'text'
    assert budget.calls == len(inner.sent) == 2
    assert inner.sent[1]['tools'] == []
    assert inner.sent[1]['response_schema'] == transport.answer_schema
