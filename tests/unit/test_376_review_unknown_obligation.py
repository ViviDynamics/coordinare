"""Dettmore resume-012m: the reviewer was refused "finding refers to unknown manifest obligation" with nothing to fix.

The full repair reached review. The single reviewer listed scope criterion ids (S9f138e018ef62d8a, Sbbd4980f2e75662c,
...) in its findings' affected_ids beside the records they concern. The refusal read only
``{"code":"review_findings_invalid","guidance":"finding refers to unknown manifest obligation","location":[]}``: no
finding, no id, no rule. One reviewer guessed for three corrections before dropping the criterion ids; the last
dropped the record ids instead and kept the criteria, and was refused identically until the repeated-refusal stop held
the attempt ("the same refusal (review_findings_invalid) 3 times in a row", ids []). The divided review's part
reviewers were always told that affected_ids name manifest obligations, never scope criterion ids.

The single review's refusal now names the finding and the ids it cannot accept, with that rule. The repeated-refusal
stop also counts a refusal that names no id as repeated only when the reply that drew it is unchanged too.
"""
from __future__ import annotations

import json
from dataclasses import replace
from types import SimpleNamespace
from typing import Any

import pytest
from coordinare_service_inference.environment.models import CoverageAssessmentProposal
from nare import Reply, Usage

from coordinare.services.agent_runtime.models import AdmissionIssue
from coordinare.services.agent_runtime.nare_runtime import NareRuntime
from coordinare.services.environment_attempt import AttemptBudget
from coordinare.services.environment_discovery import _declaration_feedback
from coordinare.services.environment_findings import (
    UNKNOWN_OBLIGATION_GUIDANCE,
    FindingValidationError,
    ReviewSubject,
    apply_evidence_review,
)
from tests.unit.test_353_review_correction_contract import (
    COMMIT,
    DIGEST,
    INPUTS,
    assessment,
    ledger,
)
from tests.unit.test_376_agent_runtime import ScriptedTransport, request

OBLIGATIONS = {'env-check-bundle', 'c00-bundle-check', 'c00-skills-wiring', 'req-bundle-gems'}


def _finding(affected: list[str]) -> dict[str, Any]:
    return {'category': 'activation', 'issue': 'bundle check writes Gemfile.lock in the read-only checkout',
            'sources': ['guide'], 'affected_ids': affected}


def _apply(*findings: dict[str, Any]) -> Any:
    data = {**assessment(), 'findings': list(findings)}
    return apply_evidence_review(ledger(), subject=ReviewSubject(COMMIT, DIGEST, OBLIGATIONS),
                                 proposal=CoverageAssessmentProposal.model_validate(data), reviewer_inputs=INPUTS)


def test_a_criterion_id_in_affected_ids_is_refused_naming_the_finding_the_id_and_the_rule() -> None:
    with pytest.raises(FindingValidationError) as refused:
        _apply(_finding(['c00-skills-wiring']), _finding(['S9f138e018ef62d8a', 'env-check-bundle']))

    assert refused.value.code == 'review_findings_invalid'
    assert refused.value.location == ('assessment', 'findings', '1', 'affected_ids')
    message = str(refused.value)
    assert 'finding 1 names S9f138e018ef62d8a' in message and 'env-check-bundle' not in message
    assert message.endswith(UNKNOWN_OBLIGATION_GUIDANCE) and 'never scope criterion ids' in message
    [feedback] = _declaration_feedback(refused.value, SimpleNamespace(), SimpleNamespace())  # type: ignore[arg-type]
    assert feedback['location'] == ['assessment', 'findings', '1', 'affected_ids']


def test_record_ids_alone_are_admitted() -> None:
    result = _apply(_finding(['env-check-bundle', 'c00-bundle-check']), _finding([]))
    assert len(result.records) == 4


def test_an_unread_citation_names_the_finding_and_the_path() -> None:
    with pytest.raises(FindingValidationError) as refused:
        _apply({**_finding(['env-check-bundle']), 'sources': ['guide', 'Gemfile.lock']})
    assert refused.value.code == 'review_citations_invalid'
    assert refused.value.location == ('assessment', 'findings', '0', 'sources')
    assert 'Gemfile.lock' in str(refused.value)


BARE = json.dumps({'code': 'review_findings_invalid', 'guidance': 'finding adjudication is incomplete or invalid',
                   'location': []})


class Varying(ScriptedTransport):
    """The reviewer changes its reply every turn; admission's refusal names no id."""

    async def turn(self, messages: Any, tools: Any, **kwargs: Any) -> Reply:
        self.requests.append({'messages': messages.copy()})
        # A new reply each turn: two replies alternating would be the cycle stop's (maintainer ruling 2026-12-07).
        text = json.dumps({'accepted': True, 'turn': len(self.requests)})
        return Reply([{'type': 'text', 'text': text}], [], Usage(input=10, output=5), 'end_turn')


async def _refuse(answer: Any) -> list[AdmissionIssue]:
    return [AdmissionIssue('review_findings_invalid', BARE)]


def _repair_budget() -> AttemptBudget:
    budget = AttemptBudget(max_calls=6, max_schema_repairs=16)
    budget.repair_triage = object()  # type: ignore[assignment]
    return budget


@pytest.mark.asyncio
async def test_an_id_less_refusal_to_changing_replies_is_not_a_repeat() -> None:
    budget = _repair_budget()
    transport = Varying('')
    schema = {'type': 'object', 'properties': {'accepted': {'type': 'boolean'}, 'turn': {'type': 'integer'}},
              'required': ['accepted']}
    refused: list[Any] = []

    async def refuse(answer: Any) -> list[AdmissionIssue]:
        refused.append(answer)
        return await _refuse(answer)

    await NareRuntime(transport=transport).run(replace(request(refuse), budget=budget, answer_schema=schema))
    assert len(transport.requests) == 6 and not budget.repeated_refusals
    assert len(refused) == 6  # every reply reached admission and drew the id-less refusal


@pytest.mark.asyncio
async def test_an_id_less_refusal_to_an_unchanged_reply_still_stops() -> None:
    budget = _repair_budget()
    transport = ScriptedTransport('{"accepted": true}')
    result = await NareRuntime(transport=transport).run(replace(request(_refuse), budget=budget))
    assert result.hold_code == 'attempt_schema_limit' and len(transport.requests) == 3
    assert budget.repeated_refusals[0]['codes'] == ['review_findings_invalid']
