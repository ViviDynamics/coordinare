"""dettmore-scope-010: two check authors re-exported BUNDLE_PATH={cache}/gems and BUNDLE_BIN={cache}/bin, which
activation already sets, in commands that use the generated database password. Told only that such a command cannot
reference {cache}, they repeated it through five merge rounds and the attempt held on executable_merge_invalid. The
correction now names the variables, and which of them activation already sets."""

from __future__ import annotations

import pytest
from coordinare_service_inference.environment.models import EnvironmentManifest
from pydantic import ValidationError

from coordinare.services.environment_admission import _validation_feedback
from tests.unit.test_353_local_credentials_contract import CHECK, manifest


def feedback(data: dict) -> dict:
    with pytest.raises(ValidationError) as failure:
        EnvironmentManifest.model_validate(data)
    [detail] = [item for item in _validation_feedback(failure.value) if item['code'] == 'local_credential_cache_data']
    return detail


def test_the_correction_names_activation_variables_the_command_re_exports() -> None:
    check = {**CHECK, 'argv': ['bash', '-lc', 'set -e; export BUNDLE_GEMFILE={repo}/Gemfile BUNDLE_PATH={cache}/gems '
                                               'BUNDLE_BIN={cache}/bin; bundle exec rails db:prepare']}
    data = manifest(checks=[check], activation={'path': ['{cache}/bin'],
                                                'env': {'BUNDLE_PATH': '{cache}/gems', 'BUNDLE_BIN': '{cache}/bin'}})
    detail = feedback(data)
    assert detail['command_id'] == 'finance-suites'
    assert detail['cache_variables'] == ['BUNDLE_BIN', 'BUNDLE_PATH']
    assert detail['activation_sets'] == ['BUNDLE_BIN', 'BUNDLE_PATH']
    assert 'activation.env already sets BUNDLE_BIN, BUNDLE_PATH' in detail['guidance']
    assert 'delete those assignments' in detail['guidance']


def test_a_cache_variable_activation_does_not_set_is_named_without_the_activation_note() -> None:
    check = {**CHECK, 'env': {**CHECK['env'], 'GEM_HOME': '{cache}/gems'}}
    detail = feedback(manifest(checks=[check]))
    assert detail['cache_variables'] == ['GEM_HOME']
    assert 'activation_sets' not in detail
    assert 'activation.env already sets' not in detail['guidance']


def test_a_bare_cache_path_keeps_the_plain_correction() -> None:
    check = {**CHECK, 'argv': ['{cache}/bin/run-suite']}
    detail = feedback(manifest(checks=[check]))
    assert 'cache_variables' not in detail and 'activation_sets' not in detail
    assert detail['guidance'].startswith('A command that uses a generated credential')
