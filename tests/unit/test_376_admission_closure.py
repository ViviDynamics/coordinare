"""Closure-limited admission repair (issue 376, maintainer ruling 2026-11-29).

A reviewed resume whose saved manifest current admission refuses repairs only the refused records: the refused checks
and the criterion and requirement mappings that list them. Every other install, check, service, activation entry and
requirement stays exactly as the saved, previously reviewed manifest has it. Synthetic fixtures in the recorded shape of
nare-review-001; saved acceptance runs are never read.
"""
from __future__ import annotations

import copy
from typing import Any

import pytest
from coordinare_service_inference.environment import models as env

from coordinare.services.environment_attempt import EnvironmentDiscoveryError
from coordinare.services.environment_delta import DeltaPlan
from coordinare.services.environment_delta_schema import apply_delta
from coordinare.services.environment_obligations import (
    REPAIR_OUTSIDE_CLOSURE,
    frozen_records,
    guard_repair_diff,
    manifest_records,
)
from coordinare.services.environment_repair_triage import (
    admission_closure,
    is_admission,
    triage_failure,
)
from tests.unit.test_351_environment_discovery import candidate

REFUSED = ('check-bench-verify', 'check-bin-build', 'check-build-gate')


def bash(script: str, **extra: Any) -> dict[str, Any]:
    return {'argv': ['bash', '-lc', script], **extra}


def saved_manifest() -> env.EnvironmentManifest:
    """The shape nare-native-047 attempt-002 saved: working installs, three checks over the 900 s ceiling, and the
    requirements and criteria that list them."""
    data = candidate()
    data['install'] = [
        {'id': 'inst-sync', **bash('cd {repo} && UV_PROJECT_ENVIRONMENT={cache}/venv uv sync --frozen --all-extras --no-editable'),
         'timeout_seconds': 900},
        {'id': 'inst-deps', **bash('/usr/local/bin/python3 -m coordinare_service_inference.environment.system_packages '
                                   '--into {cache}/deps gh bubblewrap'), 'timeout_seconds': 600},
    ]
    data['checks'] = [
        {'id': 'version', 'argv': ['zog', '--version'], 'required': True},
        {'id': 'check-ruff', **bash('cd {repo} && {cache}/venv/bin/ruff check src'), 'timeout_seconds': 300},
        {'id': 'check-bench-verify', **bash('cd {repo} && {cache}/venv/bin/python -m benchmarks.runner verify --tier full'),
         'timeout_seconds': 3600},
        {'id': 'check-bin-build', **bash('cd {repo} && bin/build'), 'timeout_seconds': 1800},
        {'id': 'check-build-gate', **bash('cd {repo} && bin/build --gate'), 'timeout_seconds': 1800},
    ]
    data['requirements'] = [
        *data['requirements'],
        {'id': 'R-ruff', 'description': 'ruff passes', 'source': data['requirements'][0]['source'], 'checks': ['check-ruff']},
        {'id': 'R-bench', 'description': 'benchmarks verify', 'source': data['requirements'][0]['source'],
         'checks': ['check-bench-verify']},
        {'id': 'R-binbuild', 'description': 'bin/build passes', 'source': data['requirements'][0]['source'],
         'checks': ['check-bin-build', 'check-build-gate', 'check-ruff']},
    ]
    data['activation'] = {'path': ['{cache}/venv/bin', '{cache}/deps/bin'], 'env': {'UV_PROJECT_ENVIRONMENT': '{cache}/venv'}}
    manifest = env.EnvironmentManifest.model_validate(data)
    return manifest.model_copy(update={'criterion_checks': {
        'S-ruff': ['check-ruff'], 'S-bench': ['check-bench-verify', 'version'],
        'S-build': ['check-bin-build', 'check-build-gate']}})


def refusal(manifest: env.EnvironmentManifest, ids: tuple[str, ...] = REFUSED) -> dict[str, Any]:
    """The admission repair record a reviewed resume persists (admission_repair_record), as nare-review-001 did."""
    error = {'location': [], 'code': 'check_timeout_ceiling', 'command_id': ids[0], 'command_ids': list(ids),
             'guidance': 'narrow each named check to a sample'}
    return {'refused_manifest_digest': manifest.digest(), 'stage': 'current_admission',
            'detail': 'check_timeout_ceiling: ' + ','.join(ids), 'codes': ['check_timeout_ceiling'],
            'record_ids': list(ids), 'check_ids': list(ids),
            'feedback': {'refused_manifest_digest': manifest.digest(), 'stage': 'current_admission', 'errors': [error]}}


def narrowed() -> list[dict[str, Any]]:
    """The refused checks narrowed to samples under their own ids, within the ceiling."""
    return [
        {'id': 'check-bench-verify', **bash('cd {repo} && {cache}/venv/bin/python -m benchmarks.runner verify --case smoke'),
         'timeout_seconds': 600},
        {'id': 'check-bin-build', **bash('cd {repo} && bin/build --target cli'), 'timeout_seconds': 900},
        {'id': 'check-build-gate', **bash('cd {repo} && bin/build --gate --target cli'), 'timeout_seconds': 900},
    ]


def base_of(plan: DeltaPlan) -> dict[str, Any]:
    """The saved proposal with its criterion mappings. A legacy (scope-less) fixture manifest drops them when dumped;
    a reviewed resume's saved manifest is always schema 3 and keeps them."""
    return {**plan.base_proposal(), 'criterion_checks': {key: list(value) for key, value in plan.base.criterion_checks.items()}}


def docker_service(**phases: Any) -> dict[str, Any]:
    return {'id': 'docker-daemon', 'required': True,
            'start': {'id': 'svc-docker-start', **bash('dockerd >/tmp/dockerd.log 2>&1 &')},
            'health': {'id': 'svc-docker-health', **bash('docker info')},
            'stop': {'id': 'svc-docker-stop', **bash('pkill dockerd')}, **phases}


def as_manifest(proposal: dict[str, Any], base: env.EnvironmentManifest) -> env.EnvironmentManifest:
    """A merged proposal as a manifest typed like ``base``; the daemon-bound fields are the base's."""
    typed = {'checks': [env.Command.model_validate(item) for item in proposal['checks']],
             'install': [env.Command.model_validate(item) for item in proposal['install']],
             'services': [env.Service.model_validate(item) for item in proposal['services']],
             'activation': env.Activation.model_validate(proposal['activation']),
             'requirements': [env.Requirement.model_validate(item) for item in proposal['requirements']],
             'criterion_checks': dict(proposal['criterion_checks'])}
    return base.model_copy(update=typed)


def test_the_admission_closure_is_the_refused_records_and_the_mappings_that_list_them():
    saved = saved_manifest()
    closure = admission_closure(saved, refusal(saved))
    assert is_admission(closure) and closure.manifest_digest == saved.digest()
    assert closure.roots == dict.fromkeys(REFUSED, 'admission')
    # No dependency is followed and nothing is a consequence: nothing ran.
    assert closure.closure_ids == tuple(sorted(REFUSED)) and closure.consequences == ()
    assert closure.requirement_ids == ('R-bench', 'R-binbuild')
    assert closure.criterion_ids == ('S-bench', 'S-build')
    assert closure.touched_parts == ('global',)
    # Deterministic, so a provider resume recomputes the same closure and its saved parts' keys.
    assert admission_closure(saved, refusal(saved)) == closure
    plan = DeltaPlan(saved, closure)
    assert plan.editable == {*REFUSED, 'R-bench', 'R-binbuild', 'S-bench', 'S-build'}
    brief = plan.brief(divided=False)
    assert sorted(brief['closure_records']) == sorted([*REFUSED, 'R-bench', 'R-binbuild'])
    assert brief['editable_ids'] == sorted(plan.editable) and brief['consequences'] == []
    assert 'fixed_ids' not in brief


def test_an_admission_closure_needs_a_named_record_of_the_refused_manifest():
    saved = saved_manifest()
    with pytest.raises(ValueError, match='names no record'):
        admission_closure(saved, refusal(saved, ('check-gone',)))
    with pytest.raises(ValueError, match='another manifest'):
        admission_closure(saved, {**refusal(saved), 'refused_manifest_digest': 'f' * 64})
    # An execution triage is never an admission closure.
    report = env.VerificationReport(manifest_digest=saved.digest(), results=[
        env.CheckResult(id='check-ruff', status='fail', required=True, exit_code=1, duration_seconds=1, output='E501')])
    assert not is_admission(triage_failure(saved, report))


def test_a_refused_check_is_narrowed_under_its_id_and_every_other_edit_is_put_back():
    saved = saved_manifest()
    plan = DeltaPlan(saved, admission_closure(saved, refusal(saved)))
    base = base_of(plan)
    delta = {
        'checks': [*narrowed(),
                   {'id': 'check-ruff', **bash('cd {repo} && ruff check .'), 'timeout_seconds': 60},
                   {'id': 'check-extra', **bash('cd {repo} && true')}],
        'install': [{'id': 'inst-deps', **bash('apt-get update && apt-get install -y gh bubblewrap')},
                    {'id': 'inst-docker', **bash('apt-get install -y docker.io')}],
        'services': [docker_service()],
        'activation': {'path': ['{cache}/bin'], 'env': {}},
        'requirements': [{**base['requirements'][1], 'description': 'ruff and mypy pass'},
                         {**base['requirements'][3], 'checks': ['check-bin-build', 'check-build-gate']}],
        'criterion_checks': {'S-ruff': ['check-ruff', 'check-extra'], 'S-build': ['check-bin-build'],
                             'S-new': ['check-extra']},
    }
    restored = plan.restore_frozen(base, apply_delta(base, delta))

    by_id = {item['id']: item for item in restored['checks']}
    # The refused checks are the author's, narrowed under their own ids; their mappings are editable.
    for item in narrowed():
        assert by_id[item['id']] == item
    assert restored['criterion_checks']['S-build'] == ['check-bin-build']
    requirements = {item['id']: item for item in restored['requirements']}
    assert requirements['R-binbuild']['checks'] == ['check-bin-build', 'check-build-gate']
    # Everything else is the saved manifest's, exactly; nothing was added.
    assert by_id['check-ruff'] == base['checks'][1] and 'check-extra' not in by_id
    assert restored['install'] == base['install'] and restored['services'] == base['services'] == []
    assert restored['activation'] == base['activation']
    assert [item for item in restored['requirements'] if item['id'] == 'R-ruff'] == [base['requirements'][1]]
    assert restored['criterion_checks']['S-ruff'] == ['check-ruff'] and 'S-new' not in restored['criterion_checks']
    # Each put back or dropped is reported to review (daemon_restored_records).
    assert plan.restored == {'check-ruff', 'check-extra', 'inst-deps', 'inst-docker', 'docker-daemon', 'activation',
                             'R-ruff', 'S-ruff', 'S-new'}
    # The restored candidate passes the closure guard; the unrestored one is refused, naming the frozen records.
    guard_repair_diff(as_manifest(restored, saved), saved, plan.triage)
    applied = apply_delta(base, delta)
    applied['install'] = [item for item in applied['install'] if item['id'] != 'inst-docker']
    with pytest.raises(EnvironmentDiscoveryError) as refused:
        guard_repair_diff(as_manifest({**applied, 'services': []}, saved), saved, plan.triage)
    assert refused.value.code == REPAIR_OUTSIDE_CLOSURE
    for identifier in ('check-ruff', 'inst-deps', 'activation', 'R-ruff', 'S-ruff'):
        assert identifier in str(refused.value)


def test_the_closure_guard_refuses_any_addition_an_execution_repair_would_allow():
    """An execution repair may add a check and grow a mapping or activation; an admission repair may not."""
    saved = saved_manifest()
    closure = admission_closure(saved, refusal(saved))
    grown = copy.deepcopy(base_of(DeltaPlan(saved, closure)))
    grown['checks'].append({'id': 'check-new', **bash('true')})
    grown['requirements'][1]['checks'].append('check-new')
    grown['activation']['path'].append('{cache}/more')
    grown['services'] = [docker_service()]
    candidate_manifest = as_manifest(grown, saved)
    frozen = frozen_records(manifest_records(saved), manifest_records(candidate_manifest), closure)
    assert frozen == {'check-new', 'svc-docker-start', 'svc-docker-health', 'svc-docker-stop', 'docker-daemon', 'R-ruff',
                      'activation'}
    report = env.VerificationReport(manifest_digest=saved.digest(), results=[
        env.CheckResult(id='check-ruff', status='fail', required=True, exit_code=1, duration_seconds=1, output='E501')])
    execution = triage_failure(saved, report)
    assert 'svc-docker-start' not in frozen_records(manifest_records(saved), manifest_records(candidate_manifest),
                                                    execution)


def test_replay_nare_review_001_keeps_only_the_refused_checks_changed():
    """nare-review-001: the low-effort author rewrote every install (apt-get, an editable uv sync), added a dockerd
    service and moved activation while narrowing the refused checks. Only the narrowing stands."""
    saved = saved_manifest()
    plan = DeltaPlan(saved, admission_closure(saved, refusal(saved)))
    base = base_of(plan)
    reply = {
        'install': [
            {'id': 'inst-sync', **bash('cd {repo} && UV_PROJECT_ENVIRONMENT={cache}/venv uv sync --frozen --all-extras'),
             'timeout_seconds': 900},
            {'id': 'inst-gh', **bash('apt-get update && DEBIAN_FRONTEND=noninteractive apt-get install -y gh'),
             'timeout_seconds': 600},
            {'id': 'inst-bwrap', **bash('apt-get update && DEBIAN_FRONTEND=noninteractive apt-get install -y bubblewrap'),
             'timeout_seconds': 600}],
        'services': [{'id': 'docker-daemon', 'required': True,
                      'start': {'id': 'svc-docker-start', **bash('dockerd >/tmp/dockerd.log 2>&1 &')},
                      'health': {'id': 'svc-docker-health', **bash('docker info')},
                      'stop': {'id': 'svc-docker-stop', **bash('pkill dockerd')}}],
        'activation': {'path': ['{cache}/venv/bin', '{cache}/bin'], 'env': {'UV_PROJECT_ENVIRONMENT': '{cache}/venv'}},
        'checks': narrowed(),
    }
    restored = plan.restore_frozen(base, apply_delta(base, reply))
    merged = as_manifest(restored, saved)
    before = {item.id: item for item in saved.checks}
    changed = sorted(item.id for item in merged.checks if item != before[item.id])
    assert changed == sorted(REFUSED)
    assert all(item.timeout_seconds <= 900 for item in merged.checks if item.id in REFUSED)
    assert merged.install == saved.install and merged.services == saved.services == []
    assert merged.activation == saved.activation and merged.requirements == saved.requirements
    assert merged.criterion_checks == saved.criterion_checks
    # inst-deps was not resent, so it carried over untouched; everything else the reply wrote is reported.
    assert plan.restored == {'inst-sync', 'inst-gh', 'inst-bwrap', 'docker-daemon', 'activation'}
    guard_repair_diff(merged, saved, plan.triage)
