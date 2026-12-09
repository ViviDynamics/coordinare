"""nare-review-005: installer checks ran in a copy of {repo} made in the carrier's own /tmp, which a private runtime's
guest does not share. nare's benchmark verify bind-mounted each reference solution from that copy; the guest daemon
served an empty directory, no patch was applied, and every case whose reference edits a file failed verification.
"""
from __future__ import annotations

import pytest
from coordinare_service_inference.environment import runner
from coordinare_service_inference.environment.runner import run_manifest

from tests.unit.test_351_environment_runner import contract


def _dirs(tmp_path):
    roots = {name: tmp_path / name for name in ("cache", "repo", "scratch")}
    for path in roots.values():
        path.mkdir()
    (roots["repo"] / "source.txt").write_text("tracked\n")
    return roots


@pytest.mark.asyncio
async def test_installer_checks_run_in_a_copy_under_the_shared_tmpdir(tmp_path, monkeypatch):
    shared = tmp_path / "shared-tmp"
    shared.mkdir()
    monkeypatch.setattr(runner, "COMMAND_TMPDIR", str(shared))
    roots = _dirs(tmp_path)
    marker = tmp_path / "repo-seen"
    manifest = contract([{"id": "baseline", "argv": ["bash", "-c", f"test -f source.txt && pwd -P > {marker}"],
                          "cwd": "{repo}"}],
                        install=[{"id": "install-deps", "argv": ["true"]}])
    report = await run_manifest(manifest, **roots, install=True)
    assert report.passed
    seen = marker.read_text().strip()
    # Each check runs in its own copy of the consumer copy, under the same shared TMPDIR (issue 376).
    assert seen.startswith(str(shared.resolve()) + "/coordinare-check-copies-") and seen.endswith("/repo")
    # The copy is still removed afterwards.
    assert not list(shared.iterdir())


@pytest.mark.asyncio
async def test_without_the_shared_tmpdir_the_copy_uses_the_default_temporary_directory(tmp_path, monkeypatch):
    monkeypatch.setattr(runner, "COMMAND_TMPDIR", str(tmp_path / "absent"))
    roots = _dirs(tmp_path)
    manifest = contract([{"id": "baseline", "argv": ["bash", "-c", "test -f source.txt"], "cwd": "{repo}"}],
                        install=[{"id": "install-deps", "argv": ["true"]}])
    report = await run_manifest(manifest, **roots, install=True)
    assert report.passed
