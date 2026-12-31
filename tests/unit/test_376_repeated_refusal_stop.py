"""Dettmore resume-012k: both repair phases spent their sixteen corrections on one refusal repeated unchanged.

The delta drew the same scope_required_check_mapping refusal on criterion S9f138 seven times in a row (and three more
after one other refusal), and the full repair the same execution_command_changed naming sixteen passing commands
twelve times in a row. Each correction after the second added nothing the author had not already been told.

Maintainer ruling (2026-12-06): a native repair phase that receives the same refusal (the same codes and ids) three
times in a row stops early, exactly as if its corrections had run out: a delta falls back to the full repair, and the
full repair holds with attempt_schema_limit. The stop is recorded (validation code repeated_refusal, the attempt's
repeated_refusals diagnostic and the hold's detail), as the three-flat-rounds review stop is. Only charged corrections
count: an uncharged one (a strictly improving reply or a prerequisite reminder) never counts towards the three.
"""
from __future__ import annotations

import json
from dataclasses import replace
from typing import Any

import pytest
from nare import Reply, Usage

from coordinare.services.agent_runtime.checkpoint import CheckpointStore
from coordinare.services.agent_runtime.models import AdmissionIssue
from coordinare.services.agent_runtime.nare_runtime import REPEATED_REFUSAL_LIMIT, NareRuntime
from coordinare.services.environment_agent import EnvironmentAgentContext
from coordinare.services.environment_attempt import AttemptBudget, EnvironmentDiscoveryError
from tests.unit.scope_chat_fixture import FixtureAssertionError
from tests.unit.test_353_delta_repair import delta_run
from tests.unit.test_353_discovery_repair import PATH, candidate
from tests.unit.test_353_scope_contract import criterion, proposal, review
from tests.unit.test_376_agent_runtime import ScriptedTransport, request
from tests.unit.test_376_bootstrap_phases import PhaseTransport
from tests.unit.test_376_native_repair import repair_assessment

S9F138 = json.dumps({'code': 'scope_required_check_mapping', 'location': ['criterion_checks'],
                     'invalid_criteria': ['S9f138e018ef62d8a'], 'invalid_check_ids': ['c00-bundle-check'],
                     'missing_criteria': [], 'unexpected_keys': 0})
CHANGED = json.dumps({'code': 'execution_command_changed', 'location': [],
                      'fixed_records': {'env-check-node': {}, 'postgres-pg17-health': {}}})


class Replies(ScriptedTransport):
    """The author answers the same proposal every turn; only admission's refusals differ."""

    async def turn(self, messages: Any, tools: Any, *, tool_choice: str | None = None) -> Reply:
        self.requests.append({'messages': messages.copy()})
        return Reply([{'type': 'text', 'text': '{"accepted": true}'}], [], Usage(input=10, output=5), 'end_turn')


def _repair_budget(**limits: Any) -> AttemptBudget:
    budget = AttemptBudget(**{'max_calls': 40, 'max_schema_repairs': 16, **limits})
    budget.repair_triage = object()  # type: ignore[assignment]  # any repair: the phase only asks whether there is one
    return budget


def _refusing(*messages: str) -> Any:
    """Admission refuses with ``messages`` in turn (the last repeats)."""
    calls: list[int] = []

    async def check(answer: Any) -> list[AdmissionIssue]:
        message = messages[min(len(calls), len(messages) - 1)]
        calls.append(1)
        return [AdmissionIssue(json.loads(message)['code'], message)]
    return check


@pytest.mark.asyncio
async def test_a_repair_phase_refused_the_same_way_three_times_stops_as_its_corrections_would() -> None:
    budget = _repair_budget()
    transport = Replies('')
    result = await NareRuntime(transport=transport).run(replace(request(_refusing(S9F138)), budget=budget))

    assert result.status == 'held' and result.hold_code == 'attempt_schema_limit'
    assert len(transport.requests) == REPEATED_REFUSAL_LIMIT == 3
    assert budget.reviewer_schema_repairs == 2  # the third refusal is not answered, as a spent allowance's is not
    assert 'repeated_refusal' in budget.validation_codes
    assert budget.repeated_refusals == [{'phase': 'review', 'role': 'reviewer', 'codes': ['scope_required_check_mapping'],
                                         'ids': ['S9f138e018ef62d8a', 'c00-bundle-check'], 'count': 3}]
    assert result.hold_detail is not None and 'scope_required_check_mapping' in result.hold_detail
    assert 'c00-bundle-check' in result.hold_detail
    assert budget.summary()['repeated_refusals'] == budget.repeated_refusals


@pytest.mark.asyncio
async def test_alternating_refusals_never_stop_early() -> None:
    """Alternating refusals to replies that change every turn. The same reply drawing the same refusal three times,
    in a row or not, is the cycle stop's (test_376_repeated_refusal_cycle, maintainer ruling 2026-12-07)."""
    class Changing(ScriptedTransport):
        async def turn(self, messages: Any, tools: Any, *, tool_choice: str | None = None) -> Reply:
            self.requests.append({'messages': messages.copy()})
            text = json.dumps({'accepted': True, 'turn': len(self.requests)})
            return Reply([{'type': 'text', 'text': text}], [], Usage(input=10, output=5), 'end_turn')

    budget = _repair_budget(max_calls=7)
    transport = Changing('')
    alternating = [S9F138, CHANGED] * 4
    result = await NareRuntime(transport=transport).run(replace(request(_refusing(*alternating)), budget=budget))

    assert result.hold_code != 'attempt_schema_limit' or budget.schema_repairs == budget.max_schema_repairs
    assert len(transport.requests) == 7 and not budget.repeated_refusals
    assert 'repeated_refusal' not in budget.validation_codes


@pytest.mark.asyncio
async def test_a_phase_outside_a_repair_spends_its_allowance_as_before() -> None:
    budget = AttemptBudget(max_calls=40, max_schema_repairs=4)
    transport = Replies('')
    result = await NareRuntime(transport=transport).run(replace(request(_refusing(S9F138)), budget=budget))

    assert result.hold_code == 'attempt_schema_limit' and budget.reviewer_schema_repairs == 4
    assert not budget.repeated_refusals and result.hold_detail is None


@pytest.mark.asyncio
async def test_an_uncharged_correction_never_counts_towards_the_three() -> None:
    """Two refusals, then one of them alone: strictly improving, so uncharged. Three more of that one follow."""
    both = json.dumps({'code': 'obligation_removed', 'location': [], 'ids': ['env-check-bundle-r1']})
    budget = _repair_budget()
    transport = Replies('')
    calls: list[int] = []

    async def check(answer: Any) -> list[AdmissionIssue]:
        calls.append(1)
        if len(calls) == 1:
            return [AdmissionIssue('obligation_removed', both), AdmissionIssue('scope_required_check_mapping', S9F138)]
        return [AdmissionIssue('scope_required_check_mapping', S9F138)]

    result = await NareRuntime(transport=transport).run(replace(request(check), budget=budget))

    assert 'correction_progress' in budget.validation_codes  # the second reply's correction was uncharged
    # Replies 2 to 5 are refused alike; reply 2's correction is uncharged, so the stop comes on reply 5, not 4.
    assert result.hold_code == 'attempt_schema_limit' and len(transport.requests) == 5
    assert budget.repeated_refusals and budget.repeated_refusals[0]['codes'] == ['scope_required_check_mapping']


def _native_repair(tmp_path: Any, budget: AttemptBudget, authored: list[str], *, full_refused: bool) -> None:
    """A native delta (and full repair) author whose every reply maps the criterion to a check that does not exist."""
    class Runtime:
        async def run(self, req: Any) -> Any:
            class Repair(PhaseTransport):
                async def turn(self, messages: Any, tools: Any, *, tool_choice: str | None = None) -> Reply:
                    reply = await super().turn(messages, tools, tool_choice=tool_choice)
                    if reply.stop_reason != 'end_turn':
                        return reply
                    packet = json.loads(''.join(self.packet_pages[k] for k in sorted(self.packet_pages)))
                    context = json.loads(packet['context'][0]['content']) if 'context' in packet else packet
                    if req.identity.phase == 'scope_author':
                        answer = proposal(criterion(PATH))
                    elif req.identity.phase == 'scope_review':
                        answer = review(sources=[PATH])
                    elif req.identity.role == 'reviewer':
                        answer = repair_assessment(context)
                    else:
                        criteria = [c.id for c in budget.scope_contract.definition.criteria]
                        refused = {identifier: ['missing-check'] for identifier in criteria}
                        if 'repair_delta' in context:
                            authored.append('delta')
                            answer = {'manifest_delta': {'criterion_checks': refused, 'checks': [
                                {'id': 'version', 'argv': ['zog', '--version'], 'required': True, 'timeout_seconds': 600}]},
                                'finding_responses': []}
                        else:
                            authored.append('full')
                            full = candidate()
                            full['criterion_checks'] = refused if full_refused else {i: ['version'] for i in criteria}
                            full['checks'][0]['timeout_seconds'] = 600
                            answer = {'manifest': full, 'finding_responses': []}
                    return Reply([{'type': 'text', 'text': json.dumps(answer)}], [], Usage(input=100, output=20),
                                 'end_turn')
            return await NareRuntime(transport=Repair({}, read_path=PATH)).run(req)
    budget.agent_context = EnvironmentAgentContext(runtime=Runtime(), attempt_id='repair', model_config_digest='a' * 64,
                                                   checkpoint_store=CheckpointStore(tmp_path))


async def _legacy(*args: Any, **kwargs: Any) -> str:
    raise FixtureAssertionError('the repair invoked the old chat transport')


@pytest.mark.asyncio
async def test_a_delta_refused_alike_three_times_falls_back_to_the_full_repair(tmp_path: Any) -> None:
    budget = AttemptBudget(max_schema_repairs=16, max_calls=64)
    authored: list[str] = []
    _native_repair(tmp_path, budget, authored, full_refused=False)
    manifest, assessed = await delta_run(_legacy, budget=budget, executed=True)

    assert assessed.verdict == 'accept' and assessed.manifest_digest == manifest.digest()
    assert authored == ['delta', 'delta', 'delta', 'full']
    assert budget.delta_fallback is True and budget.delta_fallback_code == 'attempt_schema_limit'
    assert budget.delta_fallback_detail is not None and 'scope_required_check_mapping' in budget.delta_fallback_detail
    assert [entry['codes'] for entry in budget.repeated_refusals] == [['scope_required_check_mapping']]


@pytest.mark.asyncio
async def test_a_full_repair_refused_alike_three_times_holds_with_its_usual_code(tmp_path: Any) -> None:
    budget = AttemptBudget(max_schema_repairs=16, max_calls=64)
    authored: list[str] = []
    _native_repair(tmp_path, budget, authored, full_refused=True)
    with pytest.raises(EnvironmentDiscoveryError) as held:
        await delta_run(_legacy, budget=budget, executed=True)

    assert held.value.code == 'attempt_schema_limit'
    assert authored == ['delta'] * 3 + ['full'] * 3
    assert budget.error_detail is not None and 'times in a row' in budget.error_detail
    assert len(budget.repeated_refusals) == 2
