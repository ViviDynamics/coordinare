"""Dettmore resume-012c: three corrections about failed checks disagreed with the merge or left out the retirement.

- The global author rewrote a failed check into its existing replacement's exact command. The merge's retire_rewrites
  retires such a check in place and keeps the replacement, but the global author's own phase refused the pair as
  duplicate_command_content first. Its global_obligation_removed correction then said only to revise in place, never
  that the removed check may be retired. Three corrections later the merge minted a second replacement.
- A check group's duplicate pair correction said "keep one of the two", and the author dropped the executed one.
- The coverage correction told the author to map a failed check back, never that it may be retired instead.

All ids below are synthetic.
"""
from __future__ import annotations

import copy
from types import SimpleNamespace
from typing import Any, cast

import pytest
from coordinare_service_inference import environment as env
from pydantic import ValidationError

from coordinare.services import environment_discovery as discovery_module
from coordinare.services.environment_admission import (
    DUPLICATE_KEEP_GUIDANCE,
    GRAPH_GUIDANCE,
    _validation_feedback,
)
from coordinare.services.environment_attempt import EnvironmentDiscoveryError
from coordinare.services.environment_obligations import (
    _preserve_criterion_checks,
    fixed_command_ids,
)
from coordinare.services.environment_shard_construction import CheckGroup, validate_group
from tests.unit.test_351_environment_discovery import candidate
from tests.unit.test_353_sharded_executable import SUMMARY, global_part, make_criterion, scope_of

RAN = ['zog', 'check', '--strict']
REWRITE = ['zog', 'check', '--strict', '--offline']


def _ran(identifier: str) -> dict[str, Any]:
    return {'id': identifier, 'argv': RAN, 'cwd': '{repo}', 'env': {}, 'depends_on': [], 'required': True,
            'scope': [], 'timeout_seconds': 600}


def _validator(*, retirable: frozenset[str], required: set[str]) -> Any:
    """The attempt's candidate validator as the global author's own phase reads it: one executed manifest whose
    ``env-check-tool`` ran (and failed, when it is ``retirable``)."""
    executed = env.EnvironmentManifest.model_validate({
        **candidate(), 'checks': [_ran('env-check-tool')],
        'requirements': [{'id': 'tool', 'description': 'zog', 'source': candidate()['requirements'][0]['source'],
                          'checks': ['env-check-tool'], 'required': True}]})
    merge = discovery_module._CandidateValidator.__new__(discovery_module._CandidateValidator)
    merge.discovery = SimpleNamespace(finding_responses=[])  # type: ignore[assignment]
    merge.construction = SimpleNamespace(budget=SimpleNamespace(scope_contract=scope_of([make_criterion(1)])),  # type: ignore[assignment]
                                         capabilities=SimpleNamespace(runtime=None, platform='linux/aarch64'))
    merge.required_ids = {'requirements': set(), 'checks': required, 'install': set(), 'services': set()}
    merge.budget = SimpleNamespace(finding_ledger=None, executed_manifests=[executed], retirable_checks=retirable,  # type: ignore[assignment]
                                   repair_delta=False, validation_codes=[], retired_in_place={})
    merge.obligation_ledger = discovery_module._ObligationLedger()
    merge.obligation_ledger.fixed = fixed_command_ids([executed])
    return merge


def _rewritten_into_its_replacement() -> dict[str, Any]:
    return global_part(checks=[{**_ran('env-check-tool'), 'argv': REWRITE},
                               {**_ran('env-check-tool-r1'), 'argv': REWRITE}])


# Fix 1: the global author's own phase judges the part as the merge's conversion leaves it.

def test_the_global_phase_accepts_a_failed_check_rewritten_into_its_replacement_as_the_merge_does() -> None:
    merge = _validator(retirable=frozenset({'env-check-tool'}), required={'env-check-tool', 'env-check-tool-r1'})
    part = _rewritten_into_its_replacement()
    written = copy.deepcopy(part)

    assert discovery_module._global_rules(merge)(part) is part
    # Kept as written, so the merge converts it with every group's mappings; and nothing is recorded yet.
    assert part == written
    assert merge.budget.retired_in_place == {} and merge.budget.validation_codes == []

    # The merge's conversion of the same part: the failed check retired as it ran, the existing replacement kept, and
    # no second replacement minted.
    converted = merge.rewrites_retired(copy.deepcopy(part))
    merged = copy.deepcopy(part)
    merge.retire_rewrites(merged)
    assert merged == converted
    checks = {check['id']: check for check in merged['checks']}
    assert sorted(checks) == ['env-check-tool', 'env-check-tool-r1']
    assert checks['env-check-tool']['argv'] == RAN and checks['env-check-tool']['required'] is False
    assert checks['env-check-tool-r1']['argv'] == REWRITE and checks['env-check-tool-r1']['required'] is True
    assert merge.budget.retired_in_place == {'env-check-tool': 'env-check-tool-r1'}


def test_a_check_that_may_not_be_retired_is_still_refused_as_a_duplicate() -> None:
    merge = _validator(retirable=frozenset(), required={'env-check-tool', 'env-check-tool-r1'})
    with pytest.raises(ValidationError) as caught:
        discovery_module._global_rules(merge)(_rewritten_into_its_replacement())
    [error] = _validation_feedback(caught.value)
    assert error['code'] == 'duplicate_command_content'
    assert error['pairs'] == [['env-check-tool', 'env-check-tool-r1']]


def test_a_malformed_global_reply_is_reported_not_crashed_on() -> None:
    merge = _validator(retirable=frozenset({'env-check-tool'}), required={'env-check-tool'})
    part = global_part(checks=[{**_ran('env-check-tool'), 'argv': REWRITE}, {'id': ['not', 'an', 'id'], 'argv': RAN}],
                       requirements=[{'id': 'tool', 'checks': [{'nested': True}]}])
    with pytest.raises(ValidationError):
        discovery_module._global_rules(merge)(part)


def test_a_removed_failed_check_is_told_it_may_be_retired() -> None:
    merge = _validator(retirable=frozenset({'env-check-tool'}), required={'env-check-tool', 'env-check-other'})
    with pytest.raises(ValidationError) as caught:
        discovery_module._global_rules(merge)(global_part(checks=[{**_ran('env-check-tool-r1'), 'argv': REWRITE}]))
    [error] = _validation_feedback(caught.value)
    assert error['code'] == 'global_obligation_removed'
    assert error['unavailable'] == ['env-check-other', 'env-check-tool']
    assert error['guidance'].startswith(GRAPH_GUIDANCE['global_obligation_removed'])
    # Only the check that may be retired is offered the retirement, in the lock's own wording.
    assert ('env-check-tool failed in an execution and never passed, so retire each instead of removing it: keep it '
            'in checks exactly as it ran with required false') in error['guidance']
    assert 'env-check-tool-r1' in error['guidance'] and 'env-check-other failed' not in error['guidance']


def test_a_removed_check_that_may_not_be_retired_keeps_the_plain_correction() -> None:
    merge = _validator(retirable=frozenset(), required={'env-check-tool'})
    validate = discovery_module._global_rules(merge)
    proposal = global_part(checks=[{**_ran('env-check-tool-r1'), 'argv': REWRITE}])
    with pytest.raises(ValidationError) as caught:
        validate(copy.deepcopy(proposal))
    [error] = _validation_feedback(caught.value)
    assert error['guidance'] == GRAPH_GUIDANCE['global_obligation_removed']
    with pytest.raises(ValidationError):
        discovery_module._revalidate_global(validate, proposal)


def test_global_fallback_keeps_already_retired_checks_outside_required_ids() -> None:
    # The last reviewed candidate retired the original check. The fallback sees only
    # its replacement in required_ids, but the executed record must remain declared.
    merge = _validator(retirable=frozenset({'env-check-tool', 'c00-peer'}), required={'env-check-tool-r1'})
    merge.obligation_ledger.fixed |= frozenset({'c00-peer'})
    validate = discovery_module._global_rules(merge)
    proposal = global_part(checks=[{**_ran('env-check-tool-r1'), 'argv': REWRITE}])
    with pytest.raises(ValidationError) as caught:
        validate(copy.deepcopy(proposal))
    [error] = _validation_feedback(caught.value)
    assert error['code'] == 'global_obligation_removed'
    assert error['unavailable'] == ['env-check-tool']
    assert 'required false' in error['guidance']
    assert discovery_module._revalidate_global(validate, copy.deepcopy(proposal)) is None
    proposal['checks'].append({**_ran('env-check-tool'), 'required': False})
    assert discovery_module._revalidate_global(validate, copy.deepcopy(proposal)) == proposal
    assert merge.required_ids['checks'] == {'env-check-tool-r1'}


def test_the_lock_and_the_global_phase_share_one_retirement_wording() -> None:
    merge = _validator(retirable=frozenset({'env-check-tool'}), required=set())
    assert merge.may_retire == frozenset({'env-check-tool'})
    assert merge._retire_instead({'env-check-tool'}).startswith(
        '. env-check-tool failed in an execution and never passed, so retire each instead of removing it: ')
    assert merge._retire_instead({'env-check-unknown'}) == ''


# Fix 2: a duplicate pair with one fixed check names it as the one to keep.

def _group_reply(*checks: dict[str, Any]) -> dict[str, Any]:
    return {'shard_checks': {'checks': list(checks), 'criterion_checks': {make_criterion(1).id: ['c00-copy']}}}


def _group_feedback(fixed: dict[str, Any]) -> dict[str, Any]:
    group = CheckGroup('c00-', (make_criterion(1),))
    with pytest.raises(ValidationError) as caught:
        validate_group(_group_reply({'id': 'c00-ran', 'argv': RAN}, {'id': 'c00-copy', 'argv': RAN}),
                       group=group, summary=SUMMARY, frozen=fixed)
    [error] = _validation_feedback(caught.value)
    assert error['code'] == 'duplicate_command_content' and error['pairs'] == [['c00-ran', 'c00-copy']]
    return error


def test_a_groups_duplicate_pair_names_its_fixed_check_as_the_one_to_keep() -> None:
    error = _group_feedback({'c00-ran': _ran('c00-ran')})
    assert error['keep'] == ['c00-ran']
    assert error['guidance'] == f"{GRAPH_GUIDANCE['duplicate_command_content']} {DUPLICATE_KEEP_GUIDANCE}"


@pytest.mark.parametrize('fixed', [{}, {'c00-ran': {}, 'c00-copy': {}}])
def test_a_pair_with_no_single_fixed_check_keeps_the_plain_correction(fixed: dict[str, Any]) -> None:
    error = _group_feedback(fixed)
    assert 'keep' not in error and error['guidance'] == GRAPH_GUIDANCE['duplicate_command_content']


def test_a_merge_duplicate_pair_names_its_fixed_check_as_the_one_to_keep() -> None:
    errors = [{'location': [], 'code': 'duplicate_command_content', 'guidance': 'Keep one of the two.',
               'pairs': [['c00-copy', 'c00-ran'], ['c01-a', 'c01-b']]},
              {'location': [], 'code': 'obligation_removed', 'guidance': 'c00-ran'}]
    discovery_module._name_kept(errors, frozenset({'c00-ran'}))
    assert errors[0]['keep'] == ['c00-ran']
    assert errors[0]['guidance'] == f'Keep one of the two. {DUPLICATE_KEEP_GUIDANCE}'
    assert 'keep' not in errors[1]


# Fix 3: the coverage correction offers the retirement of a failed check alongside mapping it back.

def _lost_coverage(retirable: frozenset[str]) -> str:
    previous = SimpleNamespace(criterion_checks={'S0000000000000001': ['c00-ran', 'c00-kept'],
                                                 'S0000000000000002': ['c00-other']})
    current = SimpleNamespace(criterion_checks={'S0000000000000001': ['c00-kept'], 'S0000000000000002': []})
    with pytest.raises(EnvironmentDiscoveryError) as caught:
        _preserve_criterion_checks(cast('Any', current), cast('Any', previous), set(), retirable=retirable)
    assert caught.value.code == 'obligation_removed'
    return str(caught.value)


def test_a_coverage_correction_names_both_options_for_a_retirable_check() -> None:
    message = _lost_coverage(frozenset({'c00-ran'}))
    assert message.startswith('required source criterion coverage removed during repair: criterion_checks for '
                              'S0000000000000001 must still include c00-ran; S0000000000000002 must still include '
                              'c00-other. ')
    assert ('c00-ran failed in an execution and never passed, so instead of mapping it back, each may be retired: '
            'keep it in checks exactly as it ran with required false, and add a new required check under a new id '
            '(such as c00-ran-r1)') in message
    assert 'c00-other failed' not in message


def test_a_coverage_correction_for_a_check_that_may_not_be_retired_is_unchanged() -> None:
    assert _lost_coverage(frozenset()) == ('required source criterion coverage removed during repair: criterion_checks '
                                           'for S0000000000000001 must still include c00-ran; S0000000000000002 must '
                                           'still include c00-other')
