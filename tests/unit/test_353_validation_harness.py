"""The opt-in field harness cannot turn accepted proposals into unverified readiness."""

from __future__ import annotations

import json
import subprocess

import pytest
from scripts.validate_environment_repositories import (
    Profile,
    Snapshot,
    execution_authorized,
    final_readiness,
    new_profile_directory,
    validate_repository,
)

from tests.unit.scope_chat_fixture import ScopeChatFixture


def test_scope_refuses_deployment_command_without_operator_review(tmp_path):
    assert not execution_authorized(
        tmp_path / "execution-approved.json",
        manifest_digest="a" * 64,
        source_commit="b" * 40,
        image="trusted@sha256:" + "c" * 64,
    )
    approval = {
        "scope": "deployment",
        "approved": True,
        "manifest_digest": "a" * 64,
        "source_commit": "b" * 40,
        "image_ref": "trusted@sha256:" + "c" * 64,
    }
    path = tmp_path / "execution-approved.json"
    path.write_text(json.dumps(approval))
    assert not execution_authorized(
        path, manifest_digest="a" * 64, source_commit="b" * 40, image=approval["image_ref"],
    )
    approval["scope"] = "environment_validation"
    path.write_text(json.dumps(approval))
    assert execution_authorized(
        path, manifest_digest="a" * 64, source_commit="b" * 40, image=approval["image_ref"],
    )
    assert not execution_authorized(
        path, manifest_digest="d" * 64, source_commit="b" * 40, image=approval["image_ref"],
    )


def test_probe_scope_is_separate_and_binds_exact_runtime(tmp_path):
    from scripts.validate_environment_repositories import probe_authorized

    from tests.unit.test_353_environment_probes import plan
    p = plan()
    path = tmp_path/'probe-approved.json'
    assert not probe_authorized(path, p)
    approval = {'approved':True, 'scope':'environment_probe', 'plan_digest':p.digest(),
        'source_commit':p.source_commit, 'image_ref':p.capabilities.image_ref, 'platform':p.capabilities.platform}
    path.write_text(json.dumps(approval))
    assert probe_authorized(path, p)
    assert not execution_authorized(path, manifest_digest=p.digest(), source_commit=p.source_commit,
        image=p.capabilities.image_ref)
    for key in ('scope', 'plan_digest', 'source_commit', 'image_ref', 'platform'):
        path.write_text(json.dumps({**approval,key:'wrong'}))
        assert not probe_authorized(path, p)


@pytest.mark.asyncio
async def test_probe_approval_timeout_cannot_execute_or_renew_deadline(tmp_path):
    import time

    from scripts.validate_environment_repositories import await_probe_approval

    from tests.unit.test_353_environment_probes import plan
    before = time.monotonic()
    with pytest.raises(TimeoutError):
        await await_probe_approval(tmp_path, plan(), seconds=0.01)
    assert time.monotonic() - before < 1
    assert (tmp_path/'probe-proposal.json').exists()
    assert not (tmp_path/'probe-approved.json').exists()


@pytest.mark.asyncio
async def test_repair_discovery_failure_reports_current_stage(tmp_path, monkeypatch):
    from types import SimpleNamespace

    from coordinare.services.env_cache import EnvCacheService
    from coordinare.services.environment_attempt import EnvironmentDiscoveryError
    from coordinare.services.environment_discovery import DiscoveryLimits
    from coordinare.services.environment_repair import begin_attempt
    from tests.unit.env_manifest_fixture import reviewed_cache

    calls = 0
    async def verify():
        return None
    snapshot = SimpleNamespace(name='suite', org='fixture', commit='a'*40, verify=verify)
    async def build(self, **kwargs):
        nonlocal calls
        calls += 1
        cache = kwargs['cache_state']
        if calls == 1:
            begin_attempt(cache, DiscoveryLimits(), outer_seconds=600)
            reviewed_cache(cache)
            return
        cache.environment_attempt['diagnostics'] = {'stage':'repair_preparation', 'error_code':'repair_evidence_unavailable'}
        raise EnvironmentDiscoveryError('mandatory evidence unavailable', code='repair_evidence_unavailable')
    async def execute(snapshot, service, state, **kwargs):
        state['env_cache']['suite'].environment_attempt['status'] = 'repair_pending'
        kwargs['result'].update(stage='installer', installer_ran=True)
    async def cleanup(*args):
        return True
    monkeypatch.setattr(EnvCacheService, '_build_manifest_artifacts', build)
    monkeypatch.setattr(EnvCacheService, 'prepare_bootstrap_generation', lambda *args:None)
    monkeypatch.setattr('scripts.validate_environment_repositories.execute_accepted', execute)
    monkeypatch.setattr('scripts.validate_environment_repositories._cleanup_case', cleanup)
    result = await validate_repository(snapshot, image='trusted@sha256:'+'a'*64,
        output=tmp_path/'profile', profile=Profile(model='fixture',base_url='http://localhost:1',execute=True),
        chat=lambda messages:None)
    assert calls == 2
    assert result['stage'] == 'repair_preparation'
    assert result['reason_code'] == 'repair_evidence_unavailable'
    assert result['ready_at_validation'] is False


@pytest.mark.parametrize(
    "values", [(True, None, True), (True, False, True), (False, True, True), (True, True, False)],
)
def test_missing_clean_evidence_never_ready(values):
    assert not final_readiness(installer_passed=values[0], clean_passed=values[1], frozen=values[2])


def test_profiles_and_snapshots_do_not_overwrite_baseline(tmp_path):
    root = tmp_path / "profile"
    new_profile_directory(root)
    (root / "report.json").write_text('{"status":"held"}')
    with pytest.raises(FileExistsError):
        new_profile_directory(root)
    assert (root / "report.json").read_text() == '{"status":"held"}'
    assert root.stat().st_mode & 0o777 == 0o700


@pytest.mark.asyncio
async def test_hold_never_launches_installer(tmp_path, monkeypatch):
    source = tmp_path / "snapshot"
    source.mkdir()
    subprocess.run(["git", "init", "-q", str(source)], check=True)
    (source / "guide").write_text("Use the documented tool")
    subprocess.run(["git", "-C", str(source), "add", "guide"], check=True)
    subprocess.run(
        [
            "git",
            "-C",
            str(source),
            "-c",
            "user.name=Fixture",
            "-c",
            "user.email=fixture@example.invalid",
            "-c",
            "core.hooksPath=/dev/null",
            "commit",
            "-qm",
            "snapshot",
        ],
        check=True,
    )
    commit = subprocess.check_output(
        ["git", "-C", str(source), "rev-parse", "HEAD"], text=True,
    ).strip()
    snapshot = Snapshot(source=source, commit=commit, org="fixture", name="sample")

    async def image_identity(image):
        return image, "linux/x86_64"

    async def invalid_model(messages):
        return "{}"

    async def forbidden(*args, **kwargs):
        raise AssertionError("a held proposal launched installation")

    monkeypatch.setattr(
        "coordinare.services.environment_capabilities._docker_identity", image_identity,
    )
    monkeypatch.setattr("scripts.validate_environment_repositories.execute_accepted", forbidden)
    result = await validate_repository(
        snapshot,
        image="trusted@sha256:" + "a" * 64,
        output=tmp_path / "attempt",
        profile=Profile(model="fixture", base_url="http://localhost:1", execute=True),
        chat=invalid_model,
    )
    assert result["status"] == "held"
    assert result["independent_review_reached"] is False
    assert result["installer_ran"] is False
    assert result["clean_consumer_ran"] is False
    assert result["live_daemon_exercised"] is False
    assert (source / "guide").read_text() == "Use the documented tool"


def test_image_must_contain_current_candidate_code(monkeypatch):
    from scripts.environment_validation_image import verify_image_code

    monkeypatch.setattr("scripts.environment_validation_image._docker", lambda *args: json.dumps({
        "platform": "linux/x86_64", "files": {"runner.py": "outdated"}}))
    with pytest.raises(ValueError, match="differs from the checkout"):
        verify_image_code("trusted@sha256:" + "c" * 64)


@pytest.mark.asyncio
async def test_scope_approval_cannot_waive_missing_clean_evidence(tmp_path, monkeypatch):
    from types import SimpleNamespace

    from scripts.validate_environment_repositories import execute_accepted

    from coordinare.services.environment_acceptance import accepted_environment
    from tests.unit.env_manifest_fixture import reviewed_cache, verification_output
    from tests.unit.test_353_bootstrap_pipeline import setup

    service, cache, state, capabilities = setup(tmp_path)
    reviewed_cache(cache, capabilities=capabilities)
    target = tmp_path / "case"
    target.mkdir()
    snapshot = SimpleNamespace(name="suite", commit=cache.bootstrap_commit_sha)

    async def verify():
        return None

    snapshot.verify = verify
    (target / "execution-approved.json").write_text(json.dumps({"scope": "environment_validation", "approved": True,
        "manifest_digest": accepted_environment(cache).digest(), "source_commit": snapshot.commit,
        "image_ref": capabilities.image_ref}))

    async def installer(*args):
        report = json.loads(verification_output(cache.environment_manifest))
        report["platform"] = capabilities.platform
        return 0, (json.dumps(report) + "\n").encode()

    async def missing_clean(*args, **kwargs):
        return None, "external verifier unavailable"

    async def forbidden_freeze(*args):
        raise AssertionError("missing clean evidence reached freeze")

    monkeypatch.setattr("scripts.validate_environment_repositories._install", installer)
    monkeypatch.setattr("scripts.validate_environment_repositories.verify_env_cache_clean", missing_clean)
    monkeypatch.setattr(service, "freeze_provenance", forbidden_freeze)
    result = {"ready_at_validation": False}
    await execute_accepted(snapshot, service, state, image=capabilities.image_ref, target=target,
        profile=Profile(model="fixture", base_url="http://localhost:1"), result=result)
    assert result["installer_ran"] is True
    assert result["clean_consumer_ran"] is True
    assert result["ready_at_validation"] is False
    assert result["reason_code"] == "clean_consumer_held"


@pytest.mark.asyncio
async def test_private_installer_clone_ignores_host_git_filters(tmp_path, monkeypatch):
    import asyncio
    import shlex

    from scripts.validate_environment_repositories import _install

    from tests.unit.env_manifest_fixture import reviewed_cache
    from tests.unit.test_353_bootstrap_pipeline import setup

    source = tmp_path / "source"
    source.mkdir()
    subprocess.run(["git", "init", "-q", str(source)], check=True)
    (source / ".gitattributes").write_text("payload filter=host-filter\n")
    (source / "payload").write_text("source bytes\n")
    subprocess.run(["git", "-C", str(source), "add", "."], check=True)
    subprocess.run(["git", "-C", str(source), "-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid",
        "-c", "core.hooksPath=/dev/null", "commit", "-qm", "snapshot"], check=True)
    commit = subprocess.check_output(["git", "-C", str(source), "rev-parse", "HEAD"], text=True).strip()
    marker = tmp_path / "host-filter-ran"
    configuration = tmp_path / "host.gitconfig"
    configuration.write_text('[filter "host-filter"]\n\tsmudge = touch ' + shlex.quote(str(marker)) + '; cat\n')
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(configuration))
    real_exec = asyncio.create_subprocess_exec

    async def boundary(*args, **kwargs):
        if args[0] == "docker":
            raise RuntimeError("isolated execution boundary reached")
        return await real_exec(*args, **kwargs)

    monkeypatch.setattr(asyncio, "create_subprocess_exec", boundary)
    _service, cache, _state, capabilities = setup(tmp_path)
    reviewed_cache(cache, capabilities=capabilities)
    target = tmp_path / "case"
    target.mkdir()
    with pytest.raises(RuntimeError, match="execution boundary"):
        await _install(Snapshot(source, commit, "fixture", "suite"), cache, capabilities.image_ref, target, 5)
    assert not marker.exists(), "repository attributes invoked a host Git filter outside the container"
    assert (target / "installer-source/payload").read_text() == "source bytes\n"


@pytest.mark.asyncio
@pytest.mark.parametrize('code,error,confirmed', [
    (0, b'', True), (1, b'Error: No such container: fixture', True),
    (1, b'Cannot connect to the Docker daemon', False),
])
async def test_cleanup_requires_confirmed_container_absence(monkeypatch, code, error, confirmed):
    from unittest.mock import AsyncMock

    from scripts.validate_environment_repositories import _remove_container

    process = AsyncMock()
    process.returncode = code
    process.communicate.return_value = (b'', error)
    monkeypatch.setattr('asyncio.create_subprocess_exec', AsyncMock(return_value=process))
    assert await _remove_container('fixture') is confirmed


@pytest.mark.asyncio
@pytest.mark.parametrize('confirmed,expected', [(True, 2), (False, 1)])
async def test_harness_archives_rejected_attempt_and_requires_new_scope(tmp_path, monkeypatch, confirmed, expected):
    from tests.unit.test_353_bootstrap_pipeline import probe_transport
    async def approve_probe(target, plan, **kwargs):
        from scripts.validate_environment_repositories import probe_authorized
        (target/'probe-approved.json').write_text(json.dumps({'approved':True,'scope':'environment_probe',
            'plan_digest':plan.digest(),'source_commit':plan.source_commit,'image_ref':plan.capabilities.image_ref,
            'platform':plan.capabilities.platform}))
        assert probe_authorized(target/'probe-approved.json', plan)
    monkeypatch.setattr('coordinare.services.environment_probe_service.execute_environment_probe', probe_transport)
    monkeypatch.setattr('scripts.validate_environment_repositories.await_probe_approval', approve_probe)

    from tests.unit.env_manifest_fixture import verification_output
    from tests.unit.test_353_bootstrap_pipeline import SOURCE, Proposal

    source = tmp_path / 'source'
    source.mkdir()
    subprocess.run(['git', 'init', '-q', str(source)], check=True)
    (source/'guide').write_text(SOURCE)
    subprocess.run(['git', '-C', str(source), 'add', '.'], check=True)
    subprocess.run(['git', '-C', str(source), '-c', 'user.name=Fixture', '-c',
        'user.email=fixture@example.invalid', '-c', 'core.hooksPath=/dev/null', 'commit', '-qm', 'source'], check=True)
    commit = subprocess.check_output(['git', '-C', str(source), 'rev-parse', 'HEAD'], text=True).strip()
    image = 'trusted@sha256:'+'a'*64
    async def identity(_image):
        return image, 'linux/x86_64'
    monkeypatch.setattr('coordinare.services.environment_capabilities._docker_identity', identity)
    paths = []
    async def cleanup(target, cache, image):
        import shutil
        if cache.cache_dir.exists():
            shutil.rmtree(cache.cache_dir)
        return True
    monkeypatch.setattr('scripts.validate_environment_repositories._cleanup_case', cleanup)
    async def execute(snapshot, service, state, *, target, result, **kwargs):
        cache = state['env_cache'][snapshot.name]
        paths.append(cache.cache_dir)
        assert not (target/'execution-approved.json').exists()
        if len(paths) == 1:
            from coordinare_service_inference.environment.execution_source import (
                ExecutionSourceIdentity,
            )
            report = json.loads(verification_output(cache.environment_manifest,
                execution_source=ExecutionSourceIdentity.model_validate(cache.environment_execution_source)))
            report.update(platform='linux/x86_64', image_ref=image)
            report['results'][0].update(status='fail', exit_code=2)
            service.record_bootstrap_execution(snapshot.name, state, report, cleanup_confirmed=confirmed)
            service.on_bootstrap_complete(snapshot.name, False, state)
        result.update(status='held', reason_code='execution_scope_not_approved')
    monkeypatch.setattr('scripts.validate_environment_repositories.execute_accepted', execute)
    output = tmp_path/'profile'
    agent = Proposal()
    result = await validate_repository(Snapshot(source, commit, 'fixture', 'suite'), image=image,
        output=output, profile=Profile(model='fixture', base_url='http://localhost:1', execute=True), chat=ScopeChatFixture(agent, 'guide'))
    assert len(paths) == expected, result
    assert agent.review_starts == expected
    assert len(result['attempts']) == expected
    assert (output/'attempt-000/accepted-manifest.json').exists()
    assert (output/'attempt-000/result.json').exists()
    if confirmed:
        assert paths[0] != paths[1]
        assert (output/'attempt-001/accepted-assessment.json').exists()
    assert not result['ready_at_validation']


def test_candidate_cleanup_releases_owned_registry_storage(tmp_path, monkeypatch):
    from types import SimpleNamespace

    from scripts import environment_validation_image as images

    storage = {'owned_registry_volume', 'unrelated_volume'}
    registry = None
    def docker(*args, **kwargs):
        nonlocal registry
        if args[0] == 'run':
            registry = args[args.index('--name')+1]
        if args[0] == 'push':
            return 'digest: sha256:'+'a'*64
        if args[:2] == ('image', 'inspect'):
            return '[]'
        return ''
    def process(args, **kwargs):
        if args[1] == 'logs':
            return SimpleNamespace(returncode=0, stdout='listening on 127.0.0.1:5000', stderr='')
        if args[1] == 'rm':
            assert args[-1] == registry
            if '-v' in args or '--volumes' in args:
                storage.remove('owned_registry_volume')
        return SimpleNamespace(returncode=0, stdout='', stderr='')
    monkeypatch.setattr(images, '_docker', docker)
    monkeypatch.setattr(images.subprocess, 'run', process)
    monkeypatch.setattr(images, 'verify_image_code', lambda image: {'image_ref':image})
    with images.candidate_image('base@sha256:'+'b'*64, tmp_path/'image'):
        assert 'owned_registry_volume' in storage
    assert storage == {'unrelated_volume'}, 'registry removal leaked its anonymous upload storage'


@pytest.mark.asyncio
@pytest.mark.parametrize('removal_confirmed', [True,False])
async def test_owned_cleanup_handles_readonly_directories_without_following_links(tmp_path,monkeypatch,removal_confirmed):
    import asyncio
    import sys
    from pathlib import Path
    from types import SimpleNamespace

    from scripts import validate_environment_repositories as harness
    monkeypatch.chdir(tmp_path)
    cache=SimpleNamespace(cache_dir=Path('case/cache'))
    target=Path('case/attempt')
    outside=tmp_path/'outside'
    outside.mkdir()
    (outside/'preserved').write_text('untouched')
    outside.chmod(0o555)
    roots=[cache.cache_dir,target/'installer-source']
    for root in roots:
        nested=root/'readonly'/'nested'
        nested.mkdir(parents=True)
        (nested/'artifact').write_text('owned')
        (root/'outside-link').symlink_to(outside,target_is_directory=True)
        nested.chmod(0o555)
        nested.parent.chmod(0o555)
    real_create=asyncio.create_subprocess_exec
    removed=[]
    async def create(*args,**kwargs):
        mount=args[args.index('-v')+1]
        owned=Path(mount.rsplit(':/cleanup',1)[0]).resolve()
        assert owned in [root.resolve() for root in roots]
        program=args[-1].replace("'/cleanup'",repr(str(owned)))
        return await real_create(sys.executable,'-c',program,**kwargs)
    async def remove(name):
        removed.append(name)
        return removal_confirmed
    monkeypatch.setattr(harness.asyncio,'create_subprocess_exec',create)
    monkeypatch.setattr(harness,'_remove_container',remove)
    assert await harness._cleanup_case(target,cache,'fixture-image') is removal_confirmed
    assert (outside/'preserved').read_text()=='untouched'
    assert outside.stat().st_mode & 0o777 == 0o555
    outside.chmod(0o755)
    if removal_confirmed:
        assert all(not root.exists() for root in roots)
        assert len(removed)==2
    else:
        assert len(removed)==1


@pytest.mark.asyncio
async def test_snapshot_bundle_ignores_mutable_checkout_and_preserves_modes(tmp_path):
    import hashlib
    import subprocess
    import time

    from coordinare_service_inference.environment.execution_source_restore import (
        restore_execution_bundle,
    )
    from scripts.validate_environment_repositories import Snapshot

    repo = tmp_path / "snapshot"
    repo.mkdir()

    def git(*args):
        return subprocess.run(
            ["git", "-C", str(repo), *args], capture_output=True, check=True,
        ).stdout

    git("init")
    git("config", "user.name", "test")
    git("config", "user.email", "test@example.com")
    (repo / "asset").write_bytes(b"\x00\xff")
    (repo / "tool").write_text("#!/bin/sh\nexit 0\n")
    (repo / "tool").chmod(0o700)
    (repo / "link").symlink_to("asset")
    git("add", ".")
    git("commit", "-m", "fixture")
    commit = git("rev-parse", "HEAD").decode().strip()
    (repo / "asset").write_bytes(b"changed")
    snapshot = Snapshot(repo, commit, "fixture", "suite")
    assert hasattr(snapshot, "prepare_execution_source")
    assert await snapshot.get_branch_head_sha() == commit
    assert await snapshot.get_file_blob_sha('fixture','suite','asset') == hashlib.sha1(b'blob 2\0\x00\xff').hexdigest()
    assert await snapshot.get_file_blob_sha('fixture','suite','missing') is None
    bundle = await snapshot.prepare_execution_source(
        "fixture",
        "suite",
        commit=commit,
        destination=tmp_path / "owned",
        deadline=time.monotonic() + 30,
    )
    restore_execution_bundle(
        bundle.payload_path, tmp_path / "restored", expected=bundle.identity, review_inputs={},
    )
    assert (tmp_path / "restored/asset").read_bytes() == b"\x00\xff"
    assert (tmp_path / "restored/link").is_symlink()
    assert (tmp_path / "restored/tool").stat().st_mode & 0o100
    assert bundle.payload_sha256 == hashlib.sha256(bundle.payload_path.read_bytes()).hexdigest()


@pytest.mark.asyncio
async def test_current_installer_report_replaces_previous_failed_generation(tmp_path, monkeypatch):
    from types import SimpleNamespace

    from scripts.validate_environment_repositories import execute_accepted

    from coordinare.services.environment_acceptance import accepted_environment
    from tests.unit.env_manifest_fixture import reviewed_cache, verification_output
    from tests.unit.test_353_bootstrap_pipeline import setup

    service, cache, state, capabilities = setup(tmp_path)
    reviewed_cache(cache, capabilities=capabilities)
    target = tmp_path / "case"
    target.mkdir()
    snapshot = SimpleNamespace(name="suite", commit=cache.bootstrap_commit_sha)

    async def verify():
        pass

    snapshot.verify = verify
    (target / "execution-approved.json").write_text(
        json.dumps(
            {
                "scope": "environment_validation",
                "approved": True,
                "manifest_digest": accepted_environment(cache).digest(),
                "source_commit": snapshot.commit,
                "image_ref": capabilities.image_ref,
            },
        ),
    )

    async def installer(*args):
        report = json.loads(verification_output(cache.environment_manifest))
        report["platform"] = capabilities.platform
        return 0, json.dumps(report).encode()

    async def clean(*args, **kwargs):
        return False, "actual check failed"

    monkeypatch.setattr("scripts.validate_environment_repositories._install", installer)
    monkeypatch.setattr("scripts.validate_environment_repositories.verify_env_cache_clean", clean)
    result = {
        "installer_evidence": {"manifest_digest": "old-failed-digest"},
        "clean_evidence": {"manifest_digest": "old-clean"},
    }
    await execute_accepted(
        snapshot,
        service,
        state,
        image=capabilities.image_ref,
        target=target,
        profile=Profile(model="fixture", base_url="http://localhost:1"),
        result=result,
    )
    assert result["installer_passed"] is True
    assert result["installer_evidence"]["manifest_digest"] == accepted_environment(cache).digest()
    assert result["installer_evidence"]["passed"] is True
    assert (
        result["clean_evidence"] is None
        or result["clean_evidence"]["manifest_digest"] != "old-clean"
    )


@pytest.mark.asyncio
async def test_real_installer_entrypoint_checks_source_before_install_actions(tmp_path):
    import importlib.util
    import subprocess
    import sys

    from coordinare_service_inference.environment.execution_source_checkout import checkout_identity

    from tests.unit.env_manifest_fixture import reviewed_metadata

    assert (
        importlib.util.find_spec(
            "coordinare_service_inference.environment.execution_source_install",
        )
        is not None
    )
    repo = tmp_path / "repo"
    repo.mkdir()

    def git(*args):
        return subprocess.run(
            ["git", "-C", str(repo), *args], capture_output=True, check=True,
        ).stdout

    git("init")
    git("config", "user.name", "test")
    git("config", "user.email", "test@example.com")
    (repo / "guide").write_text("baseline")
    git("add", ".")
    git("commit", "-m", "fixture")
    commit = git("rev-parse", "HEAD").decode().strip()
    identity = await checkout_identity(repo, commit=commit, review_inputs={})
    cache = tmp_path / "cache"
    cache.mkdir()
    marker = cache / "installed"
    metadata = reviewed_metadata(
        source_commit=commit,
        inputs={"guide": __import__("hashlib").sha256(b"baseline").hexdigest()},
        install=[
            {
                "id": "install",
                "argv": [
                    sys.executable,
                    "-c",
                    'import pathlib,sys;pathlib.Path(sys.argv[1]).write_text("installed")',
                    "{cache}/installed",
                ],
            },
        ],
    )
    payload = json.dumps(
        {"manifest": metadata["environment_manifest"], "execution_source": identity.model_dump()},
    ).encode()
    args = [
        sys.executable,
        "-I",
        "-m",
        "coordinare_service_inference.environment.execution_source_install",
        "--repo",
        str(repo),
        "--cache",
        str(cache),
        "--scratch",
        str(tmp_path),
    ]
    (repo / "guide").write_text("modified")
    failed = subprocess.run(args, input=payload, capture_output=True)
    assert failed.returncode != 0 and not marker.exists()
    (repo / "guide").write_text("baseline")
    passed = subprocess.run(args, input=payload, capture_output=True)
    assert passed.returncode == 0, passed.stderr.decode()
    assert marker.read_text() == "installed"
    assert json.loads(passed.stdout)["execution_source_digest"] == identity.digest()


@pytest.mark.asyncio
async def test_pinned_missing_directory_link_does_not_abort_text_batch(tmp_path):
    from coordinare.services.environment_discovery import DiscoveryLimits
    from coordinare.services.environment_inspection import SourceInspection

    repo = tmp_path / "snapshot"
    repo.mkdir()

    def git(*args):
        return subprocess.run(["git", "-C", str(repo), *args], capture_output=True, check=True).stdout

    git("init", "-q")
    (repo / ".opencode").mkdir()
    (repo / ".opencode/skill").symlink_to("../.agents/skills")
    (repo / ".gitattributes").write_text("* text=auto\n")
    (repo / "attributes-link").symlink_to(".gitattributes")
    git("add", ".")
    git("-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid",
        "-c", "core.hooksPath=/dev/null", "commit", "-qm", "snapshot")
    commit = git("rev-parse", "HEAD").decode().strip()
    # A host-only target must never become evidence for the pinned repository.
    (repo / ".agents/skills").mkdir(parents=True)
    (repo / ".agents/skills/private").write_text("host-only content")
    snapshot = Snapshot(repo, commit, "fixture", "sample")
    paths = await snapshot.get_repository_paths("fixture", "sample", ref=commit)

    async def fetch(path):
        return await snapshot.get_file_content("fixture", "sample", path, ref=commit)

    inspection = SourceInspection(paths, fetch, DiscoveryLimits())
    result = await inspection.tool_result({"tool": "read_files",
        "paths": [".opencode/skill", ".gitattributes", "attributes-link"]})
    assert snapshot.modes[".opencode/skill"] == "120000"
    assert result["errors"] == [{"index": 0, "code": "source_unavailable"}]
    assert [item["path"] for item in result["files"]] == [".gitattributes", "attributes-link"]
    assert all(item["content"] == "* text=auto\n" for item in result["files"])
    assert set(inspection.inputs) == {".gitattributes", "attributes-link"}
    assert "host-only" not in json.dumps(result)


@pytest.mark.asyncio
async def test_source_review_count_is_visible_before_executable_review(tmp_path, monkeypatch):
    from tests.unit.test_353_bootstrap_pipeline import SOURCE, Proposal

    source = tmp_path/'source'
    source.mkdir()
    subprocess.run(['git', 'init', '-q', str(source)], check=True)
    (source/'guide').write_text(SOURCE)
    subprocess.run(['git', '-C', str(source), 'add', '.'], check=True)
    subprocess.run(['git', '-C', str(source), '-c', 'user.name=Fixture', '-c',
        'user.email=fixture@example.invalid', '-c', 'core.hooksPath=/dev/null', 'commit', '-qm', 'source'], check=True)
    commit = subprocess.check_output(['git', '-C', str(source), 'rev-parse', 'HEAD'], text=True).strip()
    image = 'trusted@sha256:'+'a'*64
    async def identity(_image):
        return image, 'linux/x86_64'
    monkeypatch.setattr('coordinare.services.environment_capabilities._docker_identity', identity)
    result = await validate_repository(Snapshot(source, commit, 'fixture', 'suite'), image=image,
        output=tmp_path/'profile', profile=Profile(model='fixture', base_url='http://localhost:1', execute=False),
        chat=ScopeChatFixture(Proposal(), 'guide'))
    assert result['independent_source_review_invocations'] == 1
    assert result['independent_source_review_reached'] is True
    assert result['independent_executable_review_invocations'] == 0
    assert result['independent_review_reached'] is False
    assert result['status'] == 'held' and result['ready_at_validation'] is False
    assert result['installer_ran'] is False and result['clean_consumer_ran'] is False


@pytest.mark.parametrize(('parse', 'good', 'bad'), [('_model_call_allowance', '1024', '5000'),
                                                     ('_context_tokens', '262144', '100'),
                                                     ('_agent_concurrency', '12', '17')])
def test_sharded_discovery_flags_use_product_bounds(parse, good, bad):
    import argparse

    from scripts import validate_environment_repositories as harness
    assert getattr(harness, parse)(good) == int(good)
    with pytest.raises(argparse.ArgumentTypeError):
        getattr(harness, parse)(bad)


def test_profile_carries_sharded_discovery_settings_into_limits():
    from coordinare.config import EnvCacheConfig
    settings = EnvCacheConfig(manifest_max_model_calls=1024, manifest_shard_context_tokens=262144,
                              manifest_agent_concurrency=12, manifest_max_total_reads=8192)
    assert (settings.manifest_max_model_calls, settings.manifest_shard_context_tokens,
            settings.manifest_agent_concurrency) == (1024, 262144, 12)
    assert EnvCacheConfig().manifest_shard_context_tokens is None


@pytest.mark.asyncio
async def test_unattended_probes_run_without_operator_approval(tmp_path, monkeypatch):
    """Dettmore e2e-41 and e2e-44 held at probe_authorization while no operator was watching; the daemon has no such gate."""
    from tests.unit.test_353_bootstrap_pipeline import SOURCE, Proposal, probe_transport

    async def forbidden_wait(*args, **kwargs):
        raise AssertionError('an unattended run waited for probe approval')

    monkeypatch.setattr('coordinare.services.environment_probe_service.execute_environment_probe', probe_transport)
    monkeypatch.setattr('scripts.validate_environment_repositories.await_probe_approval', forbidden_wait)
    source = tmp_path / 'source'
    source.mkdir()
    subprocess.run(['git', 'init', '-q', str(source)], check=True)
    (source/'guide').write_text(SOURCE)
    subprocess.run(['git', '-C', str(source), 'add', '.'], check=True)
    subprocess.run(['git', '-C', str(source), '-c', 'user.name=Fixture', '-c',
        'user.email=fixture@example.invalid', '-c', 'core.hooksPath=/dev/null', 'commit', '-qm', 'source'], check=True)
    commit = subprocess.check_output(['git', '-C', str(source), 'rev-parse', 'HEAD'], text=True).strip()
    image = 'trusted@sha256:'+'a'*64

    async def identity(_image):
        return image, 'linux/x86_64'

    async def cleanup(target, cache, image):
        return True

    executed = []

    async def execute(snapshot, service, state, *, target, result, profile, **kwargs):
        executed.append(profile.unattended)
        result.update(status='held', reason_code='fixture_stop')

    monkeypatch.setattr('coordinare.services.environment_capabilities._docker_identity', identity)
    monkeypatch.setattr('scripts.validate_environment_repositories._cleanup_case', cleanup)
    monkeypatch.setattr('scripts.validate_environment_repositories.execute_accepted', execute)
    output = tmp_path/'profile'
    await validate_repository(Snapshot(source, commit, 'fixture', 'suite'), image=image, output=output,
        profile=Profile(model='fixture', base_url='http://localhost:1', execute=True, unattended=True),
        chat=ScopeChatFixture(Proposal(), 'guide'))
    assert executed and executed[0] is True
    assert (output/'probe-000'/'probe-proposal.json').is_file()
    assert not (output/'probe-000'/'probe-approved.json').exists()


@pytest.mark.asyncio
@pytest.mark.parametrize('unattended', [True, False])
async def test_execution_gate_is_skipped_only_when_unattended(tmp_path, monkeypatch, unattended):
    from types import SimpleNamespace

    from scripts.validate_environment_repositories import execute_accepted

    from tests.unit.env_manifest_fixture import reviewed_cache
    from tests.unit.test_353_bootstrap_pipeline import setup

    service, cache, state, capabilities = setup(tmp_path)
    reviewed_cache(cache, capabilities=capabilities)
    target = tmp_path / 'case'
    target.mkdir()
    snapshot = SimpleNamespace(name='suite', commit=cache.bootstrap_commit_sha)

    async def verify():
        return None

    snapshot.verify = verify
    installs = []

    async def installer(*args):
        installs.append(args)
        raise TimeoutError

    monkeypatch.setattr('scripts.validate_environment_repositories._install', installer)
    result: dict = {}
    await execute_accepted(snapshot, service, state, image=capabilities.image_ref, target=target,
        profile=Profile(model='fixture', base_url='http://localhost:1', approval_timeout=0.01, unattended=unattended),
        result=result)
    assert not (target / 'execution-approved.json').exists()
    assert result['execution_authorization'] == ('unattended' if unattended else 'operator')
    if unattended:
        assert len(installs) == 1 and result['reason_code'] == 'installer_timeout'
    else:
        assert not installs and result['reason_code'] == 'execution_scope_not_approved'


async def _resume_source(tmp_path, *, image):
    """A finished synthetic source run whose accepted contract is bound to the pipeline fixture repository."""
    from tests.unit.test_353_bootstrap_pipeline import Repository
    from tests.unit.test_376_resume import (
        bundle_identity,
        native_capabilities,
        saved_contract,
        write_source,
    )

    manifest, assessment = saved_contract(native_capabilities(image, mount='/devenv/elsewhere'))
    root = tmp_path / 'source'
    write_source(root, manifest.model_dump(mode='json'), assessment.model_dump(mode='json'),
                 execution_source=await bundle_identity(tmp_path, Repository()))
    return root, manifest


async def _resumed_run(tmp_path, monkeypatch, *, passed, **profile):
    from scripts import validate_environment_repositories as harness

    from coordinare.services.environment_acceptance import accepted_environment
    from tests.unit.test_353_bootstrap_pipeline import COMMIT, Repository
    from tests.unit.test_376_resume import NEW_IMAGE, OLD_IMAGE

    class FixtureSnapshot(Repository):
        name, org, commit = 'suite', 'fixture', COMMIT

        async def verify(self):
            return None

    async def identity(image):
        return image, 'linux/aarch64'

    executed = []

    async def execute(snapshot, service, state, *, target, result, **kwargs):
        executed.append(accepted_environment(state['env_cache'][snapshot.name]))
        if passed:
            result.update(status='ready', stage='readiness', ready_at_validation=True)
        else:
            result.update(status='held', stage='installer', reason_code='installer_failed')

    async def no_model(*args, **kwargs):
        raise AssertionError('a resumed run called a model')

    monkeypatch.setattr('coordinare.services.environment_capabilities._docker_identity', identity)
    monkeypatch.setattr(harness, 'execute_accepted', execute)
    source, manifest = await _resume_source(tmp_path, image=OLD_IMAGE)
    output = tmp_path / 'resumed'
    result = await harness.validate_repository(FixtureSnapshot(), image=NEW_IMAGE, output=output, chat=no_model,
        profile=Profile(model='fixture', base_url='http://localhost:1', execute=True, unattended=True,
                        resume_from=source, max_execution_repairs=0, **profile))
    return result, executed, manifest, output


@pytest.mark.asyncio
@pytest.mark.parametrize('passed', [True, False])
async def test_resumed_run_is_never_ready_and_never_gate_eligible(tmp_path, monkeypatch, passed):
    from scripts.validate_environment_repositories import RESUME_PASSED_EXIT, exit_status

    result, executed, manifest, output = await _resumed_run(tmp_path, monkeypatch, passed=passed)
    assert len(executed) == 1 and executed[0] is not None
    assert executed[0].source_commit == manifest.source_commit and executed[0].digest() != manifest.digest()
    assert result['gate_eligible'] is False and result['mode'] == 'resume_debug'
    assert result['ready_at_validation'] is False and result['status'] != 'ready'
    assert result['model_calls'] == 0 and not result['independent_review_reached']
    assert all(attempt['status'] != 'ready' and attempt['gate_eligible'] is False for attempt in result['attempts'])
    recorded = json.loads((output / 'result.json').read_text())
    assert recorded['status'] == result['status'] and recorded['gate_eligible'] is False
    resumed = result['resumed_from']
    assert resumed['source_commit'] == manifest.source_commit and resumed['attempt'] == 0
    assert resumed['original']['manifest_digest'] == manifest.digest() != resumed['rebound']['manifest_digest']
    assert 'manifest.capabilities_digest' in resumed['changed_binding_fields']
    assert json.loads((output / 'attempt-000' / 'accepted-manifest.json').read_text())['capabilities_digest'] \
        == resumed['rebound']['capabilities_digest']
    if passed:
        assert result['status'] == 'resume_ready' and result['resume_passed'] is True
        assert exit_status([result]) == RESUME_PASSED_EXIT != 0
    else:
        # No repair by default: the failure holds with its real reason code.
        assert result['status'] == 'held' and result['reason_code'] == 'installer_failed'
        assert len(result['attempts']) == 1 and exit_status([result]) == 1


@pytest.mark.asyncio
async def test_resume_refuses_a_reused_scope_or_an_unfinished_source(tmp_path, monkeypatch):
    result, executed, _, output = await _resumed_run(tmp_path, monkeypatch, passed=True,
                                                    reuse_scope_from=tmp_path / 'scope')
    assert not executed and result['status'] == 'held' and result['reason_code'] == 'resume_refused'
    assert result['gate_eligible'] is False and not (output / 'attempt-000').exists()
    (tmp_path / 'source' / 'suite' / 'result.json').unlink()
    from scripts import validate_environment_repositories as harness

    from tests.unit.test_353_bootstrap_pipeline import COMMIT, Repository

    class FixtureSnapshot(Repository):
        name, org, commit = 'suite', 'fixture', COMMIT

        async def verify(self):
            return None

    result = await harness.validate_repository(FixtureSnapshot(), image='trusted@sha256:' + 'a' * 64,
        output=tmp_path / 'unfinished', profile=Profile(model='fixture', base_url='http://localhost:1', execute=True,
                                                        resume_from=tmp_path / 'source', max_execution_repairs=0))
    assert result['reason_code'] == 'resume_refused' and 'result.json' in result['reason']


def test_exit_status_never_passes_a_resumed_run():
    from scripts.validate_environment_repositories import RESUME_PASSED_EXIT, exit_status

    ready = {'status': 'ready', 'ready_at_validation': True}
    assert exit_status([ready]) == 0
    assert exit_status([{**ready, 'gate_eligible': False}]) == 1
    assert exit_status([{'status': 'resume_ready', 'ready_at_validation': False, 'gate_eligible': False}]) == RESUME_PASSED_EXIT
    assert exit_status([ready, {'status': 'resume_ready', 'ready_at_validation': False, 'gate_eligible': False}]) == 1


@pytest.mark.parametrize('extra', [
    ['--resume-from', 'source', '--reuse-scope-from', 'scope', '--execute'],
    ['--resume-from', 'source'],
    ['--resume-attempt', '1', '--execute'],
    ['--resume-mode', 'reviewed', '--execute'],
    ['--resume-from', 'source', '--resume-mode', 'reviewed'],
    ['--resume-from', 'source', '--resume-mode', 'gating', '--execute'],
])
def test_resume_flags_refuse_scope_reuse_and_no_execution(tmp_path, monkeypatch, extra):
    from scripts.validate_environment_repositories import main

    monkeypatch.chdir(tmp_path)
    output = tmp_path / 'out'
    with pytest.raises(SystemExit) as raised:
        main(['suite', '--snapshots', 'snapshots', '--output', str(output), '--image', 'trusted@sha256:' + 'a' * 64,
              '--model', 'fixture', '--base-url', 'http://localhost:1', *extra])
    assert raised.value.code == 2
    assert not output.exists()


class _SlowCheckProposal:
    """A source run that predates the 900 s check ceiling, as nare-native-047's did: its check is given 1800 s."""

    def __new__(cls):
        from tests.unit.test_353_bootstrap_pipeline import Proposal

        class Slow(Proposal):
            async def __call__(self, messages):
                data = json.loads(await super().__call__(messages))
                if 'manifest' in data:
                    data['manifest']['checks'][0]['timeout_seconds'] = 1800
                return json.dumps(data)

        return Slow()


async def _reviewed_source(tmp_path, *, journal=True, slow=False):
    """A finished fixture run, discovered and reviewed through the fixture chat, written as the harness writes it."""
    from tests.unit.test_376_resume import native_capabilities, write_source
    from tests.unit.test_376_resume_review import source_run

    if slow:
        with pytest.MonkeyPatch.context() as patch:
            patch.setattr('coordinare_service_inference.environment.static_rules.CHECK_TIMEOUT_CEILING', 7200.0)
            source = await source_run(tmp_path, _SlowCheckProposal())
        assert source['manifest'].checks[0].timeout_seconds == 1800
    else:
        source = await source_run(tmp_path)
    root = tmp_path / 'source-run'
    write_source(root, source['manifest'].model_dump(mode='json'), source['assessment'].model_dump(mode='json'),
                 execution_source=source['execution_source'])
    (root / 'suite' / 'attempt-000' / 'execution-capabilities.json').write_text(
        json.dumps(native_capabilities().model_dump(mode='json')))
    if journal:
        (root / 'suite' / 'environment-attempt.json').write_text(json.dumps(source['journal']))
    return root, source


async def _reviewed_run(tmp_path, monkeypatch, *, chat=None, passed=True, journal=True, slow=False, repairs=0,
                        **profile):
    from scripts import validate_environment_repositories as harness

    from coordinare.services.environment_acceptance import accepted_environment
    from tests.unit.test_353_bootstrap_pipeline import COMMIT, Repository, probe_transport
    from tests.unit.test_376_resume import NEW_IMAGE
    from tests.unit.test_376_resume_review import Chat

    class FixtureSnapshot(Repository):
        name, org, commit = 'suite', 'fixture', COMMIT

        async def verify(self):
            return None

    async def identity(image):
        return image, 'linux/aarch64'

    executed = []

    async def execute(snapshot, service, state, *, target, result, **kwargs):
        executed.append(accepted_environment(state['env_cache'][snapshot.name]))
        if passed:
            result.update(status='ready', stage='readiness', ready_at_validation=True)
        else:
            result.update(status='held', stage='installer', reason_code='installer_failed')

    monkeypatch.setattr('coordinare.services.environment_capabilities._docker_identity', identity)
    monkeypatch.setattr(harness, 'execute_accepted', execute)
    monkeypatch.setattr('coordinare.services.environment_probe_service.execute_environment_probe', probe_transport)
    source, saved = await _reviewed_source(tmp_path, journal=journal, slow=slow)
    chat = chat or Chat()
    output = tmp_path / 'reviewed'
    result = await harness.validate_repository(FixtureSnapshot(), image=NEW_IMAGE, output=output, chat=chat,
        profile=Profile(model='fixture', base_url='http://localhost:1', execute=True, unattended=True,
                        resume_from=source, resume_mode='reviewed', max_execution_repairs=repairs, **profile))
    return result, executed, saved, chat, output


@pytest.mark.asyncio
@pytest.mark.parametrize('passed', [True, False])
async def test_a_reviewed_resume_is_gate_evidence_once_its_fresh_review_accepts(tmp_path, monkeypatch, passed):
    from coordinare_service_inference.environment.models import CoverageAssessment
    from scripts.validate_environment_repositories import exit_status

    from coordinare.services.environment_resume_review import assessment_digest

    result, executed, saved, chat, output = await _reviewed_run(tmp_path, monkeypatch, passed=passed)
    assert len(executed) == 1 and executed[0].digest() != saved['manifest'].digest()
    assert executed[0].checks == saved['manifest'].checks
    assert result['mode'] == 'resume_reviewed' and result['gate_eligible'] is True
    assert result['model_calls'] > 0 and result['independent_review_reached'] is True
    assert result['independent_source_review_reached'] is True and not chat.authored
    resumed = result['resumed_from']
    published = json.loads((output / 'attempt-000' / 'accepted-assessment.json').read_text())
    assert resumed['fresh_review']['assessment_digest'] == assessment_digest(CoverageAssessment.model_validate(published))
    assert resumed['fresh_review']['verdict'] == 'accept'
    assert resumed['fresh_review']['source_probe_reports_dropped'] == len(saved['journal']['probe_reports']) > 0
    assert resumed['original']['manifest_digest'] == saved['manifest'].digest() != resumed['rebound']['manifest_digest']
    assert 'capabilities_digest' in resumed['changed_binding_fields']
    assert json.loads((output / 'result.json').read_text())['gate_eligible'] is True
    if passed:
        assert result['status'] == 'ready' and result['ready_at_validation'] is True
        assert exit_status([result]) == 0
    else:
        assert result['status'] == 'held' and result['reason_code'] == 'installer_failed'
        assert exit_status([result]) == 1


@pytest.mark.asyncio
async def test_a_reviewed_resume_whose_fresh_review_does_not_accept_holds_unexecuted(tmp_path, monkeypatch):
    from scripts.validate_environment_repositories import exit_status

    from tests.unit.test_376_resume_review import Chat, RevisingProposal

    result, executed, _, chat, output = await _reviewed_run(tmp_path, monkeypatch, chat=Chat(RevisingProposal()))
    assert not executed and not chat.authored
    assert result['status'] == 'held' and result['reason_code'] == 'resume_review_held'
    assert result['gate_eligible'] is False and result['mode'] == 'resume_reviewed'
    assert 'resumed_from' not in result and exit_status([result]) == 1
    assert not (output / 'attempt-000' / 'accepted-manifest.json').exists()


@pytest.mark.asyncio
async def test_a_reviewed_resume_requires_the_source_journal(tmp_path, monkeypatch):
    async def no_model(*args, **kwargs):
        raise AssertionError('a refused resume called a model')

    result, executed, *_ = await _reviewed_run(tmp_path, monkeypatch, chat=no_model, journal=False)
    assert not executed and result['reason_code'] == 'resume_refused' and 'environment-attempt.json' in result['reason']
    assert result['gate_eligible'] is False


@pytest.mark.asyncio
async def test_a_reviewed_resume_refused_at_admission_holds_without_an_execution_repair(tmp_path, monkeypatch):
    from scripts.validate_environment_repositories import exit_status

    async def no_model(*args, **kwargs):
        raise AssertionError('admission refuses before any model call')

    result, executed, *_ = await _reviewed_run(tmp_path, monkeypatch, chat=no_model, slow=True, repairs=0)
    assert not executed and result['status'] == 'held' and result['reason_code'] == 'resume_admission_refused'
    assert result['gate_eligible'] is False and 'resumed_from' not in result and exit_status([result]) == 1


@pytest.mark.asyncio
async def test_a_reviewed_resume_refused_at_admission_repairs_it_and_can_be_gate_evidence(tmp_path, monkeypatch):
    """Maintainer ruling 2026-11-29: with an execution repair allowed, an admission refusal starts an admission repair
    whose accepted, admitted result goes through execution as usual and may be gate eligible."""
    from scripts.validate_environment_repositories import exit_status

    from tests.unit.test_376_resume_review import Chat, ClosureAuthor

    result, executed, saved, chat, output = await _reviewed_run(tmp_path, monkeypatch, chat=Chat(ClosureAuthor()),
                                                                slow=True, repairs=1)
    [offending] = [check.id for check in saved['manifest'].checks]
    assert result['status'] == 'ready' and result['gate_eligible'] is True and exit_status([result]) == 0
    assert chat.authored and result['independent_review_reached'] and result['independent_source_review_reached']
    [manifest] = executed
    assert manifest.digest() != saved['manifest'].digest()
    assert [check.timeout_seconds <= 900 for check in manifest.checks] == [True]
    resumed = result['resumed_from']
    assert resumed['began_with_admission_repair'] is True
    repair = resumed['admission_repair']
    assert repair['codes'] == ['check_timeout_ceiling'] and repair['check_ids'] == [offending]
    assert repair['refused_manifest_digest'] == saved['manifest'].digest() == resumed['original']['manifest_digest']
    assert repair['authored_manifest_digest'] == manifest.digest() == resumed['fresh_review']['manifest_digest']
    assert repair['execution_repairs_spent'] == 1 and repair['stage'] == 'current_admission'
    # Nothing was executed before the repair: the journal holds no rejected execution.
    journal = json.loads((output / 'environment-attempt.json').read_text())
    assert journal['rejected'] == [] and journal['execution_repairs'] == 1
    assert json.loads((output / 'result.json').read_text())['resumed_from']['admission_repair'] == repair


@pytest.mark.asyncio
async def test_an_admission_repair_that_holds_is_recorded_and_never_gate_evidence(tmp_path, monkeypatch):
    from scripts.validate_environment_repositories import exit_status

    from tests.unit.test_376_resume_review import Chat, ClosureAuthor

    # A rejected closure-limited repair with no revision left holds; it never falls back to the full repair.
    result, executed, saved, chat, _ = await _reviewed_run(tmp_path, monkeypatch, chat=Chat(ClosureAuthor(verdict='revise')),
                                                           slow=True, repairs=1, max_coverage_revisions=0)
    assert not executed and chat.authored and chat.proposal.full_repairs == 0
    assert result['status'] == 'held' and result['reason_code'] == 'resume_review_held'
    assert result['gate_eligible'] is False and exit_status([result]) == 1
    resumed = result['resumed_from']
    assert resumed['began_with_admission_repair'] is True and 'fresh_review' not in resumed
    assert resumed['admission_repair']['check_ids'] == [saved['manifest'].checks[0].id]
