"""dettmore-golden-001: the carrier account has HOME=/tmp/home but no home directory (useradd -M). In the installer an
install created it on first use (gem, npm), so every check passed; in the clean consumer, a fresh carrier where no
install runs, RuboCop's cache root resolved File.realpath(Dir.home) and failed with "No such file or directory".

Commands always find their HOME, as on a developer machine or CI runner. And installer services and checks get a fresh,
empty one, as the clean consumer has: what an install left in HOME is not carried to the consumer, so a check that
relies on it fails where a repair can still correct it. That is a private runtime's installer (runtime_env given); a
performer's HOME is its own and is kept.
"""
from __future__ import annotations

import pytest
from coordinare_service_inference.environment import runner
from coordinare_service_inference.environment.runner import _run_manifest_commands, run_manifest

from tests.unit.test_351_environment_runner import contract


def _dirs(tmp_path):
    roots = {name: tmp_path / name for name in ("cache", "repo", "scratch")}
    for path in roots.values():
        path.mkdir()
    return roots


@pytest.mark.asyncio
async def test_a_missing_home_is_created_before_commands_run(tmp_path, monkeypatch):
    home = tmp_path / "carrier" / "home"
    monkeypatch.setenv("HOME", str(home))
    manifest = contract([{"id": "home", "argv": ["bash", "-c", 'test -d "$HOME" && test -w "$HOME"']}])
    report = await run_manifest(manifest, **_dirs(tmp_path))
    assert report.passed, report.results
    assert home.is_dir()


@pytest.mark.asyncio
async def test_installer_checks_get_a_fresh_empty_home_not_the_installs_one(tmp_path, monkeypatch):
    shared = tmp_path / "shared-tmp"
    shared.mkdir()
    monkeypatch.setattr(runner, "COMMAND_TMPDIR", str(shared))
    home = tmp_path / "carrier-home"
    monkeypatch.setenv("HOME", str(home))
    seen = tmp_path / "check-home"
    manifest = contract(
        [{"id": "clean-home", "argv": ["bash", "-c",
          f'test -d "$HOME" && test -z "$(ls -A "$HOME")" && printf %s "$HOME" > {seen}']}],
        install=[{"id": "install-into-home", "argv": ["bash", "-c", 'touch "$HOME/installed-state"']}])
    report = await _run_manifest_commands(manifest, **_dirs(tmp_path), install=True, runtime_env={})
    assert report.passed, report.results
    assert (home / "installed-state").is_file()
    assert seen.read_text() != str(home)
    # The checks' home is removed with the repo copy.
    assert not list(shared.iterdir())


@pytest.mark.asyncio
async def test_an_installer_check_relying_on_install_state_in_home_fails(tmp_path, monkeypatch):
    monkeypatch.setattr(runner, "COMMAND_TMPDIR", str(tmp_path / "absent"))
    monkeypatch.setenv("HOME", str(tmp_path / "carrier-home"))
    manifest = contract(
        [{"id": "needs-home-state", "argv": ["bash", "-c", 'test -f "$HOME/advisory-db"']}],
        install=[{"id": "fetch-into-home", "argv": ["bash", "-c", 'touch "$HOME/advisory-db"']}])
    report = await _run_manifest_commands(manifest, **_dirs(tmp_path), install=True, runtime_env={})
    status = {result.id: result.status for result in report.results}
    assert status["fetch-into-home"] == "pass"
    assert status["needs-home-state"] == "fail"


@pytest.mark.asyncio
async def test_a_performer_install_keeps_its_own_home_for_checks(tmp_path, monkeypatch):
    monkeypatch.setattr(runner, "COMMAND_TMPDIR", str(tmp_path / "absent"))
    home = tmp_path / "performer-home"
    monkeypatch.setenv("HOME", str(home))
    manifest = contract(
        [{"id": "same-home", "argv": ["bash", "-c", f'test "$HOME" = {home} && test -f "$HOME/state"']}],
        install=[{"id": "install-into-home", "argv": ["bash", "-c", 'touch "$HOME/state"']}])
    report = await run_manifest(manifest, **_dirs(tmp_path), install=True)
    assert report.passed, report.results


def test_the_installer_guidance_says_checks_start_with_an_empty_home():
    from coordinare.services import environment_capabilities

    source = __import__("inspect").getsource(environment_capabilities)
    assert "Services and checks start " in source and "with an empty HOME, as the clean consumer does" in source
