"""Offline reproductions of lost bootstrap obligations and partial execution failures."""
from __future__ import annotations

from types import SimpleNamespace

import pytest
from coordinare_service_inference.environment import runtime_execution
from coordinare_service_inference.environment.models import Service

from coordinare.services.environment_discovery import compact_scope_identity
from coordinare.services.environment_repair import repair_time_estimate
from tests.unit.test_353_repair_trial import command, report, runtime_manifest


def service():
    return Service.model_validate({
        'id': 'fixture', 'start': command('start'), 'health': command('health', 'probe-worker'), 'stop': command('stop'),
    })


@pytest.mark.parametrize('kind', ['mount', 'network'])
def test_namespace_limit_does_not_turn_a_command_failure_into_a_disk_failure(monkeypatch, kind):
    import ast
    import errno
    import os

    from coordinare_service_inference.environment import offline_phase, runner

    from coordinare.services.environment_failure_class import environment_failures

    def unavailable(flags):
        raise OSError(errno.ENOSPC, os.strerror(errno.ENOSPC))

    kernel = SimpleNamespace(getuid=lambda: 1, getgid=lambda: 1, unshare=unavailable,
                             CLONE_NEWUSER=1, CLONE_NEWNS=2, CLONE_NEWNET=4)
    if kind == 'mount':
        # Exercise just the isolated supervisor's mount function, without its process management.
        script = ast.parse(runner._LINUX_SUPERVISOR)
        script.body = [node for node in script.body if isinstance(node, ast.Import)
                       or (isinstance(node, ast.FunctionDef) and node.name == 'read_only_view')]
        module = {}
        exec(compile(script, '<supervisor>', 'exec'), module)
        module['os'] = kernel
        with pytest.raises(OSError) as caught:
            module['read_only_view'](['/cache'])
    else:
        monkeypatch.setattr(offline_phase, 'os', kernel)
        monkeypatch.setattr(offline_phase, 'sys', SimpleNamespace(platform='linux'))
        with pytest.raises(OSError) as caught:
            offline_phase.isolate()
    assert caught.value.errno == errno.ENOSPC
    assert 'namespace limit' in str(caught.value)
    result = {'id': 'smoke', 'required': True, 'status': 'fail', 'output': f'{caught.value}\nError: missing fixture'}
    attempt = {'manifest': {'checks': [{'id': 'smoke'}]}, 'report': {'results': [result]}}
    assert environment_failures([attempt]) == []
    result['output'] += '\nwrite: No space left on device'
    assert [f.line for f in environment_failures([attempt])] == ['write: No space left on device']


def test_global_author_sees_the_operational_requirement_past_the_index_cut():
    criterion = SimpleNamespace(id='stack', description='Requires the complete stack. ' * 8 + 'Also launch the worker.',
                                usability='Both health probes succeed', runtime_needs=['queue', 'worker'],
                                applicability='required', sources=['guide'])
    scope = SimpleNamespace(definition=SimpleNamespace(criteria=[criterion]))
    packet = compact_scope_identity({'scope_contract': {'ledger': 'large'}}, scope)
    assert 'scope_contract' not in packet
    assert packet['scope_criteria_index'][0] == vars(criterion)


def test_activation_failure_allows_service_diagnostics_only_after_successful_install():
    manifest = runtime_manifest().model_copy(update={'services': [service()]})
    installed = {'id': manifest.install[0].id, 'status': 'pass', 'required': True}
    missing = {'id': 'activation', 'status': 'fail', 'required': True}
    failed = {'id': 'start', 'status': 'fail', 'required': True}
    ready = report(installed, missing, failed)
    assert not runtime_execution.installs_passed(manifest, ready)
    assert runtime_execution.trial_eligible(manifest, ready)
    assert not runtime_execution.trial_eligible(manifest, report(installed, missing))
    assert not runtime_execution.trial_eligible(manifest, report(missing, failed))
    assert not runtime_execution.trial_eligible(manifest, report({**installed, 'status': 'fail'}, missing, failed))
    assert not ready.passed


def test_repair_reserves_reuse_clean_install_and_consumer_separately():
    full = {'timing': {'generation': 0, 'discovery_seconds': 300, 'execution_seconds': 2000},
            'report': {'runtime_phase': 'installer', 'results': []}}
    reused = {'timing': {'generation': 1, 'discovery_seconds': 120, 'execution_seconds': 500},
              'report': {'runtime_phase': 'installer', 'reused_installs': ['setup'], 'results': []}}
    estimate = repair_time_estimate([full, reused], install_only=False, margin=60)
    assert estimate['reuse_seconds'] == 500
    assert estimate['execution_seconds'] == 2000
    assert estimate['consumer_seconds'] > 0
    assert estimate['total_seconds'] == 120 + 500 + 2000 + estimate['consumer_seconds'] + 60


@pytest.mark.asyncio
async def test_schema_correction_keeps_the_valid_service_fix_and_never_admits_an_invalid_draft():
    from coordinare.services.agent_runtime.nare_runtime import NareRuntime
    from coordinare.services.environment_agent import EnvironmentPhaseRequest, run_environment_phase
    from coordinare.services.environment_attempt import AttemptBudget
    from coordinare.services.environment_response_schema import final_response_schema
    from tests.unit.test_376_bootstrap_phases import PhaseTransport

    activation = {'path': ['{cache}/tools']}
    fixed = {'activation': activation, 'services': [service().model_dump(mode='json')]}
    bad = {**fixed, 'requirements': [{'id': 'server', 'description': 'server', 'source': 'guide', 'checks': []}]}
    answers = iter([bad, {'activation': activation}, fixed])

    class Retry(PhaseTransport):
        async def turn(self, messages, tools, *, tool_choice=None):
            self.answer = {'manifest_delta': next(answers), 'finding_responses': []}
            return await super().turn(messages, tools, tool_choice=tool_choice)

    admitted = []
    transport = Retry({})
    req = EnvironmentPhaseRequest(
        attempt_id='fixture', phase='discovery', role='author', source_commit='a' * 40,
        domain_digests=(), model_config_digest='a' * 64, instructions='Repair the service.',
        packet={}, sources=(), required=frozenset(), envelope='manifest_delta',
        schema=final_response_schema('manifest_delta'), validate=admitted.append,
        runtime=NareRuntime(transport=transport), budget=AttemptBudget(max_schema_repairs=3), phase_timeout_seconds=10,
    )
    await run_environment_phase(req)
    assert admitted == [fixed]
    assert transport.calls == 3
    assert 'fixture' in str(transport.messages[-1][-1].content)


@pytest.mark.asyncio
@pytest.mark.parametrize(('envelope', 'code'), [
    ('assessment', 'review_citations_invalid'), ('scope_assessment', 'scope_citations_invalid')])
async def test_reviewer_cannot_cite_a_catalog_entry_or_a_partial_delivery(envelope, code):
    from coordinare.services.agent_runtime.evidence import EvidenceRead
    from coordinare.services.environment_agent import (
        EnvironmentAgentContext,
        SourcePhase,
        run_source_phase,
    )
    from tests.unit.test_376_source_packet_references import (
        TEXT,
        CapturedPacketError,
        setup_inspection,
    )

    inspection = setup_inspection()
    inspection.bound_inputs = {'guide': inspection.admit_content('guide', TEXT, fetched=False)['sha256']}

    class Runtime:
        async def run(self, req):
            store = req.evidence_catalog
            while store.remaining_required:
                await store.read(EvidenceRead())
            reply = {envelope: {'sources': ['guide']}}
            assert (await req.check(reply))[0].code == code
            await store.read(EvidenceRead((0,)))
            assert (await req.diagnose(reply))[0].code == code
            for page in range(store.page_count):
                await store.read(EvidenceRead((page,)))
            assert await req.check(reply) == []
            raise CapturedPacketError

    inspection.budget.agent_context = EnvironmentAgentContext(Runtime(), 'fixture', 'a' * 64)
    with pytest.raises(CapturedPacketError):
        await run_source_phase(inspection, [{'role': 'system', 'content': 'review'}, {'role': 'user', 'content': '{}'}],
                               SourcePhase(envelope=envelope, schema={'type': 'object'}, source_commit='a' * 40,
                                           validate=lambda _: True, role='reviewer'))


def test_manifest_references_include_lifecycle_commands_and_exclude_scope_and_activation():
    from coordinare_service_inference.environment.models import Command

    from coordinare.services.environment_review_evidence import ReviewRequirements

    server = service().model_copy(update={'init': Command.model_validate(command('prepare'))})
    manifest = runtime_manifest().model_copy(update={'services': [server]})
    expected = {item.id for item in [*manifest.checks, *manifest.requirements]}
    expected.update({'install-tool', 'fixture', 'prepare', 'start', 'health', 'stop'})
    packet = ReviewRequirements.for_manifest(manifest).packet()
    assert packet['permitted_manifest_ids'] == sorted(expected)


def test_removing_a_stale_path_cannot_dispose_of_a_service_failure():
    from coordinare_service_inference.environment.models import Activation, Command

    from coordinare.services.environment_attempt import EnvironmentDiscoveryError
    from coordinare.services.environment_obligations import (
        PartView,
        manifest_records,
        refuse_unrepaired_roots,
    )
    from coordinare.services.environment_repair_triage import triage_failure
    from coordinare.services.environment_review_evidence import ReviewRequirements

    old = runtime_manifest().model_copy(update={'activation': Activation(path=['{cache}/missing']), 'services': [service()]})
    triage = triage_failure(old, report(*[{'id': key, 'status': 'fail', 'required': True}
                                          for key in ('activation', 'start', 'health')]))
    new = old.model_copy(update={'activation': Activation(env={'PACKAGE_CONFIG': '{repo}/config'})})
    before = manifest_records(old)
    view = PartView(before.install_ids, before.install_ids)
    with pytest.raises(EnvironmentDiscoveryError, match='start'):
        refuse_unrepaired_roots(before, manifest_records(new), triage, view)
    changed = service().model_copy(update={'start': Command.model_validate(command('start', 'start-with-dependencies'))})
    new = new.model_copy(update={'services': [changed]})
    refuse_unrepaired_roots(before, manifest_records(new), triage, view)
    requirements = ReviewRequirements.for_manifest(new, previous=old, roots=triage.roots)
    fix = {'changed_id': 'start', 'reason': 'Starts the server with its dependencies before the probe.'}
    dispositions = {'activation': {'changed_id': 'activation', 'reason': 'Removes an unused directory.'},
                    'health': fix}
    with pytest.raises(EnvironmentDiscoveryError, match='start') as missing:
        requirements.validate(acceptance(root_fixes=dispositions))
    assert missing.value.location == ('assessment', 'root_fixes', 'start')
    assert missing.value.rule == 'missing_root_fix'
    dispositions.update(start=fix, health=dispositions['activation'])
    with pytest.raises(EnvironmentDiscoveryError, match='health') as unrelated:
        requirements.validate(acceptance(root_fixes=dispositions))
    assert unrelated.value.location == ('assessment', 'root_fixes', 'health', 'changed_id')
    assert unrelated.value.rule == 'ineligible_root_change'
    dispositions.update(health=fix)
    requirements.validate(acceptance(root_fixes=dispositions))


def acceptance(**fields):
    from coordinare_service_inference.environment.models import CoverageAssessmentProposal
    return CoverageAssessmentProposal(verdict='accept', rationale='All conditions are demonstrated', sources=['guide'],
                                      findings=[], decisions=[], capability_unavailable=False, **fields)


def test_outcome_review_requires_mapped_usability_and_each_runtime_need():
    from coordinare_service_inference.environment.models import Command

    from coordinare.services.environment_attempt import EnvironmentDiscoveryError
    from coordinare.services.environment_review_evidence import ReviewRequirements

    criterion = SimpleNamespace(id='stack', applicability='required', runtime_needs=['worker', 'queue'])
    scope = SimpleNamespace(definition=SimpleNamespace(criteria=[criterion]))
    checks = [Command.model_validate(command('submit', 'enqueue-and-await')), Command.model_validate(command('other'))]
    new = runtime_manifest().model_copy(update={'scope_contract': scope, 'checks': checks,
        'criterion_checks': {'stack': ['submit']}, 'services': [service()]})
    requirements = ReviewRequirements.for_manifest(new)
    assert requirements.packet()['approval_requirements']['eligible_commands'] == {'stack': [
        {'positions': [1], 'command_ids': ['submit']},
        {'positions': [2, 3], 'command_ids': ['health', 'install-tool', 'other', 'start', 'submit']},
    ]}
    outcome = {'command_id': 'submit', 'excerpt': 'enqueue-and-await', 'demonstrates': 'A submitted job completes.'}
    need = {'command_id': 'health', 'excerpt': 'probe-worker', 'demonstrates': 'The worker answers the queue probe.'}
    for invalid, field, rule in (
        ([], (), 'wrong_observation_count'),
        ([outcome], (), 'wrong_observation_count'),
        ([dict(outcome, command_id='other', excerpt='true'), need, need], ('0', 'command_id'), 'ineligible_command'),
        ([outcome, need, dict(need, excerpt='imaginary')], ('2', 'excerpt'), 'excerpt_not_in_command'),
        ([outcome, need, dict(need, command_id='stop')], ('2', 'command_id'), 'ineligible_command'),
    ):
        with pytest.raises(EnvironmentDiscoveryError, match='stack') as problem:
            requirements.validate(acceptance(outcome_evidence={'stack': invalid}))
        assert problem.value.location == ('assessment', 'outcome_evidence', 'stack', *field)
        assert problem.value.rule == rule
    requirements.validate(acceptance(outcome_evidence={'stack': [outcome, need, outcome]}))
    requirements.validate(acceptance().model_copy(update={'verdict': 'revise'}))


def _forwarded_review(*, activation=None, env=None, script='app verify', need=None):
    from coordinare_service_inference.environment.models import Activation, Command
    from coordinare_service_inference.environment.runtime import RuntimeEndpoint

    from coordinare.services.environment_review_evidence import ReviewRequirements

    criterion = SimpleNamespace(
        id='stack', applicability='required', description='Store reachable via STORE_HOST/STORE_PORT/STORE_USERNAME.',
        sources=['guide'], usability='Store a record and read it back.',
        runtime_needs=[need or 'Network reachability from the app to the configured STORE_HOST/PORT'])
    scope = SimpleNamespace(definition=SimpleNamespace(criteria=[criterion]))
    manifest = runtime_manifest()
    forward = RuntimeEndpoint(id='store', bind_address='127.0.0.1', guest_port=4321, outer_port=14321)
    checks = [Command.model_validate(command('ready', 'docker exec store probe && nc -z 127.0.0.1 14321')),
              Command.model_validate({**command('use', script), 'env': env or {}, 'depends_on': ['ready']})]
    current = manifest.model_copy(update={'scope_contract': scope, 'checks': checks, 'services': [service()],
        'runtime': manifest.runtime.model_copy(update={'endpoints': [forward]}),
        'activation': Activation(env=activation or {}), 'criterion_checks': {'stack': ['ready', 'use']}})
    return ReviewRequirements.for_manifest(current)


def test_forwarded_client_requires_evidence_of_the_application_connection():
    from coordinare.services.environment_attempt import EnvironmentDiscoveryError

    missing = _forwarded_review()
    use = {'command_id': 'use', 'excerpt': 'app verify', 'demonstrates': 'Round trip with the application.'}
    ready = {'command_id': 'ready', 'excerpt': 'docker exec store probe', 'demonstrates': 'Service is up.'}
    for second in (use, ready):
        with pytest.raises(EnvironmentDiscoveryError) as problem:
            missing.validate(acceptance(outcome_evidence={'stack': [use, second]}))
        assert problem.value.rule == 'ineligible_command'
    assert missing.packet()['approval_requirements']['eligible_commands']['stack'][-1] == {
        'positions': [2], 'command_ids': []}
    missing.validate(acceptance().model_copy(update={'verdict': 'revise'}))


@pytest.mark.parametrize(('env', 'expected'), [
    ({}, ['use']),
    ({'STORE_PORT': '4321'}, []),
    ({'STORE_HOST': ''}, []),
    ({'STORE_HOST': 'store'}, []),
    ({'STORE_USERNAME': ''}, []),
    ({'STORE_PORT': '14321', 'STORE_USERNAME': 'reader'}, ['use']),
])
def test_client_check_uses_outer_port_and_command_overrides(env, expected):
    settings = {'STORE_HOST': '127.0.0.1', 'STORE_PORT': '14321', 'STORE_USERNAME': 'worker'}
    review = _forwarded_review(activation=settings, env=env)
    choices = review.packet()['approval_requirements']['eligible_commands']['stack']
    assert choices[-1] == {'positions': [2], 'command_ids': expected}


def test_only_the_check_with_client_settings_can_prove_reachability():
    settings = {'STORE_HOST': '127.0.0.1', 'STORE_PORT': '14321', 'STORE_USERNAME': 'user'}
    for review in (_forwarded_review(env=settings),
                   _forwarded_review(script='cd {repo} && STORE_HOST=127.0.0.1 STORE_PORT=14321 STORE_USERNAME=user app verify')):
        assert review.packet()['approval_requirements']['eligible_commands']['stack'] == [
            {'positions': [1], 'command_ids': ['ready', 'use']}, {'positions': [2], 'command_ids': ['use']}]


def test_declared_client_aliases_resolve_before_review_without_inheriting_host_values(monkeypatch):
    monkeypatch.setenv('FORWARD', '14321')
    settings = {'STORE_HOST': 'localhost', 'STORE_USERNAME': 'user'}
    for activation, eligible in ((settings, []), ({**settings, 'FORWARD': '14321'}, ['use'])):
        review = _forwarded_review(activation=activation, env={'STORE_PORT': '${FORWARD}'})
        assert review.packet()['approval_requirements']['eligible_commands']['stack'][-1]['command_ids'] == eligible


def test_an_inline_setting_on_an_unrelated_command_cannot_supply_the_client():
    review = _forwarded_review(script='STORE_HOST=127.0.0.1 STORE_PORT=14321 STORE_USERNAME=user true && app verify')
    assert review.packet()['approval_requirements']['eligible_commands']['stack'][-1]['command_ids'] == []


@pytest.mark.parametrize(('script', 'expected'), [
    ("set -euo pipefail\nbundle exec ruby -rpg <<'RUBY'\nPG.connect(host: ENV['STORE_HOST'])\nRUBY\n", ['use']),
    ('ruby << "APP"\nStore.open\nAPP', ['use']),
    ("cat <<'APP'\nbundle exec ruby -rpg\nAPP", []),
    ("docker exec app ruby <<'APP'\nStore.open\nAPP", []),
    ("echo ruby <<'APP'\nStore.open\nAPP", []),
    ("ruby <<APP\n$(app test)\nAPP", []),
    ("ruby <<'APP'\nStore.open\nOTHER", []),
    ("ruby <<'APP'\nAPP", []),
    ("ruby <<'APP'\nputs 1\nAPP\napp test\nAPP", []),
    ("set -n\nruby <<'APP'\nStore.open\nAPP", []),
])
def test_only_the_literal_client_reading_a_quoted_here_document_is_eligible(script, expected):
    settings = {'STORE_HOST': '127.0.0.1', 'STORE_PORT': '14321', 'STORE_USERNAME': 'reader'}
    for env, eligible in (({}, expected), ({'STORE_PORT': '4321'}, [])):
        review = _forwarded_review(activation=settings, env=env, script=script)
        assert review.packet()['approval_requirements']['eligible_commands']['stack'][-1]['command_ids'] == eligible


def test_here_document_body_cannot_supply_shell_client_settings():
    review = _forwarded_review(script="ruby <<'APP'\nexport STORE_HOST=127.0.0.1 STORE_PORT=14321 STORE_USERNAME=user\nAPP")
    assert review.packet()['approval_requirements']['eligible_commands']['stack'][-1]['command_ids'] == []


def test_optional_host_mention_does_not_require_a_client_binding():
    review = _forwarded_review(need='Optional reachability via the configured STORE_HOST or an embedded store')
    assert review.packet()['approval_requirements']['eligible_commands']['stack'][-1] == {
        'positions': [2], 'command_ids': ['health', 'install-tool', 'ready', 'start', 'use']}


def test_divided_author_gets_only_explicit_client_setting_names():
    criterion = SimpleNamespace(id='stack', applicability='required', sources=['guide'], usability='Reads records',
        description='Connect via STORE_HOST/STORE_PORT/STORE_USERNAME. Optional OTHER_HOST, STORE_PASSWORD.',
        runtime_needs=['Reachable at the configured STORE_HOST with credentials.'])
    scope = SimpleNamespace(definition=SimpleNamespace(criteria=[criterion]))
    assert compact_scope_identity({}, scope)['client_settings'] == {'stack': ['STORE_HOST', 'STORE_PORT', 'STORE_USERNAME']}


def test_compose_version_and_a_database_port_cannot_demonstrate_a_required_image_build():
    from coordinare_service_inference.environment.models import Command

    from coordinare.services.environment_attempt import EnvironmentDiscoveryError
    from coordinare.services.environment_review_evidence import ReviewRequirements

    scope = SimpleNamespace(definition=SimpleNamespace(criteria=[SimpleNamespace(
        id='stack', applicability='required', runtime_needs=['Application image pre-built from the root Dockerfile'])]))
    check = Command.model_validate(command('verify', 'docker compose version && probe-port 1234'))
    current = runtime_manifest().model_copy(update={'scope_contract': scope, 'checks': [check],
        'criterion_checks': {'stack': ['verify']}})
    observation = {'command_id': 'verify', 'excerpt': 'docker compose version', 'demonstrates': 'Reports the stack.'}
    # Even an exact quote of a real mapped command fails when it only queries tooling.
    with pytest.raises(EnvironmentDiscoveryError, match='stack'):
        ReviewRequirements.for_manifest(current).validate(acceptance(outcome_evidence={'stack': [observation, observation]}))
    current.install = [Command.model_validate(command('build', 'docker build -t sample:local .'))]
    current.checks = [Command.model_validate(command('verify', 'docker run --rm sample:local check-ready'))]
    ready = dict(observation, excerpt='sample:local check-ready', demonstrates='Checks readiness inside the app image.')
    build = dict(observation, command_id='build', excerpt='docker build', demonstrates='Builds the application image.')
    requirements = ReviewRequirements.for_manifest(current)
    assert requirements.packet()['approval_requirements']['eligible_commands'] == {'stack': [
        {'positions': [1], 'command_ids': ['verify']},
        {'positions': [2], 'command_ids': ['build']},
    ]}
    requirements.validate(acceptance(outcome_evidence={'stack': [ready, build]}))


@pytest.mark.parametrize(('need', 'expected'), [
    ('Docker Compose v2', True),
    ('qare runner executes the suites via docker compose exec (per .qa/config.yml commands)', True),
    ('docker-compose to start the stack', True),
    ('container runtime with Compose', False),
    ('Docker/Compose available to run the worker, or an equivalent host Ruby + PostgreSQL setup', False),
    ('Ruby/Bundler (rack) or the docker compose service for the stub', False),
    ('Docker engine without Docker Compose', False),
])
def test_only_a_need_naming_docker_compose_outright_requires_a_compose_command(need, expected):
    from coordinare.services.environment_review_evidence import requires_compose

    assert requires_compose(need) is expected


def test_a_compose_need_is_only_evidenced_by_a_command_that_runs_compose():
    """Effort test 051: run 047's manifest named Compose needs and only ever printed the Compose version."""
    from coordinare_service_inference.environment.models import Command

    from coordinare.services.environment_attempt import EnvironmentDiscoveryError
    from coordinare.services.environment_review_evidence import ReviewRequirements

    scope = SimpleNamespace(definition=SimpleNamespace(criteria=[SimpleNamespace(
        id='stack', applicability='required', runtime_needs=['Docker Compose v2', 'Docker engine'])]))
    suite = Command(id='suite', argv=['bash', '-c', 'docker network create qa; docker run --rm --network qa web bin/suite'])
    version = Command(id='envcheck-docker', argv=['bash', '-c', 'set -eu; docker image inspect web >/dev/null; docker compose version'])
    current = runtime_manifest().model_copy(update={'scope_contract': scope, 'install': [], 'services': [],
                                                    'checks': [suite, version], 'criterion_checks': {'stack': ['suite']}})
    requirements = ReviewRequirements.for_manifest(current)
    approval = requirements.packet()['approval_requirements']
    assert approval['compose_positions'] == {'stack': [2]}
    assert approval['compose_commands'] == []
    assert approval['eligible_commands']['stack'] == [
        {'positions': [1], 'command_ids': ['suite']}, {'positions': [2], 'command_ids': []},
        {'positions': [3], 'command_ids': ['envcheck-docker', 'suite']}]
    ran = {'command_id': 'suite', 'excerpt': 'docker run --rm', 'demonstrates': 'Runs the suite.'}
    reported = {'command_id': 'envcheck-docker', 'excerpt': 'docker compose version', 'demonstrates': 'Compose answers.'}
    with pytest.raises(EnvironmentDiscoveryError, match='stack'):
        requirements.validate(acceptance(outcome_evidence={'stack': [ran, reported, ran]}))

    up = Command(id='stack-up', argv=['bash', '-c', 'docker compose -f compose.qa.yaml up -d --wait web'])
    repaired = current.model_copy(update={'checks': [suite, version, up]})
    requirements = ReviewRequirements.for_manifest(repaired)
    approval = requirements.packet()['approval_requirements']
    assert approval['compose_commands'] == ['stack-up']
    brought_up = {'command_id': 'stack-up', 'excerpt': 'up -d --wait web', 'demonstrates': 'Compose starts web.'}
    requirements.validate(acceptance(outcome_evidence={'stack': [ran, brought_up, ran]}))


def test_a_check_mapped_to_no_criterion_may_evidence_a_runtime_need_but_never_usability():
    """Effort test 051: 10 of 11 ineligible citations named a global check that verifies the need."""
    from coordinare_service_inference.environment.models import Command

    from coordinare.services.environment_attempt import EnvironmentDiscoveryError
    from coordinare.services.environment_review_evidence import ReviewRequirements

    criteria = [SimpleNamespace(id=name, applicability='required', runtime_needs=['Node 22']) for name in ('assets', 'lint')]
    scope = SimpleNamespace(definition=SimpleNamespace(criteria=criteria))
    build = Command(id='assets-build', argv=['npm', 'run', 'build'])
    lint = Command(id='lint-run', argv=['npm', 'run', 'lint'])
    node = Command(id='envcheck-node', argv=['bash', '-c', 'test "$(node -p process.versions.node)" = 22.11.0'])
    current = runtime_manifest().model_copy(update={
        'scope_contract': scope, 'install': [], 'services': [], 'checks': [build, lint, node],
        'criterion_checks': {'assets': ['assets-build'], 'lint': ['lint-run']}})
    requirements = ReviewRequirements.for_manifest(current, criteria={'assets'})
    assert requirements.packet()['approval_requirements']['eligible_commands']['assets'] == [
        {'positions': [1], 'command_ids': ['assets-build']},
        {'positions': [2], 'command_ids': ['assets-build', 'envcheck-node']}]
    built = {'command_id': 'assets-build', 'excerpt': 'npm run build', 'demonstrates': 'Builds the assets.'}
    pinned = {'command_id': 'envcheck-node', 'excerpt': 'node -p process.versions.node', 'demonstrates': 'Node is 22.'}
    requirements.validate(acceptance(outcome_evidence={'assets': [built, pinned]}))
    with pytest.raises(EnvironmentDiscoveryError, match='assets'):
        requirements.validate(acceptance(outcome_evidence={'assets': [pinned, pinned]}))
    other = {'command_id': 'lint-run', 'excerpt': 'npm run lint', 'demonstrates': 'Another criterion.'}
    with pytest.raises(EnvironmentDiscoveryError, match='assets'):
        requirements.validate(acceptance(outcome_evidence={'assets': [built, other]}))


def test_login_shell_compose_build_is_eligible_for_the_image_observation_only():
    from coordinare_service_inference.environment.models import Command

    from coordinare.services.environment_attempt import EnvironmentDiscoveryError
    from coordinare.services.environment_review_evidence import ReviewRequirements

    scope = SimpleNamespace(definition=SimpleNamespace(criteria=[SimpleNamespace(
        id='stack', applicability='required', runtime_needs=['Build the worker image from its Dockerfile'])]))
    script = 'set -eux; docker compose -f compose.local.yml build worker mail-stub'
    install = Command(id='prepare', argv=['bash', '-lc', script])
    check = Command(id='launch', argv=['bash', '-lc', 'docker compose -f compose.local.yml up --no-build --wait'])
    current = runtime_manifest().model_copy(update={'scope_contract': scope, 'install': [install], 'checks': [check],
                                                    'criterion_checks': {'stack': ['launch']}})
    requirements = ReviewRequirements.for_manifest(current)
    approval = requirements.packet()['approval_requirements']
    assert approval['image_build_commands'] == ['prepare']
    assert approval['eligible_commands']['stack'] == [
        {'positions': [1], 'command_ids': ['launch']}, {'positions': [2], 'command_ids': ['prepare']}]
    ready = {'command_id': 'launch', 'excerpt': 'up --no-build --wait', 'demonstrates': 'Waits for readiness.'}
    build = {'command_id': 'prepare', 'excerpt': 'build worker mail-stub', 'demonstrates': 'Builds both images.'}
    requirements.validate(acceptance(outcome_evidence={'stack': [ready, build]}))
    with pytest.raises(EnvironmentDiscoveryError, match='stack'):
        requirements.validate(acceptance(outcome_evidence={'stack': [ready, ready]}))
    assert install.argv == ['bash', '-lc', script]


@pytest.mark.parametrize(('argv', 'builds'), [
    (['/bin/bash', '-cl', 'docker build -t worker:local .'], True),
    (['sh', '-l', '-c', 'docker compose up --build worker'], True),
    (['env', 'MODE=test', 'bash', '--login', '-c', 'docker-compose build worker'], True),
    (['sh', '-c', "bash -lc 'docker compose build worker'"], True),
    (['bash', '-lc', 'docker compose build --help'], False),
    (['bash', '-lc', 'docker compose --dry-run build worker'], False),
    (['bash', '-lc', 'docker compose --dry-run=true build worker'], False),
    (['bash', '-lc', 'docker compose --dry-run=false build worker'], True),
    (['bash', '-lc', 'docker compose build --help=true'], False),
    (['bash', '-lc', 'docker compose config --images'], False),
    (['bash', '-lc', "printf '%s' 'docker compose build worker'"], False),
    (['bash', '-lnc', 'docker compose build worker'], False),
    (['bash', '-lc', 'echo done', 'docker compose build worker'], False),
])
def test_image_evidence_follows_only_executable_login_shell_commands(argv, builds):
    from coordinare_service_inference.environment.models import Command

    from coordinare.services.environment_image_builds import invokes_image_build

    assert invokes_image_build(Command(id='prepare', argv=argv)) is builds


def test_restart_preserves_author_deadline_and_leaves_executor_its_reserve(tmp_path):
    from coordinare.services.environment_attempt import EnvironmentDiscoveryError
    from coordinare.services.environment_discovery import DiscoveryLimits
    from coordinare.services.environment_repair import (
        begin_attempt,
        prepare_repair,
        record_execution_failure,
        remaining_seconds,
    )
    from tests.unit.test_353_execution_repair import cache_fixture, failed_report, started

    cache = cache_fixture(tmp_path)
    started(cache)
    assert record_execution_failure(cache, failed_report(cache), cleanup_confirmed=True, now=101)
    cache.environment_attempt['rejected'][0]['timing'] = {
        'generation': 0, 'install_only': False, 'discovery_seconds': 30, 'execution_seconds': 100}
    prepare_repair(cache, now=102)
    for now in (103, 250):
        budget = begin_attempt(cache, DiscoveryLimits(), outer_seconds=3600, now=now)
        assert budget.timeout_seconds == 500
        assert remaining_seconds(cache, now=now) == 700 - now
    with pytest.raises(EnvironmentDiscoveryError, match='reserved execution'):
        begin_attempt(cache, DiscoveryLimits(), outer_seconds=3600, now=601)


def test_draft_protection_covers_full_repair_endpoints_and_keeps_untrusted_text_out_of_feedback():
    from coordinare.services.environment_delta_schema import repair_record_ids

    proposal = {'runtime_endpoints': [{'id': 'preview', 'bind_address': '127.0.0.1', 'guest_port': 1234, 'outer_port': 4321}],
                'criterion_checks': {'stack': ['verify'], 'private text\n' * 100: ['verify']},
                'requirements': [{'id': 'r', 'description': 'fixture', 'source': 'guide', 'checks': []}]}
    assert repair_record_ids({'manifest': proposal}, 'manifest') == {'runtime_endpoints/preview', 'criterion_checks/stack'}


@pytest.mark.asyncio
async def test_repair_guard_survives_private_tool_checkpoint():
    from coordinare.services.environment_agent import PhaseToolState

    first = PhaseToolState(None, None)
    first.pending_repairs.add('services/queue')
    resumed = PhaseToolState(None, None)
    await resumed.restore(first.snapshot())
    assert resumed.pending_repairs == {'services/queue'}

# Untrusted check scripts are inspected, never executed by the reviewer.
_BAD_QUERY = r"""set -eu; bundle exec ruby -e "db.exec('SELECT id FROM entries WHERE kind='\''demo'\'')" """
_LOST_SQL = """bundle exec ruby -rpg -e 'c = PG.connect; c.exec("SELECT current_setting(''work_mem'') AS setting")'"""
_BAD_DOWN = ('bin/sample; status=$?; docker compose -p fixture -f stack.yml down -f -v --remove-orphans '
             '>/dev/null 2>&1 || true; exit $status')
_BAD_STATUS = 'set -euo pipefail; bin/app queue:prepare; timeout 30 bin/worker; rc=$?; if [ "$rc" -eq 124 ]; then exit 0; fi'


@pytest.mark.parametrize(('script', 'code'), [
    (_BAD_QUERY, 'ruby_shell_quote'), (_BAD_STATUS, 'unreachable_timeout_status'),
    (_LOST_SQL, 'ruby_shell_quote'), (_BAD_DOWN, 'compose_down_force'),
    ("""ruby -e 'db.exec("SELECT count(*) FROM entries WHERE kind = ''demo''")'""", 'ruby_shell_quote'),
    ('docker compose --file=stack.yml --project-name=sample down -f', 'compose_down_force'),
])
def test_broken_inline_checks_are_corrected_in_their_own_phase_and_at_merge(script, code):
    from coordinare_service_inference.environment.models import Activation, Command
    from coordinare_service_inference.environment.static_rules import validate_static_rules
    from pydantic_core import PydanticCustomError

    from coordinare.services.environment_scope import _ResponseReferenceError
    from coordinare.services.environment_shard_construction import CheckGroup, validate_group

    check = command('c01-example', script)
    data = {'shard_checks': {'checks': [check], 'criterion_checks': {}}}
    group = CheckGroup('c01-', ())
    summary = {'checks': [], 'readiness_ids': []}
    with pytest.raises(_ResponseReferenceError) as part:
        validate_group(data, group=group, summary=summary)
    assert [(e['code'], e['command_id']) for e in part.value.errors] == [(code, 'c01-example')]
    validate_group(data, group=group, summary=summary, frozen={'c01-example'})
    with pytest.raises(PydanticCustomError) as merged:
        validate_static_rules([], Activation(), checks=[Command.model_validate(check)])
    assert merged.value.type == code
    assert merged.value.context['command_id'] == 'c01-example'


@pytest.mark.parametrize('script', [
    """bundle exec ruby -e "db.exec(%q{SELECT id FROM entries WHERE kind='demo'})" """,
    r"""ruby -e 'puts "I'\''m ready"'""",
    r"""echo "db.exec('SELECT '\''demo'\'')" """,
    """ruby -e 'db.exec_params("SELECT current_setting($1)", ["work_mem"])'""",
    r"""ruby -e 'db.exec("SELECT current_setting('\''work_mem'\'')")'""",
    """ruby -e 'puts "label = ''demo''"'""",
    """echo 'db.exec("SELECT current_setting(''work_mem'')")'""",
    'docker compose -f stack.yml down -v --remove-orphans',
    'docker compose -f down -f backup.yml up -d',
    'docker compose -p demo run --rm app down -f -v',
    'echo docker compose down -f -v',
    'docker rm -f -v scratch',
    'set -e; rc=0; timeout 30 bin/worker || rc=$?; test "$rc" = 124',
    'set -e; if timeout 30 bin/worker; then exit 0; else rc=$?; test "$rc" = 124; fi',
    'set -e; set +e; timeout 30 bin/worker; rc=$?; test "$rc" = 124',
    'set -e; echo "timeout 30 bin/worker; rc=$?"; exit 0',
])
def test_valid_quoting_and_guarded_status_reads_remain_admissible(script):
    from coordinare_service_inference.environment.models import Activation, Command
    from coordinare_service_inference.environment.static_rules import validate_static_rules

    validate_static_rules([], Activation(), checks=[Command.model_validate(command('sample', script))])


def _check_packet(*items):
    from coordinare_service_inference.environment.models import Command

    from coordinare.services.environment_review_evidence import ReviewRequirements

    manifest = runtime_manifest().model_copy(update={'checks': [Command.model_validate(x) for x in items]})
    return ReviewRequirements.for_manifest(manifest).packet()


def test_review_surfaces_shared_resets_in_actual_prerequisite_order_without_http_data():
    read = command('c01-read', 'curl -fsS http://127.0.0.1:4311/catalog/demo')
    reset = command('c00-control', 'curl -X POST http://127.0.0.1:4311/__reset__?nonce=private')
    separate = command('c02-read', 'curl http://127.0.0.1:4312/catalog')
    other = command('c03-log', 'echo curl http://127.0.0.1:4311/other')
    packet = _check_packet({**read, 'depends_on': ['c00-control']}, reset, separate, other)
    assert packet['shared_service_order'] == [
        {'port': 4311, 'commands': ['c00-control', 'c01-read'], 'resets': ['c00-control']}]
    assert 'private' not in str(packet['shared_service_order'])
    assert _check_packet(read, reset)['shared_service_order'][0]['commands'] == ['c01-read', 'c00-control']
    assert _check_packet(read, {**reset, 'required': False})['shared_service_order']
    assert 'shared_service_order' not in _check_packet(reset, separate, other)


def test_check_review_flags_ambiguous_load_paths_and_anonymous_volume_cleanup():
    load = command('gems', """bundle exec ruby -e "require 'ledger'; require 'test/runner'" """)
    stack = command('stack', "trap 'docker rm -f scratch-db' EXIT; docker run -d --name scratch-db fixture")
    safe = command('isolated', "trap 'docker rm -fv tmp' EXIT; docker run -d --name tmp fixture")
    assert _check_packet(load, stack, safe)['check_review'] == {
        'gems': ['verify_ruby_load_paths'], 'stack': ['verify_anonymous_volumes']}
    assert 'check_review' not in _check_packet(safe, command('tests', 'bundle exec runner spec/example.rb'))


@pytest.mark.parametrize(('launch', 'flag'), [
    ('docker compose --project-name=other --file=stack.yml up -d --wait app', True),
    ('docker compose -f stack.yml -p other run --rm app test', True),
    ('docker compose -p sample -f stack.yml up --no-build app', False),
    ('docker compose -p other -f separate.yml up app', False),
    ('docker compose -p other -f stack.yml config', False),
    ('docker compose -p "$PROJECT" -f stack.yml up app', False),
    ('echo docker compose -p other -f stack.yml up app', False),
])
def test_review_compares_explicit_compose_projects_for_the_same_files(launch, flag):
    from coordinare_service_inference.environment.models import Command

    from coordinare.services.environment_review_evidence import ReviewRequirements

    def build(name):
        return Command.model_validate(command('build-' + name, f'docker compose -p {name} -f stack.yml build app'))

    manifest = runtime_manifest().model_copy(update={
        'install': [build('sample')], 'checks': [Command.model_validate(command('launch', launch))],
    })
    packet = ReviewRequirements.for_manifest(manifest).packet()
    assert packet.get('check_review', {}) == ({'launch': ['verify_compose_project']} if flag else {})
    assert 'check_review' not in ReviewRequirements.for_manifest(manifest, visible_checks=set()).packet()
    manifest.install.append(build('other'))
    assert 'check_review' not in ReviewRequirements.for_manifest(manifest).packet()


def test_review_distinguishes_external_runtime_references_from_manifest_providers(monkeypatch):
    from coordinare_service_inference.environment.models import Activation, Command, LocalCredential

    from coordinare.services.environment_review_evidence import ReviewRequirements

    def check(identifier, name, **options):
        return Command.model_validate({**command(identifier), 'env': {name: '${' + name + '}'}, **options})

    monkeypatch.setenv('CATALOG_API_KEY', 'private-sentinel')
    manifest = runtime_manifest().model_copy(update={
        'activation': Activation(env={'CATALOG_HOST': 'localhost'}),
        'local_credentials': [LocalCredential(name='STORE_PASSWORD', service='fixture', purpose='Test store')],
        'checks': [check('seed', 'CATALOG_API_KEY'), check('store', 'STORE_PASSWORD'),
                   check('host', 'CATALOG_HOST'), check('extra', 'OTHER_TOKEN', required=False),
                   check('peer', 'PEER_SECRET')],
    })
    packet = ReviewRequirements.for_manifest(manifest, visible_checks={'seed', 'host', 'store', 'extra'}).packet()
    assert packet['check_review'] == {'seed': ['verify_runtime_provider']}
    assert 'private-sentinel' not in str(packet)
    assert 'CATALOG_API_KEY' not in str(packet['check_review'])
    assert 'check_review' not in ReviewRequirements.for_manifest(manifest, visible_checks={'store', 'host'}).packet()


def test_check_author_and_reviewer_distinguish_lookup_from_provisioning():
    from coordinare.services.environment_discovery import EXECUTABLE_REVIEW_CRITERIA
    from coordinare.services.environment_shard_construction import CHECK_AUTHOR_INSTRUCTIONS

    for instructions in (CHECK_AUTHOR_INSTRUCTIONS, EXECUTABLE_REVIEW_CRITERIA):
        assert 'A self-reference' in instructions and 'local_credentials' in instructions
        assert 'external credential' in instructions


@pytest.mark.parametrize(('extra', 'port', 'flag'), [
    ([], '14321', True),
    (['--env', 'STORE_PASSWORD'], '14321', False),
    (['--env-file=/tmp/store.env'], '14321', False),
    (['-eMODE=local'], '14321', False),
    ([], '14322', False),
])
def test_global_review_checks_fresh_container_defaults_for_a_configured_login(extra, port, flag):
    from coordinare_service_inference.environment.models import Activation, Command
    from coordinare_service_inference.environment.runtime import RuntimeEndpoint

    from coordinare.services.environment_review_evidence import ReviewRequirements

    manifest = runtime_manifest()
    forward = RuntimeEndpoint(id='fixture', bind_address='127.0.0.1', guest_port=4321, outer_port=14321)
    start = Command(id='boot', argv=['docker', 'run', '--rm', '-p', '4321:4321', *extra, 'store:1'])
    candidate = manifest.model_copy(update={
        'services': [service().model_copy(update={'start': start})],
        'runtime': manifest.runtime.model_copy(update={'endpoints': [forward]}),
        'activation': Activation(env={'STORE_USERNAME': 'example', 'STORE_HOST': '127.0.0.1', 'STORE_PORT': port}),
    })
    packet = ReviewRequirements.for_manifest(candidate, criteria=set()).packet()
    assert packet.get('verify_service_defaults', []) == (['boot'] if flag else [])
    assert 'verify_service_defaults' not in ReviewRequirements.for_manifest(candidate, criteria={'peer'}).packet()
    candidate.services[0].init = Command.model_validate(command('init', 'initialize-store'))
    assert 'verify_service_defaults' not in ReviewRequirements.for_manifest(candidate).packet()


@pytest.mark.parametrize(('script', 'flag'), [
    ('cd {cache}/dl && tar xzf archive && cp package.json package-lock.json {cache}/npm/', True),
    ('cd {scratch}/build; cp -p ./package.json {cache}/npm/', True),
    ('cd {cache}/dl && cp {repo}/package.json {cache}/npm/', False),
    ('cd {cache}/dl && cd {repo} && cp package.json {cache}/npm/', False),
    ('cd {cache}/dl && cp archive.tar.gz package.json', False),
    ('cd {cache}/dl && echo cp package.json {cache}/npm/', False),
    ('cp package.json {cache}/npm/', False),
])
def test_relative_input_copies_after_changing_directory_reach_install_review_only(script, flag):
    from coordinare_service_inference.environment.models import Command

    from coordinare.services.environment_review_evidence import ReviewRequirements

    manifest = runtime_manifest().model_copy(update={
        'inputs': {'package.json': 'a' * 64},
        'install': [Command.model_validate(command('assets', script))],
    })
    for criteria in (None, set()):
        packet = ReviewRequirements.for_manifest(manifest, criteria=criteria).packet()
        assert packet.get('relative_input_copies', []) == (['assets'] if flag else [])
    assert 'relative_input_copies' not in ReviewRequirements.for_manifest(manifest, criteria={'peer'}).packet()


@pytest.mark.parametrize(('option', 'seconds'), [([], 900), (['7200'], 7200), (['0'], None), (['7201'], None)])
def test_validation_installer_budget_reaches_execution_and_the_profile(tmp_path, monkeypatch, option, seconds):
    import json

    from scripts import validate_environment_repositories as validation

    output = tmp_path / 'result'
    args = ['fixture', '--snapshots', str(tmp_path), '--output', str(output), '--model', 'test',
            '--base-url', 'http://localhost:1', '--image', 'fixture@sha256:' + 'a' * 64]
    if option:
        args += ['--installer-timeout', *option]
    if seconds is None:
        with pytest.raises(SystemExit) as refused:
            validation.main(args)
        assert refused.value.code == 2 and not output.exists()
        return

    async def execute(_args, _image, profile):
        assert profile.installer_timeout == seconds
        return [{'ready_at_validation': False}]

    monkeypatch.setattr(validation, 'verify_image_code', lambda _image: {})
    monkeypatch.setattr(validation, '_batch', execute)
    assert validation.main(args) == 1
    assert json.loads((output / 'profile.json').read_text())['profile']['installer_timeout'] == seconds


def test_an_unset_installer_budget_leaves_a_launcher_profile_its_own(tmp_path, monkeypatch):
    """resume-056a: the flag's default overrode a launcher's two-hour Profile subclass and cut a build at 900 s."""
    from dataclasses import dataclass

    from scripts import validate_environment_repositories as validation

    @dataclass(frozen=True)
    class TwoHourProfile(validation.Profile):
        installer_timeout: float = 7200

    seen = []

    async def execute(_args, _image, profile):
        seen.append(profile.installer_timeout)
        return [{'ready_at_validation': False}]

    monkeypatch.setattr(validation, 'Profile', TwoHourProfile)
    monkeypatch.setattr(validation, 'verify_image_code', lambda _image: {})
    monkeypatch.setattr(validation, '_batch', execute)
    base = ['fixture', '--snapshots', str(tmp_path), '--model', 'test', '--base-url', 'http://localhost:1',
            '--image', 'fixture@sha256:' + 'a' * 64]
    assert validation.main([*base, '--output', str(tmp_path / 'unset')]) == 1
    assert validation.main([*base, '--output', str(tmp_path / 'set'), '--installer-timeout', '600']) == 1
    assert seen == [7200, 600]


def _shared_merge(*groups):
    from coordinare_service_inference.environment.models import ShardChecks

    from coordinare.services.environment_shard_construction import merge_parts

    parts = [ShardChecks.model_validate({'checks': group, 'criterion_checks': {f'S{i}': [group[0]['id']]}})
             for i, group in enumerate(groups)]
    shared = {'services': [service().model_dump(mode='json')], 'checks': [command('env-tools', 'bin/inspect')]}
    merged = merge_parts(shared, parts)
    assert merged['criterion_checks'] == {f'S{i}': [group[0]['id']] for i, group in enumerate(groups)}
    assert merged['checks'][0] == shared['checks'][0]
    assert {c['id']: c for c in merged['checks'][1:]} == {
        c.id: c.model_dump(mode='json') for p in parts for c in p.checks}
    return merged['checks'][1:]


def _client(identifier, script):
    return {**command(identifier, script), 'depends_on': ['health']}


@pytest.mark.parametrize('setup', [
    'curl -fsS http://127.0.0.1:4311/healthz && ',
    'set -eu; curl -fsS -X POST http://127.0.0.1:4311/__entries__ -d "{}"; ',
])
@pytest.mark.parametrize('verify', [
    'entries=$(curl -fsS http://127.0.0.1:4311/catalog); echo "$entries" | grep seed',
    'curl -fsS http://127.0.0.1:4311/catalog/$id && curl -XPOST http://127.0.0.1:4311/__reset__',
])
def test_divided_merge_preserves_startup_data_and_each_authors_sequence(setup, verify):
    before = command('c00-before', 'bin/first')
    reset = _client('c00-reset', setup + 'curl -fsS -X POST http://127.0.0.1:4311/__reset__')
    after = command('c00-after', 'bin/last')
    inspect = _client('c01-read', verify)
    later = _client('c01-clean', 'curl --request POST http://127.0.0.1:4311/__reset__ && echo cleaned')
    checks = _shared_merge([before, reset, after], [inspect, later])
    assert [c['id'] for c in checks] == ['c00-before', 'c01-read', 'c00-reset', 'c00-after', 'c01-clean']
    assert _check_packet(*checks)['shared_service_order'][0]['commands'] == ['c01-read', 'c00-reset', 'c01-clean']


@pytest.mark.parametrize(('script', 'read', 'fields'), [
    ('curl http://127.0.0.1:4311/__reset__', 'http://127.0.0.1:4311/items', {}),
    ('echo curl -X POST http://127.0.0.1:4311/__reset__', 'http://127.0.0.1:4311/items', {}),
    ('curl -X POST http://127.0.0.1:4311/user/reset', 'http://127.0.0.1:4311/items', {}),
    ('curl -X POST http://127.0.0.1:4311/__reset__', 'http://127.0.0.1:4312/items', {}),
    ('curl -X POST http://127.0.0.1:4311/__reset__', 'http://localhost:4311/items', {}),
    ('curl -X POST http://127.0.0.1:4311/__reset__', 'http://127.0.0.1:4311/items', {'depends_on': []}),
    ('curl -X POST http://127.0.0.1:4311/__reset__', 'http://127.0.0.1:4311/items', {'required': False}),
    ('curl -X POST http://127.0.0.1:4311/__reset__', 'http://127.0.0.1:4311/healthz', {}),
])
def test_shared_merge_leaves_unrelated_or_ambiguous_commands_in_place(script, read, fields):
    reset = {**_client('c00-first', script), **fields}
    inspect = _client('c01-second', 'curl -fsS ' + read)
    assert [c['id'] for c in _shared_merge([reset], [inspect])] == ['c00-first', 'c01-second']


def test_shared_merge_never_reorders_a_single_authors_checks_or_ignores_prerequisites():
    reset = _client('c00-reset', 'curl -X POST http://127.0.0.1:4311/__reset__')
    read = _client('c00-empty', 'curl -fsS http://127.0.0.1:4311/items')
    assert [c['id'] for c in _shared_merge([reset, read])] == ['c00-reset', 'c00-empty']
    other = {**read, 'id': 'c01-empty', 'depends_on': ['health', 'c00-reset']}
    assert [c['id'] for c in _shared_merge([reset], [other])] == ['c00-reset', 'c01-empty']


def test_shared_merge_leaves_conflicting_service_preferences_for_review():
    first = [_client('c00-clear', 'curl -X POST http://localhost:4321/__reset__'),
             _client('c00-list', 'curl http://localhost:4322/items')]
    second = [_client('c01-clear', 'curl -X POST http://localhost:4322/__reset__'),
              _client('c01-list', 'curl http://localhost:4321/items')]
    assert [c['id'] for c in _shared_merge(first, second)] == [c['id'] for c in first + second]


def test_shared_merge_keeps_a_dependent_read_with_its_startup_probe():
    reset = _client('c00-reset', 'curl -X POST http://localhost:4321/__reset__')
    first = _client('c01-list', 'curl http://localhost:4321/items')
    detail = {**_client('c01-detail', 'curl http://localhost:4321/items/1'), 'depends_on': ['health', 'c01-list']}
    assert [c['id'] for c in _shared_merge([reset], [first, detail])] == ['c01-list', 'c01-detail', 'c00-reset']
