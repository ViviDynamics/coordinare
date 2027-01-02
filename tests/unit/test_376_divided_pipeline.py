"""Divided native construction preserves global ownership and complete final coverage."""
from __future__ import annotations

import json
from typing import Any

import pytest
from nare import Reply, Usage

from coordinare.services.agent_runtime.checkpoint import CheckpointStore
from coordinare.services.agent_runtime.nare_runtime import NareRuntime
from coordinare.services.environment_agent import EnvironmentAgentContext
from coordinare.services.environment_attempt import AttemptBudget
from coordinare.services.environment_discovery import discover_and_review
from coordinare.services.environment_discovery_prompts import EXECUTION_RULES
from tests.unit.scope_chat_fixture import FixtureAssertionError
from tests.unit.test_351_environment_discovery import CAPABILITIES
from tests.unit.test_353_shard_scope import COMMIT, ENTRIES, LIMITS, SOURCES, Router, criterion
from tests.unit.test_353_sharded_executable import global_part
from tests.unit.test_376_bootstrap_phases import PhaseTransport


@pytest.mark.parametrize('weights, expected', [
    ([5, 4, 13, 3], [[5, 4], [13], [3]]),
    ([4, 4, 2, 6, 6, 2], [[4, 4, 2], [6, 6], [2]]),
])
def test_long_review_keeps_whole_criteria_and_one_decision_owner(weights, expected):
    from types import SimpleNamespace

    from coordinare.services.environment_review_evidence import observation_count
    from coordinare.services.environment_shard_construction import (
        check_groups,
        review_groups,
        review_owners,
        single_author_review,
    )
    from tests.unit.test_353_finding_reach import record
    from tests.unit.test_353_sharded_executable import make_criterion, scope_of

    criteria = [make_criterion(index, needs=count - 1) for index, count in enumerate(weights)]
    scope = scope_of(criteria)
    author = single_author_review(scope)
    assert author is not None
    for group in [author, *check_groups(scope)]:
        shared = group.prefix + 'render'
        last = group.prefix + 'publish'
        mapping = {item.id: [shared] for item in criteria}
        mapping[criteria[-1].id].append(last)
        groups = review_groups([group], mapping)
        assert [[observation_count(item) for item in batch.criteria] for batch in groups] == expected
        assert [item for batch in groups for item in batch.criteria] == criteria
        ledger = SimpleNamespace(records=[record('F0001', shared, last), record('F0002', last)])
        assert review_owners(ledger, groups) == {groups[0].review_key: ['F0001'], groups[-1].review_key: ['F0002']}


@pytest.mark.asyncio
async def test_divided_native_authoring_merges_all_criteria_without_global_mapping(tmp_path: Any) -> None:
    await run_divided_pipeline(tmp_path, needs=0)


@pytest.mark.asyncio
async def test_dense_reviews_cover_every_outcome_once_through_the_native_runtime(tmp_path: Any) -> None:
    await run_divided_pipeline(tmp_path, needs=3)


async def run_divided_pipeline(tmp_path: Any, *, needs: int) -> None:
    class ManyCriteria(Router):
        def author(self, messages: Any, user: Any) -> dict[str, Any]:
            path = next(s for s in self.plan.shards if user['shard']['id'].startswith(s.id)).paths[0]
            duties = [{**criterion(path, f'{path} duty {i}'), 'runtime_needs': [f'worker {j}' for j in range(needs)]}
                      for i in range(10)]
            return {'shard_summary': {'criteria': duties,
                                     'cross_references': [], 'questions': []}}
    router = ManyCriteria()
    phases = []
    briefed: list[str] = []
    review_ids: list[list[str]] = []
    reviewed: list[str] = []
    budget = AttemptBudget(max_calls=256)
    class Runtime:
        async def run(self, req: Any) -> Any:
            phases.append(req.identity.phase)
            if '"tool":"read_file"' in req.instructions:
                raise FixtureAssertionError('Native role advertised old transport')
            class Routed(PhaseTransport):
                async def turn(self, messages: Any, tools: Any, *, tool_choice: str | None = None) -> Reply:
                    reply = await super().turn(messages, tools, tool_choice=tool_choice)
                    if reply.stop_reason != 'end_turn':
                        return reply
                    packet = json.loads(''.join(self.packet_pages[k] for k in sorted(self.packet_pages)))
                    original = [{'role': 'system', 'content': req.instructions}, *packet['context'],
                                {'role': 'user', 'content': '{}'}]
                    content = json.loads(packet['context'][0]['content'])
                    if req.identity.phase.startswith('scope_'):
                        answer = json.loads(await router(original, response_schema=req.answer_schema))
                    elif req.identity.phase == 'discovery':
                        assert 'criterion_checks maps every required criterion ID' not in req.instructions
                        answer = {'manifest': global_part(requirements=[{'id': 'tool', 'description': 'Fixture tool',
                            'source': 'README.md', 'checks': ['toolchain'], 'required': True}]), 'finding_responses': []}
                    elif req.identity.phase == 'executable_checks':
                        # Check authors are told where checks run (read-only {cache}, writes under {scratch}).
                        assert content['execution_rules'] == EXECUTION_RULES
                        briefed.append(content['check_id_prefix'])
                        check = content['check_id_prefix'] + 'smoke'
                        answer = {'shard_checks': {'checks': [{'id': check, 'argv': ['fixture-smoke']}],
                            'criterion_checks': {c['id']: [check] for c in content['assigned_criteria']}}}
                    else:
                        own = content['own']
                        if not self.read_path:
                            self.read_path = own['mandatory_evidence'][0]['path']
                            return await super().turn(messages, tools, tool_choice=tool_choice)
                        review_ids.append(own['permitted_manifest_ids'])
                        answer = {'assessment': {'verdict': 'accept', 'rationale': 'Independent fixture review',
                            'sources': [own['mandatory_evidence'][0]['path']], 'findings': [], 'decisions': [],
                            'capability_unavailable': False}}
                        counts = own['approval_requirements']['observation_counts']
                        assert sum(counts.values()) <= 12
                        assert 'Omit root_fixes' in req.instructions
                        assert 'Omit root_fixes' in own['approval_requirements']['instruction']
                        assert '"root_fixes":{}' not in req.instructions
                        fields = req.answer_schema['$defs']['CoverageAssessmentProposal']['properties']
                        assert list(fields)[-1] == 'outcome_evidence'
                        assert fields['outcome_evidence']['additionalProperties']['type'] == 'array'
                        assert not any(key in json.dumps(req.answer_schema) for key in counts)
                        assert fields['root_fixes']['additionalProperties'] is False
                        assert fields['root_fixes']['properties'] == {}
                        reviewed.extend(counts)
                        choices = own['approval_requirements']['eligible_commands']
                        assert choices.keys() == counts.keys()
                        for key in counts:
                            assert choices[key][0]['command_ids'] == own['part']['criterion_checks'][key]
                        issues = await req.diagnose(answer)
                        assert any(issue.code == 'review_outcome_count' for issue in issues) == bool(counts)
                        answer['assessment']['outcome_evidence'] = {
                            key: [{'command_id': own['part']['criterion_checks'][key][0], 'excerpt': 'fixture-smoke',
                                   'demonstrates': 'Exercises the fixture workflow.'}] * count for key, count in counts.items()}
                        misplaced = {**answer['assessment']['outcome_evidence'], 'root_fixes': {}}
                        issue, = await req.diagnose({'assessment': dict(answer['assessment'], outcome_evidence=misplaced)})
                        assert issue.code == 'review_unassigned_criterion' and 'Omit root_fixes' in issue.message
                        assert await req.diagnose(answer) == []
                    return Reply([{'type': 'text', 'text': json.dumps(answer)}], [], Usage(input=100, output=20), 'end_turn')
            result = await NareRuntime(transport=Routed({})).run(req)
            if result.status != 'accepted':
                raise FixtureAssertionError(f'{req.identity.phase}: {result.hold_code}')
            return result
    budget.agent_context = EnvironmentAgentContext(runtime=Runtime(), attempt_id='divided',
        model_config_digest='a'*64, checkpoint_store=CheckpointStore(tmp_path))
    async def fetch(path: str) -> str:
        return SOURCES[path]
    async def legacy(*args: Any, **kwargs: Any) -> str:
        raise FixtureAssertionError('Divided pipeline invoked legacy chat')
    manifest, review = await discover_and_review(symphony_name='suite', commit=COMMIT, paths=list(SOURCES),
        entries=ENTRIES, fetch=fetch, chat=legacy, capabilities=CAPABILITIES, budget=budget, limits=LIMITS)
    assert review.verdict == 'accept' and review.manifest_digest == manifest.digest()
    assert briefed, 'no check author was briefed'
    assert len(manifest.scope_contract.definition.criteria) > 25
    assert set(manifest.criterion_checks) == {c.id for c in manifest.scope_contract.definition.criteria}
    assert phases.count('executable_checks') >= 2 and phases.count('review') >= 3
    assert sorted(reviewed) == sorted(manifest.criterion_checks)
    if needs:
        assert phases.count('review') > phases.count('executable_checks') + 1
    # Identical smoke checks can be merged. Review the IDs that survived the merge.
    expected = sorted(record.id for record in [*manifest.requirements, *manifest.checks])
    assert review_ids == [expected] * phases.count('review')
    assert budget.schema_repairs == 0
