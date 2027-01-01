from __future__ import annotations

import os
import re
import string
import tempfile
from collections import Counter
from datetime import date
from enum import StrEnum
from pathlib import Path, PurePosixPath
from typing import Any, ClassVar, Literal, Self, get_args
from urllib.parse import urlparse

import structlog
import yaml
from coordinare_service_inference.environment.runtime import (
    RuntimePolicy,  # noqa: TC002 - pydantic resolves this field at runtime
)
from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    RootModel,
    SecretStr,
    field_validator,
    model_validator,
)
from pydantic_settings import BaseSettings, PydanticBaseSettingsSource, SettingsConfigDict

from coordinare.lifecycle import ROLE_TO_STAGE
from coordinare.models.notification import ChannelType, EventType
from coordinare.models.performer_endpoint import (
    PerformerEndpointConfig,
    detect_duplicate_endpoints,
)
from coordinare.presets import PRESET_NAMES, expand_preset
from coordinare.services.board_provider import (
    DEFAULT_ARCHIVE_DONE_AFTER_DAYS,
    MAX_ARCHIVE_DONE_AFTER_DAYS,
)
from coordinare.services.environment_attempt import REPAIR_LIMITS
from coordinare.services.event_store_settings import EventStoreConfig
from coordinare.services.observer import OBSERVER_TRIGGERS
from coordinare.services.otlp_settings import ObservabilityConfig
from coordinare.services.retune import EFFORT_RANK, RETUNE_KNOBS
from coordinare.services.run_transcript import _within
from coordinare.services.work_item_providers import (
    DEFAULT_WORK_ITEM_PROVIDER,
    WORK_ITEM_PROVIDER_NAMES,
)
from coordinare.stage_provider_config import StageProviderConfig, provider_role_errors
from coordinare.user_config import expand_environment_values, load_config_environment

logger = structlog.get_logger(__name__)

# ---------------------------------------------------------------------------
# 052 — Branch collision strategy
# ---------------------------------------------------------------------------


class BranchCollisionStrategy(StrEnum):
    delete = "delete"
    suffix = "suffix"


# ---------------------------------------------------------------------------
# 015 — Webhook config model
# ---------------------------------------------------------------------------


class WebhookConfig(BaseModel):
    enabled: bool = False
    secret: SecretStr | None = None
    path: str = "/webhook/github"

    @field_validator("path", mode="before")
    @classmethod
    def _validate_path(cls, v: Any) -> str:
        path_str = str(v).strip()
        if not path_str:
            msg = "webhooks.path must not be empty"
            raise ValueError(msg)
        if any(ch.isspace() for ch in path_str):
            msg = "webhooks.path must not contain whitespace"
            raise ValueError(msg)
        if not path_str.startswith("/"):
            path_str = "/" + path_str
        return path_str

# ---------------------------------------------------------------------------
# 497 — Dashboard OIDC login config model
# ---------------------------------------------------------------------------


class DashboardOidcConfig(BaseModel):
    """Spec 497. Presence on ``ProjectConfiguration`` enables dashboard OIDC.

    All validation errors here surface through ``coordinare config validate``
    and daemon boot; none of them ever echo ``client_secret`` (SecretStr masks
    its repr, and the validators below raise fixed messages).
    """

    discovery_url: str
    client_id: str
    client_secret: SecretStr
    redirect_url: str
    session_hours: int = Field(default=12, ge=1, le=168)

    @field_validator("discovery_url", mode="before")
    @classmethod
    def _https_discovery(cls, v: Any) -> str:
        url = str(v).strip()
        parsed = urlparse(url)
        if parsed.scheme != "https" or not parsed.hostname:
            msg = "dashboard_oidc.discovery_url must be an https URL"
            raise ValueError(msg)
        return url

    @field_validator("client_id", "client_secret", mode="after")
    @classmethod
    def _non_empty(cls, v: Any) -> Any:
        value = v.get_secret_value() if isinstance(v, SecretStr) else str(v)
        if not value.strip():
            msg = "dashboard_oidc.client_id and client_secret must not be empty"
            raise ValueError(msg)
        return v

    @field_validator("redirect_url", mode="before")
    @classmethod
    def _absolute_redirect(cls, v: Any) -> str:
        url = str(v).strip()
        parsed = urlparse(url)
        try:
            _ = parsed.port
        except ValueError:
            msg = "dashboard_oidc.redirect_url must contain a valid port"
            raise ValueError(msg) from None
        hostname = (parsed.hostname or "").lower()
        if parsed.netloc.rsplit("@", 1)[-1].startswith("[") and hostname.startswith("v"):
            msg = "dashboard_oidc.redirect_url does not support IPvFuture hosts"
            raise ValueError(msg)
        loopback = hostname in ("localhost", "127.0.0.1", "::1")
        if parsed.scheme not in ("http", "https") or not hostname:
            msg = "dashboard_oidc.redirect_url must be an absolute http(s) URL"
            raise ValueError(msg)
        if parsed.scheme != "https" and not loopback:
            msg = (
                "dashboard_oidc.redirect_url must use https for a remote host; "
                "http is only accepted for loopback"
            )
            raise ValueError(msg)
        if parsed.fragment or (parsed.path or "/") != "/oidc/callback":
            msg = "dashboard_oidc.redirect_url must target /oidc/callback without a fragment"
            raise ValueError(msg)
        return url

    @field_validator("client_id", "discovery_url", "redirect_url", mode="after")
    @classmethod
    def _strip(cls, v: str) -> str:
        return v.strip()


# ---------------------------------------------------------------------------
# 006 — Notification & Alerting config models
# ---------------------------------------------------------------------------


class ChannelConfig(BaseModel):
    name: str
    type: ChannelType

    # Slack-specific
    webhook_url: SecretStr | None = None

    # Email-specific
    smtp_host: str | None = None
    smtp_port: int = 587
    smtp_username: str | None = None
    smtp_password: SecretStr | None = None
    # Neutral by default. A shipped default on a real domain would make every
# self-hoster's notifications claim to come from that domain, which also
# fails SPF/DKIM and looks like spoofing. Operators set their own.
    smtp_sender: str = "coordinare@localhost"
    smtp_recipient: str | None = None

    # Rate limiting
    rate_limit: int = Field(default=0, ge=0)
    rate_window_seconds: int = Field(default=60, ge=1)

    # Deduplication
    dedup_window_seconds: int = Field(default=600, ge=0)

    # Retry
    retry_count: int = Field(default=5, ge=1)
    retry_delay_seconds: float = Field(default=2.0, ge=0.0)

    # Message template
    message_template: str = "{event_type}: {source}"
    subject_template: str | None = None

    @field_validator("message_template", "subject_template", mode="before")
    @classmethod
    def _validate_template_syntax(cls, v: str | None) -> str | None:
        if v is None:
            return v
        try:
            list(string.Formatter().parse(v))
        except (ValueError, KeyError) as exc:
            msg = f"Invalid template syntax: {exc}"
            raise ValueError(msg) from exc
        return v

    @model_validator(mode="after")
    def _validate_type_fields(self) -> ChannelConfig:
        if self.type == ChannelType.slack and not self.webhook_url:
            msg = "webhook_url required for slack channels"
            raise ValueError(msg)
        if self.type == ChannelType.email and (not self.smtp_host or not self.smtp_recipient):
            msg = "smtp_host and smtp_recipient required for email channels"
            raise ValueError(msg)
        return self


class RoutingEntry(BaseModel):
    event_type: EventType
    channels: list[str]
    enabled: bool = True


class NotificationsConfig(BaseModel):
    channels: list[ChannelConfig] = Field(default_factory=list)
    routing: list[RoutingEntry] = Field(default_factory=list)
    history_max_age_hours: int = Field(default=24, ge=1)
    prolonged_idle_threshold_seconds: int = Field(default=1800, ge=60)
    # 492: dedup window for events with no routed channel. The per-channel
    # dedup windows below never ran on that path, so recurring events with a
    # dedup_key re-fired every poll cycle.
    unrouted_dedup_window_seconds: int = Field(default=600, ge=0)
    # 069 FR-004: minimum wall-clock interval between `card_blocked`
    # re-emissions for the same card.  Gates `notify()` against the per-session
    # `last_blocked_slack_delivered_at` watermark so cycle-rate dispatch loops
    # can't bypass dedup once the per-channel window expires.
    card_blocked_reminder_cooldown_seconds: int = Field(default=3600, ge=0)
    # 071 FR-005: cap on total inlined CI log content per PR-checks BOUNCE body.
    # `0` disables log inlining and falls back to the name-only bounce body.
    pr_checks_bounce_log_max_chars: int = Field(default=6000, ge=0)

    @model_validator(mode="after")
    def _validate_unique_channel_names(self) -> NotificationsConfig:
        names = [c.name for c in self.channels]
        if len(names) != len(set(names)):
            msg = "Channel names must be unique"
            raise ValueError(msg)
        return self

    @model_validator(mode="after")
    def _validate_routing_references(self) -> NotificationsConfig:
        channel_names = {c.name for c in self.channels}
        for entry in self.routing:
            for ch in entry.channels:
                if ch not in channel_names:
                    msg = f"Routing entry references unknown channel '{ch}'"
                    raise ValueError(msg)
        return self


# ---------------------------------------------------------------------------
# 018 — Performer Personas config models
# ---------------------------------------------------------------------------

PERSONA_MAX_LENGTH = 8_000


class ScopeTierBehavior(BaseModel):
    """074 — Per-tier behavior for a persona at a given scope depth."""

    max_tool_calls: int | None = Field(default=None, ge=1, le=500)
    prompt_addon: str = Field(default="", max_length=4096)


class ScopeBehavior(BaseModel):
    """074 — Per-persona tier-specific behavior (skim/normal/full)."""

    model_config = ConfigDict(extra="forbid")

    skim: ScopeTierBehavior | None = None
    normal: ScopeTierBehavior | None = None
    full: ScopeTierBehavior | None = None


class UnknownPersonaRoleError(ValueError):
    """An invalid persona key, with a public message that excludes the key."""

    def __init__(self, role: str) -> None:
        valid_roles = f"Valid roles: {', '.join(sorted(PersonasConfig.model_fields))}."
        self.public_message = f"Unknown persona role. {valid_roles}"
        super().__init__(f"Unknown persona role: {role!r}. {valid_roles}")


class PersonaConfig(BaseModel):
    """Per-role behavioral instructions for the AI agent."""

    instructions: str = ""
    # 074 — Persona scope tiering (opt-in per persona; FR-010 additive default).
    scope_behavior: ScopeBehavior | None = None

    @field_validator("instructions", mode="before")
    @classmethod
    def _validate_instructions_length(cls, v: Any) -> str:
        if v is None:
            return ""
        if not isinstance(v, str):
            msg = f"instructions must be a string, got {type(v).__name__}"
            raise ValueError(msg)
        if len(v) > PERSONA_MAX_LENGTH or len(v.strip()) > PERSONA_MAX_LENGTH:
            msg = f"Instructions exceed maximum length ({PERSONA_MAX_LENGTH} chars)"
            raise ValueError(msg)
        return v


class PersonasConfig(BaseModel):
    """Container for all ten role personas."""

    advocate: PersonaConfig = Field(default_factory=PersonaConfig)
    curator: PersonaConfig = Field(default_factory=PersonaConfig)
    assessor: PersonaConfig = Field(default_factory=PersonaConfig)
    architect: PersonaConfig = Field(default_factory=PersonaConfig)
    implementer: PersonaConfig = Field(default_factory=PersonaConfig)
    reviewer: PersonaConfig = Field(default_factory=PersonaConfig)
    security: PersonaConfig = Field(default_factory=PersonaConfig)
    qa: PersonaConfig = Field(default_factory=PersonaConfig)
    tech_writer: PersonaConfig = Field(default_factory=PersonaConfig)
    closer: PersonaConfig = Field(default_factory=PersonaConfig)


# ---------------------------------------------------------------------------
# 030 — Live Requirement Sync config
# ---------------------------------------------------------------------------

RequirementChangePolicy = Literal["ignore", "warn", "re-dispatch"]


class PriceRates(BaseModel):
    """134: dollars per million tokens, one rate for each token kind."""

    model_config = ConfigDict(extra="forbid")

    input_per_million: float = Field(ge=0.0)
    output_per_million: float = Field(ge=0.0)
    cache_read_per_million: float = Field(ge=0.0)
    cache_write_per_million: float = Field(ge=0.0)


_PATTERN_MSG = "model pattern {pattern!r} must be an id, an alias, or a prefix ending in '*'"
_PRICING_DATE_MSG = "cost_tracking.pricing_as_of is required when prices or default_price are configured"
_DUPLICATE_MODEL_MSG = "cost_tracking.prices: model {pattern!r} is priced by more than one entry"


class ModelPriceConfig(PriceRates):
    """134: one price entry. ``models`` holds exact ids, aliases, or ``prefix*`` patterns."""

    models: list[str] = Field(min_length=1)

    @field_validator("models")
    @classmethod
    def _valid_patterns(cls, models: list[str]) -> list[str]:
        for pattern in models:
            body = pattern.removesuffix("*")
            if not body or "*" in body or any(ch.isspace() for ch in body):
                raise ValueError(_PATTERN_MSG.format(pattern=pattern))
        return models


class CostTrackingConfig(BaseModel):
    """034 / 134: cost budget and the per-model price table.

    ``prices`` (with ``pricing_as_of``, the date the table was checked) prices each
    model by its own rates. ``default_price`` is an optional entry for models no
    entry matches. ``cost_per_million_tokens`` is the deprecated flat rate: it still
    loads, prices every model at one rate, and is ignored once a table is configured.
    """

    model_config = ConfigDict(extra="forbid")

    cost_per_million_tokens: float | None = Field(default=None, ge=0.0)
    cost_budget_per_card: float | None = Field(default=None, ge=0.0)
    pricing_as_of: date | None = None
    prices: list[ModelPriceConfig] = Field(default_factory=list)
    default_price: PriceRates | None = None

    @field_validator("pricing_as_of", mode="before")
    @classmethod
    def _iso_date(cls, value: object) -> object:
        if isinstance(value, str):
            return date.fromisoformat(value)
        return value

    @model_validator(mode="after")
    def _check_pricing(self) -> CostTrackingConfig:
        priced = bool(self.prices) or self.default_price is not None
        if priced and self.pricing_as_of is None:
            raise ValueError(_PRICING_DATE_MSG)
        seen: set[str] = set()
        for entry in self.prices:
            for pattern in entry.models:
                if pattern in seen:
                    raise ValueError(_DUPLICATE_MODEL_MSG.format(pattern=pattern))
                seen.add(pattern)
        if self.cost_budget_per_card is not None and not priced and self.cost_per_million_tokens is None:
            # Without a price no card has a cost, so the budget alert can never fire.
            logger.warning(
                "config.cost_budget_without_price",
                budget_usd=self.cost_budget_per_card,
                action="add cost_tracking.prices (with pricing_as_of) or default_price",
            )
        if self.cost_per_million_tokens is not None:
            if priced:
                logger.warning("config.cost_per_million_tokens_ignored", replacement="cost_tracking.prices")
            else:
                logger.warning(
                    "config.cost_per_million_tokens_deprecated",
                    replacement="cost_tracking.prices with cost_tracking.pricing_as_of",
                )
        return self


# ---------------------------------------------------------------------------
# 062 — Coordinare's internal "brain" — what the coordinare uses on the podium
# to interpret cards and make routing decisions (separate from the assessor performer).
# ---------------------------------------------------------------------------

ConductingBackendName = Literal[
    "anthropic_api", "openai_api", "claude_cli", "codex_cli", "opencode", "none",
]


class ConductingConfig(BaseModel):
    """Configuration for the coordinare's internal "brain" (card assessor + ad-hoc prompts).

    Mirrors the performer config surface: pick a backend, optionally pin a model,
    and tune max_tokens / temperature.  Unset fields fall back to backend defaults.
    """

    backend: ConductingBackendName = "anthropic_api"
    model: str | None = None
    max_tokens: int = Field(default=4096, ge=1, le=200_000)
    # 416: the output budget of environment discovery and coverage review, whose one JSON
    # reply can reach 256 KiB. None sizes it from that limit (64000 tokens); set it lower for
    # a model whose output cap, or context window less discovery's reads, is smaller.
    # max_tokens stays the budget of every other prompt.
    discovery_max_tokens: int | None = Field(default=None, ge=1, le=200_000)
    temperature: float | None = None
    # Reasoning effort — applied to opencode (--effort), codex (model_reasoning_effort),
    # and openai (reasoning_effort).  No-op for anthropic_api / claude_cli where
    # extended thinking isn't enabled.  Default low because the conducting brain
    # runs short one-shot prompts where extra reasoning budget is mostly waste.
    effort: Literal["low", "medium", "high"] | None = "low"
    # Environment bootstrap's native route raises a low effort to medium for a repair author once an execution has
    # failed (medium, not high: ruling 2026-12-14). First drafts, reviewers and scope phases keep `effort` (reviewers: ruling 2026-12-09, more invalid
    # reviews at high effort in the reviewer bake-off).
    # Issue 376 (research item 5, ruling 2026-12-09): laddering beat a uniform effort in the only study measuring it.
    effort_ladder: bool = True
    # Environment bootstrap's native route seats this model, at the same endpoint and credential, in every independent
    # review (scope and executable). Authors keep `model`. Unset, one model does both.
    # Issue 376, effort test 051 (2026-12-30): GLM-5.3-Flash authored well and accepted one manifest in six with a
    # known defect, where a second open-weight model refused the same contract both times.
    reviewer_model: str | None = None
    # The review phases reviewer_model seats; empty seats every review. ('review',) leaves scope review on `model`.
    reviewer_phases: tuple[str, ...] = ()
    # Per-request read timeout (seconds) for the native API transport; None keeps the transport's default (600 s).
    # nare-native-048: at medium effort 26 calls outlasted the default on a slow self-hosted model.
    request_timeout: float | None = Field(default=None, gt=0, le=3600)
    # Ask the native OpenAI-compatible transport for each reply as a stream. request_timeout then bounds each wait for
    # bytes, not the whole reply. Dettmore resume-056c and 056d: a repair author's reply of up to 25 minutes needed a
    # 60 minute whole-reply limit, so a request the route had stopped serving was only noticed an hour later. Streamed,
    # a long reply that keeps arriving is never cut off and a silent one is resent after request_timeout. The
    # transport also stops a reply that starts repeating itself while it is still arriving. Off by default; the native
    # Anthropic transport refuses it.
    streaming: bool = False
    # CLI overrides for subprocess backends (claude_cli / codex_cli / opencode).
    executable: str | None = None
    # OpenAI-compatible base URL override (lets you point openai_api at proxies / Azure).
    base_url: str | None = None
    # Name of the env var holding the bearer token for openai_api.  Defaults to
    # OPENAI_API_KEY; set to e.g. "LITELLM_MASTER_KEY" when pointing base_url at
    # a proxy that uses a different env var.
    api_key_env: str | None = None
    # Explicit provider capability; local environment validation is unchanged.
    structured_transport: Literal["json_schema", "tool_call", "json_object"] = "json_schema"

    @field_validator("temperature")
    @classmethod
    def _validate_temperature(cls, v: float | None) -> float | None:
        if v is not None and not (0.0 <= v <= 2.0):
            raise ValueError(f"temperature must be between 0.0 and 2.0, got {v}")
        return v


# ---------------------------------------------------------------------------
# 033 — Smart Health-Check Retry config
# ---------------------------------------------------------------------------


class HealthCheckConfig(BaseModel):
    """Configuration for health-check retry in dispatch_performer."""

    max_attempts: int = Field(default=3, ge=1, le=10)  # total attempts including first (1 = no retry)
    backoff_seconds: float = Field(default=1.0, ge=0.0, le=30.0)  # base backoff; exponential: backoff * 2^(attempt-1)


# ---------------------------------------------------------------------------
# 025 — Card Prioritization config
# ---------------------------------------------------------------------------


class PriorityConfig(BaseModel):
    """Configuration for priority-aware card selection from TODO column."""

    field_name: str | None = None  # GitHub Project V2 custom field name (e.g. "Priority")
    priority_order: list[str] = Field(default_factory=list)  # Custom sort precedence (e.g. ["P0", "P1", "P2"])


# ---------------------------------------------------------------------------
# 028 — Stuck Card Alerts config
# ---------------------------------------------------------------------------


class StuckAlertConfig(BaseModel):
    """Configuration for stuck card detection and alerting."""

    threshold_seconds: int = Field(default=1800, ge=0)  # 30 min default; 0 = disabled
    per_phase_thresholds: dict[str, int] = Field(
        default_factory=lambda: {
            "monitoring_performer": 3600,  # 60 min — codex sessions routinely run 30-40 min
            "monitoring_agent": 3600,      # 60 min — same rationale
        },
    )  # phase → seconds; 0 = disabled
    cooldown_seconds: int = Field(default=1800, ge=0)  # min interval between repeated stuck alerts
    # 138: silence before the dashboard marks a card quiet. 0 disables. Must stay
    # below the smallest stuck threshold (FR-029) — at 300 s it fires 6x sooner
    # than the fastest stuck alert and 12x sooner than the monitoring-phase one.
    quiet_threshold_seconds: int = Field(default=300, ge=0)


# ---------------------------------------------------------------------------
# 080 — Dual-model orchestration config catalogs
#
# Root-level, reference-by-name catalogs that unify all model selection:
#   performer.mode -> modes[] -> model_endpoints[] -> endpoints[]
# `endpoint.kind` splits native (vendor cloud, no override/proxy) from
# self-hosted (provider override / proxy-eligible). `mode.strategy` decides
# single-model vs the dual-model planner/executor proxy.
# ---------------------------------------------------------------------------

_NATIVE_ENDPOINT_KINDS = frozenset({"openai", "anthropic"})
_SELF_HOSTED_ENDPOINT_KINDS = frozenset({"litellm", "ollama", "vllm"})

# 083 US3 — weak-judge denylist. The `security` role is the authoritative review
# lever; binding it to one of these models is a load-time error (fail-closed).
# These models fail contract-bound roles across coding agents (MEMORY.md
# project_qwen_coder_limitations) and must never gate security. Matched against
# the bare model name (provider prefixes like "local/" are stripped first).
_SECURITY_MODEL_DENYLIST = frozenset({
    "qwen3.6:35b",
    "qwq:32b",
    "qwen2.5:14b-instruct",
    "qwen2.5:32b",
    "qwen3-coder:30b",
})

# Default regex for the think_once "error marker" (FR-016); scans incoming
# tool results only.
DEFAULT_THINK_ONCE_ERROR_PATTERN = r"(?i)\b(error|exception|traceback|fatal|exit code [1-9])\b"


class Endpoint(BaseModel):
    """A model-serving location (080).

    ``kind`` decides behavior: native vendor kinds (openai/anthropic) use the
    harness's own client with no provider override and are never proxied;
    self-hosted kinds (litellm/ollama/vllm) require a ``base_url`` and are
    provider-override / proxy eligible.
    """

    model_config = ConfigDict(extra="forbid")

    name: str
    kind: Literal["litellm", "ollama", "vllm", "openai", "anthropic"]
    base_url: str | None = None
    auth_env: str | None = None  # NAME of the env var holding the token — never the secret

    @model_validator(mode="after")
    def _validate_kind_rules(self) -> Endpoint:
        if self.kind in _SELF_HOSTED_ENDPOINT_KINDS and not self.base_url:
            raise ValueError(
                f"endpoint '{self.name}': kind '{self.kind}' is self-hosted and requires base_url",
            )
        if self.kind in _NATIVE_ENDPOINT_KINDS and self.base_url:
            raise ValueError(
                f"endpoint '{self.name}': kind '{self.kind}' is native and must not set base_url",
            )
        return self

    @property
    def is_native(self) -> bool:
        return self.kind in _NATIVE_ENDPOINT_KINDS


class ModelEndpoint(BaseModel):
    """A named (model @ endpoint) pair — the unit of model selection (080)."""

    model_config = ConfigDict(extra="forbid")

    name: str
    endpoint: str  # references Endpoint.name
    model: str
    reasoning_policy: Literal["disable_thinking"] | None = None

    @model_validator(mode="after")
    def _reject_harmful_reasoning_policy(self) -> ModelEndpoint:
        if self.reasoning_policy and self.model.rsplit("/", 1)[-1].lower() == "glm-5.3-flash":
            raise ValueError("disable_thinking is measured harmful for glm-5.3-flash: thinking contaminates the answer")
        return self


class Mode(BaseModel):
    """A named orchestration behavior (080).

    ``strategy: single`` reads only ``tool`` and reproduces single-model
    behavior (no proxy). The multi-model strategies (always/conditional/
    think_once) drive the in-container planner/executor proxy.
    """

    model_config = ConfigDict(extra="forbid")

    name: str
    strategy: Literal["single", "always", "conditional", "think_once"]
    tool: str  # ModelEndpoint.name — executor / sole model (required for all strategies)
    thinking: str | None = None  # ModelEndpoint.name — planner (multi-model strategies)
    classifier: str | None = None  # ModelEndpoint.name (conditional only)
    threshold: float | None = None  # conditional only
    invalidate_after_turns: int | None = Field(default=None, ge=1)  # think_once only
    invalidate_on_error: bool | None = None  # think_once only
    error_pattern: str | None = None  # think_once only; default applied at use-site
    expose_plan_as: Literal["thinking", "prepend_content", "drop"] = "thinking"
    on_think_error: Literal["fall_back_to_act", "fail"] = "fall_back_to_act"

    @model_validator(mode="after")
    def _validate_strategy_fields(self) -> Mode:
        think_once_params = {
            "invalidate_after_turns": self.invalidate_after_turns,
            "invalidate_on_error": self.invalidate_on_error,
            "error_pattern": self.error_pattern,
        }
        conditional_params = {"classifier": self.classifier, "threshold": self.threshold}

        if self.strategy == "single":
            forbidden = [
                k
                for k, v in ({"thinking": self.thinking} | conditional_params | think_once_params).items()
                if v is not None
            ]
            if forbidden:
                raise ValueError(
                    f"mode '{self.name}': strategy 'single' must not set {', '.join(sorted(forbidden))} "
                    f"(single is one model via 'tool')",
                )
        else:
            if self.thinking is None:
                raise ValueError(
                    f"mode '{self.name}': strategy '{self.strategy}' requires 'thinking'",
                )
            if self.strategy == "conditional":
                missing = [k for k, v in conditional_params.items() if v is None]
                if missing:
                    raise ValueError(
                        f"mode '{self.name}': strategy 'conditional' requires {', '.join(sorted(missing))}",
                    )
            else:
                set_conditional = [k for k, v in conditional_params.items() if v is not None]
                if set_conditional:
                    raise ValueError(
                        f"mode '{self.name}': strategy '{self.strategy}' must not set "
                        f"{', '.join(sorted(set_conditional))} (conditional-only)",
                    )
            if self.strategy != "think_once":
                set_think_once = [k for k, v in think_once_params.items() if v is not None]
                if set_think_once:
                    raise ValueError(
                        f"mode '{self.name}': strategy '{self.strategy}' must not set "
                        f"{', '.join(sorted(set_think_once))} (think_once-only)",
                    )

        if self.threshold is not None and not (0.0 <= self.threshold <= 1.0):
            raise ValueError(f"mode '{self.name}': threshold must be between 0.0 and 1.0")
        return self


# ---------------------------------------------------------------------------
# 019 — Performer Lifecycle config models
# ---------------------------------------------------------------------------


#: Workflow names the performer can run (spec 164).
#:
#: Mirrors ``performer.workflows.SUPPORTED_WORKFLOWS``.  It is duplicated rather
#: than imported because coordinare and the performer are separately deployed and
#: coordinare cannot import the performer package in production — the same reason
#: ``cdn_upload`` exists on both sides.  ``test_config_workflow_field.py`` asserts
#: the two stay in step wherever both packages are installed.
KNOWN_WORKFLOWS: frozenset[str] = frozenset({"env_bootstrap", "noop", "qa", "architect", "assessor", "reviewer", "implementer", "security", "documenter", "closer", "advocate", "curator"})


class PerformerRoleConfig(BaseModel):
    """Configuration for a single performer role's backend.

    Fields that are None fall back to the global ProjectConfiguration
    defaults (e.g. agent_transport, agent_executable, transport_timeout_seconds).
    """

    # 382: nare is the harness a role runs when it names none.
    backend: str = "nare"
    # 164: optional role workflow. None (default) means the pre-164 path —
    # one backend invocation plus role post-processing — so existing configs
    # are unaffected (FR-005). A name here selects a multi-step workflow that
    # runs entirely inside the performer; the backend above is still used, as
    # a step primitive rather than as the whole run.
    workflow: str | None = None
    # 164: environment handed to the role's workflow (e.g. QA_APP_START_COMMAND,
    # QA_APP_SEED_COMMAND, PORT for the app under test). Layered over the env
    # cache's activation env, so an operator can name the app's start command
    # for a project infer_app_start_command does not recognise -- previously
    # this override existed only as an env var nothing in production set.
    workflow_env: dict[str, str] = Field(default_factory=dict)
    # 402: a stage provider from the root ``stage_providers`` catalog fills this role
    # instead of a performer (Scrutare for reviewer). None (default) runs a performer.
    # The provider runs its own harness, so ``backend``/``mode``/``workflow`` have no
    # effect on a provider-backed role.
    provider: str | None = Field(
        default=None,
        description=(
            "A stage provider from stage_providers that fills this role instead of a "
            "performer (Scrutare for reviewer). It runs its own harness, so backend, mode, "
            "workflow and tuning have no effect while it is set."
        ),
    )
    # 080: model selection moved to the root-level catalogs. A role references a
    # `mode` (modes → model_endpoints → endpoints); inline `model`/`base_url`/
    # `api_key_env`/`auth_token_env` are removed (hard cut, see validator below).
    mode: str | None = None  # references modes[].name
    transport: str | None = None
    image: str | None = None
    executable: str | None = None
    host: str | None = None
    port: int | None = None
    timeout_seconds: int | None = None
    # 048: Maximum concurrent instances of this role.  Clamped to 1 for
    # assessor/closer (SINGLETON_STAGES).  0 disables the role entirely.
    max_concurrency: int = Field(default=1, ge=0)
    # 055: Backend-agnostic tuning knobs — translated to backend-specific params at dispatch.
    # effort:      low / medium / high  (opencode → --effort; anthropic → thinking budget)
    # temperature: 0.0-1.0             (lower = more deterministic; None = backend default)
    # max_tokens:  max output tokens    (primary cost-control lever)
    #   None / omitted → inherit from default (or backend default if no default set)
    #   0              → unlimited (explicitly remove cap, overrides any inherited default)
    #   N > 0          → cap at N tokens
    effort: Literal["low", "medium", "high"] | None = None
    temperature: float | None = None
    max_tokens: int | None = None

    @field_validator("workflow_env", mode="before")
    @classmethod
    def _coerce_workflow_env(cls, value: Any) -> Any:
        """Env vars are strings; accept the scalars YAML naturally produces.

        An operator writes ``PORT: 3000`` and ``QA_APP_BOOT_TIMEOUT: 180`` --
        unquoted, the way everyone writes YAML -- and gets ints. Rejecting them
        makes the natural spelling a validation error. Nested values are still
        refused: a dict or list is not an environment variable.
        """
        if value is None:
            return {}
        if not isinstance(value, dict):
            raise ValueError("workflow_env must be a mapping of NAME: value")
        out: dict[str, str] = {}
        for k, v in value.items():
            if isinstance(v, (dict, list, tuple, set)):
                raise ValueError(
                    f"workflow_env[{k!r}] must be a scalar; got {type(v).__name__}",
                )
            if isinstance(v, bool):
                v = "1" if v else "0"
            out[str(k)] = "" if v is None else str(v)
        return out

    @field_validator("workflow", mode="before")
    @classmethod
    def _validate_workflow(cls, value: Any) -> Any:
        """Reject a typo'd workflow name while the operator is still looking.

        Coordinare's config schema does not constrain ``backend``, and spec 161
        added a supported-names constant precisely so a typo fails at load
        rather than mid-run.  A workflow name gets the same treatment: an
        unrecognised one would otherwise produce a role that looks configured
        and never runs its workflow.
        """
        if value is None or value == "":
            return None
        if value not in KNOWN_WORKFLOWS:
            supported = ", ".join(sorted(KNOWN_WORKFLOWS))
            raise ValueError(
                f"unknown workflow {value!r}; supported: {supported}",
            )
        return value

    @model_validator(mode="before")
    @classmethod
    def _reject_removed_inline_model_fields(cls, data: Any) -> Any:
        """080 hard cut (FR-006): inline model/endpoint fields are removed.

        Their presence is a loud error directing the operator to the catalogs,
        rather than being silently ignored.
        """
        if isinstance(data, dict):
            present = [
                k for k in ("model", "base_url", "api_key_env", "auth_token_env") if k in data
            ]
            if present:
                raise ValueError(
                    f"performer role sets removed inline field(s) {', '.join(present)} — "
                    "080 moved all model selection to the root-level "
                    "endpoints/model_endpoints/modes catalogs; reference a mode with "
                    "`mode: <mode-name>` instead (see specs/080-dual-model-orchestration).",
                )
        return data

    @field_validator("temperature")
    @classmethod
    def _validate_temperature(cls, v: float | None) -> float | None:
        if v is not None and not (0.0 <= v <= 1.0):
            raise ValueError(f"temperature must be between 0.0 and 1.0, got {v}")
        return v

    @field_validator("max_tokens")
    @classmethod
    def _validate_max_tokens(cls, v: int | None) -> int | None:
        if v is not None and v < 0:
            raise ValueError(f"max_tokens must be >= 0 (use 0 for unlimited), got {v}")
        return v


class PerformersConfig(BaseModel):
    """Per-role performer backend configuration.

    A role is considered configured when its field is non-None.
    Roles that are None are skipped in the lifecycle sequence.

    The optional ``default`` entry supplies base values inherited by every
    configured role.  Role-level fields that are explicitly set override the
    default; fields left unset inherit from it.  This lets operators define a
    single backend / effort / max_tokens baseline and only spell out
    per-role exceptions.
    """

    default: PerformerRoleConfig | None = None
    advocate: PerformerRoleConfig | None = None
    assessor: PerformerRoleConfig | None = None
    architect: PerformerRoleConfig | None = None
    implementer: PerformerRoleConfig | None = None
    reviewer: PerformerRoleConfig | None = None
    security: PerformerRoleConfig | None = None
    qa: PerformerRoleConfig | None = None
    tech_writer: PerformerRoleConfig | None = None
    closer: PerformerRoleConfig | None = None
    env_bootstrap: PerformerRoleConfig | None = None

    def resolved_role(self, role_name: str) -> PerformerRoleConfig | None:
        """Return the effective config for a role, merging default + role overrides.

        Returns None when the role is not configured (skipped in the lifecycle).
        Explicitly-set role fields take precedence over the default; unset fields
        fall back to the default.

        max_tokens=0 in a role config is the "unlimited" sentinel: it overrides a
        default max_tokens and resolves to None (omitted from the backend payload).
        """
        role: PerformerRoleConfig | None = getattr(self, role_name, None)
        if role is None:
            return None
        if self.default is None:
            resolved = role
        else:
            base = self.default.model_dump()
            for field in role.model_fields_set:
                base[field] = getattr(role, field)
            resolved = PerformerRoleConfig(**base)
        # Treat max_tokens=0 as the unlimited sentinel — convert to None so the
        # backend payload key is omitted (backend uses its own default = unlimited).
        if resolved.max_tokens == 0:
            resolved = resolved.model_copy(update={"max_tokens": None})
        return resolved


# ---------------------------------------------------------------------------
# 007 — Customer advocate config model
# ---------------------------------------------------------------------------

_DEFAULT_SENSITIVE_KEYWORDS = [
    "billing", "payment", "legal", "security", "breach",
    "abuse", "harassment", "lawsuit", "GDPR", "refund",
]


class AdvocateConfig(BaseModel):
    enabled: bool = False
    confidence_threshold: float = Field(default=0.70, gt=0.0, le=1.0)
    sensitive_keywords: list[str] = Field(default_factory=lambda: list(_DEFAULT_SENSITIVE_KEYWORDS))
    doc_sources: list[str] = Field(default_factory=lambda: ["README.md"])
    # Branch ref used when fetching documentation files via the GitHub GraphQL API
    # (repository.object(expression: "<ref>:<path>")). Defaults to "HEAD" (the
    # repository's default branch). Override if docs live on a dedicated branch
    # (e.g. "docs", "stable").
    doc_branch: str = "HEAD"
    handled_label: str = "advocate-handled"
    escalation_label: str = "needs-human"
    holding_comment_template: str = (
        "Thanks for reaching out — a team member will follow up shortly."
    )
    acknowledgement_template: str = (
        "Thanks for the feature request! We've noted it for our roadmap."
    )
    redirect_template: str = (
        "This doesn't seem related to the project. "
        "For support, please visit {support_channel_url}."
    )
    # Used only in GitHub comment bodies (via _post_comment), never emitted
    # directly into structured log fields, so the emoji is safe here.
    disclosure_template: str = (
        "\U0001f916 This response was generated automatically — "
        "please verify before acting on it."
    )
    support_channel_url: str = ""
    github_repo: str = ""
    # 173: a floor between runs.  The daemon poll is ~30s and a webhook can
    # shorten a cycle to nearly nothing, so "once per cycle" is not a rate
    # limit.  This is the cooldown the intake gate measures against
    # ``last_advocate_run_at``.
    scan_interval_seconds: int = Field(default=900, ge=60, le=86400)

    @model_validator(mode="after")
    def _validate_github_repo_when_enabled(self) -> AdvocateConfig:
        if self.enabled and not self.github_repo.strip():
            msg = "advocate.github_repo must be non-empty when advocate.enabled is True"
            raise ValueError(msg)
        return self


# ---------------------------------------------------------------------------
# 173 - Board-curating intake config model
# ---------------------------------------------------------------------------

#: Columns coordinare dispatches work from.  The curator proposes; a human
#: promotes.  Targeting one of these would put work straight into the pipeline
#: on a model's judgement, which is the one thing the role must not do.
# 416: "READY" joins the set. GitHub's default automation files newly added
# items in Ready, so a curator pointed there would load the dispatch column
# by accident rather than by choice -- the exact promotion the role forbids.
_DISPATCH_COLUMNS = frozenset({"TODO", "IN_PROGRESS", "IN_REVIEW", "READY"})

_DEFAULT_SELECTION_CRITERIA = [
    "Clear, testable acceptance criteria",
    "Well-defined scope (single concern, not a meta-epic)",
    "No unresolved blockers, open questions, or external dependencies",
]


class CuratorConfig(BaseModel):
    """The board-intake role: propose ready work, never promote it."""

    enabled: bool = False
    github_repo: str = ""
    label: str = "curator-proposed"
    backlog_column: str = "Backlog"
    #: 416: columns an operator's board dispatches from beyond the defaults,
    #: declared so the backlog_column check can refuse them too.
    dispatch_columns: list[str] = Field(default_factory=list)
    criteria: list[str] = Field(
        default_factory=lambda: list(_DEFAULT_SELECTION_CRITERIA),
    )
    scan_interval_seconds: int = Field(default=3600, ge=60, le=86400)
    max_per_run: int = Field(default=5, ge=1, le=50)
    #: 416: the skipped label is what makes a decline durable, the escalation
    #: label and sensitive keywords are the intake triage, and max_per_call
    #: bounds how much issue text one gateway conversation may see at once.
    skipped_label: str = "curator-skipped"
    escalation_label: str = "needs-human"
    sensitive_keywords: list[str] = Field(
        default_factory=lambda: list(_DEFAULT_SENSITIVE_KEYWORDS),
    )
    max_per_call: int = Field(default=10, ge=1, le=50)

    @model_validator(mode="after")
    def _validate_when_enabled(self) -> CuratorConfig:
        if self.enabled and not self.github_repo.strip():
            msg = "curator.github_repo must be non-empty when curator.enabled is True"
            raise ValueError(msg)
        dispatch_columns = _DISPATCH_COLUMNS | {
            column.strip().upper().replace(" ", "_") for column in self.dispatch_columns
        }
        if self.backlog_column.strip().upper().replace(" ", "_") in dispatch_columns:
            msg = (
                f"curator.backlog_column must not be a column coordinare "
                f"dispatches from (got {self.backlog_column!r}); the curator "
                f"proposes work and a human promotes it"
            )
            raise ValueError(msg)
        return self


# ---------------------------------------------------------------------------
# 005 — Resilience config models
# ---------------------------------------------------------------------------


class ServiceRetryConfig(BaseModel):
    attempts: int = Field(default=3, ge=1, le=10)
    wait_initial_seconds: float = Field(default=2.0, ge=0.1, le=60.0)
    wait_max_seconds: float = Field(default=30.0, ge=1.0, le=300.0)
    wait_jitter_seconds: float = Field(default=1.0, ge=0.0, le=30.0)
    wait_exp_base: float = Field(default=1.618, ge=1.0, le=5.0)  # golden ratio ≈ fibonacci growth


class ServiceCircuitConfig(BaseModel):
    failure_threshold: int = Field(default=3, ge=1, le=20)
    recovery_window_seconds: float = Field(default=120.0, ge=10.0, le=3600.0)
    observation_window_seconds: float = Field(default=300.0, ge=10.0, le=3600.0)


class ResilienceConfig(BaseModel):
    github_retry: ServiceRetryConfig = Field(
        default_factory=lambda: ServiceRetryConfig(
            attempts=5, wait_initial_seconds=3.0, wait_max_seconds=30.0, wait_jitter_seconds=2.0,
        ),
    )
    slack_retry: ServiceRetryConfig = Field(
        default_factory=lambda: ServiceRetryConfig(
            attempts=3, wait_initial_seconds=1.0, wait_max_seconds=15.0, wait_jitter_seconds=1.0,
        ),
    )
    smtp_retry: ServiceRetryConfig = Field(
        default_factory=lambda: ServiceRetryConfig(
            attempts=3, wait_initial_seconds=2.0, wait_max_seconds=20.0, wait_jitter_seconds=1.5,
        ),
    )
    anthropic_retry: ServiceRetryConfig = Field(
        default_factory=lambda: ServiceRetryConfig(
            attempts=4, wait_initial_seconds=5.0, wait_max_seconds=30.0, wait_jitter_seconds=2.0,
        ),
    )
    agent_retry: ServiceRetryConfig = Field(
        default_factory=lambda: ServiceRetryConfig(
            attempts=3, wait_initial_seconds=2.0, wait_max_seconds=20.0, wait_jitter_seconds=1.0,
        ),
    )
    github_circuit: ServiceCircuitConfig = Field(
        default_factory=lambda: ServiceCircuitConfig(
            failure_threshold=5, recovery_window_seconds=180.0, observation_window_seconds=300.0,
        ),
    )
    slack_circuit: ServiceCircuitConfig = Field(
        default_factory=lambda: ServiceCircuitConfig(
            failure_threshold=5, recovery_window_seconds=120.0, observation_window_seconds=300.0,
        ),
    )
    smtp_circuit: ServiceCircuitConfig = Field(
        default_factory=lambda: ServiceCircuitConfig(
            failure_threshold=5, recovery_window_seconds=300.0, observation_window_seconds=600.0,
        ),
    )
    anthropic_circuit: ServiceCircuitConfig = Field(
        default_factory=lambda: ServiceCircuitConfig(
            failure_threshold=3, recovery_window_seconds=120.0, observation_window_seconds=300.0,
        ),
    )
    agent_circuit: ServiceCircuitConfig = Field(
        default_factory=lambda: ServiceCircuitConfig(
            failure_threshold=3, recovery_window_seconds=60.0, observation_window_seconds=180.0,
        ),
    )


# ---------------------------------------------------------------------------
# 051 — Performer environment isolation
# ---------------------------------------------------------------------------


class BotIdentityConfig(BaseModel):
    """Git author/committer identity used for all performer commits."""

    name: str = "Coordinare Bot"
    email: str = "coordinare@localhost"


# ---------------------------------------------------------------------------
# 063 — LLM-driven service inference
# ---------------------------------------------------------------------------


class ServiceInferenceConfig(BaseModel):
    """Budgets and gates for the LLM service-inference pass.

    Phase 2 (LLM agent) ships with ``enabled=False`` by default. Operators
    flip the gate once the deterministic manual-override path (Phase 1) has
    been exercised on real symphonies and the inference cost envelope is
    understood.

    Field-to-phase mapping:

    * ``enabled`` — Phase 2: master switch. When False, only the Phase 1
      manual-override path runs and an absent override yields an empty manifest.
    * ``retry_budget`` — Phase 2: how many agent → validate loops the
      orchestrator runs before writing ``services.json.rejected``.
    * ``max_tool_calls`` — Phase 2: hard cap on the agent's sandbox tool
      invocations per attempt (cost & loop-prevention guard).
    * ``max_tokens`` — Phase 2: per-LLM-call token budget, surfaced in
      structured logs for cost telemetry.
    * ``web_search_enabled`` — Phase 2 gate, Phase 4 backend: when False the
      ``web_search`` tool returns a deterministic empty result. The real
      backend lands in Phase 4 alongside broader web-search integration.
    """

    enabled: bool = False
    retry_budget: int = Field(default=3, ge=0, le=10)
    max_tool_calls: int = Field(default=50, ge=1, le=500)
    max_tokens: int = Field(default=100_000, ge=1)
    web_search_enabled: bool = False


ONE_HOUR_SECONDS = 3600
# Maintainer ruling for sharded source discovery (issue 353): calls, reads and the attempt deadline.
SHARDED_BUDGET_DEFAULTS = {"manifest_max_model_calls": 1024, "manifest_max_total_reads": 8192,
                           "manifest_attempt_timeout_seconds": 6 * 3600.0,
                           "manifest_max_coverage_revisions": 8, "manifest_max_scope_revisions": 8}


class EnvCacheConfig(BaseModel):
    """Env-cache bootstrap configuration (spec 063+).

    Phases:
      * Phase 1 — Deterministic manual-override (``.coordinare/score.json``).
      * Phase 2 — LLM-driven inference (this file's ``inference`` block).
      * Phase 3 — Cache invalidation via SHA of manifest ``cache_inputs``.
      * Phase 4 — Runtime-health self-healing & web-search backend.
    """

    inference: ServiceInferenceConfig = Field(default_factory=ServiceInferenceConfig)
    private_service_runtime: RuntimePolicy | None = None

    # 116: master switch for the coordinare-managed stateful-service subsystem
    # (091→115: deb-fetch persona, rendered services-{start,health,stop}.sh, the
    # 101 service-readiness gate). Default OFF restores the pre-091 behavior where
    # the env-bootstrap PERFORMER owns environment setup end-to-end (it runs
    # service inference, writes its own scripts, and is verified by the toolchain
    # verify.sh). Flip to True to re-enable coordinare-managed services.
    coordinare_manages_services: bool = False

    # 351: bounded read-only discovery and mandatory independent coverage review.
    kubernetes_verifier_network_isolated: bool = False
    manifest_max_reads: int = Field(default=256, ge=1, le=4096)
    manifest_max_file_bytes: int = Field(default=256 * 1024, ge=1, le=4 * 1024 * 1024)
    manifest_max_source_bytes: int = Field(default=4 * 1024 * 1024, ge=1, le=16 * 1024 * 1024)
    manifest_max_inventory_entries: int = Field(default=100_000, ge=1, le=1_000_000)
    # Over one hour only for sharded discovery; one phase may take up to four hours of an attempt's six.
    manifest_phase_timeout_seconds: float = Field(default=120.0, gt=0, le=4 * 3600)
    # An execution repair's phases, once a repair is under way; unset keeps manifest_phase_timeout_seconds. Dettmore
    # native-011 (Jason, 2026-12-11): repair 2's high-effort authors ran about 7 minutes a call on a shared model
    # server and held on the two-hour phase limit before answering.
    manifest_repair_phase_timeout_seconds: float | None = Field(default=None, gt=0, le=4 * 3600)
    # Up to one hour; sharded discovery (manifest_shard_context_tokens set) may run up to eight
    # (environment_attempt.MAX_SHARDED_ATTEMPT_SECONDS); its defaults keep six.
    manifest_attempt_timeout_seconds: float = Field(default=600.0, gt=0, le=8 * 3600)
    manifest_max_model_calls: int = Field(default=128, ge=1, le=4096)
    manifest_max_total_reads: int = Field(default=512, ge=1, le=8192)
    manifest_max_review_context_bytes: int = Field(default=1024 * 1024, ge=1, le=16 * 1024 * 1024)
    # Sharded source discovery: the model context size that sets each agent's share (unset keeps one conversation).
    manifest_shard_context_tokens: int | None = Field(default=None, ge=8192, le=4_000_000)
    manifest_agent_concurrency: int = Field(default=12, ge=1, le=16)
    manifest_max_repairs: int | None = Field(default=None, ge=0, le=2, exclude=True)
    manifest_max_schema_repairs: int = Field(default=2, ge=0, le=REPAIR_LIMITS["schema"])
    # Executable review revisions (the name predates the scope budget) and scope review revisions, counted separately.
    manifest_max_coverage_revisions: int = Field(default=2, ge=0, le=REPAIR_LIMITS["coverage"])
    manifest_max_scope_revisions: int = Field(default=8, ge=0, le=REPAIR_LIMITS["scope"])
    manifest_max_execution_repairs: int = Field(default=REPAIR_LIMITS["execution"], ge=0, le=REPAIR_LIMITS["execution"])
    # An execution repair re-authors only its failure closure (changed and added records). False restores the full repair.
    manifest_delta_repair: bool = True

    @model_validator(mode="after")
    def _attempt_ceiling(self) -> Self:
        if self.manifest_shard_context_tokens is None and self.manifest_attempt_timeout_seconds > ONE_HOUR_SECONDS:
            message = "attempts over one hour require sharded discovery (manifest_shard_context_tokens)"
            raise ValueError(message)
        if self.manifest_shard_context_tokens is None and max(
                self.manifest_phase_timeout_seconds, self.manifest_repair_phase_timeout_seconds or 0) > ONE_HOUR_SECONDS:
            message = "phases over one hour require sharded discovery (manifest_shard_context_tokens)"
            raise ValueError(message)
        return self

    @model_validator(mode="before")
    @classmethod
    def _sharded_budget_defaults(cls, data: Any) -> Any:
        """Sharded discovery gets the maintainer's larger shared budget unless a value is set explicitly."""
        if not isinstance(data, dict) or data.get("manifest_shard_context_tokens") is None:
            return data
        return {**SHARDED_BUDGET_DEFAULTS, **data}

    @model_validator(mode="before")
    @classmethod
    def _legacy_repair_limit(cls, data: Any) -> Any:
        if not isinstance(data, dict) or data.get("manifest_max_repairs") is None:
            return data
        fields = ("manifest_max_schema_repairs", "manifest_max_coverage_revisions", "manifest_max_scope_revisions",
                  "manifest_max_execution_repairs")
        if any(name in data for name in fields):
            message = "cannot combine legacy and category manifest repair limits"
            raise ValueError(message)
        return {**data, **dict.fromkeys(fields, data["manifest_max_repairs"])}



    # 234: the bounds on one frozen env cache. A cache over either is refused at freeze (or at a later check),
    # with a reason that names the knob. The defaults suit a real toolchain (see services/env_provenance.py).
    provenance_max_entries: int = Field(default=1_000_000, ge=1_000, le=10_000_000)
    provenance_max_bytes: int = Field(default=16 * 1024 * 1024 * 1024, ge=1024 * 1024, le=256 * 1024 ** 3)
    # 234 review 4: how long a passing stat check is reused without another walk. Concurrent dispatches share one walk
    # in flight regardless. 0 disables the reuse.
    provenance_stat_fresh_s: float = Field(default=30.0, ge=0.0, le=3600.0)
    # 234 review 5: a stat walk that has not finished in this long refuses the dispatches waiting on it, and the next
    # dispatch starts a new walk. The walk thread cannot be killed, so this bounds the wait, not the work.
    provenance_stat_walk_timeout_s: float = Field(default=300.0, ge=10.0, le=3600.0)


class PerformerDigestPinConfig(BaseModel):
    """Performer image digest pinning at dispatch time (#526).

    When enabled, the daemon resolves the performer image tag to its current
    registry digest before each dispatch and pins the container/Pod to
    ``name@sha256:...`` so all performers of one deployment run a bit-identical
    image, even when the tag is re-pushed mid-release. Resolution failure fails
    loud at dispatch — never a silent fallback to the mutable tag. Node-cache
    behavior is unchanged (FR-013): a digest ref is pulled once by digest, not
    per dispatch.
    """

    model_config = ConfigDict(extra="forbid")

    enabled: bool = False
    # How often a tag's digest is re-resolved after a successful lookup (the
    # "slow clock"). Within the window, dispatches reuse the cached digest.
    refresh_seconds: int = Field(default=300, ge=1, le=86400)


# ---------------------------------------------------------------------------
# 553 — Orphaned PR reconciliation (opt-in; default-off)
# ---------------------------------------------------------------------------


class OrphanPrConfig(BaseModel):
    """553: reconcile open PRs of completed cards (issue #78).

    Opt-in: default-off means byte-identical behavior to a pre-553 build
    (SC-003). ``completion_reconciliation`` closes superseded open PRs when a
    card completes via its winning PR; ``sweep`` runs a per-cycle janitor over
    open PRs whose resolved board card is terminal (DONE/CLOSED). Both
    ``completion_reconciliation`` and ``sweep`` additionally require
    ``enabled=True`` so a single master switch can silence the feature.
    """

    model_config = ConfigDict(extra="forbid")

    enabled: bool = False
    completion_reconciliation: bool = False
    sweep: bool = False


# ---------------------------------------------------------------------------
# 555 — Implementer-side rebase (default-on; set enabled: false to opt out)
# ---------------------------------------------------------------------------


class ImplementerRebaseConfig(BaseModel):
    """555: hand a diverged in-flight PR branch to the implementer.

    Coordinare never clones, rebases or pushes. When ``enabled``, it reads the
    platform's mergeability verdict for in-flight PRs and routes a CONFLICTING
    or BEHIND branch to the implementer with a divergence instruction on the
    relay-feedback channel. On by default (owner decision, 2026-10-13): it
    replaces the daemon-side rebase that 047/096/097 ran unconditionally, and
    the guard fails open, so it cannot wedge dispatch. With ``enabled: false``
    no classification runs and dispatch is independent of mergeability.
    """

    model_config = ConfigDict(extra="forbid")

    enabled: bool = True


# ---------------------------------------------------------------------------
# 129: Run transcripts (default on)
# ---------------------------------------------------------------------------


class TranscriptsConfig(BaseModel):
    """129: a full, untruncated JSONL transcript per performer run.

    Written to ``<state directory>/transcripts/<symphony>/<card>/<run_id>.jsonl``
    (``transcripts.dir`` overrides the root; it must lie outside every performer mount)
    (see ``coordinare.services.run_transcript``). ``enabled: false`` means no
    transcript collection on the wire and no files. ``retention_days: 0`` keeps
    transcripts forever. ``max_bytes_per_run`` caps one run's file; when reached,
    one ``truncated`` marker is written and later content records are dropped.
    """

    model_config = ConfigDict(extra="forbid", populate_by_name=True)

    enabled: bool = True
    # Optional root override. Default: <state directory>/transcripts. Must not be
    # inside a directory mounted into a performer (checked at startup).
    directory: Path | None = Field(default=None, alias="dir")
    retention_days: int = Field(default=30, ge=0, le=3650)
    max_bytes_per_run: int = Field(default=50 * 1024 * 1024, ge=1024, le=1024 * 1024 * 1024)


# ---------------------------------------------------------------------------
# 132: Full run logs (default on)
# ---------------------------------------------------------------------------


class RunLogsConfig(BaseModel):
    """132: the complete stdout and stderr of each containerized run, kept after the container.

    Written to ``<state directory>/run-logs/<run_id>.log`` (``run_logs.dir`` overrides
    the root; it must lie outside every performer mount and must not be a protected
    daemon directory; see ``coordinare.services.run_log``). The dashboard serves a run's
    log from its card, one page at a time or as a download. ``enabled: false`` means no
    collection at teardown and no files. ``max_bytes`` caps one run's file: the first and
    last parts are kept and a marker says how many bytes were dropped between them.
    ``retention_days`` defaults to the transcripts' default and is swept with them.
    """

    model_config = ConfigDict(extra="forbid", populate_by_name=True)

    enabled: bool = True
    # Optional root override. Default: <state directory>/run-logs. Must not be
    # inside a directory mounted into a performer (checked at startup).
    directory: Path | None = Field(default=None, alias="dir")
    retention_days: int = Field(default=30, ge=0, le=3650)
    max_bytes: int = Field(default=16 * 1024 * 1024, ge=4096, le=1024 * 1024 * 1024)


def expand_config_text(text: str) -> str:
    """Return environment-expanded YAML shared by loading and validation.

    Recognized presets expand ``${VAR}`` in parsed scalar values, then serialize
    the result so credentials cannot become YAML syntax. Other configs expand
    the source text before parsing for compatibility. The loader, preflight and
    dashboard saves validate the same expanded values, not the original bytes.
    """
    try:
        raw = yaml.safe_load(text)
    except yaml.YAMLError:
        return os.path.expandvars(text)
    if isinstance(raw, dict) and raw.get("preset") in PRESET_NAMES:
        return yaml.safe_dump(expand_environment_values(raw))
    return os.path.expandvars(text)


def _holds_secret(annotation: Any) -> bool:
    """True when a field annotation is a ``SecretStr``, or a union (``Optional``) that holds one."""
    return annotation is SecretStr or any(_holds_secret(arg) for arg in get_args(annotation))


class ProjectConfiguration(BaseSettings):
    """Application configuration loaded from YAML and COORDINARE_* env vars."""

    model_config = SettingsConfigDict(env_prefix="COORDINARE_", extra="ignore", env_ignore_empty=True, hide_input_in_errors=True)

    @model_validator(mode="before")
    @classmethod
    def _expand_first_launch_preset(cls, data: Any) -> Any:
        return expand_preset(data) if isinstance(data, dict) else data

    preset: Literal["solo", "containers"] | None = None
    harness: str | None = None
    github_repo: str = ""

    @model_validator(mode="before")
    @classmethod
    def _empty_secret_is_unset(cls, data: Any) -> Any:
        """225: an empty secret means unset. A cleared optional secret is written as absent, and an
        empty value that reaches the loader (an unset ``${VAR}``, an older save) is read the same way."""
        if not isinstance(data, dict):
            return data
        cleared = {
            name: None
            for name, info in cls.model_fields.items()
            if _holds_secret(info.annotation)
            and isinstance(data.get(name), str) and not data[name].strip()
        }
        return {**data, **cleared} if cleared else data

    project_name: str = ""
    github_org: str
    github_project_number: int = 0

    # 036 — GitHub Enterprise: configurable API base URL and GraphQL endpoint
    github_api_url: str = "https://api.github.com"
    github_graphql_url: str = "https://api.github.com/graphql"

    # 151 — bench: configurable git host for clone/push. Default is real GitHub;
    # the board-sim real bench overrides it to a loopback git daemon
    # (git://127.0.0.1:<port>). This is the HOST-facing base — WorkspaceManager's
    # host clone reaches it directly.
    git_base_url: str = "https://github.com"

    # 151 — bench: the CONTAINER-facing git base handed to the performer as its
    # clone/push remote (WorkspaceInfo.repo_url). Defaults to None → falls back to
    # git_base_url (production: host and container reach the same real GitHub). The
    # real bench sets it to git://host.docker.internal:<port> so a bridged
    # container reaches the host's git daemon while the host still uses 127.0.0.1.
    performer_git_base_url: str | None = None

    # 225: a credential the model refuses to leave empty while github_auth is the named mode.
    # Settings reads this for each field's "required" flag, so the page offers Clear only where
    # clearing would be accepted. Keep it in step with _validate_auth_config.
    AUTH_REQUIRED_CREDENTIALS: ClassVar[dict[str, str]] = {"github_token": "pat"}

    # Auth mode — "pat" (default) or "app"
    github_auth: Literal["pat", "app"] = "pat"
    github_token: SecretStr | None = None

    # GitHub App credentials (required when github_auth == "app")
    github_app_id: int | None = None
    github_private_key_path: Path | None = None
    github_installation_id: int | None = None
    # 142: logins that count as coordinare's own comments, added to the login coordinare
    # resolves from its App or token. Only for unusual setups; empty by default.
    github_self_logins: list[str] = Field(default_factory=list)

    agent_transport: Literal["subprocess", "ssh", "kubernetes"] = "subprocess"
    agent_executable: str = ""
    transport_timeout_seconds: int = Field(default=30, ge=1, le=300)

    agent_host: str = ""
    agent_port: int = 22
    agent_user: str = ""
    agent_key_path: Path = Path("~/.ssh/id_ed25519")
    agent_command: str | None = None
    # Docker image used when agent_transport = "kubernetes" (or future Docker transport)
    performer_image: str = "coordinare-performer:full"

    human_reviewers: list[str]
    trusted_bot_reviewers: list[str] = Field(default_factory=list)  # bot logins whose reviews are actionable

    poll_interval_seconds: int = Field(default=30, ge=0, le=3600)
    webhooks: WebhookConfig = Field(default_factory=WebhookConfig)
    blocked_reminder_hours: int = 24
    startup_deadline_seconds: float = Field(default=600.0, gt=0, le=3600)
    health_check_port: int = 8080
    # Deliberately 0.0.0.0 and NOT loopback, unlike dashboard_host below. The health
    # endpoints are liveness signals meant to be polled by an orchestrator or load
    # balancer (README documents them as such), and a containerised daemon bound to
    # loopback is unreachable from the host. Narrowing this default would be a silent
    # breaking change for a documented deployment. It is configurable so an operator
    # who wants the tighter posture can have it; the exposure (chiefly /metrics) is
    # documented as residual risk in docs/security/threat-model.md. See spec 144
    # research D4 before "fixing" this to match dashboard_host.
    health_check_host: str = "0.0.0.0"
    dashboard_port: int = Field(default=8090)
    dashboard_host: str = "127.0.0.1"
    dashboard_auth_token: SecretStr | None = None
    # Extra hostnames permitted by the dashboard's localhost guard, for an operator
    # who deliberately fronts it with a proxy. Empty by default so the safe posture
    # is what you get by doing nothing; widening it requires naming an exact host,
    # which is a moment to think about it. X-Forwarded-Host is deliberately NOT
    # honoured (attacker-controlled). See spec 144 research D3.
    trusted_dashboard_hosts: list[str] = Field(default_factory=list)
    # Spec 497: OIDC Authorization Code login for remote operators. Presence
    # enables the login flow; a configured token keeps working alongside it.
    # Nested model, so the config API's global section never serializes it
    # (_is_scalar_field skips nested models) and the client secret cannot leak
    # through /api/config responses.
    dashboard_oidc: DashboardOidcConfig | None = None
    # Spec 155 (#202): the config assistant. Off by default and off even when on
    # if no conducting backend exists, because the flag alone would only let an
    # operator enable the feature into a failure. Every existing deployment has a
    # conducting backend, so keying it on that alone would switch the feature on
    # for all of them without anyone choosing it.
    config_assistant_enabled: bool = False
    # Spec 146 (#200): Kubernetes transport. Namespace-scoped by design — the
    # daemon never needs cluster-wide permissions.
    kubernetes_namespace: str = "default"
    # Stable deployment identity for destructive orphan sweeps. Without one,
    # shared-namespace ownership cannot be established and cleanup is skipped.
    kubernetes_owner: str | None = Field(
        default=None, min_length=1, max_length=63,
        pattern=r"^[a-zA-Z0-9]([a-zA-Z0-9_.-]*[a-zA-Z0-9])?$",
    )
    # Optional on purpose: a cluster with no default StorageClass must still run
    # performers, with a cold cache, rather than failing to schedule them. That
    # describes most minikube and microk8s installs.
    kubernetes_cache_claim: str | None = None
    kubernetes_image_pull_secrets: list[str] = Field(default_factory=list)
    # 265: daemon-owned verifier image. Reviewed cache consumers must use this image too.
    kubernetes_verifier_platform: str | None = Field(default=None, pattern=r"^linux/(x86_64|aarch64)$")
    kubernetes_verifier_image: str | None = Field(
        default=None, pattern=r"^[A-Za-z0-9][A-Za-z0-9._/:@-]*$",
    )
    # #526 — performer image digest pinning (opt-in; default-off keeps dispatch
    # behavior byte-identical to a pre-#526 build).
    performer_digest_pin: PerformerDigestPinConfig = Field(
        default_factory=PerformerDigestPinConfig,
    )
    output_mode: str = Field(default="human", pattern="^(human|structured)$")
    log_level: str = Field(default="info", pattern="^(debug|info|warning|error)$")
    heartbeat_interval_seconds: int = Field(default=30, ge=5, le=300)
    max_cycles: int | None = Field(default=None, ge=1)
    # The default is RELATIVE, so it resolves against the directory the daemon is launched from.
    # Whether a performer mount under $HOME refuses at load therefore depends on that directory.
    # Set an absolute path to make the rule independent of the launch directory (220).
    state_file_path: Path = Field(
        default=Path("./coordinare.state.json"),
        description=(
            "Where the daemon keeps its state JSON. The default is relative to the working "
            "directory the daemon is launched from, so the performer-mount rule (220) depends on "
            "that directory. Use an absolute path to pin it."
        ),
    )
    health_check_timeout_seconds: int = Field(default=2, ge=1, le=30)
    optional_subsystems: list[str] = Field(default_factory=list)
    resilience: ResilienceConfig = Field(default_factory=ResilienceConfig)
    notifications: NotificationsConfig = Field(default_factory=NotificationsConfig)
    advocate: AdvocateConfig = Field(default_factory=AdvocateConfig)
    curator: CuratorConfig = Field(default_factory=CuratorConfig)
    personas: PersonasConfig = Field(default_factory=PersonasConfig)
    performers: PerformersConfig = Field(default_factory=PerformersConfig)
    # 080 — dual-model orchestration catalogs (reference-by-name; see Endpoint/ModelEndpoint/Mode)
    endpoints: list[Endpoint] = Field(default_factory=list)
    model_endpoints: list[ModelEndpoint] = Field(default_factory=list)
    modes: list[Mode] = Field(default_factory=list)
    # 402: outside services that can fill a stage (referenced by performers.<role>.provider)
    stage_providers: dict[str, StageProviderConfig] = Field(
        default_factory=dict,
        description=(
            "Outside services that can fill a stage, chosen per role with "
            "performers.<role>.provider. A provider runs its own harness, so a role it "
            "fills ignores its backend, mode and workflow. Read from the global config only."
        ),
    )
    priority: PriorityConfig = Field(default_factory=PriorityConfig)
    # 050 — Only dispatch cards assigned to this GitHub login. None = no filter.
    assignee_filter: str | None = Field(default=None)
    # 160 — Opt in cards carrying NO assignee. Eligibility is the union of the
    # two opt-ins: ``assignee_filter`` admits cards assigned to a login, this
    # admits cards nobody has claimed, and a card claimed by somebody else is in
    # neither. Set on its own it is a complete policy ("unassigned only"), which
    # is what a deployment authenticating as a GitHub App needs: an App cannot be
    # assigned to an issue, so it has no login to name. Per-symphony via
    # ``overrides``.
    include_unassigned: bool = False
    # 051 — Git commit identity and subprocess env pass-through
    bot_identity: BotIdentityConfig = Field(default_factory=BotIdentityConfig)
    env_passthrough: list[str] = Field(default_factory=list)
    stuck_alerts: StuckAlertConfig = Field(default_factory=StuckAlertConfig)
    # 553 — Orphaned PR reconciliation (opt-in; default-off; see specs/553-...).
    orphan_pr: OrphanPrConfig = Field(default_factory=OrphanPrConfig)
    # 89 — delete defunct head branches after the conductor closes their PR
    # (merge path and 553 orphan path). Opt-in; default-off means
    # byte-identical behavior to a pre-89 build. Per-symphony via ``overrides``.
    delete_defunct_branches: bool = False
    # 555 — Implementer-side rebase (default-on; see specs/555-...).
    implementer_rebase: ImplementerRebaseConfig = Field(default_factory=ImplementerRebaseConfig)
    health_check: HealthCheckConfig = Field(default_factory=HealthCheckConfig)
    requirement_change_policy: RequirementChangePolicy = "warn"  # 030: ignore | warn | re-dispatch
    cost_tracking: CostTrackingConfig = Field(default_factory=CostTrackingConfig)

    # 035: Multi-Card Parallelism. 171: the budget counts cards, not containers. The
    # description names what runs outside it (specs/171-side-run-budget/spec.md).
    max_concurrent_cards: int = Field(
        default=1, ge=1, le=20,
        description=(
            "How many work items may hold a pipeline slot at once. A work item holds its slot while it "
            "has work under way. Its documenter side run shares that slot, or takes a free one when the "
            "work item is parked on review. A side run waits while no slot is free, and also while its own "
            "work item's performer is live; it starts once that has finished. A waiting side run is shown "
            "on the work item. Env bootstrap, the advocate and curator intake, and wiki-init run outside "
            "this budget: each is a container with no work item, gated by an in-flight marker, so at "
            "most one run of "
            "each kind is in flight per symphony, per daemon process (a restart clears the marker). "
            "Architect and assessor intake run inside it, as lifecycle stages."
        ),
    )
    # 179: a card waiting on PR review holds no pipeline slot, so the next card
    # can start. This caps how many cards may wait in review at once; when it is
    # reached no new card is admitted until a review lands. null removes the cap.
    max_cards_in_review: int | None = Field(
        default=3, ge=1, le=50,
        description="How many work items may wait on PR review at once before new work items stop being started.",
    )
    # 186: a card may hold its slot in monitoring_pr while waiting on CI checks or
    # on the daemon, but only this long. After that it is treated as waiting on a
    # human: it releases the slot and counts toward max_cards_in_review.
    review_slot_hold_seconds: int = Field(
        default=900, ge=60,
        description="How long a work item may hold its slot while waiting on checks or the daemon before it is treated as waiting on a human.",
    )

    # 073 (drive-by) — Hold all regular card dispatch while env_bootstrap is
    # in-flight.  When ``False`` (default), only the on-disk ``activate.sh``
    # gate applies; consumers can dispatch as soon as bootstrap writes the
    # file, which may overlap with bootstrap container teardown.  When
    # ``True``, consumers hold until ``EnvCacheState.bootstrap_in_flight``
    # clears, guaranteeing zero overlap with the bootstrap container --
    # required when bootstrap and consumer performers share a single LLM
    # backend (e.g. one ollama server) that can't tolerate concurrent calls.
    serialize_env_bootstrap: bool = False

    # 076 (live QA #150) — hard wall-clock ceiling on a single env_bootstrap
    # container.  The bootstrap poll loop declares failure AND reaps the
    # container once this elapses, so a slow or hung bootstrap can't gate the
    # whole symphony (the legacy ceiling was a hardcoded ~2 h).  A failed
    # bootstrap leaves the cache un-ready, so the next dispatch cycle simply
    # re-dispatches it (automatic retry).  Set to 0 to restore the legacy
    # ~2 h behaviour (no early reap).  Tune up for slow single-tenant
    # backends whose first-run install legitimately exceeds the default.
    bootstrap_max_seconds: int = Field(default=3600, ge=0, le=8 * 3600)

    # Bootstrap silence outside a tool call is bounded separately from installs.
    # Open tools get a 45 minute ceiling; the job wall clock still applies.
    # Set idle timeout to 0 to disable the silence limit.
    bootstrap_idle_timeout_seconds: int = Field(default=1800, ge=0, le=7200)

    # 045 — Maximum number of reviewer/security/qa → implementer feedback
    # cycles before blocking the card for human intervention.  Each
    # ``changes_requested`` / ``security_failed`` / ``qa_failed`` that routes
    # back to the implementer counts as one cycle.  Replaces the per-
    # Performance REVIEWER_MAX_CYCLES etc. which reset on every dispatch
    # and never actually bounded anything.  Set to 0 to disable the bound
    # (not recommended — a flaky reviewer can loop until token budget is
    # exhausted).
    max_feedback_cycles: int = Field(default=5, ge=0, le=50)

    # 062 — Coordinare's internal-brain config (backend / model / max_tokens / temperature).
    # Drives the card-assessor node and any ad-hoc reasoning calls.  Distinct from the
    # ``assessor`` performer (which executes a separate, heavier code-review role).
    conducting: ConductingConfig = Field(default_factory=ConductingConfig)

    # 011 — Agent Workspace Management
    # COORDINARE_WORKSPACE_ROOT: optional path to a persistent directory (e.g. a PVC
    # mount) under which all workspace containers are created. When unset, falls back
    # to the system temporary directory (tempfile.gettempdir()).
    workspace_root: Path | None = Field(default=None)

    # 068: Optional host directory for per-job performer artifacts.
    # When set, every ephemeral performer container is started with this
    # path bind-mounted read-write at ``/var/log/performer`` and
    # ``PERFORMER_LOG_DIR`` exported into its env. Backends that honour
    # ``PERFORMER_LOG_DIR`` (e.g. Hermes) write per-job prompt / stdout /
    # stderr artifacts here. The daemon writes nothing into this directory
    # (spec 208): the run's output is kept under the state directory (132).
    performer_log_dir: Path | None = Field(default=None)

    # 129: Full per-run transcripts. Opt-out via ``transcripts.enabled: false``.
    transcripts: TranscriptsConfig = Field(default_factory=TranscriptsConfig)
    event_store: EventStoreConfig = Field(default_factory=EventStoreConfig)
    observability: ObservabilityConfig = Field(default_factory=ObservabilityConfig)
    # 132: Full per-run logs, kept after the container is removed. Opt-out via ``run_logs.enabled``.
    run_logs: RunLogsConfig = Field(default_factory=RunLogsConfig)

    # 052 — Stale Branch Cleanup
    stale_branch_cleanup: bool = True
    # #105: default is suffix. The daemon steps around a colliding branch; it
    # deletes one only when an operator explicitly sets "delete".
    branch_collision_strategy: BranchCollisionStrategy = BranchCollisionStrategy.suffix

    # 053 — PR churn guard
    # Maximum number of CLOSED (unmerged) PRs linked to a card's issue before
    # coordinare blocks fresh implementer dispatches. 0 disables this guard.
    max_closed_pr_attempts_per_issue: int = Field(default=0, ge=0, le=100)

    # 056 — Containerized performer registrations.
    # Each entry registers an ephemeral or persistent performer endpoint;
    # subprocess-mode entries coexist for backwards compatibility but carry
    # only id + roles (no image/endpoint/auth_token).
    performer_endpoints: list[PerformerEndpointConfig] = Field(default_factory=list)

    # 060 — Performer environment caching.
    # Root directory under which per-symphony env-cache subdirectories are created.
    # Expanded to an absolute path at load time.
    # Lives here on ProjectConfiguration (the global-defaults layer) rather than in a
    # separate GlobalConfig model because per-symphony configs already overlay this via
    # effective_config() — there is no architectural need for another indirection.
    env_cache_root: Path = Path("~/.coordinare/env-caches/")

    # 088 (FR-009): bootstrap circuit breaker — consecutive failed bootstrap
    # attempts allowed per spec SHA before the breaker trips
    # (bootstrap_exhausted) and dispatch stops until the spec changes.
    env_bootstrap_max_attempts: int = Field(default=3, ge=1, le=20)

    # 063 — LLM-driven service inference for env-cache bootstrap.
    env_cache: EnvCacheConfig = Field(default_factory=lambda: EnvCacheConfig())

    @model_validator(mode="after")
    def _validate_kubernetes_verifier_image(self) -> ProjectConfiguration:
        if self.agent_transport == "kubernetes" and self.kubernetes_verifier_image is None:
            if re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._/:@-]*", self.performer_image) is None:
                message = "kubernetes_verifier_image is required when performer_image is not a valid daemon image"
                raise ValueError(message)
            self.kubernetes_verifier_image = self.performer_image
        return self

    @field_validator("env_cache_root", mode="after")
    @classmethod
    def _expand_env_cache_root(cls, v: Path) -> Path:
        return v.expanduser()

    @model_validator(mode="after")
    def _validate_performer_endpoints(self) -> ProjectConfiguration:
        ids = [cfg.id for cfg in self.performer_endpoints]
        dup_ids = {i for i, n in Counter(ids).items() if n > 1}
        if dup_ids:
            raise ValueError(
                f"performer_endpoints contains duplicate id(s): {sorted(dup_ids)}",
            )
        dup_endpoints = detect_duplicate_endpoints(self.performer_endpoints)
        if dup_endpoints:
            raise ValueError(
                f"performer_endpoints contains duplicate endpoint URL(s): {dup_endpoints}",
            )
        return self

    def _performer_mount_entries(self) -> list[tuple[str, Path]]:
        """Every host path a performer container can see, with the config key that names it."""
        mounts: list[tuple[str, Path]] = []
        if self.performer_log_dir is not None:
            mounts.append(("performer_log_dir", self.performer_log_dir))
        for endpoint in self.performer_endpoints:
            for index, volume in enumerate(endpoint.volumes):
                if volume.host_path is None:
                    continue
                label = f"performer_endpoints[{endpoint.id}].volumes[{index}].host_path"
                mounts.append((label, volume.host_path))
        return mounts

    @model_validator(mode="after")
    def _validate_daemon_paths_outside_mounts(self) -> ProjectConfiguration:
        """220: the state directory and the workspace root stay out of every performer mount.

        The state store loads and saves by path, so a performer inside the state directory can
        plant a link at the state file or at a temporary name. Clones under ``workspace_root`` are
        reached by path-based git and ``rmtree``, so a performer that can reach that directory can
        redirect them. Both are refused at load with the 219 rule (resolved paths, case folded
        where the filesystem folds case, NFC before any fold, ``~`` expanded). Without an explicit
        ``workspace_root`` the clones go under the system temp directory, which is checked too.
        """
        state_file = self.state_file_path.expanduser()
        state_dir = state_file.parent
        workspace = (
            self.workspace_root.expanduser()
            if self.workspace_root is not None
            else Path(tempfile.gettempdir())
        )
        for label, raw in self._performer_mount_entries():
            mount = raw.expanduser()
            # The state file itself: a volume that is the file, or a link whose target lies in a
            # volume, lets a performer write the state JSON. The directory check alone misses both.
            # _within resolves each side, so a link is compared by its target.
            if _within(state_file, mount) or _within(mount, state_file):
                msg = (
                    f"state_file_path {state_file.resolve()} overlaps {label} {mount.resolve()}: "
                    "a performer that can see that file can rewrite the daemon's state. Move "
                    "state_file_path outside every performer mount."
                )
                raise ValueError(msg)
            if _within(state_dir, mount):
                msg = (
                    f"state_file_path {state_dir.resolve()} is inside {label} {mount.resolve()}: "
                    "a performer that can see that path can plant a link at the state file. "
                    "Move state_file_path outside every performer mount."
                )
                raise ValueError(msg)
            if _within(workspace, mount):
                msg = (
                    f"workspace_root {workspace.resolve()} is inside {label} {mount.resolve()}: "
                    "a performer that can see that path can redirect the daemon's clones. Move "
                    "workspace_root (or the temp directory it defaults to) outside every "
                    "performer mount."
                )
                raise ValueError(msg)
        return self

    @model_validator(mode="after")
    def _validate_env_cache_root_disjoint(self) -> ProjectConfiguration:
        """219: the env-cache root may not overlap any host path a performer can see.

        A performer that can see the root (or a directory that contains it) can replace the root
        itself. This rejects, at load, a root that is inside, equal to, or containing the
        performer log dir or any endpoint volume. Compared on resolved paths, so a symlinked
        spelling cannot slip past. Operators move the root outside the performer mounts.
        """
        root = self.env_cache_root.expanduser()
        for label, raw in self._performer_mount_entries():
            mount = raw.expanduser()
            # _within compares case-insensitively where the filesystem folds case, so a root
            # spelled "WS/caches" is refused when the volume is "ws" (same directory there).
            if _within(root, mount) or _within(mount, root):
                msg = (
                    f"env_cache_root {root.resolve()} overlaps {label} {mount.resolve()}: a "
                    "performer that can see that path can rewrite the env-cache root. Move "
                    "env_cache_root outside every performer mount."
                )
                raise ValueError(msg)
        return self

    @model_validator(mode="after")
    def _validate_orchestration_catalogs(self) -> ProjectConfiguration:
        """080: validate endpoints/model_endpoints/modes references + unique names.

        No-op when all three catalogs are empty (backwards compatible). Enforces
        unique names within each catalog and that every reference resolves
        (model_endpoint.endpoint -> endpoints; mode.{tool,thinking,classifier}
        -> model_endpoints). The performer.mode -> modes check is added when the
        performer config grows a `mode` field.
        """
        def _dups(names: list[str]) -> list[str]:
            return sorted({n for n, c in Counter(names).items() if c > 1})

        for label, items in (
            ("endpoints", self.endpoints),
            ("model_endpoints", self.model_endpoints),
            ("modes", self.modes),
        ):
            dups = _dups([i.name for i in items])
            if dups:
                raise ValueError(f"{label} contains duplicate name(s): {dups}")

        endpoint_names = {e.name for e in self.endpoints}
        model_endpoint_names = {m.name for m in self.model_endpoints}

        for me in self.model_endpoints:
            if me.endpoint not in endpoint_names:
                raise ValueError(
                    f"model_endpoint '{me.name}' references unknown endpoint '{me.endpoint}'",
                )

        for me in self.model_endpoints:
            endpoint = self.resolve_endpoint(me.endpoint)
            if me.reasoning_policy and endpoint is not None and endpoint.is_native:
                raise ValueError(f"reasoning_policy for '{me.name}' requires a self-hosted endpoint")

        for mode in self.modes:
            for field in ("tool", "thinking", "classifier"):
                ref = getattr(mode, field)
                if ref is not None and ref not in model_endpoint_names:
                    raise ValueError(
                        f"mode '{mode.name}' {field} references unknown model_endpoint '{ref}'",
                    )

        # performer.mode -> modes[] (FR-004/FR-005). Runs regardless of catalog
        # contents so a stray mode reference is caught even with empty catalogs.
        mode_names = {m.name for m in self.modes}
        for role_name in (
            "default", "advocate", "curator", "assessor", "architect", "implementer",
            "reviewer", "security", "qa", "tech_writer", "closer", "env_bootstrap",
        ):
            role = getattr(self.performers, role_name, None)
            if role is not None and role.mode is not None and role.mode not in mode_names:
                raise ValueError(
                    f"performers.{role_name} references unknown mode '{role.mode}'",
                )
        return self

    @model_validator(mode="after")
    def _validate_stage_providers(self) -> ProjectConfiguration:
        """402: every role's provider exists, fits the role, and is never a human reviewer."""
        roles = {
            role: resolved.provider
            for role in ROLE_TO_STAGE
            if (resolved := self.performers.resolved_role(role)) is not None and resolved.provider
        }
        errors = provider_role_errors(self.stage_providers, roles, self.human_reviewers)
        if errors:
            raise ValueError("; ".join(errors))
        return self

    @model_validator(mode="after")
    def _validate_security_model_not_denylisted(self) -> ProjectConfiguration:
        """083 US3: reject a `security` role bound to a weak-judge model (fail-closed).

        Scope is the `security` role ONLY — it is the authoritative review lever,
        so its model must not come from the known weak-judge denylist. Resolves
        through the role's mode → tool leg → model_endpoint.model (reuse of the
        dispatch resolver), strips any provider prefix, and raises at load on a
        denylist hit. Logs nothing (no `auth_env` values, FR-011)."""
        dispatch = self.resolve_performer_dispatch_model("security")
        model = dispatch.get("model")
        if not model:
            return self
        bare = model.rsplit("/", 1)[-1]
        if bare in _SECURITY_MODEL_DENYLIST:
            raise ValueError(
                f"performers.security model '{model}' is on the weak-judge denylist "
                f"and may not gate security review (spec 083); choose a capable model",
            )
        return self

    def resolve_endpoint(self, name: str) -> Endpoint | None:
        """080: return the Endpoint by name, or None."""
        return next((e for e in self.endpoints if e.name == name), None)

    def resolve_model_endpoint(self, name: str) -> ModelEndpoint | None:
        """080: return the ModelEndpoint by name, or None."""
        return next((m for m in self.model_endpoints if m.name == name), None)

    def resolve_mode(self, name: str) -> Mode | None:
        """080: return the Mode by name, or None."""
        return next((m for m in self.modes if m.name == name), None)

    def resolve_performer_dispatch_model(self, role_name: str) -> dict[str, str]:
        """080: resolve a role's mode → model/endpoint into dispatch card_context.

        Returns the subset of {model, endpoint_kind, base_url, api_key_env,
        auth_token_env} that applies (empty when the role has no mode). Self-hosted endpoints map to
        bearer auth (auth_token_env) + a base_url override; native endpoints map
        to api_key_env with no override. Uses the mode's ``tool`` leg as the
        primary model — correct for ``single`` and the executor leg for the
        multi-model strategies (whose planner orchestration is layered on in 080
        US2 via the dispatch ``orchestration`` block).
        """
        role = self.performers.resolved_role(role_name)
        if role is None or role.mode is None:
            return {}
        mode = self.resolve_mode(role.mode)
        if mode is None:
            return {}
        me = self.resolve_model_endpoint(mode.tool)
        if me is None:
            return {}
        out: dict[str, str] = {"model": me.model}
        if me.reasoning_policy is not None:
            out["reasoning_policy"] = me.reasoning_policy
        ep = self.resolve_endpoint(me.endpoint)
        if ep is None:
            return out
        # 360: a harness with more than one provider rail (nare) picks it from
        # the endpoint kind; the auth fields alone cannot tell anthropic from openai.
        out["endpoint_kind"] = ep.kind
        if ep.is_native:
            if ep.auth_env:
                out["api_key_env"] = ep.auth_env
        else:
            if ep.base_url:
                out["base_url"] = ep.base_url
            if ep.auth_env:
                out["auth_token_env"] = ep.auth_env
        return out

    def _upstream_ref(self, model_endpoint_name: str | None) -> dict[str, Any] | None:
        """080: resolve a model_endpoint name into a proxy UpstreamRef dict.

        ``wire_format`` follows the endpoint kind (anthropic → anthropic; openai/
        litellm/ollama/vllm → openai-compatible); ``auth_style`` is x-api-key for
        native anthropic, bearer otherwise. ``auth_env`` is the env-var NAME (the
        token itself rides the existing secrets path), never the secret value.
        """
        if model_endpoint_name is None:
            return None
        me = self.resolve_model_endpoint(model_endpoint_name)
        if me is None:
            return None
        ep = self.resolve_endpoint(me.endpoint)
        kind = ep.kind if ep else "openai"
        return {
            "name": me.name,
            "model": me.model,
            "wire_format": "anthropic" if kind == "anthropic" else "openai",
            "base_url": ep.base_url if ep else None,
            "auth_env": ep.auth_env if ep else None,
            "auth_style": "x-api-key" if kind == "anthropic" else "bearer",
            **({"reasoning_policy": me.reasoning_policy} if me.reasoning_policy else {}),
        }

    def resolve_performer_orchestration(self, role_name: str) -> dict[str, Any] | None:
        """080: resolve a role's mode into the dispatch ``orchestration`` block.

        Returns None for ``single`` (no proxy) or an unmoded role. Otherwise a
        dict the performer hands to ``DualModelProxy.build_strategy``: strategy +
        resolved tool/thinking(/classifier) UpstreamRefs + strategy params.
        """
        role = self.performers.resolved_role(role_name)
        if role is None or role.mode is None:
            return None
        mode = self.resolve_mode(role.mode)
        if mode is None:
            return None
        if mode.strategy == "single":
            tool = self._upstream_ref(mode.tool)
            if tool and tool.get("reasoning_policy"):
                return {"strategy": "single", "tool": tool}
            return None
        out: dict[str, Any] = {
            "strategy": mode.strategy,
            "tool": self._upstream_ref(mode.tool),
            "thinking": self._upstream_ref(mode.thinking),
            "expose_plan_as": mode.expose_plan_as,
            "on_think_error": mode.on_think_error,
        }
        if mode.strategy == "conditional":
            out["classifier"] = self._upstream_ref(mode.classifier)
            out["threshold"] = mode.threshold
        if mode.strategy == "think_once":
            out["invalidate_after_turns"] = mode.invalidate_after_turns
            out["invalidate_on_error"] = mode.invalidate_on_error
            out["error_pattern"] = mode.error_pattern
        return out

    @classmethod
    def settings_customise_sources(
        cls,
        settings_cls: type[BaseSettings],
        init_settings: PydanticBaseSettingsSource,
        env_settings: PydanticBaseSettingsSource,
        dotenv_settings: PydanticBaseSettingsSource,
        file_secret_settings: PydanticBaseSettingsSource,
    ) -> tuple[PydanticBaseSettingsSource, ...]:
        # Explicitly give environment variables higher priority than YAML/init values.
        return env_settings, init_settings, dotenv_settings, file_secret_settings

    @classmethod
    def from_yaml(cls, path: Path | str) -> ProjectConfiguration:
        import os

        from coordinare.start_checks import validate_expanded_secrets

        config_path = Path(path)
        raw: dict[str, Any] = {}
        if config_path.exists():
            try:
                load_config_environment(config_path)
            except ValueError as exc:
                message = f"Failed to read config file {config_path}: {exc}"
                raise OSError(message) from exc
            loaded = yaml.safe_load(expand_config_text(config_path.read_text()))
            validate_expanded_secrets(loaded)
            if isinstance(loaded, dict):
                raw = loaded
        # 062 — assessment_backend was replaced by the structured ``conducting`` block.
        # pydantic's extra="ignore" would silently drop the old flat key, leaving the
        # deployment on defaults; fail loudly with a migration hint instead.  Check
        # both YAML and the env-var leg (COORDINARE_ASSESSMENT_BACKEND) since either
        # path silently no-ops without this guard.
        legacy_env = os.environ.get("COORDINARE_ASSESSMENT_BACKEND")
        if "assessment_backend" in raw or legacy_env:
            old = raw.get("assessment_backend", legacy_env)
            source = "config.yaml" if "assessment_backend" in raw else "COORDINARE_ASSESSMENT_BACKEND env var"
            raise ValueError(
                f"{source} uses the legacy 'assessment_backend' key, which was replaced "
                "in spec 062 by the structured 'conducting:' block. Migrate to:\n"
                "  conducting:\n"
                f"    backend: {old!r}\n"
                "    model: <model-id>\n"
                "    max_tokens: 4096\n"
                "    temperature: 0.0\n"
                "See config.example.yaml for the full schema.",
            )
        return cls(**raw)

    @model_validator(mode="after")
    def _validate_retry_backoff_caps(self) -> ProjectConfiguration:
        if self.poll_interval_seconds == 0:
            return self
        poll = float(self.poll_interval_seconds)
        retry_fields = (
            "github_retry", "slack_retry", "smtp_retry",
            "anthropic_retry", "agent_retry",
        )
        for name in retry_fields:
            cfg = getattr(self.resilience, name)
            if cfg.wait_max_seconds > poll:
                msg = (
                    f"resilience.{name}.wait_max_seconds ({cfg.wait_max_seconds}) "
                    f"exceeds poll_interval_seconds ({poll})"
                )
                raise ValueError(msg)
        return self

    @model_validator(mode="after")
    def _validate_auth_config(self) -> ProjectConfiguration:
        if self.github_auth == "pat":
            if not self.github_token or not self.github_token.get_secret_value().strip():
                msg = "github.auth=pat requires github.token to be set"
                raise ValueError(msg)
            token = self.github_token.get_secret_value().strip()
            if token.startswith("${") and token.endswith("}"):
                name = token[2:-1]
                msg = (
                    f"github_token still holds ${{{name}}}, an unresolved placeholder: "
                    f"the environment variable {name} is not set. "
                    f"Set {name} in the daemon's environment, or write the token in config.yaml."
                )
                raise ValueError(msg)
        elif self.github_auth == "app":
            missing = []
            if self.github_app_id is None:
                missing.append("github_app_id")
            if self.github_private_key_path is None:
                missing.append("github_private_key_path")
            if self.github_installation_id is None:
                missing.append("github_installation_id")
            if missing:
                msg = (
                    "github.auth=app requires github_app_id, github_private_key_path, "
                    f"and github_installation_id (missing: {', '.join(missing)})"
                )
                raise ValueError(msg)
        return self

    @model_validator(mode="after")
    def _validate_webhook_config(self) -> ProjectConfiguration:
        if self.webhooks.enabled and (not self.webhooks.secret or not self.webhooks.secret.get_secret_value().strip()):
            msg = "webhooks.secret is required when webhooks.enabled=true"
            raise ValueError(msg)
        return self

    @field_validator("git_base_url", "performer_git_base_url", mode="before")
    @classmethod
    def _normalize_git_base_url(cls, v: Any) -> str | None:
        # 151: git host for clone/push. https:// (production) or git:// (bench
        # loopback daemon) only. The scheme is enforced HERE, not downstream: the
        # performer's repo_url validator covers the container-facing clone, but
        # WorkspaceManager builds the host-side clone URL straight from this value
        # and hands it to `git clone`, so file://ssh:// would otherwise reach the
        # host unvalidated.
        if v is None:
            return None
        url = str(v).strip()
        if any(ch.isspace() for ch in url):
            msg = "git_base_url must not contain whitespace"
            raise ValueError(msg)
        url = url.rstrip("/")
        scheme = urlparse(url).scheme
        if scheme not in {"https", "git"}:
            msg = f"git_base_url must use https:// or git://, got: {url!r}"
            raise ValueError(msg)
        return url

    @field_validator("github_api_url", "github_graphql_url", mode="before")
    @classmethod
    def _validate_github_urls(cls, v: Any) -> str:
        url = str(v).strip()
        if any(ch.isspace() for ch in url):
            msg = "GitHub URL must not contain whitespace"
            raise ValueError(msg)
        url = url.rstrip("/")
        parsed = urlparse(url)
        # Redact credentials/query/fragment from error messages
        safe = f"{parsed.scheme}://{parsed.hostname or ''}{parsed.path or ''}"
        if parsed.scheme not in {"http", "https"}:
            msg = f"GitHub URL must use http or https scheme, got {parsed.scheme!r}: {safe}"
            raise ValueError(msg)
        if not parsed.netloc:
            msg = f"GitHub URL must include a host (netloc), got: {safe!r}"
            raise ValueError(msg)
        if parsed.username is not None or parsed.password is not None:
            msg = f"GitHub URL must not include embedded credentials: {safe!r}"
            raise ValueError(msg)
        if parsed.query or parsed.fragment:
            msg = f"GitHub URL must not include query parameters or fragments: {safe!r}"
            raise ValueError(msg)
        # Restrict http to loopback to prevent credential leaks. 151:
        # `host.docker.internal` is included because it is the Docker-only name for
        # the container's host (mapped via `--add-host ...:host-gateway`) — it does
        # not resolve to anything routable off-box, so it is loopback-equivalent
        # from the container's point of view. The board-sim bench needs it: the
        # container-facing github_api_url/github_graphql_url handed to a bridged
        # performer is `http://host.docker.internal:<port>`, and without this the
        # value is one the model itself forbids, so any path that revalidates the
        # config (SymphonyConfig.effective_config re-runs
        # `ProjectConfiguration(**model_dump(exclude_unset=True))`) raises
        # mid-run. The performer applies its own opt-in gate on the same host
        # (ALLOW_HOST_GATEWAY_GITHUB, performer/config.py).
        if parsed.scheme == "http":
            host = parsed.hostname or ""
            if host not in ("localhost", "127.0.0.1", "::1", "host.docker.internal"):
                msg = f"GitHub URL with http scheme is only allowed for localhost, got host={host!r}: {safe}"
                raise ValueError(msg)
        return url

    @field_validator("human_reviewers")
    @classmethod
    def _validate_human_reviewers(cls, value: list[str]) -> list[str]:
        if not value:
            msg = "human_reviewers must contain at least one entry"
            raise ValueError(msg)
        return value


# ---------------------------------------------------------------------------
# 064 — Closer PR-Checks Gate
# ---------------------------------------------------------------------------


class CloserPrChecksConfig(BaseModel):
    """Per-symphony config for the closer PR-checks gate (spec 064)."""

    model_config = ConfigDict(extra="forbid")

    enabled: bool = True
    pending_timeout_seconds: int = Field(default=900, ge=60)
    poll_interval_seconds: int = Field(default=30, ge=5)
    fail_open_on_error: bool = True
    treat_unknown_required_as: Literal["pass", "block"] = "pass"


# ---------------------------------------------------------------------------
# 075 — Implementer CI Gate (nested under PersonaScopeConfig)
# ---------------------------------------------------------------------------


class PersonaCheckMapPerDepth(BaseModel):
    """Per-depth glob patterns selecting required CI checks for a persona (spec 075).

    The ``skim``/``normal``/``full`` fields correspond to the ``Depth`` values
    from ``session.Depth`` and are used when 074 persona-scope tiering is active
    (the runtime scope supplies a depth). The ``any`` field is depth-agnostic:
    it lets the implementer CI gate be scoped **without** enabling 074 tiering
    (077 decoupling) and also serves as a fallback when the depth-specific list
    is empty. An unrecognised depth value falls through to ``any``, then to
    resolver layer 2.
    """

    model_config = ConfigDict(extra="forbid")

    any: list[str] = Field(default_factory=list)
    skim: list[str] = Field(default_factory=list)
    normal: list[str] = Field(default_factory=list)
    full: list[str] = Field(default_factory=list)


class PersonaCheckMapConfig(RootModel[dict[str, PersonaCheckMapPerDepth]]):
    """Mapping persona name -> per-depth check globs (spec 075)."""


class CIGateConfig(BaseModel):
    """Implementer CI gate config nested under PersonaScopeConfig (spec 075)."""

    model_config = ConfigDict(extra="forbid")

    enabled: bool = False
    max_bounces_per_head: int = Field(default=3, ge=1, le=20)
    pending_timeout_seconds: int = Field(default=900, ge=60, le=7200)


class LocalTestGateConfig(BaseModel):
    """Implementer local test gate (spec 089), sibling of CIGateConfig.

    Opt-in pre-filter: when enabled, the implementer runs the detected
    test_command locally before push. Default-off → byte-identical to pre-089
    (SC-005). ``max_fix_attempts`` is coordinare-only (drives the bounded
    self-fix loop); it is never sent to the performer.
    """

    model_config = ConfigDict(extra="forbid")

    enabled: bool = False
    timeout_seconds: int = Field(default=600, ge=60, le=7200)
    # 409: operator overrides, all optional — absent means the performer keeps
    # discovering. command/lint_command pin what the gates run; roots declares
    # the monorepo sub-trees probed when the workspace root matches no
    # convention; test_path_patterns extends the test-file conventions the
    # implementer's scope guard enforces.
    command: str | None = None
    lint_command: str | None = None
    test_path_patterns: list[str] = Field(default_factory=list)
    roots: list[str] = Field(default_factory=list)

    @field_validator("test_path_patterns")
    @classmethod
    def _patterns_are_valid_regexes(cls, patterns: list[str]) -> list[str]:
        """A malformed pattern must fail config validate, not the implementer
        mid-turn: the performer compiles these on every scope check."""
        for pattern in patterns:
            try:
                re.compile(pattern)
            except re.error as exc:
                raise ValueError(
                    f"test_path_patterns entry {pattern!r} is not a valid regex: {exc}",
                ) from exc
        return patterns
    max_fix_attempts: int = Field(default=2, ge=0, le=20)


# ---------------------------------------------------------------------------
# 090 — Baseline Repair Autonomy (three guarded-autonomy layers, all default-off)
# ---------------------------------------------------------------------------


class BaselinePreventionGateConfig(BaseModel):
    """L1 merge-precondition gate (spec 090, US1).

    When enabled, the closer refuses to merge while the base branch's REQUIRED
    checks are red — re-read every cycle, fail-safe (an unreadable base never
    hard-blocks). Default-off → routing/verdicts/merge stay byte-identical to
    the pre-feature baseline (SC-006).
    """

    model_config = ConfigDict(extra="forbid")

    enabled: bool = False


class BaselineClassificationGateConfig(BaseModel):
    """L2 inherited/introduced/flake/unknown classification (spec 090, US2).

    Observe-only when enabled: compares head failures against a merge-base
    baseline using the reason-sensitive failure signature and emits the
    classification, taking no autonomous action. Default-off (SC-006).
    """

    model_config = ConfigDict(extra="forbid")

    enabled: bool = False


class InheritedRepairGateConfig(BaseModel):
    """L3 bounded autonomous repair of inherited stable failures (spec 090, US3).

    When enabled, the implementer may repair INHERITED stable failures on the
    card's existing branch into its open PR, gated by the dual test-integrity
    guard and a per-head attempt budget; never auto-merged. Default-off → the
    repair loop is dormant; ``max_repair_attempts_per_head`` defaults to a
    single attempt (0 = repair disabled even when ``enabled``). (SC-006)
    """

    model_config = ConfigDict(extra="forbid")

    enabled: bool = False
    max_repair_attempts_per_head: int = Field(default=1, ge=0, le=20)


class EnvSignaturePattern(BaseModel):
    """095: one infrastructure/environment failure signature (operator-defined).

    Matched (case-insensitive regex) against a failing check's normalized reason.
    A match labels the failure ENV_BLOCKED — surfaced with ``cause`` + ``action``,
    never autonomously repaired or bounced.
    """

    model_config = ConfigDict(extra="forbid")

    id: str
    regex: str
    cause: str
    action: str


class EnvBlockedGateConfig(BaseModel):
    """095: infrastructure/environment CI-failure classification (ENV_BLOCKED).

    When enabled, a failing required check whose normalized reason matches a
    built-in or operator-supplied infra pattern is held (not repaired, not
    re-dispatched) and surfaced to the operator. ``patterns`` are matched in
    addition to the shipped built-ins (artifact-storage quota / runner-offline /
    billing-limit). Default-off → behavior identical to the pre-feature baseline.
    """

    model_config = ConfigDict(extra="forbid")

    enabled: bool = False
    patterns: list[EnvSignaturePattern] = Field(default_factory=list)


# ---------------------------------------------------------------------------
# 074 — Persona Scope Tiering
# ---------------------------------------------------------------------------


class PersonaScopeConfig(BaseModel):
    """Symphony-level config for persona scope tiering (spec 074).

    Opt-in: feature is dormant unless `enabled=True` AND `path_classes` is non-empty.
    Coordinare ships no path-class defaults — projects own their taxonomy (FR-004).
    """

    model_config = ConfigDict(extra="forbid")

    enabled: bool = False
    path_classes: dict[str, list[str]] = Field(default_factory=dict)
    forced_full_on_path_classes: dict[str, list[str]] = Field(default_factory=dict)
    classifier_latency_budget_seconds: float = Field(default=30.0, ge=1.0, le=600.0)
    classifier_failure_warning_cooldown_seconds: float = Field(default=600.0, ge=0.0)

    # 075 — Implementer CI gate (opt-in; default-off, see contracts/config-schema.md).
    persona_check_map: PersonaCheckMapConfig | None = None
    ci_gate: CIGateConfig = Field(default_factory=CIGateConfig)

    # 089 — Implementer local test gate (opt-in; default-off, see
    # contracts/local_test_gate_config.md).
    local_test_gate: LocalTestGateConfig = Field(default_factory=LocalTestGateConfig)

    # 090 — Baseline repair autonomy (three layers, all opt-in / default-off; see
    # specs/090-baseline-repair-autonomy/data-model.md §10, SC-006).
    baseline_prevention_gate: BaselinePreventionGateConfig = Field(
        default_factory=BaselinePreventionGateConfig,
    )
    baseline_classification_gate: BaselineClassificationGateConfig = Field(
        default_factory=BaselineClassificationGateConfig,
    )
    inherited_repair_gate: InheritedRepairGateConfig = Field(
        default_factory=InheritedRepairGateConfig,
    )
    # 095 — Infrastructure/environment CI-failure classification (ENV_BLOCKED;
    # opt-in / default-off). See specs/095-env-blocked-ci/.
    env_blocked_gate: EnvBlockedGateConfig = Field(
        default_factory=EnvBlockedGateConfig,
    )

    @field_validator("path_classes")
    @classmethod
    def _validate_path_classes(cls, v: dict[str, list[str]]) -> dict[str, list[str]]:
        cleaned: dict[str, list[str]] = {}
        for name, globs in v.items():
            stripped_name = name.strip()
            if not stripped_name:
                msg = "path_classes contains an empty class name"
                raise ValueError(msg)
            if not globs:
                msg = f"path_classes[{stripped_name!r}] has an empty glob list"
                raise ValueError(msg)
            cleaned_globs: list[str] = []
            for g in globs:
                if not isinstance(g, str):
                    msg = f"path_classes[{stripped_name!r}] glob must be a string, got {type(g).__name__}"
                    raise ValueError(msg)
                stripped_glob = g.strip()
                if not stripped_glob:
                    msg = f"path_classes[{stripped_name!r}] contains an empty/whitespace glob"
                    raise ValueError(msg)
                cleaned_globs.append(stripped_glob)
            cleaned[stripped_name] = cleaned_globs
        return cleaned

    @model_validator(mode="after")
    def _classes_in_forced_full_must_exist(self) -> PersonaScopeConfig:
        defined = set(self.path_classes.keys())
        for persona, classes in self.forced_full_on_path_classes.items():
            unknown = set(classes) - defined
            if unknown:
                msg = (
                    f"forced_full_on_path_classes[{persona!r}] references undefined "
                    f"classes: {sorted(unknown)}"
                )
                raise ValueError(msg)
        return self


# ---------------------------------------------------------------------------
# 092 — Symphony test-environment injection
# ---------------------------------------------------------------------------


class TestEnvConfig(BaseModel):
    """Symphony test-environment file (spec 092).

    Names a dotenv-style file whose ``KEY=VALUE`` pairs coordinare injects into
    every container that runs project code (the start-phase validation dry-run,
    the env-cache QA runtime, and code-running performers). Exactly one source
    must be supplied:

    - ``repo_path``: resolved INSIDE the cloned symphony repo (containment-checked).
    - ``host_path``: an absolute host path, read directly.

    The file carries genuine test credentials; loaded values are treated as
    secret-like (routed through the redacted secrets channel — never logged or
    persisted as literals). See contracts/test_env_config.md.
    """

    model_config = ConfigDict(extra="forbid")

    # Not a pytest test class despite the ``Test`` prefix (silences collection warning).
    __test__ = False

    repo_path: str | None = None
    host_path: str | None = None

    @model_validator(mode="after")
    def _exactly_one_source(self) -> TestEnvConfig:
        if self.repo_path is not None and self.host_path is not None:
            msg = "test_env: set exactly one of repo_path / host_path, not both"
            raise ValueError(msg)
        if self.repo_path is None and self.host_path is None:
            msg = "empty test_env block; set repo_path or host_path, or omit it"
            raise ValueError(msg)
        if self.repo_path is not None:
            rp = self.repo_path
            if PurePosixPath(rp).is_absolute() or Path(rp).is_absolute():
                msg = f"test_env.repo_path must be repo-relative, got absolute: {rp!r}"
                raise ValueError(msg)
            if ".." in PurePosixPath(rp).parts:
                msg = f"test_env.repo_path escapes the clone (contains '..'): {rp!r}"
                raise ValueError(msg)
        return self


# ---------------------------------------------------------------------------
# 425 — Observer core (per-symphony lightweight judge)
# ---------------------------------------------------------------------------


def _retune_bound_not_int(value: Any) -> bool:
    """True unless the value is a genuine int (bools excluded, they subclass int)."""
    return isinstance(value, bool) or not isinstance(value, int)


#: The performer contract's max_tool_calls domain (agent/performer Score model):
#: a bound outside it would turn a clamped retune into a dispatch failure.
PERFORMER_MAX_TOOL_CALLS_MIN = 1
PERFORMER_MAX_TOOL_CALLS_MAX = 500


class ObserverConfig(BaseModel):
    """Configuration for the observer: a lightweight judge woken when mechanical
    triggers fire during monitoring.

    Triggers are wake conditions, not judges — they bias toward waking, never
    against. The verdict vocabulary is fixed (continue | correction | kill |
    retune | escalate); 425 ships the schema, the call, and the continue path
    only. ``model_endpoint`` is a name in the global ``model_endpoints`` catalog
    (080 resolution chain), so the judge runs on a cheap model while the
    performers keep their own.

    Enabling this also folds the stall watchdog's expired floor (430) into the
    observer: a stalled turn is judged once by this observer instead of by the
    retired standalone convergence ask, and the floor blocks untouched when
    this is disabled. The ``triggers`` subset gates the trigger-driven wake
    only — the stall fold is gated by ``enabled`` alone.
    """

    model_config = ConfigDict(extra="forbid")

    enabled: bool = False
    model_endpoint: str | None = None  # name in the 080 model_endpoints catalog
    # None = the full trigger vocabulary. A subset gates which wakes are armed.
    triggers: list[str] | None = None
    quiet_window_seconds: float = Field(default=300.0, ge=0.0)  # 0 disables the trigger
    repetition_signature_threshold: int = Field(default=3, ge=1, le=100)
    token_burn_min_tokens: int = Field(default=200_000, ge=0)
    # Bounds for a future retune action (426+); carried in the prompt evidence.
    retune_bounds: dict[str, Any] | None = None

    @field_validator("retune_bounds")
    @classmethod
    def _validate_retune_bounds(cls, v: dict[str, Any] | None) -> dict[str, Any] | None:
        """428: the retunable knobs and their floor/ceiling, loud at load.

        A malformed bound is a config error, not a runtime surprise: retune
        never touches a knob the operator did not explicitly declare.
        """
        if v is None:
            return None
        unknown = set(v) - RETUNE_KNOBS
        if unknown:
            msg = (
                f"unknown retunable knobs: {sorted(unknown)}; "
                f"retunable vocabulary is {sorted(RETUNE_KNOBS)}"
            )
            raise ValueError(msg)
        for knob, bound in v.items():
            if not isinstance(bound, dict) or "floor" not in bound or "ceiling" not in bound:
                msg = f"retune_bounds['{knob}'] must declare floor and ceiling"
                raise ValueError(msg)
            if knob == "effort":
                for side in ("floor", "ceiling"):
                    if bound[side] not in EFFORT_RANK:
                        msg = (
                            f"retune_bounds['effort'].{side} must be low|medium|high, "
                            f"got {bound[side]!r}"
                        )
                        raise ValueError(msg)
                if EFFORT_RANK[bound["floor"]] > EFFORT_RANK[bound["ceiling"]]:
                    msg = "retune_bounds['effort'] floor must not exceed ceiling"
                    raise ValueError(msg)
            else:
                for side in ("floor", "ceiling"):
                    side_value = bound[side]
                    if _retune_bound_not_int(side_value):
                        msg = f"retune_bounds['{knob}'].{side} must be integers, got {side_value!r}"
                        raise ValueError(msg)
                if bound["floor"] > bound["ceiling"]:
                    msg = f"retune_bounds['{knob}'] floor must not exceed ceiling"
                    raise ValueError(msg)
                if knob == "max_tool_calls" and (
                    bound["floor"] < PERFORMER_MAX_TOOL_CALLS_MIN
                    or bound["ceiling"] > PERFORMER_MAX_TOOL_CALLS_MAX
                ):
                    msg = (
                        "retune_bounds['max_tool_calls'] must sit inside the performer "
                        f"domain 1..500, got [{bound['floor']}, {bound['ceiling']}]"
                    )
                    raise ValueError(msg)
                if knob == "max_tokens" and bound["floor"] < 1:
                    msg = (
                        "retune_bounds['max_tokens'] must bound a positive per-turn "
                        f"token budget, got floor {bound['floor']!r}"
                    )
                    raise ValueError(msg)
        return v

    @field_validator("triggers")
    @classmethod
    def _validate_trigger_vocabulary(cls, v: list[str] | None) -> list[str] | None:
        if v is None:
            return None
        unknown = set(v) - OBSERVER_TRIGGERS
        if unknown:
            msg = (
                f"unknown observer triggers: {sorted(unknown)}; "
                f"vocabulary is {sorted(OBSERVER_TRIGGERS)}"
            )
            raise ValueError(msg)
        return v

    @model_validator(mode="after")
    def _validate_enabled(self) -> ObserverConfig:
        if self.enabled and not self.model_endpoint:
            msg = "model_endpoint is required when observer.enabled is true"
            raise ValueError(msg)
        return self


# ---------------------------------------------------------------------------
# 057 — Symphony Management & Multi-Project Orchestration
# ---------------------------------------------------------------------------


class WorkItemsConfig(BaseModel):
    """Where a symphony's work items come from (#394).

    Optional on a symphony. Without it the symphony reads GitHub Projects through
    its ``github_project_number``, exactly as before the block existed.
    """

    model_config = ConfigDict(extra="forbid")

    provider: str = DEFAULT_WORK_ITEM_PROVIDER
    # 365: GitHub Projects archives a work item after this many days in Done; 0 turns it off.
    # Archived items leave the project's board and can be restored from its archive on GitHub.
    archive_done_after_days: int = Field(
        default=DEFAULT_ARCHIVE_DONE_AFTER_DAYS, ge=0, le=MAX_ARCHIVE_DONE_AFTER_DAYS,
    )

    @field_validator("provider")
    @classmethod
    def _known_provider(cls, v: str) -> str:
        if v not in WORK_ITEM_PROVIDER_NAMES:
            msg = f"unknown work item provider {v!r}; use one of: {', '.join(WORK_ITEM_PROVIDER_NAMES)}"
            raise ValueError(msg)
        return v


def _refuse_moved_progettare_host(effective: ProjectConfiguration, global_config: ProjectConfiguration) -> None:
    """403: a Progettare architect clones from the global git host, where its service runs.

    Provider services are built once from the global config, so a symphony that moves
    git_base_url would have every issue refused as being on another host.
    """
    if effective.git_base_url == global_config.git_base_url:
        return
    architect = effective.performers.resolved_role("architect")
    name = getattr(architect, "provider", None) if architect is not None else None
    if name and getattr(effective.stage_providers.get(name), "kind", None) == "progettare":
        msg = (
            "a symphony whose architect uses a progettare provider cannot override git_base_url: "
            "Progettare clones from the global git_base_url"
        )
        raise ValueError(msg)


class SymphonyConfig(BaseModel):
    """A named project orchestration configuration."""

    model_config = ConfigDict(extra="forbid")

    name: str
    github_project_number: int = Field(ge=1)
    enabled: bool = True
    overrides: dict[str, Any] | None = None   # partial ProjectConfiguration fields merged with global
    personas: dict[str, Any] | None = None    # per-symphony persona overrides

    # 060 — Performer environment caching per symphony.
    env_bootstrap_performer_id: str | None = None
    env_spec_files: list[str] = Field(default_factory=lambda: ["README.md"])

    # 064 — Closer PR-checks gate per symphony.
    closer_pr_checks: CloserPrChecksConfig = Field(default_factory=lambda: CloserPrChecksConfig())

    # 074 — Persona scope tiering per symphony (opt-in; FR-010 additive default).
    persona_scope: PersonaScopeConfig | None = None

    # 425 — Observer core per symphony (opt-in; None = no observer at all).
    observer: ObserverConfig | None = None

    # 092 — Symphony test-environment injection (opt-in; None = agent-discovery fallback).
    test_env: TestEnvConfig | None = None

    # 394: where the work items come from (opt-in; None means GitHub Projects).
    work_items: WorkItemsConfig | None = None

    @property
    def work_item_provider(self) -> str:
        """The provider name this symphony reads, the default when it names none."""
        return self.work_items.provider if self.work_items is not None else DEFAULT_WORK_ITEM_PROVIDER

    @field_validator("env_spec_files")
    @classmethod
    def _validate_env_spec_files(cls, v: list[str]) -> list[str]:
        for entry in v:
            if entry.startswith("/"):
                msg = f"env_spec_files entries must be relative paths, got: {entry!r}"
                raise ValueError(msg)
        return v

    @field_validator("name")
    @classmethod
    def validate_name(cls, v: str) -> str:
        if not re.match(r"^[a-z0-9]([a-z0-9\-]*[a-z0-9])?$", v):
            msg = "name must be alphanumeric + dash, start/end with alphanumeric"
            raise ValueError(msg)
        return v

    def effective_config(self, global_config: ProjectConfiguration) -> ProjectConfiguration:
        """Resolve effective config by merging global with overrides."""
        # Use exclude_unset=True so that fields which were never explicitly set
        # (i.e. pure schema defaults) are omitted from the dict.  When
        # ProjectConfiguration(**base_dict) is reconstructed below, pydantic will
        # only mark those omitted fields as unset — preserving the model_fields_set
        # state that resolved_role() relies on to distinguish explicit overrides
        # from inherited defaults (fixing the backend-inheritance bug).
        base_dict = global_config.model_dump(exclude_unset=True)
        if self.overrides:
            valid_fields = set(ProjectConfiguration.model_fields)
            # github_project_number is a reserved per-symphony field; it cannot be
            # set via overrides because the symphony's own value always takes precedence,
            # so any override value would be silently discarded.
            reserved_keys = frozenset({"github_project_number"})
            reserved_used = set(self.overrides) & reserved_keys
            if reserved_used:
                msg = (
                    f"Override keys {sorted(reserved_used)} are reserved per-symphony fields; "
                    "set them directly on the symphony configuration instead of via overrides."
                )
                raise ValueError(msg)
            unknown = set(self.overrides) - valid_fields
            if unknown:
                msg = f"Unknown override keys: {sorted(unknown)}"
                raise ValueError(msg)
            if "stage_providers" in self.overrides:
                # 402: provider services are started once, from the global catalog.
                msg = (
                    "stage_providers is read from the global config only; declare providers "
                    "there and opt a role in with overrides.performers.<role>.provider"
                )
                raise ValueError(msg)
            base_dict.update(self.overrides)
        if self.personas:
            global_personas = PersonasConfig.model_validate(base_dict.get("personas") or {})
            base_dict["personas"] = self.effective_personas(global_personas).model_dump(exclude_unset=True)
        # Per-symphony fields always take precedence over global defaults.
        # project_name: use symphony name unless the global config already has one
        # (preserves backward compatibility with legacy single-project configs).
        base_dict["github_project_number"] = self.github_project_number
        if not base_dict.get("project_name"):
            base_dict["project_name"] = self.name
        effective = ProjectConfiguration(**base_dict)
        _refuse_moved_progettare_host(effective, global_config)
        return effective

    def effective_personas(self, global_personas: PersonasConfig) -> PersonasConfig:
        """Replace nonempty instruction text per role, inheriting all other persona fields."""
        merged = global_personas.model_dump(exclude_unset=True)
        for role, raw_persona in (self.personas or {}).items():
            if role not in PersonasConfig.model_fields:
                raise UnknownPersonaRoleError(role)
            persona = PersonaConfig.model_validate(raw_persona)
            replacement = persona.model_dump(exclude_unset=True)
            if not persona.instructions.strip():
                replacement.pop("instructions", None)
            merged[role] = {**merged.get(role, {}), **replacement}
        return PersonasConfig.model_validate(merged)


class OrchestraConfig(BaseModel):
    """Shared performer pool configuration."""

    model_config = ConfigDict(extra="forbid")

    mode: Literal["shared_pool"] = "shared_pool"
    performers: list[Any] = Field(default_factory=list)
    allocation_strategy: Literal["round_robin", "priority_order"] = "priority_order"


def _default_multi_pr_check_triggers() -> list[Literal["dispatch", "restart", "webhook"]]:
    return ["dispatch", "restart", "webhook"]


class DispatcherDedupConfig(BaseModel):
    """Dispatcher deduplication / reconciliation tunables (spec 076).

    Controls the in-flight guard, startup reconciliation pass, idle-timeout
    retry budget, wedge-invariant promotion, and multi-PR detection cadence
    introduced by spec 076.  All defaults reflect the clarification answers
    recorded in ``specs/076-qa-cycle/spec.md`` (Q1-Q5).
    """

    model_config = ConfigDict(extra="forbid")

    enabled: bool = True
    reconciliation_budget_seconds: float = Field(default=30.0, gt=0.0, le=600.0)
    drain_budget_seconds: float = Field(default=5.0, ge=0.0, le=60.0)
    reap_budget_seconds: float = Field(default=5.0, ge=0.0, le=60.0)
    idle_timeout_retries: int = Field(default=2, ge=0, le=20)
    idle_timeout_window_hours: int = Field(default=24, ge=1, le=168)
    # 077 stall watchdog: a performer turn that is still "working" but has made
    # NO forward progress (no new events, no token growth) for this many seconds
    # is treated as wedged (e.g. a hung upstream model read the backend reports as
    # "busy") and killed + retried via the idle-timeout budget. The backend's own
    # idle_timeout and the opt-in role_timeouts both miss this case. 0 disables it
    # (default — opt-in per deployment); set conservatively above the slowest
    # legitimate no-output gap so working turns are never falsely tripped.
    stall_timeout_seconds: int = Field(default=0, ge=0, le=7200)
    # T171: empty-output (e.g. empty architecture plan) is usually a
    # deterministic model-capability failure on a given card, so the
    # default budget is low (1 retry, then BLOCK for a human) — bounding
    # the previous infinite block→requeue churn loop.
    empty_output_retries: int = Field(default=1, ge=0, le=20)
    empty_output_window_hours: int = Field(default=24, ge=1, le=168)
    wedge_block_threshold: int = Field(default=3, ge=1, le=100)
    wedge_block_window_hours: int = Field(default=24, ge=1, le=168)
    multi_pr_check_triggers: list[Literal["dispatch", "restart", "webhook"]] = Field(
        default_factory=_default_multi_pr_check_triggers,
    )

    @field_validator("multi_pr_check_triggers")
    @classmethod
    def _validate_triggers_non_empty(
        cls, v: list[str],
    ) -> list[str]:
        if not v:
            msg = "multi_pr_check_triggers must contain at least one of: dispatch, restart, webhook"
            raise ValueError(msg)
        return v


class CoordinareConfiguration(BaseModel):
    """Root configuration combining global defaults + multiple symphonies + orchestra."""

    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)

    global_config: ProjectConfiguration
    symphonies: list[SymphonyConfig]
    orchestra: OrchestraConfig = Field(default_factory=OrchestraConfig)
    # 076 — Dispatcher dedup + reconciliation tunables (top-level so all
    # symphonies share the same dispatcher invariants).
    dispatcher_dedup: DispatcherDedupConfig = Field(default_factory=DispatcherDedupConfig)

    @property
    def agent_transport(self) -> Literal["subprocess", "ssh", "kubernetes"]:
        """Expose the global transport to services holding the root configuration."""
        return self.global_config.agent_transport

    @field_validator("symphonies")
    @classmethod
    def validate_non_empty(cls, v: list[SymphonyConfig]) -> list[SymphonyConfig]:
        if not v:
            msg = "at least one symphony is required"
            raise ValueError(msg)
        return v

    @field_validator("symphonies")
    @classmethod
    def validate_unique_names(cls, v: list[SymphonyConfig]) -> list[SymphonyConfig]:
        names = [s.name for s in v]
        if len(names) != len(set(names)):
            msg = "symphony names must be unique"
            raise ValueError(msg)
        return v

    @field_validator("symphonies")
    @classmethod
    def validate_unique_boards(cls, v: list[SymphonyConfig]) -> list[SymphonyConfig]:
        boards = [s.github_project_number for s in v]
        if len(boards) != len(set(boards)):
            msg = "symphony project numbers must be unique"
            raise ValueError(msg)
        return v

    @model_validator(mode="after")
    def validate_env_bootstrap_performer_ids(self) -> CoordinareConfiguration:
        known_ids = {p.id for p in self.global_config.performer_endpoints if hasattr(p, "id")}
        for symphony in self.symphonies:
            if (
                symphony.env_bootstrap_performer_id is not None
                and symphony.env_bootstrap_performer_id not in known_ids
            ):
                msg = (
                    f"Symphony '{symphony.name}' env_bootstrap_performer_id "
                    f"'{symphony.env_bootstrap_performer_id}' not found in performer_endpoints"
                )
                raise ValueError(msg)
        return self

    @model_validator(mode="after")
    def validate_kubernetes_consumer_images(self) -> CoordinareConfiguration:
        """A shared reviewed cache is verified for one daemon-selected consumer image."""
        if self.agent_transport != "kubernetes" or not any(
            symphony.env_bootstrap_performer_id is not None for symphony in self.symphonies
        ):
            return self
        verifier_image = self.global_config.kubernetes_verifier_image
        for endpoint in self.global_config.performer_endpoints:
            if not any(role != "env_bootstrap" for role in endpoint.roles):
                continue
            if endpoint.image != verifier_image:
                msg = (
                    f"Consumer performer endpoint '{endpoint.id}' must use kubernetes_verifier_image "
                    "when Kubernetes environment caching is configured; set both to the same immutable "
                    "image reference. An endpoint with only the env_bootstrap role may use a different image."
                )
                raise ValueError(msg)
        return self

    @model_validator(mode="after")
    def validate_env_bootstrap_roles(self) -> CoordinareConfiguration:
        """270: the endpoint a symphony bootstraps on must carry the literal ``env_bootstrap`` role.

        Registration maps an endpoint by its roles, so an endpoint with no roles is never
        reachable for bootstrap: that is an error, and the message says what to add. An
        endpoint with other roles but no ``env_bootstrap`` is reached only by id, through
        an unrelated role, so it is a warning and the config still loads.
        """
        endpoints = {p.id: p for p in self.global_config.performer_endpoints}
        for symphony in self.symphonies:
            performer_id = symphony.env_bootstrap_performer_id
            endpoint = endpoints.get(performer_id) if performer_id is not None else None
            if endpoint is None or "env_bootstrap" in endpoint.roles:
                continue
            if not endpoint.roles:
                msg = (
                    f"Symphony '{symphony.name}' env_bootstrap_performer_id "
                    f"'{performer_id}' has roles: [] and can never be registered for "
                    "bootstrap. Set roles: [env_bootstrap] on that performer endpoint."
                )
                raise ValueError(msg)
            logger.warning(
                "config.env_bootstrap_role_missing",
                symphony=symphony.name,
                performer_id=performer_id,
                roles=endpoint.roles,
                detail="add 'env_bootstrap' to this endpoint's roles; it dispatches now only by id",
            )
        return self

    @model_validator(mode="after")
    def validate_observer_model_endpoints(self) -> CoordinareConfiguration:
        """425: an enabled observer must reference a resolvable 080 model_endpoint."""
        for symphony in self.symphonies:
            observer = symphony.observer
            if observer is None or not observer.enabled:
                continue
            name = observer.model_endpoint or ""
            if self.global_config.resolve_model_endpoint(name) is None:
                msg = (
                    f"Symphony '{symphony.name}' observer references "
                    f"unknown model_endpoint '{name}'"
                )
                raise ValueError(msg)
        return self


# ---------------------------------------------------------------------------
# Persona-scope startup validation (spec 074)
# ---------------------------------------------------------------------------

_PERSONA_SCOPE_CLASSIFIER_NAMES: tuple[str, ...] = (
    "reviewer",
    "security",
    "qa",
    "tech_writer",
    "closer",
)


def validate_persona_scope_config(
    persona_scope: PersonaScopeConfig | None,
    personas: PersonasConfig | None,
) -> list[tuple[str, str]]:
    """Emit startup warnings for persona-scope config edge cases (FR-009, FR-010).

    Returns a list of (level, message) tuples. Caller is responsible for logging
    via the project's logger. Three scenarios per contracts/config-schema.md:

      - enabled=True with empty path_classes  → warning (classifier will run
        but no path memberships will resolve; effectively shadow-only).
      - any persona has scope_behavior but persona_scope is missing/disabled
        → info ("scope_behavior configured but feature is off").
      - closer.scope_behavior is set → warning (FR-009: closer is
        scope-invariant; the block is ignored).
    """
    findings: list[tuple[str, str]] = []
    scope_enabled = persona_scope is not None and persona_scope.enabled

    if scope_enabled and persona_scope is not None and not persona_scope.path_classes:
        findings.append((
            "warning",
            "persona_scope.enabled=true but path_classes is empty; classifier will "
            "run with no path-class taxonomy (no per-persona tier overrides will "
            "fire). Define path_classes or set enabled=false.",
        ))

    if personas is not None:
        configured: list[str] = []
        for name in _PERSONA_SCOPE_CLASSIFIER_NAMES:
            pc = getattr(personas, name, None)
            if pc is not None and getattr(pc, "scope_behavior", None) is not None:
                configured.append(name)
        if configured and not scope_enabled:
            findings.append((
                "info",
                "scope_behavior configured for personas "
                f"{configured} but persona_scope is disabled or missing; "
                "these blocks have no effect until persona_scope.enabled=true.",
            ))

        closer_pc = getattr(personas, "closer", None)
        if closer_pc is not None and getattr(closer_pc, "scope_behavior", None) is not None:
            findings.append((
                "warning",
                "personas.closer.scope_behavior is set but closer is "
                "scope-invariant (FR-009); the configured tier overrides will be "
                "ignored. Remove the block to silence this warning.",
            ))

    # 077 — persona_check_map depth lists need 074 tiering to supply a depth.
    # When tiering is off, only the depth-agnostic `any` list applies. Warn if an
    # operator scoped via depth keys alone without enabling tiering.
    pcm = getattr(persona_scope, "persona_check_map", None) if persona_scope else None
    if pcm is not None and not scope_enabled:
        pcm_dict = pcm.model_dump() if hasattr(pcm, "model_dump") else dict(pcm)
        depth_only = [
            persona
            for persona, slots in (pcm_dict or {}).items()
            if isinstance(slots, dict)
            and not (slots.get("any") or [])
            and any(slots.get(d) for d in ("skim", "normal", "full"))
        ]
        if depth_only:
            findings.append((
                "info",
                "persona_check_map depth lists "
                f"{depth_only} are set but persona_scope.enabled=false, so no "
                "depth is supplied to the resolver; these lists will not apply. "
                "Use the depth-agnostic `any` list to scope the CI gate without "
                "enabling 074 tiering.",
            ))

    return findings

