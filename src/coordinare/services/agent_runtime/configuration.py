"""Bind the existing conductor selection to a supported native transport."""
from __future__ import annotations

import hashlib
import json
from dataclasses import asdict, dataclass, field, replace
from typing import TYPE_CHECKING, Literal

from coordinare.services.environment_attempt import EnvironmentDiscoveryError
from coordinare.services.model_output_cap import (
    CAPPED_EFFORTS,
    DISCOVERY_OUTPUT_TOKEN_CAP,
    phase_output_cap,
)

if TYPE_CHECKING:
    from collections.abc import Mapping

    from nare.transport import Transport

    from coordinare.config import ConductingConfig


@dataclass(frozen=True)
class AgentModelConfig:
    provider: Literal['openai', 'anthropic']
    model: str
    max_tokens: int
    temperature: float | None
    effort: Literal['low', 'medium', 'high'] | None
    base_url: str | None = field(default=None, repr=False)
    api_key: str | None = field(default=None, repr=False)
    structured_transport: Literal['json_schema', 'tool_call', 'json_object'] = 'json_schema'
    request_timeout: float | None = None
    # OpenAI route only: each reply is read as a stream, and request_timeout bounds each wait for bytes.
    streaming: bool = False
    effort_ladder: bool = False
    # A second model, at the same endpoint and credential, for the independent review seats. None seats `model`.
    reviewer_model: str | None = None
    # The review phases that model seats; empty seats every review.
    reviewer_phases: tuple[str, ...] = ()

    def for_phase(self, phase: str, *, role: str | None = None, repair: bool = False) -> AgentModelConfig:
        """This model for one phase: at LADDER_EFFORT where the ladder raises it (laddered), and otherwise with
        max_tokens lowered to the phase's output cap, the one the chat route applies, at an effort the caps were
        measured at. A capped reply that reaches the limit stops with max_tokens, the same cutoff path the configured
        maximum takes. A reviewer is seated on reviewer_model when one is configured, in reviewer_phases when any
        are named."""
        if role == REVIEWER and self.reviewer_model and (not self.reviewer_phases or phase in self.reviewer_phases):
            return replace(self, model=self.reviewer_model, reviewer_model=None).for_phase(phase, role=role, repair=repair)
        if laddered(self, phase, role=role, repair=repair):
            return replace(self, effort=LADDER_EFFORT)
        cap = phase_output_cap(phase)
        if cap is None or cap >= self.max_tokens or self.effort not in CAPPED_EFFORTS:
            return self
        return replace(self, max_tokens=cap)

    def transport(self, instructions: str) -> Transport:
        # Imported here: nare loads the whole agent runtime, which the daemon does not need to read its configuration
        # at start (the daemon cold-start benchmark, issue 376).
        if self.provider == 'anthropic':
            # nare's Anthropic rail, plus the tool_call answer encoding its structured output cannot replace for
            # schemas holding maps (anthropic_answers). The OpenAI route below is built exactly as before.
            from coordinare.services.agent_runtime.anthropic_answers import (  # noqa: PLC0415, RUF100
                AnthropicAnswerTransport,
            )

            return AnthropicAnswerTransport(model=self.model, base_url=self.base_url, api_key=self.api_key,
                                            max_tokens=self.max_tokens, temperature=self.temperature,
                                            effort=self.effort, system=instructions,
                                            request_timeout=self.request_timeout)
        from nare import make_transport  # noqa: PLC0415, RUF100

        return make_transport(self.provider, model=self.model, base_url=self.base_url,
                              api_key=self.api_key, max_tokens=self.max_tokens,
                              temperature=self.temperature, effort=self.effort, system=instructions,
                              request_timeout=self.request_timeout, streaming=self.streaming)


# The role every independent review runs under (scope, shard, merge and executable reviews).
REVIEWER = 'reviewer'

# Maintainer ruling 2026-12-14: medium, not high. Dettmore native-023's second repair spent 109 minutes on seven
# high-effort calls of up to 25,350 output tokens and nine more hit the 30-minute request timeout, so the three-hour
# repair phase ran out; its low-effort first drafts never exceeded 6,891.
LADDER_EFFORT: Literal['medium'] = 'medium'


def model_config_digest(config: AgentModelConfig) -> str:
    """The digest a session's identity carries for its model configuration. An option that is off is left out, so a
    configuration saved before the option existed keeps its digest and its sessions' checkpoints."""
    fields = asdict(config)
    if not fields['streaming']:
        del fields['streaming']
    return hashlib.sha256(json.dumps(fields, sort_keys=True).encode()).hexdigest()


def laddered(config: AgentModelConfig, phase: str, *, role: str | None, repair: bool) -> bool:
    """The effort ladder (issue 376, research item 5): low for first drafts, LADDER_EFFORT for a repair author once an
    execution has failed. Verification actions rose with effort for every model in the study that measured it, and laddering beat
    a uniform effort; no study shows higher effort reduces shortcuts.

    Reviewers keep the configured effort (ruling 2026-12-09): in the reviewer bake-off glm-5.3-flash at high effort gave
    8 invalid reviews against 3 at low, with no clear gain in judgement."""
    del phase  # every author phase of a repair is raised alike
    if not config.effort_ladder or config.effort != 'low':
        return False
    return role == 'author' and repair


def resolve_conducting(config: ConductingConfig, *, environ: Mapping[str, str]) -> AgentModelConfig:
    """Preserve bootstrap's conductor configuration; refuse CLI-only backends."""
    if config.backend not in {'openai_api', 'anthropic_api'}:
        message = 'Bootstrap requires a supported API transport in conducting configuration.'
        raise EnvironmentDiscoveryError(message, code='agent_transport_unsupported')
    anthropic = config.backend == 'anthropic_api'
    if anthropic and config.temperature is not None:
        message = 'The native Anthropic transport does not support temperature.'
        raise EnvironmentDiscoveryError(message, code='agent_parameters_unsupported')
    if anthropic and config.streaming:
        # Required reads refuse nare's streaming Anthropic mode; refused here, before any phase starts.
        message = 'The native Anthropic transport does not support streaming.'
        raise EnvironmentDiscoveryError(message, code='agent_parameters_unsupported')
    model = config.model or ('claude-sonnet-4-20250514' if anthropic else 'gpt-4o-mini')
    # 416 on the native route: bootstrap is discovery, so it takes discovery's output budget and never the
    # short-prompt max_tokens (4096 by default), which cut its answers off. conducting.discovery_max_tokens when the
    # operator set it, else the discovery cap, within what the transport takes.
    max_tokens = config.discovery_max_tokens or DISCOVERY_OUTPUT_TOKEN_CAP
    if anthropic:
        # nare's Anthropic rail refuses a larger max_tokens without streaming, and the request stages that check for
        # it refuse streaming; refused here, before any phase starts, instead of when the first phase builds it.
        from nare.transport.anthropic import nonstreaming_ceiling  # noqa: PLC0415, RUF100

        ceiling = nonstreaming_ceiling(model)
        if config.discovery_max_tokens is None:
            max_tokens = min(max_tokens, ceiling)
        elif max_tokens > ceiling:
            message = (f'The native Anthropic transport takes at most {ceiling} discovery_max_tokens '
                       'without streaming.')
            raise EnvironmentDiscoveryError(message, code='agent_parameters_unsupported')
    key = environ.get(config.api_key_env or ('ANTHROPIC_API_KEY' if anthropic else 'OPENAI_API_KEY'))
    if not key:
        message = 'The configured bootstrap API credential is missing.'
        raise EnvironmentDiscoveryError(message, code='agent_credentials_missing')
    return AgentModelConfig(
        provider='anthropic' if anthropic else 'openai',
        model=model,
        max_tokens=max_tokens, temperature=config.temperature,
        # ConductingConfig explicitly documents effort as a no-op on anthropic_api.
        effort=None if anthropic else config.effort,
        base_url=config.base_url,
        api_key=key,
        structured_transport=config.structured_transport,
        request_timeout=config.request_timeout,
        streaming=config.streaming,
        effort_ladder=config.effort_ladder and not anthropic,
        reviewer_model=config.reviewer_model,
        reviewer_phases=config.reviewer_phases,
    )
