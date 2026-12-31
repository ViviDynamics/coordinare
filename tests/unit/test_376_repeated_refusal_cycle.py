"""Dettmore resume-012p: a delta revision author alternated two replies until its sixteen corrections ran out.

From its seventh correction on, the author resent two replies byte for byte: the full delta with one closing brace
missing (refused by nare as an incomplete JSON document) and a cut-down delta without its install records (refused as
obligation_removed and local_credential_unused). The two refusals strictly alternated, so the consecutive
repeated-refusal stop (three identical refusals in a row) never fired, and the attempt-wide allowance was spent.

Maintainer ruling (2026-12-07): a repair phase also stops, as if its corrections had run out, once the same
byte-identical reply has drawn the same refusal three times anywhere in the phase. Parse failures count; only charged
corrections count. It is recorded like the consecutive stop, with a cycle marker. The consecutive rule is unchanged.
"""
from __future__ import annotations

import json
from dataclasses import replace
from typing import Any

import pytest
from nare import Reply, Usage

from coordinare.services.agent_runtime.models import AdmissionIssue
from coordinare.services.agent_runtime.nare_runtime import NareRuntime
from coordinare.services.environment_attempt import AttemptBudget
from tests.unit.test_376_agent_runtime import ScriptedTransport, request

# A full reply nare refuses as incomplete, and the cut-down reply admission refuses, as in 012p. 012p's own full reply
# only lacked a closing brace, which nare has settled itself since 2026.12.24 (nare issue 428), so this one stops at a
# dangling comma.
FULL = '{"accepted": true, "reason": {"install": ["install-gh"],'
MISSING_CLOSER = '{"accepted": true, "reason": {"install": ["install-gh"]'
CUT = '{"accepted": true}'
OBLIGATION = json.dumps({'code': 'obligation_removed', 'location': [], 'ids': ['install-gh', 'install-node-deps']})
CREDENTIAL = json.dumps({'code': 'local_credential_unused', 'location': [], 'unavailable': ['POSTGRES_PASSWORD']})


class Alternating(ScriptedTransport):
    """The author resends ``replies`` in turn."""

    def __init__(self, *replies: str) -> None:
        super().__init__('')
        self.replies = replies

    async def turn(self, messages: Any, tools: Any, **kwargs: Any) -> Reply:
        text = self.replies[len(self.requests) % len(self.replies)]
        self.requests.append({'messages': messages.copy()})
        return Reply([{'type': 'text', 'text': text}], [], Usage(input=10, output=5), 'end_turn')


def _budget() -> AttemptBudget:
    budget = AttemptBudget(max_calls=20, max_schema_repairs=16)
    budget.repair_triage = object()  # type: ignore[assignment]  # any repair
    return budget


async def _refuse_cut(answer: Any) -> list[AdmissionIssue]:
    return [AdmissionIssue('obligation_removed', OBLIGATION), AdmissionIssue('local_credential_unused', CREDENTIAL)]


SCHEMA = {'type': 'object', 'properties': {'accepted': {'type': 'boolean'}}, 'required': ['accepted']}


async def _run(transport: Any, check: Any, budget: AttemptBudget) -> Any:
    return await NareRuntime(transport=transport).run(replace(request(check), budget=budget, answer_schema=SCHEMA))


@pytest.mark.asyncio
async def test_two_alternating_replies_stop_on_the_third_repeat() -> None:
    budget = _budget()
    transport = Alternating(FULL, CUT)
    result = await _run(transport, _refuse_cut, budget)

    # FULL, CUT, FULL, CUT, FULL: the third identical FULL and parse failure stops the phase, unanswered.
    assert result.status == 'held' and result.hold_code == 'attempt_schema_limit'
    assert len(transport.requests) == 5 and budget.reviewer_schema_repairs == 4
    [stop] = budget.repeated_refusals
    assert stop['cycle'] is True and stop['count'] == 3 and stop['codes'] == ['schema_invalid']
    assert result.hold_detail is not None and 'times in this phase' in result.hold_detail
    assert 'repeated_refusal' in budget.validation_codes


@pytest.mark.asyncio
async def test_a_domain_refusal_cycle_names_its_codes_and_ids() -> None:
    """Two parseable replies refused differently, alternating: the third identical pair stops."""
    other = '{"accepted": false}'

    async def check(answer: Any) -> list[AdmissionIssue]:
        if answer == {'accepted': False}:
            return [AdmissionIssue('local_credential_unused', CREDENTIAL)]
        return await _refuse_cut(answer)

    budget = _budget()
    transport = Alternating(CUT, other)
    result = await _run(transport, check, budget)

    assert result.hold_code == 'attempt_schema_limit' and len(transport.requests) == 5
    [stop] = budget.repeated_refusals
    assert stop['cycle'] is True and stop['codes'] == ['local_credential_unused', 'obligation_removed']
    assert stop['ids'] == ['POSTGRES_PASSWORD', 'install-gh', 'install-node-deps']


@pytest.mark.asyncio
async def test_replies_that_keep_changing_never_stop_early() -> None:
    budget = _budget()
    budget.max_calls = 8
    transport = Alternating(*(f'{{"accepted": true, "n": {n},' for n in range(8)))
    await _run(transport, _refuse_cut, budget)
    assert len(transport.requests) == 8 and not budget.repeated_refusals


@pytest.mark.asyncio
async def test_the_consecutive_rule_still_stops_first() -> None:
    budget = _budget()
    transport = Alternating(CUT)
    await _run(transport, _refuse_cut, budget)
    [stop] = budget.repeated_refusals
    assert 'cycle' not in stop and len(transport.requests) == 3


@pytest.mark.asyncio
async def test_a_reply_missing_only_its_final_closers_needs_no_correction() -> None:
    """Effort test 051: closing-brace miscounts were the largest group of refused GLM answers. Nare 2026.12.24 reads them."""
    async def accept(answer: Any) -> list[AdmissionIssue]:
        assert answer == {'accepted': True, 'reason': {'install': ['install-gh']}}
        return []

    budget = _budget()
    transport = Alternating(MISSING_CLOSER)
    result = await _run(transport, accept, budget)
    assert result.status == 'accepted' and len(transport.requests) == 1 and budget.reviewer_schema_repairs == 0
