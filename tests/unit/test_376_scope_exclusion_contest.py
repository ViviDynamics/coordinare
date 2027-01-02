"""An executable review is shown what the reviewed scope left out, and contests an exclusion only through the scope.

Dettmore native-055 (maintainer ruling 2027-01-01): executable reviewers never saw the scope's exclusions. One that
found an excluded workflow uncovered raised a coverage finding no manifest author could resolve, and the attempt
spent its revisions on it. The manifest owes an exclusion nothing; one a reviewer judges wrong is contested by its
identifier, the scope is reopened for its own reviewer to rule, and that happens once in an attempt.
"""
from __future__ import annotations

import json
from types import SimpleNamespace
from typing import Any

import pytest
from coordinare_service_inference.environment.models import (
    MAX_SCOPE_CONTESTS,
    CoverageAssessmentProposal,
)
from nare import Reply, Usage

from coordinare.services.agent_runtime.checkpoint import CheckpointStore
from coordinare.services.agent_runtime.nare_runtime import NareRuntime
from coordinare.services.environment_agent import EnvironmentAgentContext
from coordinare.services.environment_attempt import AttemptBudget
from coordinare.services.environment_construction import ScopeReopenedError
from coordinare.services.environment_discovery import _reopen_for_release, discover_and_review
from coordinare.services.environment_repair import begin_attempt, save_attempt
from coordinare.services.environment_response_schema import final_response_schema
from coordinare.services.environment_scope import _ResponseReferenceError
from coordinare.services.environment_scope_contest import (
    CONTEST_REVIEW_NOTE,
    EXCLUSIONS_NOTE,
    ContestRules,
    contest_errors,
    contest_grounds,
    contest_rules,
    contested,
    exclusions_packet,
    pending_contests,
    settle_contests,
)
from coordinare.services.environment_shard_construction import ReviewIds, validate_review_part
from coordinare.services.environment_shard_scope import AgentTask
from tests.unit.scope_chat_fixture import FixtureAssertionError
from tests.unit.test_351_environment_discovery import CAPABILITIES
from tests.unit.test_353_execution_repair import cache_fixture
from tests.unit.test_353_shard_scope import COMMIT, criterion
from tests.unit.test_353_sharded_executable import global_part
from tests.unit.test_376_bootstrap_phases import PhaseTransport
from tests.unit.test_376_declared_operations_scope import ENTRIES, LIMITS, SOURCES, Declared

RELEASE, NIGHTLY, UNIT = 'O' + '1' * 16, 'O' + '2' * 16, 'O' + '3' * 16


def operation(identifier: str, name: str, decision: str = 'excluded') -> SimpleNamespace:
    return SimpleNamespace(id=identifier, source='ci/pipeline.yml', name=name, decision=decision,
                           reason='publish_or_deploy' if decision == 'excluded' else None)


def definition() -> SimpleNamespace:
    return SimpleNamespace(
        operations=[operation(RELEASE, 'release'), operation(NIGHTLY, 'nightly'), operation(UNIT, 'unit', 'in_scope')],
        exclusions=[SimpleNamespace(path='docs', files=40, rationale='Prose only')])


def proposal(**changes: Any) -> dict[str, Any]:
    return {'assessment': {'findings': [], 'decisions': [], 'capability_unavailable': False, 'verdict': 'accept',
                           'rationale': 'Judged against the criteria it has', 'sources': ['a.md'], **changes}}


def test_a_review_is_shown_the_excluded_operations_and_areas_and_nothing_in_scope():
    budget = AttemptBudget()
    shown = exclusions_packet(definition(), budget)['scope_exclusions']
    assert shown == {'contest': 'open',
                     'operations': [
                         {'id': RELEASE, 'source': 'ci/pipeline.yml', 'name': 'release', 'reason': 'publish_or_deploy'},
                         {'id': NIGHTLY, 'source': 'ci/pipeline.yml', 'name': 'nightly', 'reason': 'publish_or_deploy'}],
                     'areas': [{'id': 'docs', 'files': 40}]}
    # A scope that excluded nothing adds nothing to a review's packet.
    assert exclusions_packet(SimpleNamespace(operations=[operation(UNIT, 'unit', 'in_scope')], exclusions=[]), budget) == {}
    assert 'not a finding' in EXCLUSIONS_NOTE and 'scope_contests' in EXCLUSIONS_NOTE


@pytest.mark.parametrize('close', ['ruled', 'pending', 'repair', 'delta', 'no_scope_review_left'])
def test_the_contest_is_open_once_and_never_in_a_repair(close):
    budget = AttemptBudget()
    assert contest_rules(definition(), budget) == ContestRules(frozenset({RELEASE, NIGHTLY, 'docs'}), True)
    if close == 'ruled':
        budget.exclusion_rulings = [RELEASE]
    elif close == 'pending':
        budget.exclusion_contests = [RELEASE]
    elif close == 'repair':
        budget.repair_triage = SimpleNamespace()
    elif close == 'delta':
        budget.repair_delta = True
    else:
        budget.scope_revisions = budget.max_scope_revisions
    assert not contest_rules(definition(), budget).open
    shown = exclusions_packet(definition(), budget)['scope_exclusions']
    assert shown['contest'] == 'closed'
    assert [item.get('ruled', False) for item in shown['operations']] == [close == 'ruled', False]


def test_a_contest_names_shown_exclusions_only_and_a_refusal_echoes_nothing_the_reviewer_wrote():
    rules = contest_rules(definition(), AttemptBudget())
    assert contest_errors([], None) == [] and contest_errors([RELEASE, 'docs'], rules) == []
    (invalid,) = contest_errors([RELEASE, 'the deploy job'], rules)
    assert invalid['code'] == 'review_contest_invalid' and invalid['contestable_ids'] == sorted([RELEASE, NIGHTLY, 'docs'])
    assert 'the deploy job' not in json.dumps(invalid)
    assert contest_errors([UNIT], rules)[0]['code'] == 'review_contest_invalid'  # in scope, so nothing to contest
    assert contest_errors([RELEASE, RELEASE], rules)[0]['code'] == 'review_contest_invalid'
    (closed,) = contest_errors([RELEASE], ContestRules(rules.ids, False))
    assert closed['code'] == 'review_contest_closed' and closed['location'] == ['assessment', 'scope_contests']
    assert contest_errors([RELEASE], None)[0]['code'] == 'review_contest_closed'
    assert CoverageAssessmentProposal.model_fields['scope_contests'].metadata[0].max_length == MAX_SCOPE_CONTESTS


def test_a_review_part_may_accept_the_manifest_and_contest_an_exclusion():
    inspection = SimpleNamespace(inputs={'a.md': 'a' * 64})
    rules = contest_rules(definition(), AttemptBudget())
    judged, _reads = validate_review_part(proposal(scope_contests=[RELEASE]), inspection=inspection, owned=[],
                                          capacity=4, known=ReviewIds(contests=rules))
    assert judged.verdict == 'accept' and judged.scope_contests == [RELEASE]
    for known in (ReviewIds(), ReviewIds(contests=ContestRules(rules.ids, False))):
        with pytest.raises(_ResponseReferenceError) as refused:
            validate_review_part(proposal(scope_contests=[RELEASE]), inspection=inspection, owned=[], capacity=4, known=known)
        assert [error['code'] for error in refused.value.errors] == ['review_contest_closed']


def test_the_answer_format_offers_a_contest_only_to_a_part_that_may_make_one():
    def fields(schema: dict[str, Any]) -> dict[str, Any]:
        return schema['$defs']['CoverageAssessmentProposal']['properties']

    assert 'scope_contests' not in fields(final_response_schema('assessment', review_decision_ids=[]))
    assert 'scope_contests' not in fields(AgentTask('assessment', lambda data: data).schema(final=True))
    offered = fields(AgentTask('assessment', lambda data: data, contest_ids=[RELEASE, 'docs']).schema(final=True))
    assert offered['scope_contests']['items'] == {'type': 'string', 'enum': [RELEASE, 'docs']}
    assert offered['scope_contests']['maxItems'] == MAX_SCOPE_CONTESTS
    assert list(offered)[-2:] == ['scope_contests', 'outcome_evidence']  # the evidence map is still written last


def test_a_contest_is_ruled_once_and_only_for_exclusions_this_scope_holds():
    budget = AttemptBudget()
    assert pending_contests({RELEASE, 'docs', UNIT, 'anything else'}, definition(), budget) == sorted([RELEASE, 'docs'])
    budget.exclusion_contests = [RELEASE, 'docs']
    assert contested(definition(), budget) == [
        {'id': RELEASE, 'source': 'ci/pipeline.yml', 'name': 'release', 'reason': 'publish_or_deploy'},
        {'id': 'docs', 'files': 40}]
    # A scope finding that answers a contest cites the entry-point file, or a file inside the contested area.
    assert contest_grounds(['ci/pipeline.yml'], definition(), budget)
    assert contest_grounds(['docs/guide/setup.md'], definition(), budget)
    assert not contest_grounds(['svc0/file0.txt', 'documents/a.md'], definition(), budget)
    assert not contest_grounds(['ci/pipeline.yml'], definition(), AttemptBudget())
    settle_contests(budget)
    assert budget.exclusion_contests == [] and budget.exclusion_rulings == sorted([RELEASE, 'docs'])
    assert pending_contests({RELEASE, NIGHTLY}, definition(), budget) == [NIGHTLY]
    assert 'stays excluded' in CONTEST_REVIEW_NOTE


@pytest.mark.asyncio
async def test_a_contest_reopens_the_scope_for_its_own_reviewer_and_is_charged_as_a_scope_review():
    budget = AttemptBudget()
    budget.scope_contract, budget.scope_phase = SimpleNamespace(), 'accepted'
    seen: list[list[str]] = []

    async def prepare() -> None:
        seen.append(list(budget.exclusion_contests))

    attempt = SimpleNamespace(budget=budget, construction=SimpleNamespace(prepare=prepare), scope_contests=[RELEASE])
    with pytest.raises(ScopeReopenedError):
        await _reopen_for_release(attempt, [])
    assert seen == [[RELEASE]] and attempt.scope_contests == []
    assert budget.scope_revisions == 1 and budget.scope_phase == 'review' and budget.scope_contract is None


def test_a_pending_contest_and_its_rulings_survive_a_restart(tmp_path):
    cache = cache_fixture(tmp_path)
    cache.bootstrap_commit_sha = COMMIT
    budget = begin_attempt(cache, LIMITS, outer_seconds=600)
    budget.exclusion_contests, budget.exclusion_rulings = [RELEASE], ['docs']
    save_attempt(cache, budget)
    resumed = begin_attempt(cache, LIMITS, outer_seconds=600)
    assert (resumed.exclusion_contests, resumed.exclusion_rulings) == ([RELEASE], ['docs'])


class ManyDeclared(Declared):
    """The declared-operations fixture, with enough criteria that the executable manifest is divided."""

    def __init__(self) -> None:
        super().__init__()
        self.merge_packets: list[dict[str, Any]] = []
        self.merge_systems: list[str] = []

    def author(self, messages: Any, user: Any) -> dict[str, Any]:
        paths = [item['path'] for item in user['shard_files']]
        if len(messages) == 2:
            return {'tool': 'read_files', 'paths': paths[:8]}
        return {'shard_summary': {'criteria': [criterion(paths[0], f'{paths[0]} duty {index}') for index in range(14)],
                                  'cross_references': [], 'questions': []}}

    def merge(self, messages: Any, user: Any) -> dict[str, Any]:
        self.merge_packets.append(user)
        self.merge_systems.append(messages[0]['content'])
        return super().merge(messages, user)


@pytest.mark.asyncio
async def test_a_contested_exclusion_is_ruled_by_the_scope_reviewer_once_and_the_manifest_is_then_accepted(tmp_path):
    router = ManyDeclared()
    phases: list[str] = []
    reviews: list[dict[str, Any]] = []
    budget = AttemptBudget(max_calls=1024)

    class Runtime:
        async def run(self, req: Any) -> Any:
            phases.append(req.identity.phase)

            class Routed(PhaseTransport):
                async def turn(self, messages: Any, tools: Any, *, tool_choice: str | None = None) -> Reply:
                    reply = await super().turn(messages, tools, tool_choice=tool_choice)
                    if reply.stop_reason != 'end_turn':
                        return reply
                    packet = json.loads(''.join(self.packet_pages[key] for key in sorted(self.packet_pages)))
                    original = [{'role': 'system', 'content': req.instructions}, *packet['context'],
                                {'role': 'user', 'content': '{}'}]
                    content = json.loads(packet['context'][0]['content'])
                    if req.identity.phase.startswith('scope_'):
                        answer = json.loads(await router(original, response_schema=req.answer_schema))
                    elif req.identity.phase == 'discovery':
                        answer = {'manifest': global_part(requirements=[{'id': 'tool', 'description': 'Fixture tool',
                            'source': 'README.md', 'checks': ['toolchain'], 'required': True}]), 'finding_responses': []}
                    elif req.identity.phase == 'executable_checks':
                        check = content['check_id_prefix'] + 'smoke'
                        # Distinct commands: identical ones are folded into a global check the fixture's global
                        # author would then have to keep when it builds the manifest again.
                        answer = {'shard_checks': {'checks': [{'id': check, 'argv': ['fixture-smoke', check]}],
                            'criterion_checks': {item['id']: [check] for item in content['assigned_criteria']}}}
                    else:
                        own, shared = content['own'], content['shared']
                        if not self.read_path:
                            self.read_path = own['mandatory_evidence'][0]['path']
                            return await super().turn(messages, tools, tool_choice=tool_choice)
                        shown = shared.get('scope_exclusions')
                        offered = 'scope_contests' in req.answer_schema['$defs']['CoverageAssessmentProposal']['properties']
                        reviews.append({'shown': shown, 'offered': offered, 'noted': EXCLUSIONS_NOTE in req.instructions})
                        counts = own['approval_requirements']['observation_counts']
                        answer = {'assessment': {
                            'verdict': 'accept', 'rationale': 'Independent fixture review',
                            'sources': [own['mandatory_evidence'][0]['path']], 'findings': [], 'decisions': [],
                            'capability_unavailable': False,
                            # Every part of the first review contests the excluded release job; none may afterwards.
                            **({'scope_contests': [shown['operations'][0]['id']]} if offered else {}),
                            'outcome_evidence': {
                                key: [{'command_id': own['part']['criterion_checks'][key][0], 'excerpt': 'fixture-smoke',
                                       'demonstrates': 'Exercises the fixture workflow.'}] * count
                                for key, count in counts.items()}}}
                    return Reply([{'type': 'text', 'text': json.dumps(answer)}], [], Usage(input=100, output=20), 'end_turn')
            result = await NareRuntime(transport=Routed({})).run(req)
            if result.status != 'accepted':
                raise FixtureAssertionError(f'{req.identity.phase}: {result.hold_code}')
            return result

    budget.agent_context = EnvironmentAgentContext(runtime=Runtime(), attempt_id='contest',
        model_config_digest='a' * 64, checkpoint_store=CheckpointStore(tmp_path))

    async def fetch(path: str) -> str:
        return SOURCES[path]

    async def legacy(*args: Any, **kwargs: Any) -> str:
        raise FixtureAssertionError('the divided pipeline invoked legacy chat')

    manifest, review = await discover_and_review(symphony_name='suite', commit=COMMIT, paths=list(SOURCES),
        entries=ENTRIES, fetch=fetch, chat=legacy, capabilities=CAPABILITIES, budget=budget, limits=LIMITS)

    release = next(item for item in manifest.scope_contract.definition.operations if item.name == 'release')
    assert review.verdict == 'accept' and review.manifest_digest == manifest.digest()
    # The first review was shown the exclusion with the contest open; after the ruling every part sees it closed.
    first = [item for item in reviews if item['offered']]
    later = [item for item in reviews if not item['offered']]
    assert first and later and all(item['noted'] for item in reviews)
    assert all(item['shown']['contest'] == 'open' and item['shown']['operations'][0]['id'] == release.id for item in first)
    assert all(item['shown']['contest'] == 'closed' and item['shown']['operations'][0].get('ruled') for item in later)
    # One scope review ruled on it, was told which exclusion is contested, and kept it excluded.
    assert budget.scope_revisions == 1 and budget.coverage_revisions == 0
    assert budget.exclusion_rulings == [release.id] and budget.exclusion_contests == []
    assert [packet.get('exclusion_contests') for packet in router.merge_packets] == [
        None, [{'id': release.id, 'source': 'ci/pipeline.yml', 'name': 'release', 'reason': 'publish_or_deploy'}]]
    assert [CONTEST_REVIEW_NOTE in system for system in router.merge_systems] == [False, True]
    assert release.decision == 'excluded'
    # The scope was reviewed again, then the manifest was authored and reviewed again against it.
    last_scope = max(index for index, phase in enumerate(phases) if phase.startswith('scope_'))
    assert 'review' in phases[:last_scope] and phases[last_scope + 1:].count('review') == len(later)


@pytest.mark.asyncio
async def test_the_scope_reviewer_may_overturn_a_contested_exclusion_on_the_file_it_already_read():
    """After an acceptance a new scope finding needs new grounds. A contest is one, for the contested operation only."""
    from coordinare_service_inference.environment.scope import (
        DECLARED_OPERATIONS_SCOPE,
        DeclaredOperation,
        DeclaredOperationProposal,
        ScopeDefinition,
        operation_id,
    )

    from coordinare.services.environment_scope import accepted_scope_review
    from tests.unit.test_376_accepted_scope_review import accepted, finding, inspection, judge

    budget, base, _target, _other = await accepted()
    declared = DeclaredOperationProposal(name='release', location='jobs.release', runs='Publishes the widget.',
                                         decision='excluded', reason='publish_or_deploy', rationale='Pushes an artifact.')
    release = DeclaredOperation(**declared.model_dump(), id=operation_id('nested/operations', declared),
                                source='nested/operations')
    scoped = ScopeDefinition.model_validate({**base.model_dump(), 'requested_scope': DECLARED_OPERATIONS_SCOPE,
                                             'operations': [release.model_dump()]})
    budget.scope_definition, budget.scope_contract, budget.scope_phase = scoped, None, 'review'
    reviewer = inspection(budget, without=('new/retirement',))
    objection = [finding(['nested/operations'], [])]
    with pytest.raises(_ResponseReferenceError) as refused:
        judge(budget, scoped, reviewer, objection)
    assert refused.value.errors[0]['code'] == 'review_finding_ungrounded'
    assert 'exclusion_contests' not in accepted_scope_review(budget, scoped)

    budget.exclusion_contests = [release.id]
    assert accepted_scope_review(budget, scoped)['exclusion_contests'] == [release.id]
    _, ledger, _ = judge(budget, scoped, reviewer, objection)
    assert ledger.open_ids() == ['F0001']
    # The contest grounds a finding about its own operation only.
    with pytest.raises(_ResponseReferenceError):
        judge(budget, scoped, reviewer, [finding(['other/operations'], [])])
