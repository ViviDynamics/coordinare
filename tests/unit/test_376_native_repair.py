"""Both delta and full domain repairs stay on native sessions and preserve frozen work."""
from __future__ import annotations

import json
from typing import Any

import pytest
from nare import Reply, Usage

from coordinare.services.agent_runtime.checkpoint import CheckpointStore
from coordinare.services.agent_runtime.nare_runtime import NareRuntime
from coordinare.services.environment_agent import EnvironmentAgentContext
from coordinare.services.environment_attempt import AttemptBudget
from tests.unit.scope_chat_fixture import FixtureAssertionError
from tests.unit.test_353_delta_repair import delta_run
from tests.unit.test_353_discovery_repair import PATH, assessment, candidate
from tests.unit.test_353_scope_contract import criterion, proposal, review
from tests.unit.test_376_bootstrap_phases import PhaseTransport


def repair_assessment(context: dict[str, Any], *, retained: bool = False) -> dict[str, Any]:
    answer = assessment(candidate(), retained=retained)
    expected = sorted(record['id'] for key in ('requirements', 'checks') for record in context['manifest'][key])
    assert context['permitted_manifest_ids'] == expected
    proof = context['approval_requirements']
    assert proof['root_changes'] == {'version': ['version']}
    assert proof['eligible_commands'] == {
        key: [{'positions': list(range(1, count + 1)), 'command_ids': ['version']}]
        for key, count in proof['observation_counts'].items()}
    answer['assessment'].update(root_fixes={'version': {
        'changed_id': 'version', 'reason': 'Extends the allowed startup time.'}},
        outcome_evidence={key: [{'command_id': 'version', 'excerpt': 'zog',
            'demonstrates': 'Invokes the documented CLI.'}] * count
            for key, count in proof['observation_counts'].items()})
    return answer


@pytest.mark.asyncio
async def test_native_scope_revision_still_answers_assigned_findings() -> None:
    from coordinare.services.environment_agent import unavailable_legacy_chat
    from tests.unit.test_353_scope_contract import closure, objection, revision, run

    budget = AttemptBudget(max_schema_repairs=0)
    reviews = iter([objection(), closure()])

    class Runtime:
        async def run(self, req: Any) -> Any:
            if req.identity.phase == 'scope_revision':
                assert '"finding_responses":[]' not in req.instructions
                assert '"affected_ids":[]' in req.instructions
                assert 'each assigned open finding' in req.instructions
                assert budget.scope_findings and budget.scope_findings.open_ids() == ['F0001']
                assert budget.scope_definition
                context = {'scope_definition': budget.scope_definition.model_dump(mode='json')}
                answer = revision()([{}, {'content': json.dumps(context)}])
            elif req.identity.role == 'author':
                answer = proposal(criterion())
            else:
                answer = next(reviews)
            return await NareRuntime(transport=PhaseTransport(answer, read_path='guide')).run(req)

    budget.agent_context = EnvironmentAgentContext(Runtime(), 'scope-revision', 'a' * 64)
    result = await run(unavailable_legacy_chat, budget=budget)
    assert budget.scope_revisions == 1
    assert [response['finding_id'] for response in budget.scope_responses] == ['F0001']
    assert result.finding_ledger.open_ids() == []


@pytest.mark.asyncio
@pytest.mark.parametrize(('fallback', 'revise'), [(None, False), ('schema', False), ('domain', False), ('review', False), (None, True)])
async def test_native_delta_restores_frozen_checks_and_full_escalation_stays_native(
    tmp_path: Any, fallback: str | None, revise: bool,
) -> None:
    budget = AttemptBudget(max_schema_repairs=1, max_calls=64)
    authored = []
    identities = []
    class Runtime:
        async def run(self, req: Any) -> Any:
            identities.append(req.identity)
            assigned = revise and req.identity.phase == 'discovery' and len(authored) == 1
            if assigned:
                assert '"finding_responses":[]' not in req.instructions
                assert 'required_finding_ids' in req.instructions
                assert 'credential names' in req.instructions and 'consuming' in req.instructions
            elif req.identity.role == 'author':
                key, = set(req.answer_schema['required']) - {'finding_responses'}
                if key == 'scope':
                    from tests.unit.test_376_bootstrap_stages import check_scope_example
                    check_scope_example(req.instructions)
                else:
                    layout = {key: {}, 'finding_responses': []}
                    assert json.dumps(layout, separators=(',', ':')) in req.instructions
                assert 'each assigned open finding' in req.instructions

            class Repair(PhaseTransport):
                async def turn(self, messages: Any, tools: Any, *, tool_choice: str | None = None) -> Reply:
                    try:
                        return await self.answer_turn(messages, tools, tool_choice=tool_choice)
                    except Exception as exc:
                        raise FixtureAssertionError(f'{req.identity.phase}: {type(exc).__name__}: {exc}') from exc

                async def answer_turn(self, messages: Any, tools: Any, *, tool_choice: str | None = None) -> Reply:
                    reply = await super().turn(messages, tools, tool_choice=tool_choice)
                    if reply.stop_reason != 'end_turn':
                        return reply
                    packet = json.loads(''.join(self.packet_pages[k] for k in sorted(self.packet_pages)))
                    context = json.loads(packet['context'][0]['content']) if 'context' in packet else packet
                    if req.identity.phase == 'scope_author':
                        answer = proposal(criterion(PATH))
                    elif req.identity.phase == 'scope_review':
                        answer = review(sources=[PATH])
                    elif req.identity.role == 'reviewer' and fallback == 'review' and authored == ['delta']:
                        # The new timeout has been checkpointed but has never run. Fail this review twice.
                        assert budget.coverage_manifest.checks[0].timeout_seconds == 600
                        answer = {}
                    elif req.identity.role == 'reviewer' and revise and len(authored) == 1:
                        answer = assessment(candidate(), 'revise')
                        answer['assessment']['findings'][0]['affected_ids'] = ['version']
                    elif req.identity.role == 'reviewer':
                        assert 'assessment.root_fixes' in req.instructions
                        assert 'assessment.root_fixes' in context['approval_requirements']['instruction']
                        assert 'Omit root_fixes' not in req.instructions
                        answer = repair_assessment(context, retained=revise)
                        issues = await req.diagnose({'assessment': dict(answer['assessment'], outcome_evidence={})})
                        assert any(issue.code == 'review_outcome_count' for issue in issues)
                    else:
                        assert packet['permitted_manifest_ids'] == ['other', 'tool', 'version']
                        assert packet['required_finding_ids'] == (['F0001'] if assigned else [])
                        mapping = {c.id: ['version'] for c in budget.scope_contract.definition.criteria}
                        if 'repair_delta' in context:
                            authored.append('delta')
                            if fallback == 'domain':
                                mapping = {identifier: ['missing-check'] for identifier in mapping}
                            answer = {} if fallback == 'schema' else {'manifest_delta': {'criterion_checks': mapping, 'checks': [
                                {'id': 'other', 'argv': ['zog', '--changed'], 'required': False},
                                # The failed check's timeout grows: left as it ran, the daemon refuses it.
                                {'id': 'version', 'argv': ['zog', '--version'], 'required': True,
                                 'timeout_seconds': 720 if assigned else 600}]},
                                'finding_responses': [{'finding_id': 'F0001', 'sources': [PATH],
                                    'rationale': 'Allow the complete startup interval.', 'affected_ids': ['version']}]
                                    if assigned else []}
                        else:
                            authored.append('full')
                            full = candidate()
                            full['checks'][0]['timeout_seconds'] = 600
                            full['checks'].append({'id': 'other', 'argv': ['zog', '--other'], 'required': False})
                            full['criterion_checks'] = mapping
                            answer = {'manifest': full, 'finding_responses': []}
                    return Reply([{'type': 'text', 'text': json.dumps(answer)}], [], Usage(input=100, output=20), 'end_turn')
            return await NareRuntime(transport=Repair({}, read_path=PATH)).run(req)
    budget.agent_context = EnvironmentAgentContext(runtime=Runtime(), attempt_id='repair', model_config_digest='a'*64,
        checkpoint_store=CheckpointStore(tmp_path))
    async def legacy(*args: Any, **kwargs: Any) -> str:
        raise FixtureAssertionError('Delta-to-full repair invoked the old chat transport')
    manifest, assessed = await delta_run(legacy, budget=budget, executed=fallback != 'review')
    assert assessed.verdict == 'accept' and assessed.manifest_digest == manifest.digest()
    assert [check.argv for check in manifest.checks if check.id == 'other'] == [['zog', '--other']]
    assert bool(budget.delta_fallback) is bool(fallback)
    if fallback == 'review':
        assert authored == ['delta', 'full']
        assert budget.reviewer_schema_repairs == 1
    else:
        assert authored == (['delta', 'delta', 'full'] if fallback else ['delta'] * (1 + int(revise)))
    assert budget.delta_revisions == int(revise)
    assert budget.schema_repairs == int(fallback in {'schema', 'domain'})
    assert any(identity.role == 'reviewer' for identity in identities)
    if fallback:
        assert budget.delta_fallback_code == 'attempt_schema_limit'
    if fallback == 'domain':
        assert 'scope_required_check_mapping' in budget.validation_codes


def test_review_refuses_a_draft_that_does_not_match_the_failure_digest():
    from types import SimpleNamespace

    from coordinare_service_inference.environment.models import (
        CheckResult,
        EnvironmentManifest,
        VerificationReport,
    )

    from coordinare.services.environment_attempt import EnvironmentDiscoveryError
    from coordinare.services.environment_discovery import _review_requirements
    from coordinare.services.environment_repair_triage import triage_failure
    from tests.unit.test_351_environment_discovery import candidate as prior_candidate

    failed = EnvironmentManifest.model_validate(prior_candidate())
    report = VerificationReport(manifest_digest=failed.digest(), results=[
        CheckResult(id='version', status='fail', required=True, exit_code=1, duration_seconds=1, output='Timed out')])
    draft = failed.model_copy(deep=True)
    draft.checks[0].argv.append('--retry')
    attempt = SimpleNamespace(budget=SimpleNamespace(agent_context=object(), repair_triage=triage_failure(failed, report)),
                              prior_manifests=[draft], options=SimpleNamespace(previous_manifest=draft))
    with pytest.raises(EnvironmentDiscoveryError) as caught:
        _review_requirements(attempt, draft)
    assert caught.value.code == 'repair_triage_stale'
