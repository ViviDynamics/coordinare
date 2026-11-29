"""nare-review-002 and 004: build-at-check-time checks failed offline, and a repair put a tool cache in {cache}."""
from __future__ import annotations

from coordinare.services.environment_discovery_prompts import EXECUTION_RULES


def test_execution_rules_say_how_a_check_builds_offline():
    assert 'must find every input already in place' in EXECUTION_RULES
    assert 'no-build-isolation' in EXECUTION_RULES
    assert "A tool's cache, lock and temporary files go under {scratch}, never {cache}" in EXECUTION_RULES
