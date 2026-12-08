"""Dettmore resume-012t: every second repair generation refused the reviewed manifest it repaired.

Generation 0 ran c00-ci-entrypoint and it failed. The generation 1 repair retired it and mapped its criterion to a new
check, c00-ci-entrypoint-r1, which review accepted and which then ran and passed. The generation 2 delta kept both
records exactly so, and admission said the criterion "needs a new required check in place of c00-ci-entrypoint".

The retirement rule asks for a replacement that did not serve the criterion when the retired check executed. It read
"when it executed" as every executed manifest, generation 1 included, where c00-ci-entrypoint-r1 served the criterion
as the replacement and the retired check served nothing. So no candidate could keep generation 1's retirements without
inventing yet another check for each, and the delta's author minted -r2 copies of four passing checks. The delta spent
its sixteen corrections and fell back to the full repair, which rewrote the manifest.

A replacement is now judged only against the executions in which the retired check itself served that criterion or
requirement. One that served beside it then still does not count. All ids below are synthetic.
"""
from __future__ import annotations

import json
from typing import Any

import pytest
from coordinare_service_inference.environment.models import EnvironmentManifest

from coordinare.services.environment_attempt import EnvironmentDiscoveryError
from coordinare.services.environment_obligations import (
    executed_manifests,
    fixed_commands,
    retirable_check_ids,
    validate_retirements,
)
from tests.unit.env_manifest_fixture import verification_output
from tests.unit.test_353_execution_obligations import contract

CRITERION = 'S1df4fa8e81d22a18'
REPLACEMENT = {'id': 'suite-r1', 'argv': ['quality-runner', 'suite', '--offline']}
# A check generation 1 added that failed there, as c01-rubycritic-r1 did: what the generation 2 repair is for.
DOCS = {'id': 'docs', 'argv': ['docs-runner', '--offline']}


def _generation(base: EnvironmentManifest, mapped: list[str], *, retire: bool,
                extra: tuple[dict[str, Any], ...] = ()) -> EnvironmentManifest:
    data = base.model_dump(mode='json')
    if retire:
        data['checks'][0]['required'] = False
        data['checks'].append({**data['checks'][0], **REPLACEMENT, 'required': True})
    data['checks'].extend({**data['checks'][1], **record} for record in extra)
    data['criterion_checks'] = {CRITERION: mapped}
    return EnvironmentManifest.model_validate(data)


def _entry(manifest: EnvironmentManifest, statuses: dict[str, str]) -> dict[str, Any]:
    report = json.loads(verification_output(manifest.model_dump()))
    for result in report['results']:
        status = statuses.get(result['id'], 'not_run')
        result.update(status=status, exit_code={'pass': 0, 'fail': 1}.get(status),
                      duration_seconds=0 if status == 'not_run' else 1)
    return {'manifest_digest': manifest.digest(), 'manifest': manifest.model_dump(mode='json'), 'report': report}


def _run() -> dict[str, Any]:
    """Generation 0 (suite fails beside assets), generation 1 (suite retired, suite-r1 passes in its place, docs
    fails)."""
    base = contract()
    gen0 = _generation(base, ['suite', 'assets'], retire=False)
    gen1 = _generation(base, ['assets', 'suite-r1', 'docs'], retire=True, extra=(DOCS,))
    history = [_entry(gen0, {'suite': 'fail', 'assets': 'pass'}),
               _entry(gen1, {'suite': 'fail', 'assets': 'pass', 'suite-r1': 'pass', 'docs': 'fail'})]
    executed = executed_manifests(history, source_commit=base.source_commit)
    return {'gen0': gen0, 'gen1': gen1, 'executed': executed,
            'retirable': retirable_check_ids(history, source_commit=base.source_commit)}


def _validate(candidate: EnvironmentManifest, run: dict[str, Any]) -> frozenset[str]:
    """As the generation 2 repair's candidate validator calls it: the failed manifest, then every executed one."""
    executed = run['executed']
    return validate_retirements(candidate, [run['gen1'], *executed], run['retirable'], fixed_commands(executed),
                                executed)


def test_the_reviewed_generation_keeps_its_executed_replacement() -> None:
    run = _run()
    assert run['retirable'] == {'suite', 'docs'}
    assert len(run['executed']) == 2
    assert _validate(run['gen1'], run) == {'suite'}


def test_a_later_candidate_that_keeps_the_retirement_beside_a_new_check_is_admitted() -> None:
    run = _run()
    extra = (DOCS, {'id': 'lint', 'argv': ['lint-runner', '--offline']})
    candidate = _generation(contract(), ['assets', 'suite-r1', 'docs', 'lint'], retire=True, extra=extra)
    assert _validate(candidate, run) == {'suite'}


def test_a_check_that_served_beside_the_retired_one_when_it_ran_is_still_no_replacement() -> None:
    run = _run()
    # assets served the criterion beside suite in generation 0: leaving only it is still refused.
    leftover = _generation(contract(), ['assets'], retire=True, extra=(DOCS,))
    with pytest.raises(EnvironmentDiscoveryError, match=f'criterion {CRITERION} needs a new required check in place '
                                                        'of suite'):
        _validate(leftover, run)
