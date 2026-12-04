"""Preflight's parallel runner covers the serial selection and keeps benchmarks out of the shards."""

from __future__ import annotations

import importlib.util
import tomllib
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[2]
SCRIPT = PROJECT_ROOT / "scripts" / "parallel_pytest.py"

_spec = importlib.util.spec_from_file_location("parallel_pytest", SCRIPT)
assert _spec is not None and _spec.loader is not None
parallel_pytest = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(parallel_pytest)


def test_the_shard_marker_keeps_the_projects_e2e_deselection() -> None:
    # A second -m replaces addopts' marker, so the runner must repeat whatever addopts deselects.
    addopts = tomllib.loads((PROJECT_ROOT / "pyproject.toml").read_text())["tool"]["pytest"]["ini_options"]["addopts"]
    assert addopts == "-m 'not e2e'"
    assert parallel_pytest.SHARD_MARKER == "not e2e and not benchmark"
    assert parallel_pytest.BENCHMARK_MARKER == "benchmark and not e2e"


def test_shards_cover_every_test_file_exactly_once() -> None:
    shards = [parallel_pytest.shard_files(n, 4) for n in range(1, 5)]
    files = [path for shard in shards for path in shard]
    assert len(files) == len(set(files))
    assert all(shard for shard in shards)
    assert not any(path.startswith("tests/e2e/") for path in files)


def test_commands_never_reuse_the_shared_pytest_cache() -> None:
    command = parallel_pytest.pytest_command("m", ["tests/unit/test_x.py"])
    assert command[command.index("-p") + 1] == "no:cacheprovider"
    assert command[-1] == "tests/unit/test_x.py"


def test_failed_tests_reads_node_ids_from_the_short_summary(tmp_path: Path) -> None:
    log = tmp_path / "shard.log"
    log.write_text(
        "....F\n"
        "=========================== short test summary info ============================\n"
        "FAILED tests/unit/test_a.py::test_one - assert 100.9 <= 100\n"
        "FAILED tests/unit/test_b.py::test_two[case - x] - AssertionError\n"
        "FAILED tests/unit/test_a.py::test_one - assert 100.9 <= 100\n"
        "2 failed, 3 passed in 1.00s\n")
    assert parallel_pytest.failed_tests(log) == ["tests/unit/test_a.py::test_one", "tests/unit/test_b.py::test_two[case - x]"]
    assert not parallel_pytest.has_errors(log)


def test_an_error_line_is_not_a_timing_failure(tmp_path: Path) -> None:
    log = tmp_path / "shard.log"
    log.write_text("ERROR tests/unit/test_c.py - ImportError\n1 error in 0.10s\n")
    assert parallel_pytest.has_errors(log)
    assert parallel_pytest.failed_tests(log) == []
