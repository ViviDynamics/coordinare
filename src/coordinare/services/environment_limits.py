"""Admission limits for one discovery attempt.

Kept apart from the discovery pipeline so a caller that only sizes a request (the conducting backend, which the
daemon loads at start) does not load the pipeline with it.
"""
from __future__ import annotations

from dataclasses import dataclass

from coordinare.services.environment_attempt import (
    MAX_ATTEMPT_SECONDS,
    MAX_PHASE_SECONDS,
    MAX_SHARDED_ATTEMPT_SECONDS,
    REPAIR_LIMITS,
)
from coordinare.services.model_output_cap import DISCOVERY_OUTPUT_TOKEN_CAP

# 416: JSON runs about four bytes a token.
_OUTPUT_BYTES_PER_TOKEN = 4


@dataclass(frozen=True)
class DiscoveryLimits:
    """Per-phase admission limits; exhaustion never yields partial acceptance."""

    max_reads: int = 256
    max_file_bytes: int = 256 * 1024
    max_source_bytes: int = 4 * 1024 * 1024
    max_inventory_entries: int = 100_000
    max_model_calls: int = 128
    max_total_reads: int = 512
    max_schema_repairs: int = 2
    max_coverage_revisions: int = 2
    max_scope_revisions: int = 8
    max_execution_repairs: int = REPAIR_LIMITS["execution"]
    attempt_timeout_seconds: float = 600
    max_review_context_bytes: int = 1024 * 1024
    max_output_bytes: int = 256 * 1024
    phase_timeout_seconds: float = 120
    # Sharded discovery is used when set and the readable repository exceeds one agent's share.
    shard_context_tokens: int | None = None
    agent_concurrency: int = 12
    # Delta repair authors only the failure closure; False restores the full repair on every execution repair.
    delta_repair: bool = True

    def __post_init__(self) -> None:
        repair_limits = {"schema": self.max_schema_repairs, "coverage": self.max_coverage_revisions,
                         "scope": self.max_scope_revisions, "execution": self.max_execution_repairs}
        if (any(value <= 0 for name, value in self.__dict__.items()
                if name not in {"max_schema_repairs", "max_coverage_revisions", "max_scope_revisions",
                                "max_execution_repairs", "delta_repair"}
                and value is not None)
                or any(not 0 <= value <= REPAIR_LIMITS[kind] for kind, value in repair_limits.items())
                or self.attempt_timeout_seconds > (MAX_SHARDED_ATTEMPT_SECONDS if self.shard_context_tokens else MAX_ATTEMPT_SECONDS)
                or self.phase_timeout_seconds > MAX_PHASE_SECONDS
                or self.max_review_context_bytes > 16 * 1024 * 1024):
            message = "discovery limits must be positive"
            raise ValueError(message)


def discovery_output_tokens(limits: DiscoveryLimits) -> int:
    """The output token budget a reply of ``limits.max_output_bytes`` needs, within the model cap (416)."""
    return min(-(-limits.max_output_bytes // _OUTPUT_BYTES_PER_TOKEN), DISCOVERY_OUTPUT_TOKEN_CAP)
