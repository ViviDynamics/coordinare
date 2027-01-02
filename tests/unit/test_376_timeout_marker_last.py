"""The runner's stop line is the last line of a timed-out command's output, however much output was still in flight.

Dettmore resume-012g: the rspec sample timed out at 900 s while it was still printing. The runner appended its
"command timed out" line as soon as the timeout fired, the drain went on reading output already in the pipe, and the
stored output read "command timed out    leaves a link an operator removed ...". stopped_at_limit judges the last line,
so the timeout no longer counted as repair feedback and the attempt held as execution_evidence_indeterminate with four
repairs unspent. The line is now appended once the drain has ended.
"""
from __future__ import annotations

import sys

import pytest
from coordinare_service_inference.environment.models import EnvironmentManifest
from coordinare_service_inference.environment.runner import (
    COMMAND_TIMED_OUT,
    run_manifest,
    stopped_at_limit,
)

# Prints a line every millisecond, in bursts larger than one pipe read, until it is killed.
CHATTY = ('import sys, time\n'
          'while True:\n'
          '    sys.stdout.write("    keeps an operator edit when the seeds run again\\n" * 400)\n'
          '    sys.stdout.flush()\n'
          '    time.sleep(0.001)\n')


def contract(checks: list[dict[str, object]]) -> EnvironmentManifest:
    return EnvironmentManifest.model_validate({
        'schema_version': 1, 'symphony_name': 'fixture', 'source_commit': 'a' * 40, 'inputs': {}, 'requirements': [],
        'install': [], 'checks': checks, 'activation': {}, 'services': [], 'empty_reason': 'uses base image',
        'policy_version': '351-v1'})


@pytest.mark.asyncio
async def test_a_command_still_printing_at_its_timeout_ends_with_the_stop_line(tmp_path):
    report = await run_manifest(contract([{'id': 'rspec-sample', 'argv': [sys.executable, '-c', CHATTY],
                                           'timeout_seconds': 1}]),
                                cache=tmp_path, repo=tmp_path, scratch=tmp_path)
    [result] = report.results
    assert result.status == 'indeterminate'
    assert result.output.rstrip().endswith(COMMAND_TIMED_OUT)
    assert stopped_at_limit(result)
