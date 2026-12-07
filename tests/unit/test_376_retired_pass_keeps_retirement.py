"""Dettmore resume-012o: a reviewed retirement read as a changed executed command once the retired record passed.

Generation 0 failed seven checks, c00-skills-wiring among them (gh not on PATH). Generation 1, independently reviewed,
retired all seven in place (each kept as it ran, required false) beside -r1 replacements, and added install-gh. It ran
with install reuse: the six other retired records failed again, but c00-skills-wiring now passed, as a retired record,
because gh was on PATH. retirable_check_ids counted that pass, so c00-skills-wiring was no longer retirable, its
retirement was judged as a change to a fixed command, and the attempt held at installer_reuse with
"required executable command c00-skills-wiring changed after project execution" before generation 2 could be repaired.

Only a pass while required now fixes a check: a retired record that passes keeps its reviewed retirement. A check that
passed while required is still fixed, so changing or retiring it is still refused.
"""
from __future__ import annotations

import json
from typing import Any

import pytest
from coordinare_service_inference.environment.models import EnvironmentManifest

from coordinare.services.environment_attempt import EnvironmentDiscoveryError
from coordinare.services.environment_obligations import (
    preserve_execution_obligations,
    retirable_check_ids,
)
from tests.unit.env_manifest_fixture import reviewed_metadata, verification_output

WIRING = {'id': 'c00-skills-wiring', 'argv': ['bash', '-c', 'cp repo.env.example repo.env && CI=1 check-wiring']}
RUBY = {'id': 'env-check-ruby', 'argv': ['bash', '-c', "ruby -e 'puts :native-modules-ok'"]}
NODE = {'id': 'env-check-node', 'argv': ['bash', '-c', 'node --version']}


def _manifest(checks: list[dict[str, Any]]) -> EnvironmentManifest:
    return EnvironmentManifest.model_validate(reviewed_metadata(checks=checks)['environment_manifest'])


def _entry(manifest: EnvironmentManifest, statuses: dict[str, str]) -> dict[str, Any]:
    report = json.loads(verification_output(manifest.model_dump()))
    for result in report['results']:
        status = statuses[result['id']]
        result.update(status=status, exit_code={'pass': 0, 'fail': 1}[status], duration_seconds=1)
    return {'manifest_digest': manifest.digest(), 'manifest': manifest.model_dump(mode='json'), 'report': report}


def _generations(*, wiring_retired: bool = True) -> tuple[EnvironmentManifest, list[dict[str, Any]]]:
    """Generation 0 fails both; generation 1 retires both in place beside -r1 checks, and its retired wiring passes."""
    first = _manifest([WIRING, RUBY, NODE])
    second = _manifest([{**WIRING, 'required': not wiring_retired},
                        {'id': 'c00-skills-wiring-r1', 'argv': ['bash', '-c', 'test -x gh; check-wiring']},
                        {**RUBY, 'required': False},
                        {'id': 'env-check-ruby-r1', 'argv': ['bash', '-c', "ruby -e 'puts 1'"]}, NODE])
    history = [_entry(first, {'c00-skills-wiring': 'fail', 'env-check-ruby': 'fail', 'env-check-node': 'pass'}),
               _entry(second, {'c00-skills-wiring': 'pass', 'c00-skills-wiring-r1': 'pass', 'env-check-ruby': 'fail',
                               'env-check-ruby-r1': 'fail', 'env-check-node': 'pass'})]
    return second, history


def test_a_retired_record_that_passes_keeps_its_reviewed_retirement() -> None:
    second, history = _generations()
    retirable = retirable_check_ids(history, source_commit=second.source_commit)
    assert {'c00-skills-wiring', 'env-check-ruby', 'env-check-ruby-r1'} <= retirable
    preserve_execution_obligations(second, history)  # admitted for the next repair


def test_a_check_that_passed_while_required_is_still_fixed() -> None:
    """env-check-node passed while required in both generations; a candidate changing it is still refused."""
    second, history = _generations()
    data = second.model_dump(mode='json')
    data['checks'] = [{**check, 'argv': ['bash', '-c', 'node -v || true']} if check['id'] == 'env-check-node'
                      else check for check in data['checks']]
    with pytest.raises(EnvironmentDiscoveryError) as refused:
        preserve_execution_obligations(EnvironmentManifest.model_validate(data), history)
    assert refused.value.code == 'execution_command_changed' and 'env-check-node' in str(refused.value)


def test_a_required_pass_still_makes_a_once_failed_check_unretirable() -> None:
    """Had generation 1 kept the wiring check required and seen it pass, it would be fixed as before."""
    second, history = _generations(wiring_retired=False)
    assert 'c00-skills-wiring' not in retirable_check_ids(history, source_commit=second.source_commit)
