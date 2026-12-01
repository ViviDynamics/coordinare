"""dettmore-golden-002: a database image initialised itself with a temporary server, stopped it and started the real
one. Health passed against the temporary server, its next query met the shutdown, and the service failed in the clean
consumer though nothing was wrong with it.

Service health is judged by the runtime, not by one run: it is re-run until it passes HEALTH_STABLE_PASSES times in a
row. A failing run is retried within a bounded window, so a health command with no wait loop of its own still sees a
slow service come up, and a broken service still fails promptly. Nothing here knows what the service is.
"""
from __future__ import annotations

import time

import pytest
from coordinare_service_inference.environment import runner
from coordinare_service_inference.environment.models import Command
from coordinare_service_inference.environment.runner import HEALTH_STABLE_PASSES, run_manifest

from tests.unit.test_351_environment_runner import contract


def _service(health_script: str, **health):
    return {"id": "service", "start": {"id": "start", "argv": ["true"]},
            "health": {"id": "health", "argv": ["bash", "-c", health_script], **health},
            "stop": {"id": "stop", "argv": ["true"]}, "required": True}


def _counting(tmp_path, body: str) -> str:
    """A health script that numbers its runs (1, 2, ...) in $n, then runs ``body``."""
    counter = tmp_path / "runs"
    return f'n=$(( $(cat {counter} 2>/dev/null || echo 0) + 1 )); echo $n > {counter}; {body}'


async def _run(tmp_path, service):
    manifest = contract([{"id": "usable", "argv": ["true"]}], services=[service])
    report = await run_manifest(manifest, cache=tmp_path, repo=tmp_path, scratch=tmp_path)
    return report, {result.id: result for result in report.results}


@pytest.mark.asyncio
async def test_a_health_that_passes_during_a_restart_is_not_ready_until_it_passes_in_a_row(tmp_path):
    # Passes on the temporary server (run 1), fails while it shuts down (run 2), then the real server is up.
    report, results = await _run(tmp_path, _service(_counting(tmp_path, '[ "$n" -ne 2 ]')))
    assert report.passed, results
    assert int((tmp_path / "runs").read_text()) == 2 + HEALTH_STABLE_PASSES
    assert results["usable"].status == "pass"


@pytest.mark.asyncio
async def test_a_health_without_a_wait_loop_still_sees_a_slow_service_come_up(tmp_path):
    report, results = await _run(tmp_path, _service(_counting(tmp_path, '[ "$n" -gt 3 ]')))
    assert report.passed, results
    assert int((tmp_path / "runs").read_text()) == 3 + HEALTH_STABLE_PASSES


@pytest.mark.asyncio
async def test_a_service_that_stops_answering_fails_and_its_checks_do_not_run(tmp_path):
    report, results = await _run(tmp_path, _service(_counting(tmp_path, '[ "$n" -eq 1 ] || { echo refused; false; }')))
    assert not report.passed
    assert results["health"].status == "fail"
    assert "health still failing after" in results["health"].output
    assert "refused" in results["health"].output
    assert results["usable"].status == "not_run"
    assert results["stop"].status == "pass"


@pytest.mark.asyncio
async def test_a_broken_service_fails_within_the_retry_window_not_at_its_timeout(tmp_path, monkeypatch):
    monkeypatch.setattr(runner, "HEALTH_RETRY_WINDOW_SECONDS", 1.0)
    started = time.monotonic()
    _, results = await _run(tmp_path, _service("false", timeout_seconds=600))
    assert time.monotonic() - started < 30
    assert results["health"].status == "fail"
    assert int(results["health"].output.split("after ")[1].split(" runs")[0]) > 1


@pytest.mark.asyncio
async def test_a_health_still_confirming_at_the_session_deadline_is_indeterminate(tmp_path, monkeypatch):
    monkeypatch.setattr(runner, "HEALTH_RETRY_SECONDS", 0.5)
    result = await runner._stable_health(
        Command(id="health", argv=["true"]), budget=time.monotonic() + 0.2,
        roots={"cache": str(tmp_path), "repo": str(tmp_path), "scratch": str(tmp_path)}, env={}, digest="d" * 64,
        scope="", results={})
    assert result.status == "indeterminate"
    assert f"passed 1 of the {HEALTH_STABLE_PASSES} runs" in result.output


def test_the_guidance_says_health_is_repeated_and_must_be_safe_to_repeat():
    from coordinare.services.environment_capabilities import SERVICE_START_GUIDANCE

    assert f"until it passes {HEALTH_STABLE_PASSES} times in a row" in SERVICE_START_GUIDANCE
    assert "Health must therefore be safe to repeat" in SERVICE_START_GUIDANCE
