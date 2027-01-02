"""Each check runs in its own copy of {repo}, so one check's output cannot break another's.

Dettmore resume-012v: retired rubycritic checks wrote tmp/rubycritic into the source copy every check shared, and the
required rubycritic check then failed with Permission denied on its logo.png.
"""
from __future__ import annotations

import pytest
from coordinare_service_inference.environment.runner import run_manifest

from tests.unit.test_351_environment_runner import contract


@pytest.mark.asyncio
async def test_a_check_never_sees_what_an_earlier_independent_check_wrote(tmp_path):
    roots = {name: tmp_path / name for name in ("cache", "repo", "scratch")}
    for path in roots.values():
        path.mkdir()
    write = "mkdir -p tmp/out && touch tmp/out/logo.png && chmod -R a-w tmp/out"
    manifest = contract([
        {"id": "writer", "argv": ["bash", "-c", write], "cwd": "{repo}", "required": False},
        {"id": "independent", "argv": ["bash", "-c", "test ! -e tmp/out && mkdir -p tmp/out && touch tmp/out/logo.png"],
         "cwd": "{repo}"},
        {"id": "dependent", "argv": ["bash", "-c", "test -e tmp/out/logo.png"], "cwd": "{repo}",
         "depends_on": ["writer"]},
    ])
    report = await run_manifest(manifest, **roots)
    statuses = {result.id: result.status for result in report.results}
    assert statuses == {"writer": "pass", "independent": "pass", "dependent": "pass"}
    assert not (roots["repo"] / "tmp").exists()


def test_a_read_only_tree_a_check_left_is_still_removed(tmp_path):
    from coordinare_service_inference.environment.runner import remove_tree

    tree = tmp_path / "copy" / "tmp" / "out"
    tree.mkdir(parents=True)
    (tree / "logo.png").touch()
    for path in (tree / "logo.png", tree, tree.parent):
        path.chmod(0o555 if path.is_dir() else 0o444)
    remove_tree(tmp_path / "copy")
    assert not (tmp_path / "copy").exists()


def test_on_linux_the_read_only_cache_keeps_its_file_modes(tmp_path, monkeypatch):
    # Dettmore resume-012x: with write bits stripped, rubycritic's copy of its gem's assets came out read-only in
    # tmp/rubycritic and its next write failed. On Linux the mount view alone makes {cache} read-only, as the
    # consumer's mount does, and copies keep their modes.
    from coordinare_service_inference.environment import runner

    asset = tmp_path / "gems" / "logo.png"
    asset.parent.mkdir()
    asset.write_bytes(b"x")
    asset.chmod(0o644)
    monkeypatch.setattr(runner.sys, "platform", "linux")
    with runner._read_only_tree(tmp_path):
        assert runner._READ_ONLY_ROOTS.get() == (str(tmp_path),)  # each command gets the read-only view
        assert asset.stat().st_mode & 0o777 == 0o644
    monkeypatch.setattr(runner.sys, "platform", "darwin")
    with runner._read_only_tree(tmp_path):
        assert asset.stat().st_mode & 0o222 == 0  # without the view, the bits are the only guard
    assert asset.stat().st_mode & 0o777 == 0o644


@pytest.mark.asyncio
async def test_a_ruby_system_error_cut_from_the_middle_stays_in_the_excerpt(tmp_path):
    # Dettmore resume-012x: the cause line ends in (Errno::EACCES), which the excerpt took for a stack frame and cut.
    roots = {name: tmp_path / name for name in ("cache", "repo", "scratch")}
    for path in roots.values():
        path.mkdir()
    line = ("/devenv/x/ruby/lib/ruby/3.4.0/fileutils.rb:2281:in 'File#initialize': Permission denied @ rb_sysopen - "
            "tmp/rubycritic/assets/images/logo.png (Errno::EACCES)")
    script = ("for i in $(seq 1 300); do echo running flog smells $i; done; echo \"$LINE\"; "
              "for i in $(seq 1 300); do echo \"\tfrom /devenv/x/fileutils.rb:2389:in 'Array#each'\"; done; exit 1")
    manifest = contract([{"id": "rubycritic", "argv": ["bash", "-c", script], "env": {"LINE": line}}])
    report = await run_manifest(manifest, **roots)
    [result] = [result for result in report.results if result.id == "rubycritic"]
    assert result.status == "fail" and result.output_truncated
    assert "(Errno::EACCES)" in result.output
