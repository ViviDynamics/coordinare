"""Dettmore resume-012p: the final reviewer was held on its first correction by the authors' spent allowance.

Each generation's schema corrections were bounded attempt-wide at 32 (twice each phase's 16), shared by authors and
reviewers. In 012p the delta, the delta revision, the full repair and two reviewers spent 31; the final reviewer's
first correction (findings missing sources) reached 32 and held the attempt "at review" before it judged a candidate
that had answered every open finding.

Maintainer ruling (2026-12-07): reviewer phases' schema corrections have their own attempt-wide allowance of 16 and
no longer count against the authors' 32; each phase keeps its own 16. Diagnostics show both totals.
"""
from __future__ import annotations

from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest
from nare import Reply, Usage

from coordinare.services.agent_runtime.models import AdmissionIssue
from coordinare.services.agent_runtime.nare_runtime import NareRuntime
from coordinare.services.environment_attempt import REVIEWER_SCHEMA_REPAIRS, AttemptBudget
from tests.unit.test_376_agent_runtime import ScriptedTransport, request


class Corrected(ScriptedTransport):
    """The first answer leaves out what admission needs; the corrected one is admitted."""

    async def turn(self, messages: Any, tools: Any, **kwargs: Any) -> Reply:
        self.requests.append({'messages': messages.copy()})
        text = '{"accepted": true}' if len(self.requests) > 1 else '{"accepted": false}'
        return Reply([{'type': 'text', 'text': text}], [], Usage(input=10, output=5), 'end_turn')


async def _sources_required(answer: Any) -> list[AdmissionIssue]:
    return [] if answer.get('accepted') else [AdmissionIssue('review_findings_invalid', 'findings[0] needs sources')]


def _spent(authors: int) -> AttemptBudget:
    """012p's shape: the authors' backstop nearly or wholly spent before the final review."""
    budget = AttemptBudget(max_calls=40, max_schema_repairs=16)
    budget.schema_repairs = authors
    return budget


def _as(role: str) -> Any:
    base = request(_sources_required)
    return replace(base, identity=replace(base.identity, role=role, phase='review' if role == 'reviewer' else 'discovery'))


@pytest.mark.asyncio
async def test_the_final_reviewer_is_not_held_by_the_authors_spent_allowance() -> None:
    budget = _spent(32)
    result = await NareRuntime(transport=Corrected('')).run(replace(_as('reviewer'), budget=budget))

    assert result.status == 'accepted'
    assert budget.schema_repairs == 32 and budget.reviewer_schema_repairs == 1
    summary = budget.summary()
    assert (summary['schema_repairs'], summary['max_schema_repairs']) == (32, 16)
    assert (summary['reviewer_schema_repairs'], summary['max_reviewer_schema_repairs']) == (1, REVIEWER_SCHEMA_REPAIRS)


@pytest.mark.asyncio
async def test_an_author_still_spends_the_authors_backstop() -> None:
    budget = _spent(32)
    result = await NareRuntime(transport=Corrected('')).run(replace(_as('author'), budget=budget))
    assert result.hold_code == 'attempt_schema_limit' and budget.reviewer_schema_repairs == 0

    budget = _spent(31)
    result = await NareRuntime(transport=Corrected('')).run(replace(_as('author'), budget=budget))
    assert result.status == 'accepted' and budget.schema_repairs == 32 and budget.reviewer_schema_repairs == 0


@pytest.mark.asyncio
async def test_reviewers_have_their_own_attempt_wide_limit() -> None:
    budget = _spent(0)
    budget.reviewer_schema_repairs = REVIEWER_SCHEMA_REPAIRS
    result = await NareRuntime(transport=Corrected('')).run(replace(_as('reviewer'), budget=budget))
    assert result.hold_code == 'attempt_schema_limit' and budget.schema_repairs == 0


@pytest.mark.asyncio
async def test_the_reviewer_count_survives_a_restart(tmp_path: Path) -> None:
    from coordinare.services.environment_discovery import DiscoveryLimits
    from coordinare.services.environment_repair import begin_attempt, save_attempt
    from tests.unit.test_353_execution_repair import cache_fixture

    cache = cache_fixture(tmp_path)
    budget = begin_attempt(cache, DiscoveryLimits(), outer_seconds=600, now=100)
    budget.reviewer_schema_repairs = 7
    save_attempt(cache, budget)
    restored = begin_attempt(cache, DiscoveryLimits(), outer_seconds=600, now=200)
    assert restored.reviewer_schema_repairs == 7
