from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest
from coordinare_service_inference.environment.models import CoverageAssessment, EnvironmentManifest
from pydantic import ValidationError

BENCHMARK_TIMEOUT_SECONDS = 60


def manifest_data():
    return {
        "schema_version": 1,
        "symphony_name": "fixture",
        "source_commit": "a" * 40,
        "inputs": {"guide.any": "a" * 64},
        "requirements": [
            {
                "id": "tool",
                "description": "arbitrary tool",
                "source": "guide.any",
                "checks": ["usable"],
                "required": True,
            },
        ],
        "install": [],
        "checks": [{"id": "usable", "argv": ["true"]}],
        "activation": {"path": [], "env": {}},
        "services": [],
        "empty_reason": None,
        "policy_version": "351-v1",
    }


@pytest.mark.parametrize("variable", ["BASH_ENV", "ENV"])
@pytest.mark.parametrize("location", ["activation", "command"])
def test_shell_startup_hooks_are_not_manifest_environment(variable, location):
    data = manifest_data()
    target = data["activation"] if location == "activation" else data["checks"][0]
    target["env"] = {variable: "{repo}/startup-hook"}
    with pytest.raises(ValidationError, match="shell startup"):
        EnvironmentManifest.model_validate(data)


def test_canonical_digest_covers_requiredness():
    data = manifest_data()
    first = EnvironmentManifest.model_validate(data)
    assert (
        first.digest()
        == EnvironmentManifest.model_validate(dict(reversed(list(data.items())))).digest()
    )
    data["checks"][0]["argv"] = ["false"]
    assert first.digest() != EnvironmentManifest.model_validate(data).digest()


@pytest.mark.parametrize(
    "mutation", ["version", "duplicate", "missing", "cycle", "optional", "source"],
)
def test_invalid_contract_rejected(mutation):
    data = manifest_data()
    if mutation == "version":
        del data["schema_version"]
    elif mutation == "duplicate":
        data["checks"].append(data["checks"][0])
    elif mutation == "missing":
        data["checks"][0]["depends_on"] = ["absent"]
    elif mutation == "cycle":
        data["checks"][0]["depends_on"] = ["usable"]
    elif mutation == "optional":
        data["checks"][0]["required"] = False
    else:
        data["requirements"][0]["source"] = "../escape"
    with pytest.raises(ValidationError):
        EnvironmentManifest.model_validate(data)


def test_roundtrip_preserves_digest():
    manifest = EnvironmentManifest.model_validate(manifest_data())
    assert EnvironmentManifest.model_validate(manifest.model_dump()).digest() == manifest.digest()


def test_checks_cannot_depend_on_install_only_evidence():
    data = manifest_data()
    data["install"] = [{"id": "install", "argv": ["true"]}]
    data["checks"][0]["depends_on"] = ["install"]
    with pytest.raises(ValidationError):
        EnvironmentManifest.model_validate(data)


@pytest.mark.parametrize('path', ['.', './guide', 'a//guide', 'a/./guide', 'a/../guide', 'guide\n'])
def test_source_paths_reject_normalization_and_controls(path):
    data = manifest_data()
    data['inputs'] = {path: 'a' * 64}
    data['requirements'][0]['source'] = path
    with pytest.raises(ValidationError):
        EnvironmentManifest.model_validate(data)


@pytest.mark.parametrize('path', ['{workspace}/bin', '{repo}/../outside', 'relative/bin', '${BAD:-fallback}'])
def test_execution_paths_reject_unknown_roots(path):
    data = manifest_data()
    data['activation']['path'] = [path]
    with pytest.raises(ValidationError):
        EnvironmentManifest.model_validate(data)


# Let the subprocess enforce its own deadline even on a busy runner.
@pytest.mark.timeout(BENCHMARK_TIMEOUT_SECONDS + 5)
def test_contract_processing_performance_budget() -> None:
    """Measure the CPU cost of the full contract while other CI jobs share the runner."""
    script = Path(__file__).parents[2] / "scripts/benchmark_environment_manifest.py"
    result = subprocess.run(
        [sys.executable, str(script), "--clock", "cpu"],
        capture_output=True, text=True, check=False, timeout=BENCHMARK_TIMEOUT_SECONDS,
    )
    assert result.returncode == 0, f"{result.stdout}\n{result.stderr}"
    measurement = json.loads(result.stdout)
    assert measurement["requirements"] == measurement["checks"] == 1000
    assert measurement["warmup"] == 10 and measurement["iterations"] == 100
    assert measurement["clock"] == "cpu"
    assert measurement["limit_ms"] == 250
    assert measurement["p95_ms"] == measurement["cpu_p95_ms"]
    assert 0 < measurement["p95_ms"] <= measurement["limit_ms"]
    assert measurement["passed"] is True


@pytest.mark.parametrize(("options", "slow_samples", "exit_code"), [
    pytest.param([], 5, 1, id="default-wall-over-budget"),
    pytest.param(["--clock", "cpu"], 5, 0, id="cpu-at-budget"),
    pytest.param(["--clock", "cpu"], 6, 1, id="cpu-over-budget"),
])
def test_contract_budget_counts_the_95th_warm_sample_on_the_selected_clock(
    monkeypatch, capsys, options, slow_samples, exit_code,
):
    from scripts import benchmark_environment_manifest as benchmark

    # Simulate a busy runner. Ten slow warmups are outside the measured window.
    costs_ms = iter([251] * (10 + slow_samples) + [250] * (100 - slow_samples))
    cpu_ns = wall_ns = 0

    def process(*_):
        nonlocal cpu_ns, wall_ns
        cpu_ns += next(costs_ms) * 1_000_000
        wall_ns += 400_000_000

    monkeypatch.setattr(benchmark, "process", process)
    monkeypatch.setattr(benchmark, "time", SimpleNamespace(
        process_time_ns=lambda: cpu_ns, perf_counter_ns=lambda: wall_ns,
    ))
    monkeypatch.setattr(sys, "argv", ["benchmark", *options])
    with pytest.raises(SystemExit) as exc:
        benchmark.main()
    assert exc.value.code == exit_code
    measurement = json.loads(capsys.readouterr().out)
    assert measurement["wall_p95_ms"] == 400
    assert measurement["cpu_p95_ms"] == (250 if slow_samples == 5 else 251)
    assert measurement["p95_ms"] == (measurement["cpu_p95_ms"] if options else 400)
    assert measurement["passed"] is (exit_code == 0)


def assessment_data():
    return {
        "schema_version": 1,
        "manifest_digest": "b" * 64,
        "source_commit": "a" * 40,
        "verdict": "accept",
        "rationale": "Independently inspected repository inputs",
        "sources": ["guide.any"],
        "inputs": {"guide.any": "a" * 64},
        "policy_version": "351-v1",
    }


@pytest.mark.parametrize("model,fixture", [
    (EnvironmentManifest, manifest_data), (CoverageAssessment, assessment_data),
])
@pytest.mark.parametrize("commit", ["main", "abc", "a" * 39, "a" * 65, "A" * 40, "g" * 40, "a" * 40 + "\n"])
def test_contract_rejects_unpinned_source_commit(model, fixture, commit):
    data = fixture()
    data["source_commit"] = commit
    with pytest.raises(ValidationError, match="source_commit"):
        model.model_validate_json(json.dumps(data))


@pytest.mark.parametrize("model,fixture", [
    (EnvironmentManifest, manifest_data), (CoverageAssessment, assessment_data),
])
@pytest.mark.parametrize("commit", ["0123456789abcdef" * 2 + "01234567", "abcdef0123456789" * 4])
def test_contract_accepts_pinned_source_commit(model, fixture, commit):
    data = fixture()
    data["source_commit"] = commit
    assert model.model_validate_json(json.dumps(data)).source_commit == commit
