"""Dettmore resume-056c and 056d: a stalled model request was only noticed when the whole-reply limit ran out.

GLM's repair author replies took up to 25 minutes, so the request limit had to be 60 minutes (the launcher's maximum),
and a request the route had stopped serving then held its phase for an hour before it was resent. nare's OpenAI
transport can read a reply as a stream, where the limit bounds each wait for bytes: a long reply that keeps arriving is
never cut off and a silent one is resent after the limit. The native runtime already carried streamed replies (request
stages, accounting and cutoff recovery are tested both ways); nothing could switch the transport to it.

conducting.streaming (and --stream-requests on the validation script and the launcher) now does, for the
OpenAI-compatible route. It is off by default, and a configuration that leaves it off keeps its model digest, so
sessions checkpointed before the option existed are still found.
"""
from __future__ import annotations

import hashlib
import json
from dataclasses import asdict, replace

import pytest

from coordinare.config import ConductingConfig
from coordinare.services.agent_runtime.configuration import (
    AgentModelConfig,
    model_config_digest,
    resolve_conducting,
)
from coordinare.services.environment_attempt import EnvironmentDiscoveryError

ENVIRON = {'OPENAI_API_KEY': 'fixture-key', 'ANTHROPIC_API_KEY': 'fixture-key'}


def _conducting(**changes: object) -> ConductingConfig:
    return ConductingConfig(backend='openai_api', model='fixture/model', base_url='https://model.example/v1',
                            request_timeout=600, **changes)


def test_streaming_is_off_unless_configured_and_reaches_the_transport() -> None:
    plain = resolve_conducting(_conducting(), environ=ENVIRON)
    streamed = resolve_conducting(_conducting(streaming=True), environ=ENVIRON)

    assert plain.streaming is False and plain.transport('rules').streaming is False
    transport = streamed.transport('rules')
    assert streamed.streaming is True and transport.streaming is True
    # The limit is each wait for bytes on a stream, and it is the configured one.
    assert transport.timeout == 600


def test_the_reviewer_seat_and_the_phase_caps_keep_the_setting() -> None:
    streamed = replace(resolve_conducting(_conducting(streaming=True, reviewer_model='fixture/reviewer'),
                                          environ=ENVIRON))
    reviewer = streamed.for_phase('review', role='reviewer')

    assert reviewer.model == 'fixture/reviewer' and reviewer.streaming is True
    assert streamed.for_phase('discovery', role='author', repair=True).streaming is True


def test_a_configuration_that_does_not_stream_keeps_its_digest() -> None:
    plain = resolve_conducting(_conducting(), environ=ENVIRON)
    before = {key: value for key, value in asdict(plain).items() if key != 'streaming'}

    assert model_config_digest(plain) == hashlib.sha256(json.dumps(before, sort_keys=True).encode()).hexdigest()
    assert model_config_digest(replace(plain, streaming=True)) != model_config_digest(plain)


def test_the_anthropic_route_refuses_streaming_before_any_phase() -> None:
    config = ConductingConfig(backend='anthropic_api', model='claude-fixture', streaming=True)
    with pytest.raises(EnvironmentDiscoveryError) as refused:
        resolve_conducting(config, environ=ENVIRON)
    assert refused.value.code == 'agent_parameters_unsupported'


def test_the_validation_profile_and_its_flag_carry_the_setting() -> None:
    from scripts import validate_environment_repositories as validation

    profile = validation.Profile(model='fixture/model', base_url='https://model.example/v1', streaming=True)
    assert validation.native_conducting(profile).streaming is True
    assert validation.native_conducting(replace(profile, streaming=False)).streaming is False
    assert isinstance(AgentModelConfig.__dataclass_fields__['streaming'].default, bool)
