"""Dettmore resume-012s: two bundle checks failed with "cp: cannot create regular file '{scratch}/Gemfile'".

Generation 0 ran, in order, the retired env-check-bundle-r1-r1, env-check-bundle-r2 and c00-bundle-check-r2, each
running `cp {cache}/Gemfile {cache}/Gemfile.lock {scratch}/`. The first passed. The other two failed with
"Permission denied", though {scratch} was writable throughout: every command of one execution shares {scratch},
and the first copy kept the read-only cache file's mode, so copying onto that path again was refused. Generation 1's
env-check-bundle-r2-r1 made its own subdirectory and copied there, and passed.

The runtime is right as it is: {scratch} is the execution's private, writable, shared directory. The execution
rules every author and reviewer reads now say so, and say to write under the command's own subdirectory.
"""
from __future__ import annotations

import os
import stat
import subprocess
from pathlib import Path

from coordinare.services.environment_discovery_prompts import EXECUTION_RULES


def test_the_execution_rules_say_scratch_is_shared_and_cache_copies_stay_read_only() -> None:
    assert 'every command of an execution shares' in EXECUTION_RULES
    assert '{scratch}/<its id>' in EXECUTION_RULES
    assert 'keeps its read-only mode' in EXECUTION_RULES and 'Permission denied' in EXECUTION_RULES


def _run(script: str, cache: Path, scratch: Path) -> subprocess.CompletedProcess[str]:
    command = script.replace('{cache}', str(cache)).replace('{scratch}', str(scratch))
    return subprocess.run(['bash', '-c', command], capture_output=True, text=True, check=False)


def test_the_cause_a_second_copy_onto_a_read_only_copy_is_refused(tmp_path: Path) -> None:
    """The run's sequence, as the guest ran it: the root stays writable; only the copied file is not."""
    cache, scratch = tmp_path / 'cache', tmp_path / 'scratch'
    cache.mkdir()
    scratch.mkdir(mode=0o700)
    for name in ('Gemfile', 'Gemfile.lock'):
        (cache / name).write_text('source "https://rubygems.org"\n')
        (cache / name).chmod(stat.S_IRUSR | stat.S_IRGRP | stat.S_IROTH)
    shared = 'set -euo pipefail; mkdir -p {scratch}/bundle-home; cp {cache}/Gemfile {cache}/Gemfile.lock {scratch}/'
    if os.geteuid() == 0:
        return  # root overwrites read-only files; the guest runs commands unprivileged
    assert _run(shared, cache, scratch).returncode == 0
    second = _run(shared, cache, scratch)
    assert second.returncode != 0 and 'Permission denied' in second.stderr
    own = 'set -euo pipefail; mkdir -p {scratch}/c00-bundle-check-r2; cp {cache}/Gemfile {cache}/Gemfile.lock {scratch}/c00-bundle-check-r2/'
    assert _run(own, cache, scratch).returncode == 0
