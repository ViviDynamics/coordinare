"""The validation harness can run its native agent runtime on nare's Anthropic transport.

Three Claude comparison runs on the OpenAI-compatible gateway route failed on translation artefacts: invented tool
names, finish_reason tool_calls with no call, and turns holding reasoning alone. The gateway also exposes Anthropic's
own Messages API, so --native-provider anthropic sends the native runtime there through nare's Anthropic transport,
where thinking, tool_use and stop reasons arrive as Anthropic sends them.

These tests run the real Anthropic SDK client against a local fake gateway (a plain HTTP server, so nothing in the
client is patched), and the production review phase on that route. The default route stays the OpenAI one, built
exactly as before.
"""
from __future__ import annotations

import json
import threading
from dataclasses import replace
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import TYPE_CHECKING, Any

import pytest
from nare import Reply, ToolCall, Usage
from nare.session import Message
from scripts.validate_environment_repositories import Profile, main, native_conducting

from coordinare.config import ConductingConfig
from coordinare.services.agent_runtime.anthropic_answers import (
    ANSWER_TOOL,
    NOT_ONE_ANSWER,
    AnthropicAnswerTransport,
    answer_reply,
)
from coordinare.services.agent_runtime.configuration import resolve_conducting
from coordinare.services.environment_attempt import EnvironmentDiscoveryError
from tests.unit.test_353_review_findings_flow import review

if TYPE_CHECKING:
    from collections.abc import Iterator
    from pathlib import Path

KEY = 'fixture-gateway-key'
READ_TOOLS = {'review_evidence', 'reread_evidence', 'locate_evidence'}
MAP_SCHEMA = {'type': 'object', 'additionalProperties': False, 'required': ['word', 'counts'],
              'properties': {'word': {'type': 'string'},
                             'counts': {'type': 'object', 'additionalProperties': {'type': 'integer'}}}}


def _message(content: list[dict[str, Any]], stop: str) -> dict[str, Any]:
    return {'id': 'msg_fixture', 'type': 'message', 'role': 'assistant', 'model': 'claude-fixture',
            'content': content, 'stop_reason': stop, 'stop_sequence': None,
            'usage': {'input_tokens': 1200, 'output_tokens': 40, 'cache_read_input_tokens': 800,
                      'cache_creation_input_tokens': 0}}


def _thinking() -> dict[str, Any]:
    # Display omitted, the Claude default: empty reasoning text, signed.
    return {'type': 'thinking', 'thinking': '', 'signature': 'fixture-signature'}


def _call(name: str, arguments: dict[str, Any], index: int = 0) -> dict[str, Any]:
    return {'type': 'tool_use', 'id': f'toolu_fixture_{name}_{index}', 'name': name, 'input': arguments}


class FakeGateway:
    """The gateway's Anthropic Messages endpoint and its model information, scripted."""

    def __init__(self, replies: list[dict[str, Any]]) -> None:
        self.replies = list(replies)
        self.sent: list[dict[str, Any]] = []
        self.paths: list[str] = []
        self.keys: list[str | None] = []
        gateway = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args: object) -> None:
                pass

            def _send(self, status: int, payload: dict[str, Any]) -> None:
                body = json.dumps(payload).encode()
                self.send_response(status)
                self.send_header('content-type', 'application/json')
                self.send_header('content-length', str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def do_GET(self) -> None:
                gateway.paths.append(self.path)
                self._send(200, {'data': [{'model_name': 'claude-fixture',
                                           'model_info': {'max_input_tokens': 1000000}}]})

            def do_POST(self) -> None:
                gateway.paths.append(self.path)
                gateway.keys.append(self.headers.get('authorization'))
                gateway.sent.append(json.loads(self.rfile.read(int(self.headers['content-length']))))
                if not gateway.replies:
                    self._send(500, {'type': 'error', 'error': {'type': 'api_error', 'message': 'script exhausted'}})
                    return
                self._send(200, gateway.replies.pop(0))

        self.server = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
        self.root = f'http://127.0.0.1:{self.server.server_address[1]}'
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)

    def __enter__(self) -> FakeGateway:
        self.thread.start()
        return self

    def __exit__(self, *exc: object) -> None:
        self.server.shutdown()
        self.server.server_close()


@pytest.fixture(autouse=True)
def _no_proxy(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    for name in ('HTTP_PROXY', 'HTTPS_PROXY', 'ALL_PROXY', 'http_proxy', 'https_proxy', 'all_proxy'):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv('NO_PROXY', '127.0.0.1')
    yield


def _anthropic_profile(root: str, **changes: Any) -> Profile:
    return replace(Profile(model='claude-fixture', base_url=root + '/v1', api_key_env='FIXTURE_GATEWAY_KEY',
                           max_tokens=21333, structured_transport='tool_call', native_provider='anthropic'), **changes)


def _bind(profile: Profile) -> Any:
    return resolve_conducting(native_conducting(profile), environ={'FIXTURE_GATEWAY_KEY': KEY})


# The default route is the OpenAI one, unchanged.


def test_default_route_is_built_exactly_as_before() -> None:
    from nare.transport.openai import OpenAITransport

    profile = Profile(model='gateway/fixture', base_url='https://gateway.example/v1', api_key_env='FIXTURE_GATEWAY_KEY',
                      max_tokens=32768, effort='low', request_timeout=900)
    assert profile.native_provider == 'openai'
    # The construction the harness used before --native-provider existed, plus the discovery budget the native
    # route now reads its output limit from.
    assert native_conducting(profile) == ConductingConfig(backend='openai_api', model='gateway/fixture',
        base_url='https://gateway.example/v1', api_key_env='FIXTURE_GATEWAY_KEY', max_tokens=32768,
        discovery_max_tokens=32768, effort='low', request_timeout=900)
    bound = _bind(profile)
    assert (bound.provider, bound.base_url, bound.effort, bound.structured_transport) == (
        'openai', 'https://gateway.example/v1', 'low', 'json_schema')
    # nare's own OpenAI transport, not a subclass: the requests it sends are the ones it always sent.
    assert type(bound.transport('instructions')) is OpenAITransport


def test_anthropic_route_reaches_the_gateway_root_and_answers_by_tool_call() -> None:
    config = native_conducting(_anthropic_profile('https://gateway.example', request_timeout=900))
    assert config.backend == 'anthropic_api'
    assert config.base_url == 'https://gateway.example'
    assert config.structured_transport == 'tool_call'
    assert config.effort is None
    assert config.request_timeout == 900
    bound = _bind(_anthropic_profile('https://gateway.example'))
    assert bound.provider == 'anthropic'
    assert bound.api_key == KEY
    assert KEY not in repr(bound)
    transport = bound.transport('instructions')
    assert isinstance(transport, AnthropicAnswerTransport)
    # No adaptive thinking is requested and the transport does not stream: required reads accept it.
    assert transport.thinking is None
    assert transport.streaming is False


def test_anthropic_max_tokens_above_the_non_streaming_ceiling_is_refused_before_any_phase() -> None:
    from nare.transport.anthropic import nonstreaming_ceiling

    ceiling = nonstreaming_ceiling('claude-fixture')
    assert _bind(_anthropic_profile('https://gateway.example', max_tokens=ceiling)).max_tokens == ceiling
    with pytest.raises(EnvironmentDiscoveryError) as caught:
        _bind(_anthropic_profile('https://gateway.example', max_tokens=ceiling + 1))
    assert caught.value.code == 'agent_parameters_unsupported'
    # The OpenAI route keeps its larger maximum.
    assert _bind(Profile(model='m', base_url='https://gateway.example/v1', api_key_env='FIXTURE_GATEWAY_KEY',
                         max_tokens=32768)).max_tokens == 32768


@pytest.mark.parametrize(('extra', 'message'), [
    (['--structured-transport', 'tool_call', '--effort', 'low'], '--effort has no effect'),
    (['--structured-transport', 'json_object'], 'answers by tool call'),
    ([], 'answers by tool call'),
])
def test_harness_refuses_anthropic_options_it_cannot_honour(tmp_path: Path, capsys: pytest.CaptureFixture[str],
                                                            extra: list[str], message: str) -> None:
    with pytest.raises(SystemExit) as caught:
        main(['repo', '--snapshots', str(tmp_path), '--output', str(tmp_path / 'out'), '--image', 'fixture-image',
              '--model', 'claude-fixture', '--base-url', 'https://gateway.example/v1', '--native-provider', 'anthropic',
              *extra])
    assert caught.value.code == 2
    assert message in capsys.readouterr().err
    assert not (tmp_path / 'out').exists()


# The Anthropic transport against the fake gateway.


@pytest.mark.asyncio
async def test_turns_reach_the_messages_endpoint_with_the_gateway_key() -> None:
    tool = {'name': 'read_file', 'description': 'Read a file.',
            'input_schema': {'type': 'object', 'properties': {'path': {'type': 'string'}}, 'required': ['path']}}
    replies = [
        _message([_thinking(), _call('read_file', {'path': 'README.md'})], 'tool_use'),
        _message([_thinking(), _call(ANSWER_TOOL, {'word': 'Bootstrap', 'counts': {'make': 1}})], 'tool_use'),
        _message([_thinking(), {'type': 'text', 'text': '{"word": "Bootstrap"}'}], 'end_turn'),
    ]
    with FakeGateway(replies) as gateway:
        transport = _bind(_anthropic_profile(gateway.root)).transport('Inspect with tools.')
        assert await transport.context_window() == 1000000
        conversation = [Message(role='user', content=[{'type': 'text', 'text': 'Read README.md.'}])]
        first = await transport.turn(conversation, [tool])
        assert first.stop_reason == 'tool_use'
        assert [(call.name, call.args) for call in first.tool_calls] == [('read_file', {'path': 'README.md'})]
        assert first.usage == Usage(input=1200, output=40, cache_read=800, cache_write=0)
        conversation += [Message(role='assistant', content=first.content), Message(role='user', content=[
            {'type': 'tool_result', 'tool_use_id': first.tool_calls[0].id, 'content': 'See docs/start.md.'}])]
        answer = await transport.turn(conversation, [], response_schema=MAP_SCHEMA, response_mode='tool_call')
        constrained = await transport.turn(conversation, [], response_schema={
            'type': 'object', 'additionalProperties': False, 'required': ['word'],
            'properties': {'word': {'type': 'string'}}})
    assert gateway.paths == ['/v1/model/info', '/v1/messages', '/v1/messages', '/v1/messages']
    # This Anthropic SDK sends the key as a bearer token, which the gateway accepts like its x-api-key.
    assert gateway.keys == [f'Bearer {KEY}'] * 3
    tool_turn, answer_turn, schema_turn = gateway.sent
    # No effort is sent, so neither adaptive thinking nor output_config is on the wire.
    assert 'thinking' not in tool_turn and 'output_config' not in tool_turn
    assert tool_turn['system'] == 'Inspect with tools.'
    assert [entry['name'] for entry in tool_turn['tools']] == ['read_file']
    # The signed reasoning goes back as it came, before the call it led to.
    assert schema_turn['messages'][1]['content'][0] == _thinking()
    # tool_call: the schema, maps and all, is the answer tool's input schema; no forced choice, no structured output.
    assert [entry['name'] for entry in answer_turn['tools']] == [ANSWER_TOOL]
    assert answer_turn['tools'][0]['input_schema'] == MAP_SCHEMA
    assert 'tool_choice' not in answer_turn and 'output_config' not in answer_turn
    assert answer.tool_calls == [] and answer.stop_reason == 'end_turn'
    assert answer.content == [{'type': 'text', 'text': '{"word": "Bootstrap", "counts": {"make": 1}}'}]
    # json_schema stays Anthropic structured output, tools withheld, exactly as nare sends it.
    assert schema_turn['output_config']['format']['type'] == 'json_schema'
    assert 'tools' not in schema_turn or schema_turn['tools'] == []
    assert constrained.content[-1] == {'type': 'text', 'text': '{"word": "Bootstrap"}'}


def test_answer_reply_turns_one_answer_call_into_the_answer() -> None:
    def reply(*calls: ToolCall, stop: str = 'tool_use', text: str | None = None) -> Reply:
        content: list[dict[str, Any]] = [_thinking()]
        if text is not None:
            content.append({'type': 'text', 'text': text})
        content += [{'type': 'tool_use', 'id': call.id, 'name': call.name, 'input': call.args} for call in calls]
        return Reply(content, list(calls), Usage(input=10, output=5), stop)

    answer = ToolCall('a', ANSWER_TOOL, {'word': 'x'})
    converted = answer_reply(reply(answer, text='Submitting the answer.'))
    assert converted.content == [{'type': 'text', 'text': '{"word": "x"}'}]
    assert (converted.tool_calls, converted.stop_reason, converted.usage) == ([], 'end_turn', Usage(input=10, output=5))
    # Arguments nare refused (a repeated key) fail validation as the bad answer they were.
    refused = ToolCall('a', ANSWER_TOOL, {}, error='tool arguments are invalid: repeated key; tool not run')
    assert answer_reply(reply(refused)).content == [{'type': 'text', 'text': refused.error}]
    # Anything but exactly one answer call is not an answer, and nothing is run.
    for calls in [(ToolCall('b', 'read_file', {'path': 'x'}),), (answer, ToolCall('b', ANSWER_TOOL, {}))]:
        converted = answer_reply(reply(*calls))
        assert converted.content == [{'type': 'text', 'text': NOT_ONE_ANSWER}] and converted.tool_calls == []
    # A cut-off answer keeps its stop reason, so nare takes its cut-off path.
    assert answer_reply(reply(answer, stop='max_tokens')).stop_reason == 'max_tokens'
    # No call: text is validated as the answer, and reasoning alone ends as nare decides.
    for unchanged in (reply(text='{"word": "x"}', stop='end_turn'), reply(stop='end_turn')):
        assert answer_reply(unchanged) is unchanged


@pytest.mark.asyncio
async def test_unknown_answer_encoding_is_refused() -> None:
    with FakeGateway([]) as gateway:
        transport = _bind(_anthropic_profile(gateway.root)).transport('instructions')
        with pytest.raises(ValueError, match='json_object'):
            await transport.turn([], [], response_schema=MAP_SCHEMA, response_mode='json_object')
    assert gateway.sent == []


# The production review phase on the Anthropic route.


async def _review(tmp_path: Path, replies: list[dict[str, Any]]) -> tuple[Any, Any, FakeGateway]:
    from coordinare.services.agent_runtime.nare_runtime import NareRuntime
    from coordinare.services.environment_agent import run_environment_phase
    from tests.unit.test_376_environment_review import phase

    with FakeGateway(replies) as gateway:
        config = _bind(_anthropic_profile(gateway.root))
        request = replace(phase(tmp_path, object()), runtime=NareRuntime(config=config))  # type: ignore[arg-type]
        try:
            result: Any = await run_environment_phase(request)
        except EnvironmentDiscoveryError as exc:
            result = exc
    assert not gateway.replies, 'the replay ended with replies left over'
    return result, request, gateway


@pytest.mark.asyncio
async def test_review_phase_reads_and_answers_on_the_anthropic_route(tmp_path: Path) -> None:
    result, request, gateway = await _review(tmp_path, [
        _message([_thinking(), _call('review_evidence', {})], 'tool_use'),
        _message([_thinking(), {'type': 'text', 'text': json.dumps(review())}], 'end_turn'),
    ])
    assert result.agent.status == 'accepted', result.agent.hold_code
    assert result.value.verdict == 'accept'
    assert request.budget.calls == len(gateway.sent) == 2
    assert all({tool['name'] for tool in payload['tools']} == READ_TOOLS for payload in gateway.sent)
    # The required read was delivered by the runtime: the first request already holds its tool_use and result.
    first = gateway.sent[0]['messages']
    assert any(block.get('type') == 'tool_use' for message in first for block in message['content']
               if isinstance(block, dict))


@pytest.mark.asyncio
async def test_reasoning_alone_is_answered_through_the_answer_tool(tmp_path: Path) -> None:
    """The silent turn's answer turn is nare's constrained one, encoded as the answer tool on this route."""
    result, request, gateway = await _review(tmp_path, [
        _message([_thinking(), _call('review_evidence', {})], 'tool_use'),
        _message([_thinking()], 'end_turn'),
        _message([_thinking(), _call(ANSWER_TOOL, review())], 'tool_use'),
    ])
    assert result.agent.status == 'accepted', result.agent.hold_code
    assert request.budget.calls == len(gateway.sent) == 3
    assert request.budget.schema_repairs == 0
    answer_turn = gateway.sent[2]
    assert [tool['name'] for tool in answer_turn['tools']] == [ANSWER_TOOL]
    assert answer_turn['messages'] == gateway.sent[1]['messages']
