"""Maintainer decision 2026-11-30 (nare-review-006 and 008): nare's bench verify runs docker build on every call, and
half the fresh scope reviews released it under the runtime network rule. On the real runtime, with the image built at
install time, the clean consumer's offline rebuild took every layer from the cache, so it stays required."""
from __future__ import annotations

from coordinare.services import environment_discovery as discovery
from coordinare.services.environment_scope import (
    GRANULARITY_GUIDANCE,
    REVIEW_INSTRUCTIONS,
    RUNTIME_NETWORK_RULE,
)


def test_a_cached_rebuild_is_not_a_per_run_network_step():
    assert 'not such a step when installation can build it in advance' in RUNTIME_NETWORK_RULE
    assert 'reuses every layer or artifact from that build: it stays required' in RUNTIME_NETWORK_RULE
    # What is still released: a build that cannot be made in advance.
    assert 'always pulls, disables its cache or changes its inputs on each run' in RUNTIME_NETWORK_RULE
    assert 'builds images from source' not in RUNTIME_NETWORK_RULE


def test_scope_reviewers_authors_and_executable_review_all_read_the_refined_rule():
    for text in (REVIEW_INSTRUCTIONS, GRANULARITY_GUIDANCE, discovery.EXECUTABLE_REVIEW_CRITERIA):
        assert RUNTIME_NETWORK_RULE in text
