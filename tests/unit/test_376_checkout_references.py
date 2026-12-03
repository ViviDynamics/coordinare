"""An install that points the cache back at the install-time checkout fails as it finishes (nare-scope-003).

The project was installed bound to the installer's checkout (a small cache file whose line was the checkout path);
every check, run in its own copy of the repository, then failed to import it, and finding that cost a repair cycle.
"""
from __future__ import annotations

import os
import time
from pathlib import Path
from typing import Any

import pytest
from coordinare_service_inference.environment.cache_links import checkout_references

CHECKOUT = '/workspace/source/repo'


def write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)


def test_a_line_that_is_a_path_into_the_checkout_is_named(tmp_path: Path) -> None:
    started = time.time() - 1
    write(tmp_path / 'venv' / 'site' / 'project.pth', f'{CHECKOUT}/src\n')
    write(tmp_path / 'venv' / 'site' / 'whole.link', f'{CHECKOUT}\n.\n')
    write(tmp_path / 'tool' / 'record.json', f'{{"url": "file://{CHECKOUT}", "dir_info": {{}}}}\n')  # provenance text
    write(tmp_path / 'tool' / 'other.txt', '/workspace/source/repository-two/src\n')  # a sibling, not the checkout
    write(tmp_path / 'big' / 'list.txt', f'{CHECKOUT}/src\n' + 'x' * 5000)  # larger than a reference file
    assert checkout_references(tmp_path, CHECKOUT, started) == ['venv/site/project.pth', 'venv/site/whole.link']


def test_files_from_before_the_command_and_links_are_not_judged_here(tmp_path: Path) -> None:
    old = tmp_path / 'earlier.pth'
    write(old, f'{CHECKOUT}/src\n')
    os.utime(old, (time.time() - 3600, time.time() - 3600))
    (tmp_path / 'link').symlink_to(f'{CHECKOUT}/src')  # links are the escaping-link check's job
    assert checkout_references(tmp_path, CHECKOUT, time.time() - 60) == []
    assert checkout_references(tmp_path, 'relative/path', 0) == []


@pytest.mark.asyncio
async def test_the_install_that_binds_the_checkout_fails_as_it_finishes(tmp_path: Path,
                                                                         monkeypatch: pytest.MonkeyPatch) -> None:
    from coordinare_service_inference.environment import runner
    from coordinare_service_inference.environment.models import CheckResult, Command

    cache = tmp_path / 'cache'
    cache.mkdir()

    async def execute(command: Command, **_: Any) -> CheckResult:
        if command.id == 'install-project':
            write(cache / 'env' / 'site' / 'project.pth', f'{CHECKOUT}/src\n')
        if command.id == 'install-copy':
            write(cache / 'env' / 'site' / 'record.json', f'{{"url": "file://{CHECKOUT}"}}\n')
        return CheckResult(id=command.id, status='pass', required=True, output='ok', manifest_digest='d' * 64)

    monkeypatch.setattr(runner, '_execute', execute)
    results: dict[str, CheckResult] = {}
    commands = [Command(id='install-copy', argv=['true']),
                Command(id='install-project', argv=['true'], depends_on=['install-copy'])]
    await runner._commands(commands, roots={}, env={}, digest='d' * 64, scope='', results=results, cache=cache,
                           checkout=CHECKOUT)
    assert results['install-copy'].status == 'pass'
    bound = results['install-project']
    assert bound.status == 'fail' and 'env/site/project.pth' in bound.output and 'install-time checkout' in bound.output
