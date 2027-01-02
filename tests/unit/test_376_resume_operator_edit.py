"""A debug resume may run a saved manifest with existing command records replaced (testing approach, 2026-12-05).

Dettmore scope-012 failed four generations on one trailing statement inside an install step; resuming its last
accepted manifest with that statement removed shows the services and checks behind it in under an hour. The edit is
debug evidence only: it replaces records by id and nothing else, and the result records what changed.
"""
from __future__ import annotations

import json

import pytest
from scripts.environment_validation_resume import (
    ResumeRefusedError,
    apply_operator_edit,
    load_source,
    rebind,
)
from scripts.validate_environment_repositories import main

from tests.unit.test_376_resume import (
    NEW_IMAGE,
    dumps,
    native_capabilities,
    saved_contract,
    write_source,
)


def source(tmp_path):
    write_source(tmp_path, *dumps(*saved_contract(native_capabilities())))
    return load_source(tmp_path, 'suite')


def edit_file(tmp_path, data):
    path = tmp_path / 'edit.json'
    path.write_text(json.dumps(data))
    return path


def test_an_edit_replaces_one_command_and_the_saved_review_moves_with_it(tmp_path):
    saved = source(tmp_path)
    path = edit_file(tmp_path, {'reason': 'drop the failing trailing sanity statement',
                                'replace': [{'id': 'install', 'argv': ['bash', '-c', 'bundle install && bundle check']}]})
    edited, record = apply_operator_edit(saved, path)
    assert [command.argv for command in edited.manifest.install] == [['bash', '-c', 'bundle install && bundle check']]
    assert edited.assessment.manifest_digest == edited.manifest.digest() != saved.manifest.digest()
    assert record == {'reason': 'drop the failing trailing sanity statement', 'edited_ids': ['install'],
                      'original_manifest_digest': saved.manifest.digest(),
                      'edited_manifest_digest': edited.manifest.digest(), 'edit_file': str(path)}
    # The edited contract still goes through the ordinary runtime rebind.
    rebound, review, _changed = rebind(edited.manifest, edited.assessment, native_capabilities(NEW_IMAGE))
    assert review.manifest_digest == rebound.digest()


@pytest.mark.parametrize(('data', 'message'), [
    ({'replace': [{'id': 'install', 'argv': ['true']}]}, 'reason'),
    ({'reason': 'x', 'replace': []}, 'replace list'),
    ({'reason': 'x', 'replace': [{'id': 'new-step', 'argv': ['true']}]}, 'does not have: new-step'),
    ({'reason': 'x', 'replace': [{'id': 'install', 'argv': ['a']}, {'id': 'install', 'argv': ['b']}]}, 'once'),
    ({'reason': 'x', 'replace': [{'id': 'install', 'argv': ['true']}], 'activation': {}}, 'unknown keys'),
    ({'reason': 'x', 'replace': [{'id': 'install', 'argv': []}]}, 'current models'),
])
def test_an_edit_that_adds_removes_or_changes_anything_else_is_refused(tmp_path, data, message):
    with pytest.raises(ResumeRefusedError, match=message):
        apply_operator_edit(source(tmp_path), edit_file(tmp_path, data))


def test_only_a_debug_resume_takes_an_edit(tmp_path, capsys):
    base = ['repo', '--snapshots', str(tmp_path), '--output', str(tmp_path / 'out'), '--image', 'example/image:1',
            '--model', 'm', '--base-url', 'http://127.0.0.1:1', '--execute']
    edit = ['--resume-edit', str(tmp_path / 'edit.json')]
    with pytest.raises(SystemExit):
        main([*base, '--resume-from', str(tmp_path), '--resume-mode', 'reviewed', *edit])
    assert 'debug resume only' in capsys.readouterr().err
    with pytest.raises(SystemExit):
        main([*base, *edit])
    assert 'require --resume-from' in capsys.readouterr().err
    assert not (tmp_path / 'out').exists()
