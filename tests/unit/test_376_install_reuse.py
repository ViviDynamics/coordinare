"""Issue 376 (maintainer ruling 2026-12-05): a repair generation reuses the previous generation's passing installs
whose record and whole depends_on closure are unchanged, and a generation that passes that way is ready only after
one clean full run from an empty cache and the clean consumer."""
from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

import pytest
from coordinare_service_inference.environment.install_reuse import InstallReuse
from coordinare_service_inference.environment.models import (
    CheckResult,
    EnvironmentManifest,
    VerificationReport,
)
from scripts.validate_environment_repositories import Profile

from coordinare.services.environment_install_reuse import (
    CarriedInstall,
    reusable_installs,
    reuse_contract,
)
from tests.unit.env_manifest_fixture import fixture_execution_source, reviewed_metadata
from tests.unit.test_351_environment_runner import contract

IMAGE = 'trusted/global@sha256:' + 'a' * 64
PLATFORM = 'linux/x86_64'
SOURCE = fixture_execution_source().digest()
INSTALLS = [
    {'id': 'install-toolchain', 'argv': ['bash', '-c', 'echo toolchain > {cache}/toolchain']},
    {'id': 'install-deps', 'argv': ['bash', '-c', 'test -f {cache}/toolchain && echo deps > {cache}/deps'],
     'depends_on': ['install-toolchain']},
    {'id': 'install-image', 'argv': ['bash', '-c', 'echo image > {cache}/image']},
]


def _manifest(install=None, activation=None) -> EnvironmentManifest:
    return EnvironmentManifest.model_validate(
        reviewed_metadata(install=install or INSTALLS, activation=activation)['environment_manifest'])


def _changed(identifier: str, argv: list[str]) -> list[dict]:
    return [{**command, 'argv': argv} if command['id'] == identifier else command for command in INSTALLS]


def _report(manifest: EnvironmentManifest, statuses: dict[str, str] | None = None, *,
            source: str = SOURCE) -> VerificationReport:
    statuses = statuses or {}
    commands = [*manifest.install, *manifest.checks]
    return VerificationReport(platform=PLATFORM, manifest_digest=manifest.digest(), execution_source_digest=source,
        results=[CheckResult(id=command.id, status=statuses.get(command.id, 'pass'), required=command.required,
                             exit_code=0 if statuses.get(command.id, 'pass') == 'pass' else 1,
                             manifest_digest=manifest.digest()) for command in commands])


def _carried(manifest: EnvironmentManifest, report: VerificationReport, tmp_path: Path) -> CarriedInstall:
    return CarriedInstall(cache_dir=tmp_path / 'carried', mount='/devenv/sym', manifest=manifest, report=report,
                          image_ref=IMAGE, carry=None)


def _plan(carried: CarriedInstall, manifest: EnvironmentManifest, **identity: str) -> list[str]:
    return reusable_installs(carried, manifest, **{'source_digest': SOURCE, 'platform': PLATFORM, 'image_ref': IMAGE,
                                                   **identity})


def test_unchanged_installs_with_unchanged_closures_are_reused(tmp_path) -> None:
    previous = _manifest()
    # The repair changed only a check, as most repairs do; every install record and closure is as it was.
    repaired = EnvironmentManifest.model_validate(reviewed_metadata(
        install=INSTALLS, checks=[{'id': 'baseline', 'argv': ['true']}, {'id': 'extra', 'argv': ['test', '-d', '.']}],
    )['environment_manifest'])
    plan = _plan(_carried(previous, _report(previous), tmp_path), repaired)
    assert plan == ['install-toolchain', 'install-deps', 'install-image']


def test_a_changed_prerequisite_reruns_with_everything_that_depends_on_it(tmp_path) -> None:
    previous = _manifest()
    repaired = _manifest(_changed('install-toolchain', ['bash', '-c', 'echo v2 > {cache}/toolchain']))
    plan = _plan(_carried(previous, _report(previous), tmp_path), repaired)
    # install-deps' own record is unchanged, but its closure is not: it reruns with its prerequisite.
    assert plan == ['install-image']


def test_a_changed_dependent_reruns_alone(tmp_path) -> None:
    previous = _manifest()
    repaired = _manifest(_changed('install-deps', ['bash', '-c', 'echo v2 > {cache}/deps']))
    assert _plan(_carried(previous, _report(previous), tmp_path), repaired) == ['install-toolchain', 'install-image']


def test_a_failed_install_reruns_with_its_dependents_even_unchanged(tmp_path) -> None:
    previous = _manifest()
    repaired = EnvironmentManifest.model_validate(reviewed_metadata(
        install=INSTALLS, checks=[{'id': 'baseline', 'argv': ['true']}, {'id': 'extra', 'argv': ['test', '-d', '.']}],
    )['environment_manifest'])
    failed = _report(previous, {'install-toolchain': 'fail', 'install-deps': 'not_run'})
    assert _plan(_carried(previous, failed, tmp_path), repaired) == ['install-image']


def test_no_reuse_when_the_source_tree_platform_image_or_activation_changes(tmp_path) -> None:
    previous = _manifest()
    repaired = EnvironmentManifest.model_validate(reviewed_metadata(
        install=INSTALLS, checks=[{'id': 'baseline', 'argv': ['true']}, {'id': 'extra', 'argv': ['test', '-d', '.']}],
    )['environment_manifest'])
    carried = _carried(previous, _report(previous), tmp_path)
    assert _plan(carried, repaired, source_digest='b' * 64) == []
    assert _plan(carried, repaired, platform='linux/aarch64') == []
    assert _plan(carried, repaired, image_ref='trusted/global@sha256:' + 'b' * 64) == []
    activated = _manifest(activation={'path': ['{cache}/bin']})
    assert _plan(carried, activated) == []
    # The carried run itself was built from another source tree.
    assert _plan(_carried(previous, _report(previous, source='c' * 64), tmp_path), repaired) == []


def test_no_reuse_of_the_same_generation_or_an_incomplete_run(tmp_path) -> None:
    previous = _manifest()
    assert _plan(_carried(previous, _report(previous), tmp_path), previous) == []
    incomplete = _report(previous)
    incomplete.runtime_incomplete = ['deadline_exhausted']
    repaired = _manifest(_changed('install-image', ['bash', '-c', 'echo v2 > {cache}/image']))
    assert _plan(_carried(previous, incomplete, tmp_path), repaired) == []


def test_a_private_runtime_manifest_reuses_only_with_its_carried_guest_disk(tmp_path) -> None:
    previous = _manifest()
    runtime = SimpleNamespace(digest=lambda: 'd' * 64)
    repaired = _manifest(_changed('install-image', ['bash', '-c', 'echo v2 > {cache}/image']))
    carried = _carried(previous, _report(previous), tmp_path)
    # Same runtime on both sides (as model equality sees it), but no carried disk: nothing can be reused.
    stand_in_previous = previous.model_copy(update={'runtime': runtime})
    stand_in_repaired = repaired.model_copy(update={'runtime': runtime})
    without_disk = CarriedInstall(cache_dir=carried.cache_dir, mount=carried.mount, manifest=stand_in_previous,
                                  report=_report(previous).model_copy(update={'manifest_digest':
                                                                              stand_in_previous.digest()}),
                                  image_ref=IMAGE, carry=None)
    assert _plan(without_disk, stand_in_repaired) == []


def test_the_installer_refuses_a_plan_that_omits_a_prerequisite_or_differs_from_the_manifest(tmp_path) -> None:
    previous = _manifest()
    repaired = _manifest(_changed('install-image', ['bash', '-c', 'echo v2 > {cache}/image']))
    carried = _carried(previous, _report(previous), tmp_path)
    contract_data = reuse_contract(carried, repaired, ['install-toolchain', 'install-deps'])
    InstallReuse.model_validate(contract_data).validate_for(repaired)
    missing = reuse_contract(carried, repaired, ['install-deps'])
    with pytest.raises(ValueError, match='prerequisite'):
        InstallReuse.model_validate(missing).validate_for(repaired)
    with pytest.raises(ValueError, match='differs from the manifest'):
        InstallReuse.model_validate(reuse_contract(carried, previous, ['install-image'])).validate_for(repaired)
    failed = {**contract_data, 'results': {**contract_data['results'], 'install-deps': {
        **contract_data['results']['install-deps'], 'status': 'fail', 'exit_code': 1}}}
    with pytest.raises(ValueError, match='only passing results'):
        InstallReuse.model_validate(failed)


@pytest.mark.asyncio
async def test_the_installer_runs_only_the_installs_it_does_not_reuse(tmp_path) -> None:
    """A reused install is not run; its output comes with the carried cache. A changed install runs."""
    from coordinare_service_inference.environment.runner import run_manifest

    counting = [
        {'id': 'install-toolchain', 'argv': ['bash', '-c', 'echo ran >> {cache}/toolchain-runs; touch {cache}/tool']},
        {'id': 'install-deps', 'argv': ['bash', '-c', 'test -f {cache}/tool && echo ran >> {cache}/deps-runs'],
         'depends_on': ['install-toolchain']},
    ]
    previous = contract([{'id': 'check', 'argv': ['true']}], install=counting)
    repaired = contract([{'id': 'check', 'argv': ['true']}],
                        install=[counting[0], {**counting[1], 'argv': ['bash', '-c',
                                 'test -f {cache}/tool && echo v2 >> {cache}/deps-runs']}])
    cache, repo, scratch = tmp_path / 'cache', tmp_path / 'repo', tmp_path / 'scratch'
    for path in (cache, repo, scratch):
        path.mkdir()
    (cache / 'tool').write_text('carried from the previous generation\n')
    reuse = InstallReuse.model_validate(reuse_contract(_carried(previous, _report(previous), tmp_path), repaired,
                                                       ['install-toolchain']))
    report = await run_manifest(repaired, cache=cache, repo=repo, scratch=scratch, install=True, reuse=reuse)
    assert report.passed
    assert report.reused_installs == ['install-toolchain']
    assert not (cache / 'toolchain-runs').exists()
    assert (cache / 'deps-runs').read_text() == 'v2\n'
    reused = next(result for result in report.results if result.id == 'install-toolchain')
    assert reused.status == 'pass' and reused.output.startswith('reused:') and reused.duration_seconds == 0
    assert reused.manifest_digest == repaired.digest()


@pytest.mark.asyncio
async def test_a_first_generation_installer_runs_everything_and_names_no_reuse(tmp_path) -> None:
    from coordinare_service_inference.environment.runner import run_manifest

    manifest = contract([{'id': 'check', 'argv': ['true']}],
                        install=[{'id': 'install-toolchain', 'argv': ['bash', '-c', 'echo ran >> {cache}/runs']}])
    cache, repo, scratch = tmp_path / 'cache', tmp_path / 'repo', tmp_path / 'scratch'
    for path in (cache, repo, scratch):
        path.mkdir()
    report = await run_manifest(manifest, cache=cache, repo=repo, scratch=scratch, install=True)
    assert report.passed and report.reused_installs is None
    assert 'reused_installs' not in report.model_dump(mode='json')
    assert (cache / 'runs').read_text() == 'ran\n'


# The validation harness: reuse in a repair generation, then a clean full run before acceptance.


def _harness_case(tmp_path: Path):
    from coordinare.services.environment_acceptance import accepted_environment
    from tests.unit.test_353_bootstrap_pipeline import setup

    service, cache, state, capabilities = setup(tmp_path)
    capabilities = capabilities.model_copy(update={'image_ref': IMAGE})
    metadata = reviewed_metadata(install=INSTALLS, capabilities=capabilities, symphony_name=cache.symphony_name)
    cache.environment_capabilities = capabilities.model_dump()
    cache.environment_execution_source = fixture_execution_source().model_dump()
    cache.environment_manifest = metadata['environment_manifest']
    cache.environment_assessment = metadata['environment_assessment']
    cache.bootstrap_commit_sha = 'a' * 40
    manifest = accepted_environment(cache)
    assert manifest is not None
    target = tmp_path / 'case'
    target.mkdir()

    async def verify() -> None:
        return None

    snapshot = SimpleNamespace(name='suite', commit=cache.bootstrap_commit_sha, verify=verify)
    previous = _manifest(_changed('install-image', ['bash', '-c', 'echo v1 > {cache}/image']))
    carried = CarriedInstall(cache_dir=tmp_path / 'carried', mount='/devenv/suite', manifest=previous,
                             report=_report(previous), image_ref=IMAGE, carry=None)
    return service, cache, state, capabilities, manifest, target, snapshot, carried


def _output(manifest: EnvironmentManifest, platform: str, *, failed: str | None = None,
            reused: list[str] | None = None) -> bytes:
    report = _report(manifest, {failed: 'fail'} if failed else None)
    report.platform = platform
    report.reused_installs = reused
    return (report.model_dump_json() + '\n').encode()


@pytest.mark.asyncio
async def test_a_generation_passing_with_reuse_gets_a_clean_full_run_before_acceptance(tmp_path, monkeypatch) -> None:
    import scripts.validate_environment_repositories as harness

    service, cache, state, capabilities, manifest, target, snapshot, carried = _harness_case(tmp_path)
    calls: list[dict] = []

    async def installer(*args, **kwargs):
        calls.append(kwargs)
        reused = sorted(kwargs['reuse']['records']) if kwargs.get('reuse') else None
        return 0, _output(manifest, capabilities.platform, reused=reused)

    clean_runs = []

    async def clean(*args, **kwargs):
        clean_runs.append(len(calls))
        return False, 'fixture consumer stop'

    monkeypatch.setattr(harness, '_install', installer)
    monkeypatch.setattr(harness, 'verify_env_cache_clean', clean)
    monkeypatch.setattr(harness, '_reuse_plan', lambda *args: ['install-toolchain', 'install-deps'])
    result: dict = {}
    last = await harness.execute_accepted(snapshot, service, state, image=IMAGE, target=target,
        profile=Profile(model='fixture', base_url='http://localhost:1', unattended=True), result=result,
        carried=carried, keep_carry=True)
    # The reusing run, in the carried cache, then the clean full run in this generation's own cache.
    assert [call.get('carried') for call in calls] == [carried, None]
    assert sorted(calls[0]['reuse']['records']) == ['install-deps', 'install-toolchain']
    assert 'reuse' not in calls[1]
    assert clean_runs == [2]  # the clean consumer judged the full run, never the reusing one
    assert result['install_reuse'] == {'reused': ['install-toolchain', 'install-deps'],
        'base_manifest_digest': carried.manifest.digest(), 'cache_mount': '/devenv/suite', 'run_passed': True,
        'seconds': result['install_reuse']['seconds'], 'command_seconds': result['install_reuse']['command_seconds'],
        'clean_confirmation_ran': True}
    assert result['installer_passed'] is True and 'reused_installs' not in result['installer_evidence']
    # The consumer failed, so the generation is rejected; the next one carries the full run's cache.
    assert last is not None and last.cache_dir == cache.cache_dir and last.mount == '/devenv/suite'


@pytest.mark.asyncio
async def test_a_failed_reusing_run_is_an_ordinary_failure_with_no_full_run(tmp_path, monkeypatch) -> None:
    import scripts.validate_environment_repositories as harness

    service, _cache, state, capabilities, manifest, target, snapshot, carried = _harness_case(tmp_path)
    calls: list[dict] = []
    recorded: list[dict] = []

    async def installer(*args, **kwargs):
        calls.append(kwargs)
        return 1, _output(manifest, capabilities.platform, failed='install-image',
                          reused=sorted(kwargs['reuse']['records']))

    monkeypatch.setattr(harness, '_install', installer)
    monkeypatch.setattr(harness, '_reuse_plan', lambda *args: ['install-toolchain', 'install-deps'])
    monkeypatch.setattr(service, 'record_bootstrap_execution',
                        lambda name, state, evidence, **kwargs: recorded.append(evidence))
    monkeypatch.setattr(service, 'on_bootstrap_complete', lambda *args: None)
    result: dict = {}
    last = await harness.execute_accepted(snapshot, service, state, image=IMAGE, target=target,
        profile=Profile(model='fixture', base_url='http://localhost:1', unattended=True), result=result,
        carried=carried, keep_carry=True)
    assert len(calls) == 1
    assert result['reason_code'] == 'installer_failed' and result['install_reuse']['run_passed'] is False
    assert 'clean_confirmation_ran' not in result['install_reuse']
    assert recorded and recorded[0]['reused_installs'] == ['install-deps', 'install-toolchain']
    # The next generation carries on in the same carried cache, at the mount its content was built for.
    assert last is not None and last.cache_dir == carried.cache_dir and last.mount == carried.mount


@pytest.mark.asyncio
async def test_a_first_generation_installs_once_as_before(tmp_path, monkeypatch) -> None:
    import scripts.validate_environment_repositories as harness

    service, _cache, state, capabilities, manifest, target, snapshot, _ = _harness_case(tmp_path)
    calls: list[tuple] = []

    async def installer(*args):  # no keyword arguments: the call is exactly the pre-reuse one
        calls.append(args)
        return 0, _output(manifest, capabilities.platform)

    async def clean(*args, **kwargs):
        return False, 'fixture consumer stop'

    monkeypatch.setattr(harness, '_install', installer)
    monkeypatch.setattr(harness, 'verify_env_cache_clean', clean)
    result: dict = {}
    await harness.execute_accepted(snapshot, service, state, image=IMAGE, target=target,
        profile=Profile(model='fixture', base_url='http://localhost:1', unattended=True), result=result)
    assert len(calls) == 1 and 'install_reuse' not in result


def test_the_reuse_plan_needs_the_carried_run_to_be_the_latest_rejection(tmp_path, monkeypatch) -> None:
    import scripts.validate_environment_repositories as harness

    _, cache, _, _, manifest, _, _, carried = _harness_case(tmp_path)
    assert harness._reuse_plan(cache, manifest, IMAGE, None) == []
    cache.environment_attempt = {'fixture': True}
    rejected = [{'manifest_digest': 'e' * 64}]
    monkeypatch.setattr(harness, 'journal_for', lambda cache: SimpleNamespace(rejected=rejected))
    assert harness._reuse_plan(cache, manifest, IMAGE, carried) == []
    rejected.append({'manifest_digest': carried.manifest.digest()})
    capabilities = dict(cache.environment_capabilities, platform=PLATFORM)
    cache.environment_capabilities = capabilities
    assert harness._reuse_plan(cache, manifest, IMAGE, carried) == ['install-toolchain', 'install-deps']


def test_a_report_that_reused_installs_is_never_acceptance_evidence(tmp_path) -> None:
    from coordinare.services.environment_acceptance import execution_report, failed_installer_report

    _, cache, _, capabilities, manifest, _, _, _ = _harness_case(tmp_path)
    passing = _output(manifest, capabilities.platform, reused=['install-toolchain']).decode()
    with pytest.raises(ValueError, match='not acceptance evidence'):
        execution_report(passing, cache, publish=False, runtime_phase='installer')
    assert cache.environment_verification is None or 'reused_installs' not in cache.environment_verification
    # Without the reuse marker the same report is admissible, so only the reuse refuses it.
    data = json.loads(passing)
    data.pop('reused_installs')
    assert execution_report(json.dumps(data), cache, publish=False, runtime_phase='installer').passed
    failing = _output(manifest, capabilities.platform, failed='install-image', reused=['install-toolchain']).decode()
    assert failed_installer_report(failing, cache).reused_installs == ['install-toolchain']


# The private runtime: a reusing installer boots the carried guest disk, and a passing one seals nothing.


def _carry_data(**changes):
    from tests.unit.test_353_runtime_supervisor import runtime_spec

    return {'schema_version': 1, 'carry': True, 'manifest_digest': '1' * 64, 'source_digest': '2' * 64,
            'runtime_digest': runtime_spec().digest(),
            'artifact': {'path': 'carry.qcow2', 'sha256': '3' * 64, 'bytes': 10}, **changes}


def test_a_carry_receipt_is_neither_a_consumer_nor_a_trial_receipt() -> None:
    from coordinare_service_inference.environment.runtime import (
        CarryReceipt,
        RuntimeArtifactReceipt,
        TrialReceipt,
    )
    from pydantic import ValidationError

    from tests.unit.test_353_runtime_supervisor import runtime_spec

    carry = CarryReceipt.model_validate(_carry_data())
    for other in (RuntimeArtifactReceipt, TrialReceipt):
        with pytest.raises(ValidationError):
            other.model_validate(carry.model_dump(mode='json'))
    with pytest.raises(ValidationError, match='another artifact'):
        CarryReceipt.model_validate(_carry_data(artifact={'path': 'other.qcow2', 'sha256': '3' * 64, 'bytes': 10}))
    with pytest.raises(ValueError, match='identity differs'):
        carry.require_binding(source_digest='9' * 64, runtime_digest=runtime_spec().digest())


def test_staging_moves_the_carried_disk_aside_without_changing_it(tmp_path) -> None:
    from coordinare_service_inference.environment.runtime import CARRY_BASE, CarryReceipt
    from coordinare_service_inference.environment.runtime_supervisor import stage_carry

    (tmp_path / 'carry.qcow2').write_bytes(b'new disk')
    (tmp_path / CARRY_BASE).write_bytes(b'the disk the sealing run booted')
    staged = stage_carry(tmp_path, CarryReceipt.model_validate(_carry_data()))
    assert staged.artifact.path == CARRY_BASE and staged.artifact.sha256 == '3' * 64
    assert (tmp_path / CARRY_BASE).read_bytes() == b'new disk' and not (tmp_path / 'carry.qcow2').exists()
    with pytest.raises(ValueError, match='missing'):
        stage_carry(tmp_path, CarryReceipt.model_validate(_carry_data()))


@pytest.mark.asyncio
async def test_only_an_installer_boots_a_staged_carried_disk_of_its_own_source(tmp_path) -> None:
    import time

    from coordinare_service_inference.environment.runtime import CARRY_BASE, CarryReceipt
    from coordinare_service_inference.environment.runtime_supervisor import open_runtime

    from tests.unit.test_353_runtime_supervisor import runtime_spec

    common = {'repo': tmp_path, 'cache': tmp_path, 'scratch': tmp_path, 'artifacts': None,
              'deadline': time.monotonic() + 30, 'manifest_digest': '1' * 64, 'source_digest': '2' * 64}
    staged = CarryReceipt.model_validate(_carry_data(artifact={'path': CARRY_BASE, 'sha256': '3' * 64, 'bytes': 10}))
    with pytest.raises(ValueError, match='artifact policy'):
        await open_runtime(runtime_spec(), install=False, purpose='consumer', carry=staged, **common)
    with pytest.raises(ValueError, match='staged'):
        await open_runtime(runtime_spec(), install=True, carry=CarryReceipt.model_validate(_carry_data()), **common)
    with pytest.raises(ValueError, match='identity differs'):
        await open_runtime(runtime_spec(), install=True, carry=staged, **{**common, 'source_digest': '9' * 64})


@pytest.mark.asyncio
async def test_a_carried_disk_is_sealed_only_by_a_failed_installer() -> None:
    import time

    from coordinare_service_inference.environment.runtime_supervisor import seal_carry

    lease = SimpleNamespace(install=True, installation_passed=False, manifest_digest='1' * 64, source_digest='2' * 64)
    for change in ({'installation_passed': True}, {'install': False}, {'source_digest': '9' * 64}):
        with pytest.raises(ValueError, match='carry identity'):
            await seal_carry(SimpleNamespace(**{**vars(lease), **change}), manifest_digest='1' * 64,
                             source_digest='2' * 64, deadline=time.monotonic() + 5)


async def _run_owned(tmp_path, monkeypatch, *, statuses: dict[str, str], reusing: bool, keep_carry: bool):
    import time

    from coordinare_service_inference.environment import runtime_execution
    from coordinare_service_inference.environment.runtime import CarryReceipt
    from coordinare_service_inference.environment.runtime_supervisor import RuntimeCleanupReport

    from tests.unit.test_353_repair_trial import runtime_manifest

    manifest = runtime_manifest()
    manifest = manifest.model_copy(update={'install': [*manifest.install, manifest.install[0].model_copy(
        update={'id': 'install-image'})]})
    opened: dict = {}
    sealed: list[str] = []

    async def close(*, deadline):
        return RuntimeCleanupReport(True, True, True, True, True)

    async def ssh(_script, **_kwargs):
        return 0, b'containers=\nvolumes=\nnetworks=\n'

    lease = SimpleNamespace(deadline=time.monotonic() + 30, activation_env={}, check_bounds=lambda: None, ssh=ssh,
                            close=close, installation_passed=False, installs_passed=False)

    async def open_runtime(*args, **kwargs):
        opened.update(kwargs)
        return lease

    async def seal(kind):
        sealed.append(kind)
        return SimpleNamespace(kind=kind)

    monkeypatch.setattr(runtime_execution, 'open_runtime', open_runtime)
    monkeypatch.setattr(runtime_execution, 'stage_carry', lambda cache, carry: carry)
    monkeypatch.setattr(runtime_execution, 'seal_runtime', lambda *a, **k: seal('installed'))
    monkeypatch.setattr(runtime_execution, 'seal_trial', lambda *a, **k: seal('trial'))
    monkeypatch.setattr(runtime_execution, 'seal_carry', lambda *a, **k: seal('carry'))

    async def commands(manifest_, **kwargs):
        ids = [command.id for command in manifest_.install] + [check.id for check in manifest_.checks]
        return VerificationReport(manifest_digest=manifest_.digest(), execution_source_digest='2' * 64, results=[
            CheckResult(id=identifier, status=statuses.get(identifier, 'pass'), required=True,
                        exit_code=0 if statuses.get(identifier, 'pass') == 'pass' else 1) for identifier in ids])

    carry = CarryReceipt.model_validate(_carry_data()) if reusing else None
    report = await runtime_execution.execute_with_runtime(
        manifest, cache=tmp_path, repo=tmp_path, scratch=tmp_path, install=True, scope='', secret_names=(),
        execution_source_digest='2' * 64, runtime_artifacts=None, runtime_deadline=time.monotonic() + 30,
        runtime_lease=None, commands=commands, carry=carry, reusing=reusing, keep_carry=keep_carry)
    return report, opened, sealed


@pytest.mark.asyncio
async def test_a_passing_reusing_installer_seals_no_consumer_receipt(tmp_path, monkeypatch) -> None:
    report, opened, sealed = await _run_owned(tmp_path, monkeypatch, statuses={}, reusing=True, keep_carry=True)
    assert report.passed and report.runtime_artifacts is None and sealed == []
    assert opened['carry'] is not None


@pytest.mark.asyncio
async def test_a_first_generation_installer_seals_as_before(tmp_path, monkeypatch) -> None:
    report, opened, sealed = await _run_owned(tmp_path, monkeypatch, statuses={}, reusing=False, keep_carry=False)
    assert report.passed and sealed == ['installed'] and opened['carry'] is None


@pytest.mark.asyncio
async def test_a_failed_installer_keeps_its_disk_only_when_asked_and_some_install_passed(tmp_path, monkeypatch) -> None:
    failed = {'install-image': 'fail'}
    _, _, sealed = await _run_owned(tmp_path, monkeypatch, statuses=failed, reusing=False, keep_carry=False)
    assert sealed == []
    report, _, sealed = await _run_owned(tmp_path, monkeypatch, statuses=failed, reusing=False, keep_carry=True)
    assert sealed == ['carry'] and report.carry_artifacts is not None
    nothing = {'install-tool': 'fail', 'install-image': 'fail'}
    _, _, sealed = await _run_owned(tmp_path, monkeypatch, statuses=nothing, reusing=False, keep_carry=True)
    assert sealed == []
    # Installs passed and a check failed: the trial disk is sealed as before, and it is the one carried.
    _, _, sealed = await _run_owned(tmp_path, monkeypatch, statuses={'baseline': 'fail'}, reusing=False,
                                    keep_carry=True)
    assert sealed == ['trial']


def test_the_carried_disk_is_whichever_disk_the_failed_run_sealed() -> None:
    from coordinare_service_inference.environment.runtime import (
        CarryReceipt,
        RuntimeArtifactReceipt,
        TrialReceipt,
    )

    from coordinare.services.environment_install_reuse import carry_receipt

    binding = {key: value for key, value in _carry_data().items() if key not in {'carry', 'artifact'}}
    plain = VerificationReport(manifest_digest='1' * 64, results=[])
    assert carry_receipt(plain) is None
    trial = TrialReceipt.model_validate({**binding, 'trial': True,
                                         'artifact': {'path': 'trial.qcow2', 'sha256': '4' * 64, 'bytes': 10}})
    assert carry_receipt(plain.model_copy(update={'trial_artifacts': trial})).artifact == trial.artifact
    installed = RuntimeArtifactReceipt.model_validate({**binding, 'sealed': True, 'artifacts': [
        {'path': 'installed.qcow2', 'sha256': '5' * 64, 'bytes': 10}]})
    derived = carry_receipt(plain.model_copy(update={'runtime_artifacts': installed}))
    assert derived is not None and derived.artifact.path == 'installed.qcow2'
    carry = CarryReceipt.model_validate(_carry_data())
    assert carry_receipt(plain.model_copy(update={'carry_artifacts': carry})) == carry


def test_a_failed_run_is_carried_only_when_the_next_generation_could_reuse_it(tmp_path) -> None:
    import scripts.validate_environment_repositories as harness

    previous = _manifest()
    assert harness._worth_carrying(None) is False
    assert harness._worth_carrying(_carried(previous, _report(previous, {'install-image': 'fail'}), tmp_path))
    nothing = {command.id: 'fail' for command in previous.install}
    assert harness._worth_carrying(_carried(previous, _report(previous, nothing), tmp_path)) is False
    runtime = previous.model_copy(update={'runtime': SimpleNamespace()})
    assert harness._worth_carrying(_carried(runtime, _report(previous), tmp_path)) is False


@pytest.mark.asyncio
@pytest.mark.parametrize('install_reuse', [True, False])
async def test_the_next_generation_gets_the_carried_cache_and_the_run_removes_it(tmp_path, monkeypatch,
                                                                                install_reuse) -> None:
    import scripts.validate_environment_repositories as harness

    from coordinare.services.env_cache import EnvCacheService
    from coordinare.services.environment_discovery import DiscoveryLimits
    from coordinare.services.environment_repair import begin_attempt
    from tests.unit.env_manifest_fixture import reviewed_cache

    async def verify() -> None:
        return None

    snapshot = SimpleNamespace(name='suite', org='fixture', commit='a' * 40, verify=verify)
    builds = 0
    first_cache: list[Path] = []

    async def build(self, **kwargs):
        nonlocal builds
        builds += 1
        cache = kwargs['cache_state']
        if builds == 1:
            begin_attempt(cache, DiscoveryLimits(), outer_seconds=600)
            first_cache.append(cache.cache_dir)
        else:
            cache.cache_dir = cache.cache_dir.parent / 'suite-r1'  # a never used generation, as prepare_repair names
        reviewed_cache(cache)

    received: list = []
    removed: list[list[Path]] = []

    async def execute(snapshot, service, state, *, result, carried=None, keep_carry=False, **kwargs):
        cache = state['env_cache']['suite']
        received.append((carried, keep_carry, len(removed)))
        result.update(stage='installer', installer_ran=True)
        if len(received) == 1:
            cache.environment_attempt['status'] = 'repair_pending'
            previous = _manifest()
            return CarriedInstall(cache_dir=cache.cache_dir, mount='/devenv/suite', manifest=previous,
                                  report=_report(previous, {'install-image': 'fail'}), image_ref=IMAGE, carry=None)
        cache.environment_attempt['status'] = 'ready'
        return None

    async def cleanup_roots(roots, image):
        removed.append(list(roots))
        return True

    async def cleanup_case(target, cache, image):
        removed.append([cache.cache_dir])
        return True

    monkeypatch.setattr(EnvCacheService, '_build_manifest_artifacts', build)
    monkeypatch.setattr(EnvCacheService, 'prepare_bootstrap_generation', lambda *args: None)
    monkeypatch.setattr(harness, 'execute_accepted', execute)
    monkeypatch.setattr(harness, '_cleanup_roots', cleanup_roots)
    monkeypatch.setattr(harness, '_cleanup_case', cleanup_case)
    await harness.validate_repository(snapshot, image=IMAGE, output=tmp_path / 'profile', chat=lambda messages: None,
        profile=Profile(model='fixture', base_url='http://localhost:1', execute=True, unattended=True,
                        max_execution_repairs=1, install_reuse=install_reuse))
    assert builds == 2
    (carried, keep_first, _), (second, keep_second, before_second) = received
    assert carried is None and keep_first is install_reuse and keep_second is False
    removed_before = [path for roots in removed[:before_second] for path in roots]
    removed_after = [path for roots in removed[before_second:] for path in roots]
    if install_reuse:
        assert second is not None and second.cache_dir == first_cache[0]
        # Kept through the repaired generation's execution, then removed with the run's other private state.
        assert first_cache[0] not in removed_before and first_cache[0] in removed_after
    else:
        assert second is None
        assert first_cache[0] in removed_before  # removed before the next generation, as before


def test_the_time_estimate_uses_the_last_full_execution_after_a_reusing_one():
    # Maintainer ruling 2026-12-05: a fast reusing run understates the next generation, which still needs a clean full
    # run to pass, so the estimate takes the last execution that installed from an empty cache.
    from coordinare.services.environment_repair import repair_time_estimate

    def entry(execution, reused=None):
        return {'timing': {'generation': 1, 'install_only': False, 'discovery_seconds': 600.0,
                           'execution_seconds': execution},
                'report': {'reused_installs': reused} if reused else {}}

    full, reusing = entry(2400.0), entry(300.0, ['install-ruby'])
    assert repair_time_estimate([full, reusing], install_only=False)['execution_seconds'] == 2400.0
    assert repair_time_estimate([reusing], install_only=False)['execution_seconds'] == 300.0
    assert repair_time_estimate([reusing, entry(1800.0)], install_only=False)['execution_seconds'] == 1800.0


def test_a_debug_resume_reuses_installs_and_a_reviewed_resume_never_does(tmp_path):
    # A debug resume is never gate evidence; a reviewed resume may be, so its generations always install from empty.
    from scripts.validate_environment_repositories import Profile, reuse_allowed

    def profile(**changes):
        return Profile(model='m', base_url='http://127.0.0.1:1', api_key_env='K', **changes)

    assert reuse_allowed(profile())
    assert reuse_allowed(profile(resume_from=tmp_path, resume_mode='debug'))
    assert not reuse_allowed(profile(resume_from=tmp_path, resume_mode='reviewed'))
    assert not reuse_allowed(profile(install_reuse=False))


def test_a_trial_credits_the_leftover_carried_base_and_nothing_else(tmp_path) -> None:
    """Dettmore native-017: a reusing installer sealed trial.qcow2 beside the carry-base.qcow2 it booted; the trial
    counted both against its cache ceiling and refused to start. Only a trial credits the leftover base."""
    from coordinare_service_inference.environment.runtime import CARRY_BASE, TRIAL_DISK
    from coordinare_service_inference.environment.runtime_supervisor import carried_allocation

    assert carried_allocation(tmp_path, 'trial', None) == 0
    (tmp_path / CARRY_BASE).write_bytes(b'b' * 65536)
    (tmp_path / TRIAL_DISK).write_bytes(b't' * 65536)
    base = (tmp_path / CARRY_BASE).stat().st_blocks * 512
    assert base > 0
    assert carried_allocation(tmp_path, 'trial', None) == base
    assert carried_allocation(tmp_path, 'consumer', None) == 0
    assert carried_allocation(tmp_path, 'installer', None) == 0
    assert carried_allocation(tmp_path, 'installer', CARRY_BASE) == base


def test_a_trial_without_a_report_names_only_the_runtime_refusal() -> None:
    from scripts.validate_environment_repositories import trial_failure_reason

    lines = ['Traceback (most recent call last):', '  File "/x.py", line 1', 'RuntimeError: private runtime cache '
             'ceiling exhausted']
    assert trial_failure_reason(lines) == 'the runtime refused it (private runtime cache ceiling exhausted)'
    assert trial_failure_reason(['RuntimeError: secret project text']) == 'it produced no report'
    assert trial_failure_reason([]) == 'it produced no report'
