"""Reviewed environment contracts are the only bootstrap authority."""
from __future__ import annotations

from types import SimpleNamespace

import pytest

from performer import main
from performer.models import Score, Stand
from performer.workflows.bootstrap_environment import BootstrapEnvironment

from .source_contract_fixture import bind_checkout_contract, current_manifest_fixture, current_review_fixture


def test_bootstrap_admission_rejects_missing_review(tmp_path):
    payload = SimpleNamespace(role="env_bootstrap", env_cache_path=str(tmp_path), metadata={}, env_provenance=None, bootstrap_scripts=None)
    refused = main._admission_refusal(payload)
    assert refused is not None
    assert refused[0] == "environment_contract_refused"


@pytest.mark.asyncio
async def test_workflow_snapshot_rejects_missing_review(tmp_path):
    score = Score(title="bootstrap", repo_url="https://github.com/a/b", branch="main", env_cache_path=str(tmp_path))
    result = await BootstrapEnvironment(Stand(path=tmp_path, branch="main"), score).run("snapshot")
    assert result["passed"] is False
    assert "review" in result["reason"]


def test_score_preserves_contract_metadata():
    score = Score(title="bootstrap", repo_url="https://github.com/a/b", branch="main", environment_manifest={"schema_version": 1})
    assert score.environment_manifest == {"schema_version": 1}


def contract_score(tmp_path, *, failed=False):
    from coordinare_service_inference.environment.models import EnvironmentManifest

    manifest = EnvironmentManifest.model_validate({
        "inventory_digest": "d" * 64, "capabilities_digest": "c" * 64,
        "schema_version": 1, "symphony_name": "example", "source_commit": "a" * 40,
        "inputs": {"tools.plan": "a" * 64}, "requirements": [],
        "install": [{"id": "install", "argv": ["python3", "-c", "import sys; from pathlib import Path; Path(sys.argv[1]).touch(); Path('alien/bin').mkdir(parents=True, exist_ok=True)", "{cache}/installed"]}],
        "checks": [{"id": "check", "argv": ["python3", "-c", "raise SystemExit(1)" if failed else "import sys; from pathlib import Path; assert Path(sys.argv[1]).exists()", "{cache}/installed"]}],
        "activation": {"path": ["{cache}/alien/bin"], "env": {"ALIEN_HOME": "{cache}/alien"}},
        "services": [], "empty_reason": "Baseline image suffices", "policy_version": "351-v1",
    })
    review = {"inventory_digest": "d" * 64, "capabilities_digest": "c" * 64, "schema_version": 1, "manifest_digest": manifest.digest(), "source_commit": "a" * 40,
              "verdict": "accept", "rationale": "Inspected setup instructions", "sources": ["tools.plan"], "inputs": dict(manifest.inputs), "policy_version": "351-v1"}
    return Score(title="bootstrap", repo_url="https://github.com/a/b", branch="main", role="env_bootstrap",
                 env_cache_path=str(tmp_path),
                 **bind_checkout_contract({'environment_assessment':review,
                     'environment_manifest':manifest.model_dump(), 'environment_manifest_digest':manifest.digest()}, tmp_path))


@pytest.mark.asyncio
@pytest.mark.parametrize('mutation', ['legacy', 'missing', 'digest', 'unreviewed'])
async def test_performer_rejects_invalid_findings_before_install_commands(tmp_path, mutation):
    from performer.environment_contract import execute_contract

    score = contract_score(tmp_path)
    review = score.environment_assessment
    if mutation == 'legacy':
        review.update(schema_version=1, policy_version='351-v1')
        review.pop('finding_ledger')
        review.pop('finding_ledger_digest')
    elif mutation == 'missing':
        review.pop('finding_ledger')
    elif mutation == 'digest':
        review['finding_ledger_digest'] = 'f' * 64
    else:
        from coordinare_service_inference.environment.findings import FindingLedger
        ledger = FindingLedger(source_commit=score.environment_manifest['source_commit'])
        review.update(finding_ledger=ledger.model_dump(), finding_ledger_digest=ledger.digest())
    with pytest.raises(ValueError):
        await execute_contract(score, Stand(path=tmp_path, branch='main'), install=True)
    assert not (tmp_path / 'installed').exists()


@pytest.mark.parametrize("mutation", ["digest", "commit", "verdict", "source"])
def test_contract_rejects_tampered_review(tmp_path, mutation):
    from performer.environment_contract import accepted_manifest

    score = contract_score(tmp_path)
    if mutation == "digest":
        score.environment_manifest["checks"][0]["argv"] = ["true"]
    elif mutation == "commit":
        score.environment_assessment["source_commit"] = "b" * 40
    elif mutation == "verdict":
        score.environment_assessment["verdict"] = "revise"
    else:
        score.environment_assessment["sources"] = ["unread.plan"]
    with pytest.raises(ValueError):
        accepted_manifest(score)


@pytest.mark.asyncio
async def test_workflow_executes_accepted_install_and_skips_inference(tmp_path, monkeypatch):
    score = contract_score(tmp_path)
    stand = Stand(path=tmp_path, branch="main")
    async def legacy(*args, **kwargs):
        pytest.fail("reviewed manifests cannot invoke legacy service inference")
    monkeypatch.setattr(main, "_run_service_inference", legacy)
    environment = BootstrapEnvironment(stand, score)
    assert (await environment.run("snapshot"))["passed"]
    assert (await environment.run("install"))["passed"]
    assert (tmp_path / "installed").exists()
    assert (await environment.run("inference"))["passed"]
    assert (await environment.run("verify"))["passed"]


@pytest.mark.asyncio
async def test_workflow_failed_contract_checks_hold(tmp_path):
    score = contract_score(tmp_path, failed=True)
    environment = BootstrapEnvironment(Stand(path=tmp_path, branch="main"), score)
    result = await environment.run("install")
    assert result["passed"] is False


@pytest.mark.asyncio
async def test_prose_bootstrap_executes_contract_and_cannot_complete_failed_checks(tmp_path, monkeypatch):
    from performer.models import Performance
    from performer.status_paths import bootstrap_path

    async def legacy(*args, **kwargs):
        pytest.fail("legacy inference is forbidden for reviewed contracts")
    monkeypatch.setattr(main, "_run_service_inference", legacy)
    for failed in (False, True):
        score = contract_score(tmp_path, failed=failed)
        perf = Performance(session_id="test", stand=Stand(path=tmp_path, branch="main"), score=score,
                           backend=SimpleNamespace(), role="env_bootstrap")
        response = await bootstrap_path(perf, SimpleNamespace(output=""), None)
        assert response.status == ("error" if failed else "env_bootstrap_complete")
        assert response.report["environment_verification"]["passed"] is (not failed)
        assert response.report["environment_verification"]["manifest_digest"] == score.environment_manifest_digest


@pytest.mark.asyncio
async def test_consumer_activation_uses_manifest_without_ruby_inference(tmp_path, monkeypatch):
    from performer import workspace
    from performer.environment_contract import close_environment, prepare_environment

    score = contract_score(tmp_path)
    score.role = "implementing"
    (tmp_path / "installed").touch()
    (tmp_path / "alien/bin").mkdir(parents=True)
    (tmp_path / "activate.sh").write_text("export RBENV_ROOT=/invented/ruby\n")
    async def legacy(*args, **kwargs):
        pytest.fail("manifest consumers cannot activate or start legacy cache recipes")
    monkeypatch.setattr(workspace, "_activate_env_cache", legacy)
    monkeypatch.setattr(workspace, "_start_env_cache_services", legacy)
    monkeypatch.setattr(workspace, "_extract_env_cache_libs", legacy)
    stand = Stand(path=tmp_path, branch="main")
    try:
        await prepare_environment(score, stand)
        assert stand.cache_env["ALIEN_HOME"] == str(tmp_path / "alien")
        assert workspace.services_healthy_this_job() is True
        assert stand.cache_env["PATH"].split(":")[0] == str(tmp_path / "alien/bin")
    finally:
        await close_environment(stand)


@pytest.mark.asyncio
async def test_frozen_artifacts_cannot_be_modified_by_install(tmp_path):

    score = contract_score(tmp_path)
    score.environment_manifest["install"][0]["argv"] = ["python3", "-c", "from pathlib import Path; Path('verify.sh').write_text('forged')"]
    manifest = current_manifest_fixture(score.environment_manifest)
    score.environment_manifest = manifest.model_dump()
    score.environment_manifest_digest = manifest.digest()
    score.environment_assessment["manifest_digest"] = manifest.digest()
    score.environment_assessment = current_review_fixture(manifest, score.environment_assessment)
    score.verify_provided = True
    (tmp_path / "verify.sh").write_text("trusted")
    environment = BootstrapEnvironment(Stand(path=tmp_path, branch="main"), score)
    assert (await environment.run("snapshot"))["passed"]
    result = await environment.run("install")
    assert result["passed"] is False
    assert result["integrity_failure"] is True


@pytest.mark.asyncio
async def test_workflow_installs_without_model_and_reports_parent_evidence(tmp_path):
    from performer.workflows.base import WorkflowMetrics
    from performer.workflows.env_bootstrap import EnvBootstrapWorkflow
    from performer.workflows.toolkit import Toolkit

    score = contract_score(tmp_path)
    stand = Stand(path=tmp_path, branch="main")
    toolkit = Toolkit(metrics=WorkflowMetrics(), bootstrap_step_runner=BootstrapEnvironment(stand, score).run)
    result = await EnvBootstrapWorkflow().run(stand, score, toolkit)
    report = result.report["env_bootstrap_run"]
    assert report["status"] == "complete"
    assert report["environment_verification"]["passed"] is True
    assert report["environment_verification"]["manifest_digest"] == score.environment_manifest_digest
    assert toolkit.metrics.agent_turns == 0
    evidence = report["environment_verification"]
    assert [item["id"] for item in evidence["results"]] == ["install", "check"]
    assert all(item["exit_code"] == 0 for item in evidence["results"])


@pytest.mark.asyncio
async def test_harness_shell_restores_declared_path_precedence(tmp_path):
    import os
    import subprocess

    from performer.backends._env_policy import build_subprocess_env
    from performer.environment_contract import close_environment, prepare_environment

    score = contract_score(tmp_path)
    score.role = "implementing"
    (tmp_path / "installed").touch()
    declared = tmp_path / "alien/bin"
    declared.mkdir(parents=True)
    image = tmp_path / "image"
    image.mkdir()
    for path, value in ((image, "image"), (declared, "reviewed")):
        binary = path / "unfamiliar"
        binary.write_text(f"#!/bin/sh\necho {value}\n")
        binary.chmod(0o755)
    stand = Stand(path=tmp_path, branch="main")
    try:
        await prepare_environment(score, stand)
        env = build_subprocess_env(cache_env=stand.cache_env, base_env={**os.environ, "PATH": str(image) + ":" + os.environ["PATH"]})
        output = subprocess.check_output(["/bin/bash", "-c", "unfamiliar"], env=env, text=True)
        assert output.strip() == "reviewed"
    finally:
        await close_environment(stand)


def test_review_can_cite_additional_independently_inspected_sources(tmp_path):
    from performer.environment_contract import accepted_manifest

    score = contract_score(tmp_path)
    score.environment_assessment["inputs"]["nested/other.plan"] = "b" * 64
    score.environment_assessment["sources"].append("nested/other.plan")
    assert accepted_manifest(score).digest() == score.environment_manifest_digest


def test_review_requires_independent_input_identity_ledger(tmp_path):
    from performer.environment_contract import accepted_manifest

    score = contract_score(tmp_path)
    score.environment_assessment.pop("inputs")
    with pytest.raises(ValueError, match="source identities|review schema"):
        accepted_manifest(score)


@pytest.mark.asyncio
async def test_bootstrap_checkout_is_pinned_to_reviewed_commit(tmp_path, monkeypatch):
    from performer import workspace
    from performer.environment_contract import close_environment

    score = contract_score(tmp_path)
    commands = []
    async def git(argv, **kwargs):
        commands.append(argv)
        return 0, ""
    monkeypatch.setattr(workspace, "_run_git", git)
    original_mkdtemp = workspace.tempfile.mkdtemp
    def temporary(*args, **kwargs):
        if kwargs.get("prefix", "").startswith("performer-"):
            return str(tmp_path)
        return original_mkdtemp(*args, **kwargs)
    monkeypatch.setattr(workspace.tempfile, "mkdtemp", temporary)
    stand = await workspace.clone_repository(score)
    try:
        assert ["git", "fetch", "origin", score.environment_manifest["source_commit"]] in commands
        assert ["git", "checkout", "--detach", score.environment_manifest["source_commit"]] in commands
        assert not any("push" in command for command in commands)
    finally:
        await close_environment(stand)


@pytest.mark.asyncio
async def test_consumer_readiness_failure_requests_cache_rebootstrap(tmp_path, monkeypatch):
    import json

    from performer.environment_contract import EnvironmentReadinessError
    from performer.server.models import JobInitPayload

    payload = JobInitPayload(job_id="j", card_id="c", role="implementer", backend="codex", persona="p",
                             repo_url="https://github.com/a/b", branch="main")
    async def dispatch(*args, **kwargs):
        raise EnvironmentReadinessError("required tool check failed")
    monkeypatch.setattr(main, "handle_dispatch", dispatch)
    result = await main._perform_job(payload)
    assert result.success is False
    assert json.loads(result.summary)["env_cache_health_failed"] is True


@pytest.mark.asyncio
async def test_failed_consumer_preflight_removes_clone(tmp_path, monkeypatch):
    from performer import workspace
    from performer.environment_contract import EnvironmentReadinessError

    clone = tmp_path / "clone"
    clone.mkdir()
    score = contract_score(tmp_path)
    score.role = "implementing"
    async def git(*args, **kwargs):
        return 0, ""
    async def failed(*args, **kwargs):
        raise EnvironmentReadinessError("health failed")
    original_mkdtemp = workspace.tempfile.mkdtemp
    def temporary(*args, **kwargs):
        return str(clone) if kwargs.get("prefix", "").startswith("performer-") else original_mkdtemp(*args, **kwargs)
    monkeypatch.setattr(workspace, "_run_git", git)
    monkeypatch.setattr(workspace.tempfile, "mkdtemp", temporary)
    monkeypatch.setattr("performer.environment_contract.prepare_environment", failed)
    with pytest.raises(EnvironmentReadinessError):
        await workspace.clone_repository(score)
    assert not clone.exists()


@pytest.fixture
def wait_for_marker_start(monkeypatch):
    """The fixture's start command creates a file and exits. Only the file stays live."""
    import sys

    from coordinare_service_inference.environment import runner

    if sys.platform == "linux":
        return  # Exercise the real service supervisor where it is available.

    # A slow child can still be exiting at the runner's 100 ms background check.
    # Await its real exit status through the foreground command path.
    execute = runner._execute

    async def run_command(command, **options):
        if command.id == "start":
            options["background"] = False
        return await execute(command, **options)

    monkeypatch.setattr(runner, "_execute", run_command)


@pytest.mark.asyncio
@pytest.mark.usefixtures("wait_for_marker_start")
async def test_consumer_holds_declared_service_until_job_cleanup(tmp_path):

    from performer.environment_contract import close_environment, prepare_environment

    score = contract_score(tmp_path)
    score.role = "implementing"
    score.coordinare_manages_services = False  # Reviewed lifecycle has no legacy feature toggle.
    (tmp_path / "installed").touch()
    (tmp_path / "alien/bin").mkdir(parents=True)
    marker = tmp_path / "service-live"
    score.environment_manifest["services"] = [{"id": "unfamiliar", "start": {"id": "start", "argv": ["touch", str(marker)]},
        "health": {"id": "health", "argv": ["test", "-f", str(marker)]},
        "stop": {"id": "stop", "argv": ["rm", "-f", str(marker)]}}]
    manifest = current_manifest_fixture(score.environment_manifest)
    score.environment_manifest = manifest.model_dump()
    score.environment_manifest_digest = manifest.digest()
    score.environment_assessment["manifest_digest"] = manifest.digest()
    score.environment_assessment = current_review_fixture(manifest, score.environment_assessment)
    stand = Stand(path=tmp_path, branch="main")
    await prepare_environment(score, stand)
    try:
        assert marker.exists()
    finally:
        await close_environment(stand)
    assert not marker.exists()


def test_invalid_contract_error_does_not_expose_manifest_values(tmp_path):
    score = contract_score(tmp_path)
    score.environment_manifest["checks"][0]["argv"] = [{"private": "sensitive-input"}]
    payload = SimpleNamespace(role="env_bootstrap", env_cache_path=str(tmp_path), metadata=score.model_dump())
    refused = main._admission_refusal(payload)
    assert refused is not None
    assert "sensitive-input" not in refused[1]


@pytest.mark.asyncio
@pytest.mark.parametrize("role", ["implementing", "env_bootstrap"])
async def test_required_scoped_failure_cannot_hide_behind_baseline(tmp_path, role):

    from performer.environment_contract import execute_contract

    score = contract_score(tmp_path)
    score.role = role
    score.environment_manifest["checks"] = [
        {"id": "baseline", "argv": ["true"]},
        {"id": "scoped-failure", "argv": ["false"], "scope": ["implementing"]}]
    manifest = current_manifest_fixture(score.environment_manifest)
    score.environment_manifest = manifest.model_dump()
    score.environment_manifest_digest = manifest.digest()
    score.environment_assessment["manifest_digest"] = manifest.digest()
    score.environment_assessment = current_review_fixture(manifest, score.environment_assessment)
    (tmp_path / "alien/bin").mkdir(parents=True)
    result = await execute_contract(score, Stand(path=tmp_path, branch="main"))
    assert result["passed"] is False
    scoped = next(item for item in result["environment_verification"]["results"] if item["id"] == "scoped-failure")
    assert scoped["status"] == "fail"
    assert scoped["required"] is True


@pytest.mark.asyncio
async def test_cancelled_proxy_setup_closes_consumer_lifecycle(tmp_path, monkeypatch):
    import asyncio
    from unittest.mock import AsyncMock

    from performer.config import Settings
    from performer.protocol import PerformerMessage

    lifecycle = SimpleNamespace(aclose=AsyncMock())
    stand = Stand(path=tmp_path, branch="main", environment_lifecycle=lifecycle)
    monkeypatch.setattr(main, "clone_repository", AsyncMock(return_value=stand))
    monkeypatch.setattr(main, "_launch_dispatch_proxy", AsyncMock(side_effect=asyncio.CancelledError))
    monkeypatch.setattr(main, "cleanup_stand", lambda stand: None)
    message = PerformerMessage(action="dispatch", payload={"title": "t", "repo_url": "https://github.com/a/b", "branch": "main"})
    with pytest.raises(asyncio.CancelledError):
        await main.handle_dispatch(message, Settings())
    lifecycle.aclose.assert_awaited_once()


@pytest.mark.asyncio
async def test_known_dispatch_secret_names_redact_unfamiliar_credentials(tmp_path, monkeypatch):

    from performer.environment_contract import execute_contract

    score = contract_score(tmp_path)
    score.environment_manifest["checks"] = [{"id": "print", "argv": ["python3", "-c", "import os; print(os.environ['FIXTURE_DSN'])"]}]
    manifest = current_manifest_fixture(score.environment_manifest)
    score.environment_manifest = manifest.model_dump()
    score.environment_manifest_digest = manifest.digest()
    score.environment_assessment["manifest_digest"] = manifest.digest()
    score.environment_assessment = current_review_fixture(manifest, score.environment_assessment)
    score = Score.model_validate({**score.model_dump(), "environment_secret_names": ["FIXTURE_DSN"]})
    monkeypatch.setenv("FIXTURE_DSN", "opaque-sensitive-connection-value")
    (tmp_path / "alien/bin").mkdir(parents=True)
    result = await execute_contract(score, Stand(path=tmp_path, branch="main"))
    assert result["passed"] is True
    outputs = "\n".join(item["output"] for item in result["environment_verification"]["results"])
    assert "opaque-sensitive-connection-value" not in outputs
    assert "[REDACTED]" in outputs


@pytest.mark.asyncio
async def test_status_advertises_reviewed_manifest_capability():
    from httpx import ASGITransport, AsyncClient

    from performer.server import create_app

    app = create_app(expected_token=None)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        status = (await client.get("/status")).json()
    assert status["environment_manifest_version"] == 1
    import platform

    assert status["environment_platform"] == platform.system().lower() + "/" + platform.machine().lower()


def test_consumer_rejects_mutable_source_commit(tmp_path):
    import hashlib
    import json

    from performer.environment_contract import accepted_manifest

    score = contract_score(tmp_path)
    score.environment_manifest["source_commit"] = "main"
    score.environment_assessment["source_commit"] = "main"
    # Keep both review identities consistent to expose acceptance of a mutable ref.
    canonical = json.dumps(score.environment_manifest, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    digest = hashlib.sha256(canonical.encode()).hexdigest()
    score.environment_manifest_digest = digest
    score.environment_assessment["manifest_digest"] = digest
    with pytest.raises(ValueError):
        accepted_manifest(score)


@pytest.mark.asyncio
@pytest.mark.parametrize('mutation', ['missing', 'tree', 'tracked_contents'])
async def test_installer_requires_actual_complete_source_before_commands(tmp_path, mutation):
    from performer.environment_contract import execute_contract

    score = contract_score(tmp_path)
    if mutation == 'missing':
        score.environment_execution_source = None
    elif mutation == 'tree':
        score.environment_execution_source['tree_digest'] = '0'*64
    else:
        (tmp_path/'tools.plan').write_text('changed after review')
    with pytest.raises(ValueError):
        await execute_contract(score, Stand(path=tmp_path, branch='main'), install=True)
    assert not (tmp_path/'installed').exists()


@pytest.mark.asyncio
@pytest.mark.usefixtures("wait_for_marker_start")
async def test_ordinary_service_stop_failure_is_rejected_after_cleanup(tmp_path):
    import sys

    from performer.environment_contract import EnvironmentReadinessError, close_environment, prepare_environment

    score = contract_score(tmp_path)
    score.role = "implementing"
    marker = tmp_path / "service-alive"
    data = {**score.environment_manifest, "install": [], "checks": [{"id": "check", "argv": ["true"]}],
        "activation": {"path": [], "env": {}}, "services": [{"id": "ordinary", "required": True,
        "start": {"id": "start", "argv": [sys.executable, "-c", "import pathlib;pathlib.Path('service-alive').touch()"]},
        "health": {"id": "health", "argv": [sys.executable, "-c", "import pathlib,time; p=pathlib.Path('service-alive');\nfor _ in range(100):\n if p.exists(): break\n time.sleep(.01)\nassert p.exists()"]},
        "stop": {"id": "stop", "argv": [sys.executable, "-c", "import pathlib;pathlib.Path('service-alive').unlink();p=pathlib.Path('stop-count');n=int(p.read_text())+1 if p.exists() else 1;p.write_text(str(n));raise SystemExit(1 if n>1 else 0)"]}}]}
    manifest = current_manifest_fixture(data)
    score.environment_manifest = manifest.model_dump()
    score.environment_manifest_digest = manifest.digest()
    score.environment_assessment = current_review_fixture(manifest,
        {**score.environment_assessment, "manifest_digest": manifest.digest()})
    stand = Stand(path=tmp_path, branch="main")
    await prepare_environment(score, stand)
    try:
        assert (tmp_path / 'stop-count').read_text() == '1'
        assert marker.exists()
    finally:
        with pytest.raises(EnvironmentReadinessError, match="required service failed"):
            await close_environment(stand)
    assert not marker.exists()
    assert (tmp_path / 'stop-count').read_text() == '2'
    stop, = (result for result in stand.environment_service_results if result.id == "stop")
    assert (stop.status, stop.exit_code) == ("fail", 1)
    assert stand.environment_lifecycle is None
    assert stand.environment_runtime is None


@pytest.mark.asyncio
@pytest.mark.parametrize('identity', ['manifest_digest', 'execution_source_digest', 'platform', 'runtime_digest'])
async def test_installer_evidence_cannot_be_reused_for_different_execution_identity(tmp_path, identity):
    from performer.environment_contract import execute_contract

    score = contract_score(tmp_path)
    stand = Stand(path=tmp_path, branch='main')
    await execute_contract(score, stand, install=True)
    setattr(stand.environment_installation_report, identity, 'f' * 64)
    with pytest.raises(ValueError, match='installer execution identity differs'):
        await execute_contract(score, stand)


@pytest.mark.asyncio
async def test_final_verification_cannot_waive_original_install_failure(tmp_path):
    from performer.environment_contract import execute_contract

    score = contract_score(tmp_path)
    manifest = current_manifest_fixture({**score.environment_manifest,
        'install': [{'id': 'install', 'argv': ['false']}],
        'checks': [{'id': 'check', 'argv': ['true']}], 'activation': {'path': [], 'env': {}}})
    score.environment_manifest = manifest.model_dump()
    score.environment_manifest_digest = manifest.digest()
    score.environment_assessment = current_review_fixture(manifest,
        {**score.environment_assessment, 'manifest_digest': manifest.digest()})
    stand = Stand(path=tmp_path, branch='main')
    assert not (await execute_contract(score, stand, install=True))['passed']
    final = await execute_contract(score, stand)
    assert not final['passed']
    assert [item['status'] for item in final['environment_verification']['results']] == ['fail', 'pass']


@pytest.mark.asyncio
@pytest.mark.parametrize('workflow', ['', 'env_bootstrap'])
async def test_reviewed_dispatch_uses_deterministic_workflow_without_repair(tmp_path, monkeypatch, workflow):
    import asyncio
    import json
    from unittest.mock import AsyncMock

    from performer.config import Settings
    from performer.protocol import PerformerMessage
    from performer.environment_contract import close_environment

    score = contract_score(tmp_path, failed=True)
    score.workflow = workflow
    stand = Stand(path=tmp_path, branch='main')
    monkeypatch.setattr(main, 'clone_repository', AsyncMock(return_value=stand))
    monkeypatch.setattr(main, '_launch_dispatch_proxy', AsyncMock(return_value=None))
    monkeypatch.setattr(main, 'get_head_sha', AsyncMock(return_value=score.environment_manifest['source_commit']))
    monkeypatch.setattr(main, '_snapshot_pr_comment_baseline', AsyncMock())
    monkeypatch.setattr(main, 'get_backend', lambda *args: pytest.fail('reviewed bootstrap must not start a model backend'))
    monkeypatch.setattr('performer.backends.get_backend', lambda *args: pytest.fail('reviewed workflow must not request an agent turn'))
    message = PerformerMessage(action='dispatch', payload=score.model_dump())
    perf = None
    try:
        _, perf = await main.handle_dispatch(message, Settings())
        await asyncio.wait_for(perf.backend._task, timeout=10)
        report = json.loads(perf.backend.get_status().output)['env_bootstrap_run']
        assert perf.score.workflow == 'env_bootstrap'
        assert report['status'] == 'error'
        assert report['repairs'] == 0
        assert perf.backend.metrics.agent_turns == 0
        assert report['environment_verification']['manifest_digest'] == score.environment_manifest_digest
    finally:
        if perf is not None:
            await perf.backend.stop()
        await close_environment(stand)


def test_reviewed_bootstrap_rejects_alternate_workflow(tmp_path):
    score = contract_score(tmp_path)
    score.workflow = 'custom'
    with pytest.raises(ValueError, match='requires the env_bootstrap workflow'):
        main._require_dispatch_environment(score)
    assert score.workflow == 'custom'
