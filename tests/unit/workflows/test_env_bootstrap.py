"""174: real production toolkit, fixture harness, real cache verifier."""
from __future__ import annotations

import asyncio
from unittest.mock import AsyncMock

import pytest
from agent.performer.tests.source_contract_fixture import bind_checkout_contract
from performer.backends.base import BackendStatus
from performer.models import Score, Stand
from performer.workflows.adapter import build_production_toolkit
from performer.workflows.base import WorkflowMetrics
from performer.workflows.env_bootstrap import EnvBootstrapWorkflow

from tests.unit.env_manifest_fixture import reviewed_metadata


@pytest.fixture
def setup(tmp_path, monkeypatch):
    repo = tmp_path / "repo"
    repo.mkdir()
    cache = tmp_path / "cache"
    cache.mkdir()
    (cache / "activate.sh").write_text("true\n")
    (cache / "verify.sh").write_text(
        '#!/bin/bash\ntest -f "$(dirname "$0")/installed" || { echo "FAIL missing tool"; exit 1; }\n')
    score = Score(title="fixture", repo_url="https://github.com/o/r", branch="fixture",
                  role="env_bootstrap", workflow="env_bootstrap", backend="codex",
                  env_cache_path=str(cache), verify_provided=True, activate_provided=True,
                  coordinare_manages_services=False, persona_instructions="Install the required tool")
    metadata = bind_checkout_contract(reviewed_metadata(checks=[{"id": "tool", "argv": ["python3", "-c",
        "from pathlib import Path; import os, sys; ready=Path(os.environ[\"DEVENV\"] + \"/installed\").exists(); print(\"PASS tool\" if ready else \"FAIL missing tool\"); sys.exit(0 if ready else 1)"]}],
        activation={"env": {"DEVENV": "{cache}"}}), repo)
    for key, value in metadata.items():
        setattr(score, key, value)
    score.workflow_env = {"ENV_BOOTSTRAP_MAX_REPAIRS": "2"}
    inference = AsyncMock(return_value={"inference_succeeded": True})
    monkeypatch.setattr("performer.main._run_service_inference", inference)
    return Stand(path=repo, branch="fixture"), score, cache, inference


class Harness:
    def __init__(self, cache, action):
        self.cache, self.action = cache, action
        self.personas = []
        self.stopped = False

    async def start(self, stand, score, **kwargs):
        self.personas.append(score.persona_instructions)
        if self.action == "install" or (self.action == "repair" and len(self.personas) == 2):
            (self.cache / "installed").touch()
        elif self.action == "overwrite":
            (self.cache / "verify.sh").write_text("exit 0\n")
        elif self.action == "delete":
            (self.cache / "activate.sh").unlink()

    def get_status(self):
        return BackendStatus(state="working" if self.action == "hang" else "done")

    def drain_events(self):
        return []

    async def stop(self):
        self.stopped = True


def toolkit(stand, score, harness):
    return build_production_toolkit(score, metrics=WorkflowMetrics(), event_sink=None,
                                    workflow_name="env_bootstrap", stand=stand,
                                    backend_factory=lambda name: harness)


def reviewed_install(setup, argv, *, checks=None):
    stand, score, _, _ = setup
    metadata = bind_checkout_contract(reviewed_metadata(
        install=[{"id": "install", "argv": argv}],
        checks=checks if checks is not None else score.environment_manifest["checks"],
        activation={"env": {"DEVENV": "{cache}"}}), stand.path)
    for key, value in metadata.items():
        setattr(score, key, value)


@pytest.mark.parametrize("outcome", ["installed", "check_failure", "overwrite", "delete"])
async def test_reviewed_install_outcomes_and_artifact_integrity(setup, outcome):
    stand, score, cache, inference = setup
    script = "from pathlib import Path; import os; p=Path(os.environ['DEVENV']); "
    script += "pass" if outcome == "check_failure" else "(p/'installed').touch()"
    if outcome == "overwrite":
        script += "; (p/'verify.sh').write_text('exit 0')"
    elif outcome == "delete":
        script += "; (p/'activate.sh').unlink()"
    reviewed_install(setup, ["python3", "-c", script])
    harness = Harness(cache, "install")
    tk = toolkit(stand, score, harness)
    report = (await EnvBootstrapWorkflow().run(stand, score, tk)).report["env_bootstrap_run"]
    assert report["status"] == ("complete" if outcome == "installed" else "error")
    assert report["repairs"] == tk.metrics.agent_turns == tk.metrics.model_calls == 0
    assert harness.personas == []
    assert "install" in tk.metrics.step_durations_ms
    inference.assert_not_awaited()
    if outcome in {"overwrite", "delete"}:
        assert "artifact" in report["reason"]


async def test_missing_promised_verifier_fails_before_install(setup):
    stand, score, cache, _ = setup
    (cache / "verify.sh").unlink()
    harness = Harness(cache, "install")
    result = await EnvBootstrapWorkflow().run(stand, score, toolkit(stand, score, harness))
    assert result.report["env_bootstrap_run"]["status"] == "error"
    assert harness.personas == []


@pytest.mark.parametrize("managed", [True, False])
async def test_readiness_precedes_verification_and_respects_mode(setup, monkeypatch, managed):
    stand, score, cache, inference = setup
    score.coordinare_manages_services = managed
    # Outside the cache: installer services and checks see {cache} read-only, as the clean consumer does.
    order = cache.parent / (cache.name + "-order")
    metadata = bind_checkout_contract(reviewed_metadata(
        services=[{"id": "custom", "start": {"id": "start", "argv": ["true"]},
                   "health": {"id": "health", "argv": ["bash", "-c", f"echo readiness >> '{order}'"]},
                   "stop": {"id": "stop", "argv": ["true"]}}],
        checks=[{"id": "verify", "argv": ["bash", "-c", f"echo verify >> '{order}'"]}]), stand.path)
    for key, value in metadata.items():
        setattr(score, key, value)
    harness = Harness(cache, "install")
    result = await EnvBootstrapWorkflow().run(stand, score, toolkit(stand, score, harness))
    assert result.report["env_bootstrap_run"]["status"] == "complete"
    # Health runs until it passes HEALTH_STABLE_PASSES times in a row (runner._stable_health), before each verification.
    from coordinare_service_inference.environment.runner import HEALTH_STABLE_PASSES

    assert order.read_text().splitlines() == (["readiness"] * HEALTH_STABLE_PASSES + ["verify"]) * 2
    inference.assert_not_awaited()


async def test_zero_repair_budget(setup):
    stand, score, cache, _ = setup
    score.workflow_env = {"ENV_BOOTSTRAP_MAX_REPAIRS": "0"}
    harness = Harness(cache, "missing")
    result = await EnvBootstrapWorkflow().run(stand, score, toolkit(stand, score, harness))
    assert result.report["env_bootstrap_run"]["status"] == "error"
    assert len(harness.personas) == 0


async def test_timeout_stops_reviewed_installation_without_agent_repair(setup):
    import os
    from contextlib import suppress

    stand, score, cache, _ = setup
    pid_path = cache / 'installer-pid'
    reviewed_install(setup, ['bash', '-c', f'echo $$ > "{pid_path}"; exec sleep 60'])
    score.workflow_env = {"ENV_BOOTSTRAP_TIMEOUT_SECONDS": "1"}
    harness = Harness(cache, "hang")
    tk = toolkit(stand, score, harness)
    try:
        report = (await EnvBootstrapWorkflow().run(stand, score, tk)).report['env_bootstrap_run']
        assert report['status'] == 'error' and 'timeout' in report['reason']
        assert tk.metrics.agent_turns == 0 and harness.personas == []
        with pytest.raises(ProcessLookupError):
            os.kill(int(pid_path.read_text()), 0)
    finally:
        if pid_path.exists():
            with suppress(ProcessLookupError):
                os.kill(int(pid_path.read_text()), 9)


async def test_cancellation_stops_reviewed_installation_and_propagates(setup):
    import os
    from contextlib import suppress

    stand, score, cache, _ = setup
    pid_path = cache / 'installer-pid'
    reviewed_install(setup, ['bash', '-c', f'echo $$ > "{pid_path}"; exec sleep 60'])
    harness = Harness(cache, "hang")
    tk = toolkit(stand, score, harness)
    task = asyncio.create_task(EnvBootstrapWorkflow().run(stand, score, tk))
    try:
        for _ in range(200):
            if pid_path.exists():
                break
            await asyncio.sleep(0.005)
        assert pid_path.exists()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert tk.metrics.agent_turns == 0 and harness.personas == []
        with pytest.raises(ProcessLookupError):
            os.kill(int(pid_path.read_text()), 0)
    finally:
        if not task.done():
            task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        if pid_path.exists():
            with suppress(ProcessLookupError):
                os.kill(int(pid_path.read_text()), 9)


@pytest.mark.parametrize("env", [
    {"ENV_BOOTSTRAP_MAX_REPAIRS": "3"}, {"ENV_BOOTSTRAP_TIMEOUT_SECONDS": "0"},
    {"ENV_BOOTSTRAP_TIMEOUT_SECONDS": "oops"},
])
async def test_invalid_budget_fails_before_install(setup, env):
    stand, score, cache, _ = setup
    score.workflow_env = env
    harness = Harness(cache, "install")
    result = await EnvBootstrapWorkflow().run(stand, score, toolkit(stand, score, harness))
    assert result.report["env_bootstrap_run"]["status"] == "error"
    assert not harness.personas


async def test_missing_unpromised_verifier_is_still_not_success(setup):
    stand, score, cache, _ = setup
    score.verify_provided = False
    score.environment_assessment = None
    (cache / "verify.sh").unlink()
    harness = Harness(cache, "install")
    result = await EnvBootstrapWorkflow().run(stand, score, toolkit(stand, score, harness))
    assert result.report["env_bootstrap_run"]["status"] == "error"


async def test_symlinked_promised_artifact_fails_before_install(setup):
    stand, score, cache, _ = setup
    verify = cache / "verify.sh"
    original = cache / "original.sh"
    verify.rename(original)
    verify.symlink_to(original)
    harness = Harness(cache, "install")
    result = await EnvBootstrapWorkflow().run(stand, score, toolkit(stand, score, harness))
    assert result.report["env_bootstrap_run"]["status"] == "error"
    assert not harness.personas


async def test_accepted_contract_never_invokes_legacy_inference(setup):
    stand, score, cache, inference = setup
    (cache / "installed").touch()
    inference.side_effect = TimeoutError
    harness = Harness(cache, "install")
    result = await EnvBootstrapWorkflow().run(stand, score, toolkit(stand, score, harness))
    run = result.report["env_bootstrap_run"]
    assert run["status"] == "complete"
    assert run["inference"] == {}
    inference.assert_not_awaited()


async def test_readiness_failure_returns_evidence_without_agent_repair(setup):
    stand, score, cache, _ = setup
    metadata = bind_checkout_contract(reviewed_metadata(services=[{"id": "database", "start": {"id": "start", "argv": ["true"]},
        "health": {"id": "health", "argv": ["bash", "-c", f"test -f '{cache / 'installed'}'"]},
        "stop": {"id": "stop", "argv": ["true"]}}]), stand.path)
    for key, value in metadata.items():
        setattr(score, key, value)
    harness = Harness(cache, "install")
    tk = toolkit(stand, score, harness)
    report = (await EnvBootstrapWorkflow().run(stand, score, tk)).report['env_bootstrap_run']
    assert report['status'] == 'error' and report['repairs'] == 0
    assert tk.metrics.agent_turns == 0 and harness.personas == []
    assert any(item['id'] == 'health' and item['status'] == 'fail'
               for item in report['environment_verification']['results'])


async def test_adapter_reports_named_steps_and_real_metrics(setup):
    from performer.workflows.adapter import WorkflowAdapter
    stand, score, cache, _ = setup
    (cache / "installed").touch()
    harness = Harness(cache, "install")
    adapter = WorkflowAdapter("env_bootstrap", toolkit_factory=lambda metrics, sink:
        build_production_toolkit(score, metrics=metrics, event_sink=sink,
                                 workflow_name="env_bootstrap", stand=stand,
                                 backend_factory=lambda name: harness))
    await adapter.start(stand, score)
    await adapter._task
    assert adapter.get_status().state == "done"
    assert adapter.metrics.agent_turns == 0
    assert adapter.metrics.model_calls == 0
    assert {"snapshot", "verify", "install"} <= adapter.metrics.step_durations_ms.keys()
    assert any(e.text == "env_bootstrap.verify" for e in adapter.drain_events())


async def test_cancelled_verification_reaps_subprocess(setup):
    import os
    import signal
    from contextlib import suppress

    from performer.workspace import run_env_cache_verify
    _, _, cache, _ = setup
    pid_path = cache / "pid"
    (cache / "verify.sh").write_text(f'echo $$ > "{pid_path}"\nexec sleep 60\n')
    task = asyncio.create_task(run_env_cache_verify(str(cache)))
    for _ in range(200):
        if pid_path.exists():
            break
        await asyncio.sleep(0.005)
    pid = int(pid_path.read_text())
    try:
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        with pytest.raises(ProcessLookupError):
            os.kill(pid, 0)
    finally:
        with suppress(ProcessLookupError):
            os.kill(pid, signal.SIGKILL)


async def test_cancellation_during_reviewed_verification_propagates(setup):
    stand, score, cache, _ = setup
    reviewed_install(setup, ['true'], checks=[{'id': 'baseline', 'argv': ['true']}])
    harness = Harness(cache, "hang")
    tk = toolkit(stand, score, harness)
    run_step = tk.run_bootstrap_step
    entered, stopped = asyncio.Event(), asyncio.Event()

    async def gate(name):
        if name != 'verify':
            return await run_step(name)
        entered.set()
        try:
            await asyncio.Event().wait()
        finally:
            stopped.set()

    tk.run_bootstrap_step = gate
    task = asyncio.create_task(EnvBootstrapWorkflow().run(stand, score, tk))
    try:
        await asyncio.wait_for(entered.wait(), 5)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert stopped.is_set()
        assert tk.metrics.agent_turns == 0 and harness.personas == []
    finally:
        if not task.done():
            task.cancel()
        await asyncio.gather(task, return_exceptions=True)


async def test_failed_install_returns_without_verification_phase_or_agent(setup):
    stand, score, cache, inference = setup
    reviewed_install(setup, ['false'])
    harness = Harness(cache, "install")
    tk = toolkit(stand, score, harness)
    report = (await EnvBootstrapWorkflow().run(stand, score, tk)).report['env_bootstrap_run']
    assert report['status'] == 'error'
    assert tk.metrics.agent_turns == 0 and harness.personas == []
    assert 'verify' not in tk.metrics.step_durations_ms
    assert any(item['id'] == 'install' and item['status'] == 'fail'
               for item in report['environment_verification']['results'])
    inference.assert_not_awaited()


async def test_no_cache_fails_before_install(setup):
    stand, score, cache, _ = setup
    score.env_cache_path = ""
    harness = Harness(cache, "install")
    result = await EnvBootstrapWorkflow().run(stand, score, toolkit(stand, score, harness))
    assert result.report["env_bootstrap_run"]["status"] == "error"
    assert "env_cache_path" in result.report["env_bootstrap_run"]["reason"]
    assert not harness.personas


@pytest.mark.parametrize("phase", ["start", "health"])
async def test_cancelled_service_gate_cannot_write_after_timeout(setup, phase):
    import os
    import signal
    from contextlib import suppress

    from performer.workspace import _run_env_cache_health_check, _start_env_cache_services
    _, _, cache, _ = setup
    services = cache / "services"
    services.mkdir()
    pid_path = cache / "pid"
    child_ready = cache / "child-ready"
    release = cache / "release-child"
    script = services / f"services-{phase}.sh"
    late = cache / "late"
    # The child cannot write until cancellation has drained. A timer here races
    # the test runner: a loaded event loop may not cancel before it expires.
    script.write_text(f'#!/bin/bash\necho $$ > "{pid_path}"\n'
        f'(touch "{child_ready}"; while [ ! -f "{release}" ]; do sleep 0.01; done; touch "{late}") &\n'
        'exec sleep 60\n')
    script.chmod(0o755)
    run = _start_env_cache_services if phase == "start" else _run_env_cache_health_check
    task = asyncio.create_task(run(str(cache), {}))
    pid = None
    try:
        for _ in range(200):
            if pid_path.exists() and child_ready.exists():
                break
            await asyncio.sleep(0.005)
        assert child_ready.exists(), "service descendant did not reach its release gate"
        pid = int(pid_path.read_text())
        assert not late.exists()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        with pytest.raises(ProcessLookupError):
            os.kill(pid, 0)
        release.touch()
        await asyncio.sleep(0.3)
        assert not late.exists()
    finally:
        if not task.done():
            task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        if pid is None and pid_path.exists():
            pid = int(pid_path.read_text())
        if pid is not None:
            with suppress(ProcessLookupError):
                os.killpg(pid, signal.SIGKILL)


async def test_verifier_cannot_rewrite_activation_and_report_success(setup):
    stand, score, cache, _ = setup
    metadata = bind_checkout_contract(reviewed_metadata(checks=[{"id": "mutating", "argv": ["bash", "-c", f"echo changed > '{cache / 'activate.sh'}'"]}]), stand.path)
    for key, value in metadata.items():
        setattr(score, key, value)
    harness = Harness(cache, "install")
    result = await EnvBootstrapWorkflow().run(stand, score, toolkit(stand, score, harness))
    assert result.report["env_bootstrap_run"]["status"] == "error"
    # The read-only cache now refuses the write itself; the artifact check still catches any that got through.
    reason = result.report["env_bootstrap_run"]["reason"]
    assert "artifact changed" in reason or "mutating: fail" in reason
    assert (cache / "activate.sh").read_text() != "changed\n"
    assert len(harness.personas) == 0


async def test_reviewed_failure_returns_original_evidence_without_agent_repair(setup):
    stand, score, cache, inference = setup
    harness = Harness(cache, 'install')
    tk = toolkit(stand, score, harness)
    result = await EnvBootstrapWorkflow().run(stand, score, tk)
    report = result.report['env_bootstrap_run']
    assert report['status'] == 'error'
    assert report['repairs'] == 0
    assert tk.metrics.agent_turns == 0
    assert harness.personas == []
    assert not (cache / 'installed').exists()
    evidence = report['environment_verification']
    assert evidence['manifest_digest'] == score.environment_manifest_digest
    assert any(item['id'] == 'tool' and item['status'] == 'fail' for item in evidence['results'])
    inference.assert_not_awaited()
