"""Dettmore resume-012d: a revision that retired a failed check beside its already mapped replacement could never merge.

In the first round of the full repair the c00 author retired a failed executed check and mapped its criteria to a new
check. A correction about another check led it to drop the failed one, and the next corrections told it only to keep
that check as fixed_checks gave it (required) and to keep its criteria mapping it. It put the check back required,
beside the replacement, and the reviewed candidate held both. The review asked for a revision, and the c00 author
retired the failed check again, leaving the replacement mapped. Admission compared the replacement with every earlier
manifest, the reviewed candidate included, so it read the replacement as a check that was already there and said
each criterion "needs a new required check". A copy of the replacement under another id was refused as a duplicate,
and the merge held on its last round, though retiring and replacing in one candidate was admitted all along.

A replacement is now any required check that did not serve the criterion or requirement when the retired check
executed. One that served it then still does not count. The two group corrections that left the retirement out now
offer it. All ids below are synthetic.
"""
from __future__ import annotations

from types import SimpleNamespace
from typing import Any, cast

import pytest
from coordinare_service_inference.environment.findings import FindingLedger
from coordinare_service_inference.environment.models import EnvironmentManifest

from coordinare.services.environment_attempt import EnvironmentDiscoveryError
from coordinare.services.environment_obligations import (
    executed_manifests,
    fixed_command_ids,
    fixed_commands,
    retirable_check_ids,
    validate_retirements,
)
from coordinare.services.environment_repair import _validate_established_candidate
from coordinare.services.environment_scope import _ResponseReferenceError
from coordinare.services.environment_shard_construction import (
    CheckGroup,
    Inheritance,
    validate_group,
)
from tests.unit.test_353_execution_obligations import contract, history

CRITERION = 'S1df4fa8e81d22a18'
REPLACEMENT = {'id': 'suite-r1', 'argv': ['quality-runner', 'suite', '--offline']}


def _manifest(base: EnvironmentManifest, *, suite_required: bool, mapped: list[str],
              replacement: bool = True) -> EnvironmentManifest:
    data = base.model_dump(mode='json')
    data['checks'][0]['required'] = suite_required
    if replacement:
        data['checks'].append({**data['checks'][0], **REPLACEMENT, 'required': True})
    data['criterion_checks'] = {CRITERION: mapped}
    return EnvironmentManifest.model_validate(data)


def _run() -> dict[str, Any]:
    """The failed generation (suite failed, assets passed), the reviewed candidate that kept suite required beside
    its replacement, and the revision that retires suite and leaves the replacement mapped."""
    failed = contract()
    ran = history(failed, ran=('suite', 'assets'))
    return {
        'failed': failed, 'history': ran,
        'executed': executed_manifests(ran, source_commit=failed.source_commit),
        'retirable': retirable_check_ids(ran, source_commit=failed.source_commit),
        'reviewed': _manifest(failed, suite_required=True, mapped=['suite', 'assets', 'suite-r1']),
        'revision': _manifest(failed, suite_required=False, mapped=['assets', 'suite-r1']),
    }


def test_a_replacement_an_earlier_candidate_mapped_beside_the_retired_check_serves_its_criterion() -> None:
    run = _run()
    assert run['retirable'] == {'suite'}
    executed = run['executed']
    retired = validate_retirements(run['revision'], [run['failed'], run['reviewed'], *executed], run['retirable'],
                                   fixed_commands(executed), executed)
    assert retired == {'suite'}


def test_without_the_executed_manifests_the_reviewed_candidate_still_decides() -> None:
    """The refusal Dettmore resume-012d held on, which a caller that passes no executed manifests keeps."""
    run = _run()
    with pytest.raises(EnvironmentDiscoveryError) as caught:
        validate_retirements(run['revision'], [run['failed'], run['reviewed'], *run['executed']], run['retirable'],
                             fixed_commands(run['executed']))
    assert caught.value.code == 'obligation_removed'
    assert f'criterion {CRITERION} needs a new required check in place of suite' in str(caught.value)


def test_a_check_that_served_the_criterion_when_the_retired_check_ran_is_still_no_replacement() -> None:
    run = _run()
    # assets was mapped beside suite when suite executed: leaving only it is still refused.
    leftover = _manifest(run['failed'], suite_required=False, mapped=['assets'], replacement=False)
    with pytest.raises(EnvironmentDiscoveryError, match=f'criterion {CRITERION} needs a new required check in place '
                                                        'of suite'):
        validate_retirements(leftover, [run['failed'], run['reviewed'], *run['executed']], run['retirable'],
                             fixed_commands(run['executed']), run['executed'])


def test_the_journal_admits_the_revision_against_its_reviewed_candidate() -> None:
    """The attempt journal judges an established candidate the same way when it is saved."""
    run = _run()
    journal = SimpleNamespace(coverage_manifest=run['reviewed'], rejected=run['history'],
                              source_commit=run['failed'].source_commit)
    _validate_established_candidate(cast('Any', journal), run['revision'])
    leftover = _manifest(run['failed'], suite_required=False, mapped=['assets'], replacement=False)
    with pytest.raises(EnvironmentDiscoveryError, match='needs a new required check in place of suite'):
        _validate_established_candidate(cast('Any', journal), leftover)


def _validator(run: dict[str, Any]) -> Any:
    """The attempt's candidate validator after the reviewed candidate was admitted, as far as _validated reads it."""
    from coordinare.services import environment_discovery as discovery_module

    validator = discovery_module._CandidateValidator.__new__(discovery_module._CandidateValidator)
    validator.prior_manifests = [run['failed'], run['reviewed']]
    validator.budget = SimpleNamespace(  # type: ignore[assignment]
        executed_manifests=run['executed'], retirable_checks=run['retirable'], repair_delta=False, repair_triage=None,
        repeated_failures=None, finding_ledger=FindingLedger(source_commit=run['failed'].source_commit))
    validator.obligation_ledger = discovery_module._ObligationLedger(fixed=fixed_command_ids(run['executed']),
                                                                     retirable=run['retirable'])
    validator.discovery = SimpleNamespace(inputs=dict(run['failed'].inputs), finding_responses=[],  # type: ignore[assignment]
                                          source_files={})
    return validator


@pytest.mark.parametrize('outcome', ['revision', 'leftover'])
def test_the_candidate_validator_admits_the_revision_and_still_refuses_no_replacement(outcome: str) -> None:
    run = _run()
    candidate = run['revision'] if outcome == 'revision' else _manifest(
        run['failed'], suite_required=False, mapped=['assets'], replacement=False)
    validator = _validator(run)
    validator.construction = SimpleNamespace(admit=lambda data, inputs: candidate,
                                             capabilities=SimpleNamespace(runtime=None, platform='linux/aarch64'))
    if outcome == 'revision':
        assert validator._validated({}) is candidate
        return
    with pytest.raises(EnvironmentDiscoveryError, match='needs a new required check in place of suite'):
        validator._validated({})


# The group corrections that left the retirement out.

def _group_errors(checks: list[dict[str, Any]], *, retirable: frozenset[str]) -> dict[str, dict[str, Any]]:
    group = cast('CheckGroup', SimpleNamespace(prefix='c00-', ids={CRITERION}))
    inherited = Inheritance(own=frozenset({'c00-run', 'c00-other'}), required=frozenset({'c00-run', 'c00-other'}),
                            mapped={CRITERION: frozenset({'c00-run', 'c00-other'})}, retirable=retirable)
    reply = {'shard_checks': {'checks': checks, 'criterion_checks': {CRITERION: ['c00-run-r1']}}}
    with pytest.raises(_ResponseReferenceError) as caught:
        validate_group(reply, group=group, summary={'checks': [], 'readiness_ids': []}, inherited=inherited,
                       frozen=frozenset({'c00-run'}))
    return {error['code']: error for error in caught.value.errors}


def test_a_dropped_failed_check_is_told_it_may_be_retired_in_both_group_corrections() -> None:
    errors = _group_errors([{'id': 'c00-run-r1', 'argv': ['zog', 'run', '--fixed']}], retirable=frozenset({'c00-run'}))
    missing, unmapped = errors['inherited_check_missing'], errors['inherited_mapping_missing']
    assert missing['missing'] == ['c00-other', 'c00-run']
    assert ('c00-run failed in an execution and never passed, so retire each instead of removing it: keep it in '
            'checks exactly as it ran with required false') in missing['guidance']
    assert unmapped['missing'] == {CRITERION: ['c00-other', 'c00-run']}
    assert ('c00-run failed in an execution and never passed, so instead of mapping it back, each may be retired: '
            ) in unmapped['guidance']
    # Only the check that may be retired is offered it.
    assert 'c00-other failed' not in missing['guidance'] + unmapped['guidance']


def test_a_dropped_check_that_may_not_be_retired_keeps_the_plain_corrections() -> None:
    errors = _group_errors([{'id': 'c00-run-r1', 'argv': ['zog', 'run', '--fixed']}], retirable=frozenset())
    assert errors['inherited_check_missing']['guidance'].endswith('never drop it.')
    assert errors['inherited_mapping_missing']['guidance'].endswith('never remove one.')
