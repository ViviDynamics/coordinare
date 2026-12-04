#!/usr/bin/env python
"""Run the default pytest selection as parallel shards, then the benchmarks alone.

Preflight's "Unit and integration" row used to run ``pytest -q`` serially, about
22-28 minutes on a developer machine. CI already splits the same suite into four
shards with ``scripts/ci_shard.py``; this runs those shards side by side on one
machine, so it covers exactly the files one serial run would.

Tests marked ``benchmark`` assert wall-clock limits, which CPU contention from the
other shards can break. They are deselected from the shards and run on their own
afterwards, with nothing else running. Some unmarked tests assert time budgets too,
so a test that fails in a shard gets one more run on its own; it counts as passing
only if that solo run passes, and the output names it. A shard that errors or
crashes, rather than reporting failed tests, fails the whole run.

Stdlib only:

    python scripts/parallel_pytest.py            # 4 shards
    python scripts/parallel_pytest.py --shards 6
"""

from __future__ import annotations

import argparse
import re
import subprocess
import sys
import tempfile
import time
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
# pyproject's addopts deselects e2e; a second -m replaces it, so repeat it here.
SHARD_MARKER = "not e2e and not benchmark"
BENCHMARK_MARKER = "benchmark and not e2e"
TAIL_LINES = 40
PARAMETRIZED = re.compile(r"(\S+?\[.*?\])(?: - |$)")


def shard_files(shard: int, shards: int) -> list[str]:
    out = subprocess.run(
        [sys.executable, str(REPO_ROOT / "scripts" / "ci_shard.py"), "--shard", str(shard), "--of", str(shards),
         "tests", "--exclude", "tests/e2e"],
        cwd=REPO_ROOT, check=True, capture_output=True, text=True).stdout
    return [line for line in out.splitlines() if line.strip()]


def pytest_command(marker: str, files: list[str]) -> list[str]:
    # The cache provider writes .pytest_cache from every process at once; shards do not need it.
    return [sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", "-m", marker, *files]


def say(text: str) -> None:
    sys.stdout.write(text + "\n")
    sys.stdout.flush()


def tail(path: Path) -> str:
    return "\n".join(path.read_text(errors="replace").splitlines()[-TAIL_LINES:])


def summary(path: Path) -> str:
    lines = [line for line in path.read_text(errors="replace").splitlines() if line.strip()]
    return lines[-1] if lines else "(no output)"


def run_parallel(jobs: list[tuple[str, list[str]]], logs: Path) -> list[tuple[str, int, Path, float]]:
    started = time.monotonic()
    running = []
    for name, command in jobs:
        log = logs / f"{name}.log"
        handle = log.open("w")
        running.append((name, subprocess.Popen(command, cwd=REPO_ROOT, stdout=handle, stderr=subprocess.STDOUT,
                                               stdin=subprocess.DEVNULL), handle, log))
    results = []
    for name, process, handle, log in running:
        code = process.wait()
        handle.close()
        results.append((name, code, log, time.monotonic() - started))
    return results


def failed_tests(log: Path) -> list[str]:
    """Node ids from pytest's short summary: ``FAILED <node id> - <message>``."""
    nodes = []
    for line in log.read_text(errors="replace").splitlines():
        if line.startswith("FAILED "):
            rest = line.removeprefix("FAILED ")
            # A parametrized id can itself contain " - "; the message starts after its closing bracket.
            match = PARAMETRIZED.match(rest)
            node = match.group(1) if match else rest.split(" - ", 1)[0].strip()
            if node and node not in nodes:
                nodes.append(node)
    return nodes


def has_errors(log: Path) -> bool:
    return any(line.startswith("ERROR ") for line in log.read_text(errors="replace").splitlines())


def run_alone(name: str, command: list[str], logs: Path) -> tuple[int, Path]:
    log = logs / f"{name}.log"
    started = time.monotonic()
    with log.open("w") as handle:
        code = subprocess.run(command, cwd=REPO_ROOT, stdout=handle, stderr=subprocess.STDOUT,
                              stdin=subprocess.DEVNULL, check=False).returncode
    say(f"{name}: exit {code} after {time.monotonic() - started:.0f}s: {summary(log)}")
    return code, log


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--shards", type=int, default=4)
    parser.add_argument("--logs", type=Path, help="directory for per-shard logs (default: a temporary directory)")
    args = parser.parse_args()
    if args.shards < 1:
        parser.error("--shards must be at least 1")
    logs = args.logs or Path(tempfile.mkdtemp(prefix="parallel-pytest-"))
    logs.mkdir(parents=True, exist_ok=True)

    jobs = []
    for shard in range(1, args.shards + 1):
        files = shard_files(shard, args.shards)
        # An empty file list would make pytest collect everything under testpaths.
        if files:
            jobs.append((f"shard{shard}", pytest_command(SHARD_MARKER, files)))
    rerun: list[str] = []
    hard_failure = False
    for name, code, log, seconds in run_parallel(jobs, logs):
        say(f"{name}: exit {code} after {seconds:.0f}s: {summary(log)}")
        if code == 0:
            continue
        say(tail(log))
        nodes = failed_tests(log)
        # Exit 1 is "tests failed"; anything else (errors, interruption, crash) is not a timing question.
        if code != 1 or not nodes or has_errors(log):
            hard_failure = True
        rerun.extend(nodes)
    if hard_failure:
        say(f"logs: {logs}")
        return 1
    if rerun:
        # Wall-clock assertions can lose to the other shards' CPU load. A failed test gets one run on
        # its own, with nothing else running, the way the serial suite ran it.
        code, log = run_alone("rerun", pytest_command(SHARD_MARKER, rerun), logs)
        if code != 0:
            say(tail(log))
            say(f"logs: {logs}")
            return 1
        say("passed when rerun alone (likely wall-clock sensitive under parallel load):")
        for node in rerun:
            say(f"  {node}")

    # Benchmarks run alone, once the shards have finished. Exit 5 is "no tests collected".
    code, log = run_alone("benchmarks", pytest_command(BENCHMARK_MARKER, ["tests"]), logs)
    if code not in (0, 5):
        say(tail(log))
        say(f"logs: {logs}")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
