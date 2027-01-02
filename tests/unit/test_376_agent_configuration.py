"""Bootstrap binds the configured route without silently changing providers."""
from __future__ import annotations

import pytest

from coordinare.config import ConductingConfig
from coordinare.services.environment_attempt import EnvironmentDiscoveryError


def test_unsupported_endpoint_fails_before_request() -> None:
    from coordinare.services.agent_runtime.configuration import resolve_conducting

    with pytest.raises(EnvironmentDiscoveryError, match='API transport') as caught:
        resolve_conducting(ConductingConfig(backend='claude_cli'), environ={})
    assert caught.value.code == 'agent_transport_unsupported'


def test_bootstrap_takes_the_discovery_budget_and_never_the_short_prompt_one() -> None:
    """416 on the native route: an unset budget is the discovery cap, and max_tokens (4096 by default) is not read."""
    from nare.transport.anthropic import nonstreaming_ceiling

    from coordinare.services.agent_runtime.configuration import resolve_conducting
    from coordinare.services.model_output_cap import DISCOVERY_OUTPUT_TOKEN_CAP

    environ = {'OPENAI_API_KEY': 'fixture-secret', 'ANTHROPIC_API_KEY': 'fixture-secret'}
    unset = resolve_conducting(ConductingConfig(backend='openai_api', model='custom/model'), environ=environ)
    assert unset.max_tokens == DISCOVERY_OUTPUT_TOKEN_CAP
    short = resolve_conducting(ConductingConfig(backend='openai_api', model='custom/model', max_tokens=512),
                               environ=environ)
    assert short.max_tokens == DISCOVERY_OUTPUT_TOKEN_CAP
    chosen = resolve_conducting(ConductingConfig(backend='openai_api', model='custom/model',
        discovery_max_tokens=20000), environ=environ)
    assert chosen.max_tokens == 20000
    # An unset budget on the Anthropic route stays within what that route takes without streaming.
    anthropic = resolve_conducting(ConductingConfig(backend='anthropic_api', model='claude-fixture', effort=None),
                                   environ=environ)
    assert anthropic.max_tokens == min(DISCOVERY_OUTPUT_TOKEN_CAP, nonstreaming_ceiling('claude-fixture'))


def test_selected_model_parameters_are_preserved() -> None:
    from coordinare.services.agent_runtime.configuration import resolve_conducting

    bound = resolve_conducting(ConductingConfig(backend='openai_api', model='custom/model',
        base_url='https://model.example/v1', api_key_env='SELECTED_KEY', discovery_max_tokens=32768,
        temperature=0.3, effort='high'), environ={'SELECTED_KEY': 'fixture-secret', 'OPENAI_API_KEY': 'wrong-key'})
    assert bound.provider == 'openai'
    assert bound.model == 'custom/model'
    assert bound.base_url == 'https://model.example/v1'
    assert bound.api_key == 'fixture-secret'
    assert bound.max_tokens == 32768
    assert bound.temperature == 0.3
    assert bound.effort == 'high'
    assert 'fixture-secret' not in repr(bound)
    assert 'wrong-key' not in repr(bound)


def test_anthropic_does_not_inherit_openai_credentials() -> None:
    from coordinare.services.agent_runtime.configuration import resolve_conducting

    bound = resolve_conducting(ConductingConfig(backend='anthropic_api', model='chosen-anthropic', effort=None),
                              environ={'ANTHROPIC_API_KEY': 'anthropic-fixture', 'OPENAI_API_KEY': 'wrong-key'})
    assert bound.provider == 'anthropic'
    assert bound.model == 'chosen-anthropic'
    assert bound.api_key == 'anthropic-fixture'


def test_missing_selected_credential_cannot_fall_back_to_another_route() -> None:
    from coordinare.services.agent_runtime.configuration import resolve_conducting

    with pytest.raises(EnvironmentDiscoveryError) as caught:
        resolve_conducting(ConductingConfig(backend='openai_api', api_key_env='SELECTED_KEY'),
                          environ={'OPENAI_API_KEY': 'wrong-key'})
    assert caught.value.code == 'agent_credentials_missing'


def test_unsupported_anthropic_sampling_fails_at_configuration() -> None:
    from coordinare.services.agent_runtime.configuration import resolve_conducting

    with pytest.raises(EnvironmentDiscoveryError) as caught:
        resolve_conducting(ConductingConfig(backend='anthropic_api', temperature=0.4),
                          environ={'ANTHROPIC_API_KEY': 'fixture'})
    assert caught.value.code == 'agent_parameters_unsupported'


def test_a_reviewer_model_seats_only_the_independent_reviews():
    """Effort test 051: one model authored, a second judged. Authors, the endpoint and the credential stay as configured."""
    from coordinare.services.agent_runtime.configuration import AgentModelConfig, resolve_conducting

    config = resolve_conducting(ConductingConfig(backend='openai_api', model='author-model', base_url='https://gateway/v1',
                                                 reviewer_model='judge-model', max_tokens=32768),
                                environ={'OPENAI_API_KEY': 'key'})
    assert isinstance(config, AgentModelConfig)
    for phase in ('review', 'scope_shard_review', 'scope_merge_review'):
        seated = config.for_phase(phase, role='reviewer')
        assert (seated.model, seated.base_url, seated.api_key, seated.effort) == ('judge-model', 'https://gateway/v1', 'key', 'low')
    for phase, repair in (('discovery', False), ('discovery', True), ('scope_shard_author', False)):
        assert config.for_phase(phase, role='author', repair=repair).model == 'author-model'
    assert config.for_phase('review').model == 'author-model'  # a phase with no declared role is never re-seated


def test_named_reviewer_phases_leave_the_other_reviews_on_the_conducting_model():
    """Run 054: a stricter scope reviewer met harness rules built for a lenient one. Naming phases seats the second
    model on the manifest review alone."""
    from coordinare.services.agent_runtime.configuration import resolve_conducting

    config = resolve_conducting(ConductingConfig(backend='openai_api', model='author-model', reviewer_model='judge-model',
                                                 reviewer_phases=('review',)), environ={'OPENAI_API_KEY': 'key'})
    assert config.for_phase('review', role='reviewer').model == 'judge-model'
    for phase in ('scope_triage', 'scope_shard_review', 'scope_merge_review', 'scope_review'):
        assert config.for_phase(phase, role='reviewer').model == 'author-model'
    assert config.for_phase('review', role='author').model == 'author-model'


def test_without_a_reviewer_model_one_model_fills_every_seat():
    from coordinare.services.agent_runtime.configuration import resolve_conducting

    config = resolve_conducting(ConductingConfig(backend='openai_api', model='only-model'), environ={'OPENAI_API_KEY': 'key'})
    assert config.for_phase('review', role='reviewer').model == 'only-model'
