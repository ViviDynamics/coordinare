"""Shared root files are authored once, by their own agent; every other shard sees them as context only.

A large-monorepo run: every shard agent was told to report what "your shard or the spine" establishes, so 32 shards each
restated the root files' obligations and 222 of 668 criteria cited only root files.
"""
from __future__ import annotations

import json

import pytest

from coordinare.services.environment_attempt import AttemptBudget
from coordinare.services.environment_shard_scope import (
    SHARD_AUTHOR_INSTRUCTIONS,
    SPINE_AUTHOR_INSTRUCTIONS,
    SPINE_SHARD_ID,
    is_spine_shard,
)
from tests.unit.test_353_shard_scope import PLAN, Router, criterion, run


class Restating(Router):
    """Each shard author first restates the root obligation, as before; the correction makes it cite its own file."""

    def __init__(self) -> None:
        super().__init__()
        self.corrections: list[dict] = []

    def author(self, messages, user):
        shard = next(s for s in self.plan.shards if user['shard']['id'].startswith(s.id))
        if len(messages) == 2:
            return {'tool': 'read_files', 'paths': list(shard.paths)[:8]}
        first = shard.paths[0]
        if len(messages) == 4:
            return {'shard_summary': {'criteria': [criterion(first, first), criterion('README.md', 'root make test')],
                                      'cross_references': [], 'questions': []}}
        self.corrections.append(json.loads(messages[-1]['content']))
        return {'shard_summary': {'criteria': [criterion(first, first)], 'cross_references': [], 'questions': []}}


@pytest.mark.asyncio
async def test_a_shard_criterion_citing_only_root_files_is_corrected():
    router = Restating()
    budget = AttemptBudget(max_calls=1024, max_reads=8192, max_coverage_revisions=8)
    contract = await run(router, budget=budget)
    assert len(router.corrections) == len(PLAN.shards)
    codes = {error['code'] for correction in router.corrections for error in correction['validation_errors']}
    assert codes == {'shard_criterion_spine_only'}
    # The root obligation still exists exactly once, from the spine agent, and every shard's own one survives.
    assert sum(c.sources == ['README.md'] for c in contract.definition.criteria) == 1
    assert {shard.paths[0] for shard in PLAN.shards} <= {path for c in contract.definition.criteria for path in c.sources}


@pytest.mark.asyncio
async def test_root_files_get_exactly_one_author_and_shards_see_them_as_context():
    router = Router()
    await run(router)
    spine = [messages for role, messages in router.conversations if role == 'spine' and len(messages) == 2]
    assert len(spine) == 1
    opening = json.loads(spine[0][1]['content'])
    assert opening['shard'] == {'id': SPINE_SHARD_ID, 'files': len(PLAN.spine)}
    assert [item['path'] for item in opening['shard_files']] == list(PLAN.spine)
    # Shard authors still receive the root files, as context they may not cite alone.
    authors = [messages for role, messages in router.conversations if role == 'author' and len(messages) == 2]
    assert authors and all('spine_evidence' in json.loads(m[1]['content'])['_shared_context'] for m in authors)
    assert all('must cite at least one source that is not in spine_evidence' in m[0]['content'] for m in authors)


@pytest.mark.asyncio
async def test_a_criterion_citing_root_and_shard_files_is_kept():
    class Mixed(Router):
        def author(self, messages, user):
            shard = next(s for s in self.plan.shards if user['shard']['id'].startswith(s.id))
            if len(messages) == 2:
                return {'tool': 'read_files', 'paths': list(shard.paths)[:8]}
            both = {**criterion(shard.paths[0], 'uses the root guide'), 'sources': ['README.md', shard.paths[0]]}
            return {'shard_summary': {'criteria': [both], 'cross_references': [], 'questions': []}}

    budget = AttemptBudget(max_calls=1024, max_reads=8192, max_coverage_revisions=8)
    contract = await run(Mixed(), budget=budget)
    assert budget.schema_repairs == 0
    assert sum('README.md' in c.sources and len(c.sources) == 2 for c in contract.definition.criteria) == len(PLAN.shards)


def test_the_spine_shard_and_its_split_parts_are_recognised():
    assert is_spine_shard('spine') and is_spine_shard('spine.0') and is_spine_shard('spine.1.0')
    assert not is_spine_shard('shard-000-0a1b2c3d') and not is_spine_shard('shard-000-0a1b2c3d.r1')
    assert not is_spine_shard('spinex')


def test_the_two_author_roles_have_distinct_openings():
    assert SHARD_AUTHOR_INSTRUCTIONS.split('. ', 1)[0] != SPINE_AUTHOR_INSTRUCTIONS.split('. ', 1)[0]
    assert 'your shard or the spine' not in SHARD_AUTHOR_INSTRUCTIONS
