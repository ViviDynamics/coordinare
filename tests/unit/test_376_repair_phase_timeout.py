"""Execution repair phases may run longer than first-draft phases (Jason, 2026-12-11).

Dettmore native-011: repair 2's high-effort authors ran about 7 minutes a call on a shared model server, and the
attempt held on the two-hour phase limit before the repair was written. A first draft keeps the shorter limit.
"""
from __future__ import annotations

from types import SimpleNamespace

import pytest
from pydantic import ValidationError

from coordinare.config import EnvCacheConfig
from coordinare.services.env_cache import EnvCacheService
from coordinare.services.environment_discovery import DiscoveryLimits


def _service(**settings) -> SimpleNamespace:
    config = EnvCacheConfig(manifest_shard_context_tokens=200_000, manifest_phase_timeout_seconds=7200, **settings)
    return SimpleNamespace(_coordinare_config=SimpleNamespace(global_config=SimpleNamespace(env_cache=config)))


def _limits(service: SimpleNamespace, repairs: int) -> DiscoveryLimits:
    limits = DiscoveryLimits(phase_timeout_seconds=7200, shard_context_tokens=200_000)
    return EnvCacheService._repair_phase_limits(service, limits, SimpleNamespace(execution_repairs=repairs))


def test_a_repair_gets_the_repair_phase_limit_and_a_first_draft_keeps_its_own() -> None:
    service = _service(manifest_repair_phase_timeout_seconds=10800)
    assert _limits(service, 0).phase_timeout_seconds == 7200
    assert _limits(service, 2).phase_timeout_seconds == 10800
    # Unset: a repair keeps the configured phase limit, as before.
    assert _limits(_service(), 2).phase_timeout_seconds == 7200


def test_the_repair_phase_limit_is_bounded_like_any_phase() -> None:
    with pytest.raises(ValidationError):
        EnvCacheConfig(manifest_repair_phase_timeout_seconds=5 * 3600)
    with pytest.raises(ValidationError, match='sharded discovery'):
        EnvCacheConfig(manifest_repair_phase_timeout_seconds=2 * 3600)


def test_the_validation_script_passes_the_repair_phase_limit_through() -> None:
    from scripts.validate_environment_repositories import Profile, env_cache_settings

    profile = Profile(model='fixture', base_url='http://localhost:1', phase_timeout=7200, context_tokens=200_000,
                      repair_phase_timeout=10800)
    settings = env_cache_settings(profile)
    assert (settings.manifest_phase_timeout_seconds, settings.manifest_repair_phase_timeout_seconds) == (7200, 10800)
    assert env_cache_settings(Profile(model='fixture', base_url='http://localhost:1')).manifest_repair_phase_timeout_seconds is None
