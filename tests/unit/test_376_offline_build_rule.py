"""nare-review-002 and 004: build-at-check-time checks failed offline, and a repair put a tool cache in {cache}."""
from __future__ import annotations

from coordinare.services.environment_discovery_prompts import EXECUTION_RULES


def test_execution_rules_say_how_a_check_builds_offline():
    assert 'must find every input already in place' in EXECUTION_RULES
    assert 'no-build-isolation' in EXECUTION_RULES
    assert "A tool's cache, lock and temporary files go under {scratch}, never {cache}" in EXECUTION_RULES


def test_execution_rules_say_which_interpreter_builds_and_when_an_image_is_built():
    """nare-review-007: `uv build --no-build-isolation` with only UV_PROJECT_ENVIRONMENT set found no hatchling, and
    the bench image built after `uv sync` (which wrote the ignored src/nare/_version.py into {repo}) missed the
    cache at COPY src in the clean consumer. Both passed offline once corrected, on the real runtime."""
    assert "pointed at the installed environment's own interpreter" in EXECUTION_RULES
    assert 'before any install that writes into {repo}' in EXECUTION_RULES
    assert 'misses the cache' in EXECUTION_RULES
