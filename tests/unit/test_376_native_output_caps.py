"""The native route applies the same per-phase output caps the chat route does.

A 7.6 hour live run spent 2.83 hours of call time on twelve native calls that each ran to the full 32,768
output tokens, while valid replies for those phases are a fraction of that. Each native request now asks for
the lower of the configured maximum and its phase's cap, and the call log records the value actually sent.
"""
from __future__ import annotations

import json
from dataclasses import replace
from typing import TYPE_CHECKING, Any

import pytest

from coordinare.services.environment_attempt import AttemptBudget

if TYPE_CHECKING:
    from pathlib import Path


def _request(phase: str) -> Any:
    from coordinare.services.agent_runtime.models import AgentIdentity, AgentRequest

    async def admit(answer: Any) -> list[Any]:
        return []

    return AgentRequest(
        identity=AgentIdentity(attempt_id='attempt-a', phase=phase, role='author', source_commit='a' * 40,
                               domain_digests=(('manifest', 'b' * 64),), policy_digest='c' * 64,
                               prompt_digest='d' * 64, schema_digest='e' * 64, model_config_digest='f' * 64),
        instructions='Judge the evidence using the supplied rules.', task='Review this contract.',
        answer_schema={'type': 'object', 'properties': {'accepted': {'type': 'boolean'}},
                       'required': ['accepted'], 'additionalProperties': False},
        check=admit, budget=AttemptBudget(max_calls=3, max_schema_repairs=0),
    )


async def _run(monkeypatch: pytest.MonkeyPatch, phase: str, configured: int, *, calls: Any = None,
               finish: str = 'stop') -> tuple[Any, list[dict[str, Any]]]:
    import httpx2

    from coordinare.config import ConductingConfig
    from coordinare.services.agent_runtime.configuration import resolve_conducting
    from coordinare.services.agent_runtime.nare_runtime import NareRuntime

    sent: list[dict[str, Any]] = []

    def provider(incoming: httpx2.Request) -> httpx2.Response:
        if incoming.method == 'GET':
            return httpx2.Response(200, json={'data': [{'model_name': 'fixture/native',
                'model_info': {'max_input_tokens': 262144}}]})
        sent.append(json.loads(incoming.content))
        return httpx2.Response(200, json={'choices': [{'message': {'role': 'assistant',
            'content': '{"accepted":true}'}, 'finish_reason': finish}],
            'usage': {'prompt_tokens': 11, 'completion_tokens': 7}})

    client = httpx2.AsyncClient(transport=httpx2.MockTransport(provider))
    monkeypatch.setattr(httpx2, 'AsyncClient', lambda **kwargs: client)
    config = resolve_conducting(ConductingConfig(backend='openai_api', model='fixture/native',
        base_url='https://model.example/v1', discovery_max_tokens=configured),
        environ={'OPENAI_API_KEY': 'fixture-key'})
    try:
        result = await NareRuntime(config=config, calls=calls).run(_request(phase))
    finally:
        await client.aclose()
    return result, sent


async def _sent_max_tokens(monkeypatch: pytest.MonkeyPatch, phase: str, configured: int,
                           calls: Any = None) -> int:
    result, sent = await _run(monkeypatch, phase, configured, calls=calls)
    assert result.status == 'accepted', result.hold_code
    assert len(sent) == 1
    return int(sent[0]['max_tokens'])


@pytest.mark.asyncio
@pytest.mark.parametrize('phase', ['scope_triage', 'scope_shard_author', 'scope_revision', 'review', 'executable_checks'])
async def test_capped_phase_sends_the_lower_of_configured_and_cap(monkeypatch: pytest.MonkeyPatch, phase: str) -> None:
    from coordinare.services.model_output_cap import OUTPUT_CAPS

    assert OUTPUT_CAPS[phase] < 32768
    assert await _sent_max_tokens(monkeypatch, phase, 32768) == OUTPUT_CAPS[phase]


@pytest.mark.asyncio
async def test_uncapped_phase_keeps_the_configured_maximum(monkeypatch: pytest.MonkeyPatch) -> None:
    from coordinare.services.model_output_cap import OUTPUT_CAPS

    assert 'discovery' not in OUTPUT_CAPS
    assert await _sent_max_tokens(monkeypatch, 'discovery', 32768) == 32768


@pytest.mark.asyncio
async def test_configured_maximum_below_the_cap_is_kept(monkeypatch: pytest.MonkeyPatch) -> None:
    assert await _sent_max_tokens(monkeypatch, 'review', 8192) == 8192


def test_phase_config_caps_without_touching_other_settings() -> None:
    from coordinare.services.agent_runtime.configuration import AgentModelConfig

    config = AgentModelConfig(provider='openai', model='m', max_tokens=32768, temperature=None, effort='low',
                              api_key='k', request_timeout=30.0)
    capped = config.for_phase('scope_triage')
    assert capped == replace(config, max_tokens=16384)
    assert config.for_phase('discovery') is config
    assert replace(config, max_tokens=4096).for_phase('scope_triage').max_tokens == 4096
    assert replace(config, effort=None).for_phase('scope_triage').max_tokens == 16384


@pytest.mark.parametrize('effort', ['medium', 'high'])
def test_efforts_the_caps_were_not_measured_at_keep_the_configured_maximum(effort: str) -> None:
    """Hidden reasoning counts against the cap: at medium effort valid native scope replies reached 25,929."""
    from coordinare.services.agent_runtime.configuration import AgentModelConfig

    config = AgentModelConfig(provider='openai', model='m', max_tokens=32768, temperature=None, effort=effort)  # type: ignore[arg-type]
    assert config.for_phase('scope_shard_review') is config


def test_operation_inventory_is_capped_and_discovery_is_not() -> None:
    from coordinare.services.model_output_cap import phase_output_cap

    assert phase_output_cap('scope_operation_inventory') == 8192
    assert phase_output_cap('discovery') is None


@pytest.mark.asyncio
async def test_call_log_records_the_effective_cap(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    from coordinare.services.conductor_calls import ConductorCallLog
    from coordinare.services.model_output_cap import OUTPUT_CAPS
    from coordinare.services.run_transcript import TranscriptCollector

    collector = TranscriptCollector(tmp_path, enabled=True, max_bytes_per_run=1000000, retention_days=0)
    calls = ConductorCallLog(collector)
    await _sent_max_tokens(monkeypatch, 'scope_revision', 32768, calls=calls)
    await calls.drain()
    rows = [json.loads(line) for path in tmp_path.rglob('*.jsonl') for line in path.read_text().splitlines()]
    recorded = [row['conductor']['parameters']['max_tokens'] for row in rows if row.get('type') == 'run_header']
    assert recorded == [OUTPUT_CAPS['scope_revision']]


@pytest.mark.asyncio
async def test_capped_reply_at_the_limit_takes_the_existing_truncation_path(monkeypatch: pytest.MonkeyPatch) -> None:
    """A reply stopped by the phase cap is the provider's length stop, the same cutoff the configured maximum
    produces: with no correction allowance left it holds as truncated, never admits a partial answer."""
    from coordinare.services.model_output_cap import OUTPUT_CAPS

    result, sent = await _run(monkeypatch, 'scope_shard_review', 32768, finish='length')
    assert [request['max_tokens'] for request in sent] == [OUTPUT_CAPS['scope_shard_review']]
    assert result.status == 'held'
    assert result.hold_code == 'agent_output_truncated'
    assert result.answer is None
