"""Issue 376 entry-point scope: a repository with entry points is scoped to the operations they declare.

A large-monorepo run authored every environment file of a monorepo of several thousand files and ran out its 8 hour attempt with 668
criteria. Entry points are now listed operation by operation; only what in-scope operations reference is authored,
the rest stays unread for reviewers, and reviewers judge coverage operation by operation.
"""
from __future__ import annotations

import json

import pytest
from coordinare_service_inference.environment.inventory import InventoryEntry
from coordinare_service_inference.environment.scope import (
    DECLARED_OPERATIONS_SCOPE,
    WHOLE_ENVIRONMENT_SCOPE,
    DeclaredOperation,
    DeclaredOperationProposal,
    ScopeDefinition,
    TriageVerdict,
    operation_id,
)
from pydantic import ValidationError

from coordinare.services.environment_attempt import AttemptBudget
from coordinare.services.environment_discovery import DiscoveryLimits
from coordinare.services.environment_scope import _ResponseReferenceError
from coordinare.services.environment_shard_scope import (
    DECLARED_REVIEW_NOTE,
    INVENTORY_INSTRUCTIONS,
    SHARD_DECLARED_NOTE,
    build_plan,
)
from coordinare.services.environment_shard_triage import (
    entry_point_files,
    named_files,
    operation_files,
    validate_triage,
)
from coordinare.services.environment_shards import Shard
from tests.unit.test_353_shard_scope import COMMIT, Router, criterion

TOKENS = 4000
LIMITS = DiscoveryLimits(max_file_bytes=4096, shard_context_tokens=TOKENS, agent_concurrency=4)
SOURCES = {'README.md': 'Root guide: run the CI pipeline locally.',
           'ci/pipeline.yml': 'jobs: unit (tests svc0), release (publishes svc2)',
           **{f'svc{d}/file{i}.txt': f'Service {d} file {i}: ' + 'x' * 1500 for d in range(3) for i in range(3)}}
ENTRIES = {path: InventoryEntry(path, len(text.encode()), '100644') for path, text in SOURCES.items()}
PLAN = build_plan(ENTRIES, context_tokens=TOKENS, max_file_bytes=LIMITS.max_file_bytes)
UNIT = {'name': 'unit', 'location': 'jobs.unit', 'runs': 'Runs the service 0 tests.', 'decision': 'in_scope',
        'rationale': 'A pull request job any developer runs locally.', 'references': ['svc0', './svc0/']}
RELEASE = {'name': 'release', 'location': 'jobs.release', 'runs': 'Publishes service 2.', 'decision': 'excluded',
           'reason': 'publish_or_deploy', 'rationale': 'Pushes a release artifact.', 'references': ['svc2']}


def verdict(path: str, kind: str) -> dict[str, str]:
    return {'path': path, 'verdict': kind, 'rationale': 'listing judgment'}


class Declared(Router):
    """The CI file is an entry point; every service file is environment; the inventory declares two jobs."""

    def __init__(self) -> None:
        super().__init__(plan=PLAN)
        self.inventories: list[dict] = []

    async def __call__(self, messages, *, response_schema):
        if INVENTORY_INSTRUCTIONS.split('. ', 1)[0] in messages[0]['content']:
            self.conversations.append(('inventory', messages))
            context = json.loads(messages[1]['content'])
            self.inventories.append({**context.pop('_shared_context', {}), **context})
            return json.dumps({'operation_inventory': {'operations': [UNIT, RELEASE]}})
        return await super().__call__(messages, response_schema=response_schema)

    def triage(self, messages, user):
        return {'listing_triage': {'verdicts': [
            verdict(item['path'], 'entry_point' if item['path'] == 'ci/pipeline.yml' else 'environment')
            for item in user['files']]}}

    def author(self, messages, user):
        if user['shard']['id'].startswith('shard-') and not any(
                user['shard']['id'].startswith(shard.id) for shard in self.plan.shards):
            raise AssertionError('unknown shard')
        paths = [item['path'] for item in user['shard_files']]
        if len(messages) == 2:
            return {'tool': 'read_files', 'paths': paths[:8]}
        return {'shard_summary': {'criteria': [criterion(paths[0], paths[0])], 'cross_references': [], 'questions': []}}


async def run_declared(router: Declared, budget: AttemptBudget | None = None):
    from coordinare.services.environment_shard_scope import discover_source_scope

    async def fetch(path):
        return SOURCES.get(path)
    budget = budget or AttemptBudget(max_calls=1024, max_reads=8192, max_coverage_revisions=8)
    return await discover_source_scope(paths=list(SOURCES), fetch=fetch, chat=router, commit=COMMIT, limits=LIMITS,
                                       budget=budget, entries=ENTRIES), budget


@pytest.mark.asyncio
async def test_only_entry_points_and_what_in_scope_operations_reference_are_authored():
    router = Declared()
    contract, _budget = await run_declared(router)
    definition = contract.definition
    assert definition.requested_scope == DECLARED_OPERATIONS_SCOPE
    assert {(operation.name, operation.decision) for operation in definition.operations} == {
        ('unit', 'in_scope'), ('release', 'excluded')}
    unit = next(operation for operation in definition.operations if operation.name == 'unit')
    assert unit.source == 'ci/pipeline.yml' and unit.references == ['svc0']  # Normalised and deduplicated.
    authored = {item['path'] for role, messages in router.conversations if role == 'author' and len(messages) == 2
                for item in json.loads(messages[1]['content'])['shard_files']}
    assert 'ci/pipeline.yml' in authored and {f'svc0/file{i}.txt' for i in range(3)} <= authored
    # Files only the excluded release job, or no operation, reaches stay unread and are listed to reviewers.
    assert not {path for path in authored if path.startswith(('svc1/', 'svc2/'))}
    unread = {item.path for item in definition.unread_unsure}
    assert all(any(path == area or path.startswith(area + '/') for area in unread)
               for path in SOURCES if path.startswith(('svc1/', 'svc2/')))


@pytest.mark.asyncio
async def test_each_entry_point_is_inventoried_once_with_root_files_as_context():
    router = Declared()
    await run_declared(router)
    assert [item['entry_point'] for item in router.inventories] == ['ci/pipeline.yml']
    assert 'spine_evidence' in router.inventories[0] and router.inventories[0]['requested_scope'] == DECLARED_OPERATIONS_SCOPE


@pytest.mark.asyncio
async def test_authors_and_reviewers_receive_the_declared_operations():
    router = Declared()
    await run_declared(router)
    authors = [json.loads(m[1]['content'])['_shared_context'] for role, m in router.conversations
               if role in {'author', 'spine'} and len(m) == 2]
    assert authors and all({item['name'] for item in context['declared_operations']} == {'unit', 'release'}
                           for context in authors)
    [merge] = [m for role, m in router.conversations if role == 'merge']
    assert DECLARED_REVIEW_NOTE in merge[0]['content']
    # Only the merge reviewer owns operation coverage, so shard reviewers never raise the same gap twice.
    shard_reviews = [m for role, m in router.conversations if role == 'review']
    assert shard_reviews and all(DECLARED_REVIEW_NOTE not in m[0]['content'] and SHARD_DECLARED_NOTE in m[0]['content']
                                 for m in shard_reviews)
    shared = json.loads(merge[1]['content'])['_shared_context']
    assert shared['requested_scope'] == DECLARED_OPERATIONS_SCOPE
    assert {item['name'] for item in shared['declared_operations']} == {'unit', 'release'}


@pytest.mark.asyncio
async def test_a_restart_does_not_inventory_an_entry_point_again():
    first = Declared()
    _contract, budget = await run_declared(first)
    saved = (budget.scope_shards or {}).get('operations', {})
    assert set(saved) == {'ci/pipeline.yml'}
    from coordinare.services.environment_shard_scope import ShardedScope, _Request

    async def fetch(path):
        return SOURCES.get(path)
    second = Declared()
    restarted = AttemptBudget(max_calls=1024, max_reads=8192, max_coverage_revisions=8)
    restarted.scope_shards = {'plan_digest': PLAN.digest(), 'operations': saved}
    scope = ShardedScope(_Request(list(SOURCES), fetch, second, COMMIT, LIMITS, restarted, entries=ENTRIES),
                         ENTRIES, PLAN, LIMITS.agent_concurrency)
    sides = [{'ci/pipeline.yml': TriageVerdict(path='ci/pipeline.yml', verdict='entry_point', rationale='r')}]
    operations = await scope.inventory(sides)
    assert not second.inventories and {operation.name for operation in operations['ci/pipeline.yml']} == {'unit', 'release'}


@pytest.mark.asyncio
async def test_a_root_file_entry_point_is_inventoried_from_the_shared_root_files():
    class RootEntry(Declared):
        def triage(self, messages, user):
            return {'listing_triage': {'verdicts': [
                verdict(item['path'], 'entry_point' if item['path'] in {'ci/pipeline.yml', 'README.md'} else 'environment')
                for item in user['files']]}}

    router = RootEntry()
    contract, _budget = await run_declared(router)
    readme = next(item for item in router.inventories if item['entry_point'] == 'README.md')
    assert [ref['path'] for ref in readme['file_evidence']] == ['README.md']
    assert {operation.source for operation in contract.definition.operations} == {'README.md', 'ci/pipeline.yml'}


@pytest.mark.asyncio
async def test_a_repository_without_entry_points_keeps_the_whole_environment_scope():
    from tests.unit.test_353_shard_scope import Router as Plain
    from tests.unit.test_353_shard_scope import run
    contract = await run(Plain())
    assert contract.definition.requested_scope == WHOLE_ENVIRONMENT_SCOPE and not contract.definition.operations


def test_an_entry_point_verdict_on_a_directory_is_corrected():
    shard = Shard(id='listing-0', paths=('ci/a.yml', 'ci/b.yml', 'src/app.txt'), readable_bytes=0, depth=0)
    with pytest.raises(_ResponseReferenceError) as raised:
        validate_triage({'listing_triage': {'verdicts': [verdict('ci', 'entry_point'), verdict('src', 'unrelated')]}},
                        shard=shard)
    [error] = raised.value.errors
    assert error['code'] == 'triage_entry_point_directory' and error['directory_files'] == ['ci/a.yml', 'ci/b.yml']
    accepted = validate_triage({'listing_triage': {'verdicts': [
        verdict('ci/a.yml', 'entry_point'), verdict('ci', 'environment'), verdict('src', 'unrelated')]}}, shard=shard,
        entries={path: InventoryEntry(path, 10, '100644') for path in shard.paths})
    assert accepted['ci/a.yml'].verdict == 'entry_point'


def test_entry_points_are_named_files_and_listed_by_file():
    sides = [{'ci/a.yml': TriageVerdict(path='ci/a.yml', verdict='entry_point', rationale='r'),
              'lib': TriageVerdict(path='lib', verdict='unrelated', rationale='r')},
             {'ci': TriageVerdict(path='ci', verdict='environment', rationale='r')}]
    readable = ['ci/a.yml', 'ci/b.yml', 'lib/x.txt']
    assert named_files(readable, spine=[], sides=sides) == {'ci/a.yml', 'ci/b.yml'}
    assert entry_point_files(readable, sides=sides) == ['ci/a.yml']


def test_a_file_one_pass_calls_an_entry_point_is_not_one_when_the_other_judged_it_unrelated():
    """dettmore-native-053: 272 of 321 entry points were tooling scripts the other pass judged unrelated by directory."""
    def judged(path, verdict):
        return TriageVerdict(path=path, verdict=verdict, rationale='r')

    scripts = [f'tools/agent/script-{index}.sh' for index in range(6)]
    keen = {path: judged(path, 'entry_point') for path in ['ci/a.yml', 'bin/setup', 'config/app.yml', *scripts]}
    sober = {'ci/a.yml': judged('ci/a.yml', 'entry_point'), 'bin': judged('bin', 'unsure'),
             'config/app.yml': judged('config/app.yml', 'environment'), 'tools': judged('tools', 'unrelated')}
    readable = ['ci/a.yml', 'bin/setup', 'config/app.yml', *scripts]
    for sides in ([keen, sober], [sober, keen]):
        assert entry_point_files(readable, sides=sides) == ['bin/setup', 'ci/a.yml', 'config/app.yml']
        # The vetoed scripts are still named files, so an operation that references one has it read.
        assert set(scripts) <= named_files(readable, spine=[], sides=sides)
    # A pass whose reply was unusable names every file environment, which vetoes nothing.
    unusable = {path: judged(path, 'environment') for path in readable}
    assert entry_point_files(readable, sides=[keen, unusable]) == sorted(readable)


def test_operation_files_follow_in_scope_references_only():
    def declared(name: str, decision: str, references: list[str]) -> DeclaredOperation:
        proposal = DeclaredOperationProposal(name=name, location=name, runs='r', decision=decision, rationale='r',
                                             references=references,
                                             reason=None if decision == 'in_scope' else 'publish_or_deploy')
        return DeclaredOperation(**proposal.model_dump(), id=operation_id('ci/a.yml', proposal), source='ci/a.yml')

    named = {'ci/a.yml', 'svc0/go.mod', 'svc0/deep/x.cfg', 'svc1/go.mod', 'README.md'}
    selected = operation_files(named, spine={'README.md'}, entry_points={'ci/a.yml': [
        declared('unit', 'in_scope', ['svc0', 'scripts/run.sh', 'README.md']),
        declared('release', 'excluded', ['svc1'])]})
    # A referenced directory brings its named files; a referenced file is read even if triage did not name it.
    assert selected == {'ci/a.yml', 'svc0/go.mod', 'svc0/deep/x.cfg', 'scripts/run.sh'}


def test_an_operation_reason_must_match_its_decision():
    base = {'name': 'n', 'location': 'l', 'runs': 'r', 'rationale': 'r'}
    with pytest.raises(ValidationError):
        DeclaredOperationProposal(**base, decision='excluded')
    with pytest.raises(ValidationError):
        DeclaredOperationProposal(**base, decision='in_scope', reason='publish_or_deploy')


def test_an_operation_id_is_bound_to_its_source_name_and_location():
    proposal = DeclaredOperationProposal(name='unit', location='jobs.unit', runs='r', decision='in_scope', rationale='r')
    with pytest.raises(ValidationError):
        DeclaredOperation(**proposal.model_dump(), id=operation_id('other.yml', proposal), source='ci/a.yml')


def test_a_definition_without_operations_keeps_its_digest_and_operations_need_the_declared_scope():
    from coordinare_service_inference.environment.scope import ScopeCriterionProposal, criterion_id
    proposal = ScopeCriterionProposal(**criterion('README.md', 'root'))
    base = {'source_commit': COMMIT, 'inventory_digest': 'b' * 64, 'inputs': {'README.md': 'c' * 64},
            'criteria': [{**proposal.model_dump(), 'id': criterion_id(proposal)}]}
    old = ScopeDefinition.model_validate(base)
    assert 'operations' not in old.model_dump(mode='json')
    assert old.requested_scope == WHOLE_ENVIRONMENT_SCOPE
    operation = DeclaredOperationProposal(name='unit', location='jobs.unit', runs='r', decision='in_scope', rationale='r')
    declared = DeclaredOperation(**operation.model_dump(), id=operation_id('README.md', operation), source='README.md')
    with pytest.raises(ValidationError):
        ScopeDefinition.model_validate({**base, 'operations': [declared.model_dump(mode='json')]})
    assert ScopeDefinition.model_validate({**base, 'operations': [declared.model_dump(mode='json')],
                                           'requested_scope': DECLARED_OPERATIONS_SCOPE}).operations == [declared]


@pytest.mark.asyncio
async def test_the_native_runtime_inventories_entry_points_and_accepts_a_declared_operations_scope(tmp_path):
    from typing import Any

    from nare import Reply, Usage

    from coordinare.services.agent_runtime.checkpoint import CheckpointStore
    from coordinare.services.agent_runtime.nare_runtime import NareRuntime
    from coordinare.services.environment_agent import EnvironmentAgentContext
    from coordinare.services.environment_discovery import discover_and_review
    from tests.unit.scope_chat_fixture import FixtureAssertionError
    from tests.unit.test_351_environment_discovery import CAPABILITIES
    from tests.unit.test_376_bootstrap_phases import PhaseTransport

    class ScopeAccepted(Exception):  # noqa: N818 - a fixture stop, not an error
        pass

    router = Declared()
    phases: list[str] = []
    budget = AttemptBudget(max_calls=512)

    class Runtime:
        async def run(self, req: Any) -> Any:
            phases.append(req.identity.phase)
            if not req.identity.phase.startswith('scope_'):
                raise ScopeAccepted  # Manifest authoring starts only after the scope was accepted.

            class Routed(PhaseTransport):
                async def turn(self, messages: Any, tools: Any, *, tool_choice: str | None = None) -> Reply:
                    reply = await super().turn(messages, tools, tool_choice=tool_choice)
                    if reply.stop_reason != 'end_turn':
                        return reply
                    packet = json.loads(''.join(self.packet_pages[k] for k in sorted(self.packet_pages)))
                    original = [{'role': 'system', 'content': req.instructions}, *packet['context'],
                                {'role': 'user', 'content': '{}'}]
                    answer = json.loads(await router(original, response_schema=req.answer_schema))
                    return Reply([{'type': 'text', 'text': json.dumps(answer)}], [], Usage(input=100, output=20), 'end_turn')
            result = await NareRuntime(transport=Routed({})).run(req)
            if result.status != 'accepted':
                raise FixtureAssertionError(f'{req.identity.phase}: {result.hold_code}')
            return result

    budget.agent_context = EnvironmentAgentContext(runtime=Runtime(), attempt_id='declared',
        model_config_digest='a' * 64, checkpoint_store=CheckpointStore(tmp_path))

    async def fetch(path: str) -> str:
        return SOURCES[path]

    async def legacy(*args: Any, **kwargs: Any) -> str:
        raise FixtureAssertionError('declared-operations pipeline invoked legacy chat')
    from coordinare.services.environment_attempt import EnvironmentDiscoveryError
    # The fixture stop surfaces as the pipeline's own request failure, after the scope was accepted.
    with pytest.raises(EnvironmentDiscoveryError):
        await discover_and_review(symphony_name='suite', commit=COMMIT, paths=list(SOURCES), entries=ENTRIES,
                                  fetch=fetch, chat=legacy, capabilities=CAPABILITIES, budget=budget, limits=LIMITS)
    assert 'scope_operation_inventory' in phases and not phases[-1].startswith('scope_')
    assert budget.scope_phase == 'accepted'
    definition = budget.scope_definition
    assert definition.requested_scope == DECLARED_OPERATIONS_SCOPE
    assert {operation.name for operation in definition.operations} == {'unit', 'release'}


def test_a_contradicted_operation_must_cite_what_contradicts_it_and_only_that_reason_may():
    base = {'name': 'Flow canvas bundle', 'location': 'row 11', 'runs': 'npm run build:flow_canvas',
            'decision': 'excluded', 'rationale': 'package.json defines no build:flow_canvas script'}
    with pytest.raises(ValidationError):
        DeclaredOperationProposal(**base, reason='contradicted_by_repository')
    with pytest.raises(ValidationError):
        DeclaredOperationProposal(**base, reason='publish_or_deploy', contradicted_by=['package.json'])
    stale = DeclaredOperationProposal(**base, reason='contradicted_by_repository', contradicted_by=['package.json'])
    assert stale.model_dump()['contradicted_by'] == ['package.json']
    # An operation without a contradiction serializes as before, so saved scopes keep their digests.
    assert 'contradicted_by' not in DeclaredOperationProposal(**{**base, 'decision': 'in_scope'}).model_dump()


@pytest.mark.asyncio
async def test_a_contradiction_counts_only_on_files_the_inventory_read():
    from coordinare.services.environment_shard_scope import ShardedScope, _Request

    async def fetch(path):
        return SOURCES.get(path)
    budget = AttemptBudget(max_calls=64, max_reads=64)
    scope = ShardedScope(_Request(list(SOURCES), fetch, Declared(), COMMIT, LIMITS, budget, entries=ENTRIES),
                         ENTRIES, PLAN, 1)
    inspection = scope.view(None, name='scope_operation_inventory')
    await inspection.read_files(['ci/pipeline.yml'], verification=True)
    stale = {'name': 'lint', 'location': 'jobs.lint', 'runs': 'make lint', 'decision': 'excluded',
             'reason': 'contradicted_by_repository', 'rationale': 'No lint target exists', 'references': []}

    def envelope(*cited: str) -> dict:
        return {'operation_inventory': {'operations': [{**stale, 'contradicted_by': list(cited)}]}}

    for cited in (['svc0/file0.txt'], ['ci/pipeline.yml']):  # unread, or only the declaring file
        with pytest.raises(_ResponseReferenceError) as raised:
            scope._validate_inventory(envelope(*cited), path='ci/pipeline.yml', inspection=inspection)
        assert raised.value.errors[0]['code'] == 'operation_contradiction_unread'
    await inspection.read_files(['svc0/file0.txt'], verification=True)
    [operation] = scope._validate_inventory(envelope('ci/pipeline.yml', 'svc0/file0.txt'), path='ci/pipeline.yml',
                                            inspection=inspection)
    assert operation.reason == 'contradicted_by_repository' and operation.contradicted_by == ['ci/pipeline.yml', 'svc0/file0.txt']


@pytest.mark.asyncio
async def test_an_in_scope_operation_naming_a_file_the_repository_lacks_is_corrected():
    # dettmore-scope-003: the stale 'Flow canvas bundle' named a vendored file the repository does not have; the path
    # was dropped silently and reviewers raised the operation until the scope revision limit.
    from coordinare.services.environment_shard_scope import ShardedScope, _Request

    async def fetch(path):
        return SOURCES.get(path)
    scope = ShardedScope(_Request(list(SOURCES), fetch, Declared(), COMMIT, LIMITS, AttemptBudget(), entries=ENTRIES),
                         ENTRIES, PLAN, 1)
    inspection = scope.view(None, name='scope_operation_inventory')

    def envelope(decision: str, references: list[str], **extra) -> dict:
        return {'operation_inventory': {'operations': [{'name': 'bundle', 'location': 'row 3', 'runs': 'build bundle',
                'decision': decision, 'rationale': 'declared', 'references': references, **extra}]}}

    with pytest.raises(_ResponseReferenceError) as raised:
        scope._validate_inventory(envelope('in_scope', ['svc0/file0.txt', 'vendor/bundle.min.js']), path='ci/pipeline.yml',
                                  inspection=inspection)
    [error] = raised.value.errors
    assert error['code'] == 'operation_reference_missing' and error['missing_paths'] == ['vendor/bundle.min.js']
    assert 'contradicted_by_repository' in error['guidance']
    # A glob over files that exist, and a directory, are fine; an excluded operation is not judged on its references.
    [ok] = scope._validate_inventory(envelope('in_scope', ['svc0/*.txt', 'svc1']), path='ci/pipeline.yml',
                                     inspection=inspection)
    assert ok.references == ['svc1']
    [excluded] = scope._validate_inventory(envelope('excluded', ['vendor/bundle.min.js'], reason='publish_or_deploy'),
                                           path='ci/pipeline.yml', inspection=inspection)
    assert excluded.decision == 'excluded'
