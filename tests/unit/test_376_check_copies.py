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
