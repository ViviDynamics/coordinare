"""A divided repair's merge hold names the records it is about.

Dettmore resume-012c and resume-012d held on executable_merge_invalid with error_detail obligation_removed and nothing
else: the merge kept the refusal's prose for its authors, so which required records were removed took a transcript
rebuild each time. Every refusal that reaches merge_detail now carries its record or criterion ids in a structured
field, and the hold's detail names them, bounded and id-shaped only. What authors are told is unchanged.
"""
from __future__ import annotations

import json

import pytest
from pydantic import ValidationError
from pydantic_core import PydanticCustomError

from coordinare.services import environment_discovery as discovery_module
from coordinare.services.environment_admission import _validation_feedback
from coordinare.services.environment_attempt import EnvironmentDiscoveryError
from coordinare.services.environment_obligations import preserve_obligations, validate_retirements
from coordinare.services.environment_scope import _ResponseReferenceError
from tests.unit.test_353_repair_triage import build, cmd
from tests.unit.test_353_sharded_executable import merge_with


def _merge_hold_detail(caught: pytest.ExceptionInfo[EnvironmentDiscoveryError]) -> str:
    assert caught.value.code == 'executable_merge_invalid'
    assert caught.value.detail is not None
    return caught.value.detail


@pytest.mark.asyncio
async def test_a_merge_held_on_a_removed_obligation_names_the_removed_record(monkeypatch):
    previous = build(checks=[cmd('c00-demo-runtime', ['demo', 'runner']), cmd('check-lint', ['lint'])])
    candidate = build(checks=[cmd('check-lint', ['lint'])])

    def validate(_data):
        preserve_obligations(candidate, previous)

    with pytest.raises(EnvironmentDiscoveryError) as caught:
        await merge_with(monkeypatch, validate)
    assert _merge_hold_detail(caught) == 'obligation_removed {"ids":["c00-demo-runtime"]}'


@pytest.mark.asyncio
async def test_the_authors_merge_errors_are_unchanged_by_the_ids(monkeypatch):
    previous = build(checks=[cmd('c00-demo-runtime', ['demo', 'runner']), cmd('check-lint', ['lint'])])
    candidate = build(checks=[cmd('check-lint', ['lint'])])
    calls: list[int] = []

    def validate(data):
        calls.append(1)
        if len(calls) == 1:
            preserve_obligations(candidate, previous)
        return data

    _merged, build_, _phases, _messages = await merge_with(monkeypatch, validate)
    sent = build_.briefs[1]['c00-']['merge_errors']
    assert sent == [{'location': [], 'code': 'obligation_removed',
                     'guidance': 'required obligation removed during repair: restore required checks entry c00-demo-runtime'}]


@pytest.mark.asyncio
async def test_a_merge_held_on_removed_global_records_names_them(monkeypatch):
    error = PydanticCustomError('global_obligation_removed', 'required records removed',
                                {'unavailable': ['check-lint', 'install-gems'], 'retirable': []})

    def validate(_data):
        raise ValidationError.from_exception_data('EnvironmentManifestProposal', [{'type': error, 'loc': (), 'input': None}])

    with pytest.raises(EnvironmentDiscoveryError) as caught:
        await merge_with(monkeypatch, validate)
    assert _merge_hold_detail(caught) == 'global_obligation_removed {"unavailable":["check-lint","install-gems"]}'


def test_a_group_refusal_names_its_criterion_and_missing_checks():
    refusal = _ResponseReferenceError([
        {'code': 'criterion_mapping_invalid', 'location': ['shard_checks', 'criterion_checks', 'S7'],
         'guidance': 'Map each criterion to one or more required, unscoped checks that exist.'},
        {'code': 'inherited_check_missing', 'location': ['shard_checks', 'checks'], 'missing': ['c00-replay'],
         'guidance': 'Keep every keep_check_ids check.'}])
    # As the merge loop records a refusal for its authors: the code and the refusal's own prose.
    errors = [{'location': [], 'code': refusal.code, 'guidance': str(refusal)}]

    assert discovery_module.merge_detail(errors, refusal) == (
        'criterion_mapping_invalid {"criterion":"S7"}; inherited_check_missing {"missing":["c00-replay"]}')


def test_a_mapping_error_names_its_unusable_checks_beside_the_criterion():
    error = {'code': 'criterion_mapping_invalid', 'location': ['shard_checks', 'criterion_checks', 'S2'],
             'unusable': ['c01-retired'], 'guidance': 'model-facing prose'}

    assert discovery_module.merge_detail([error]) == (
        'criterion_mapping_invalid {"criterion":"S2","unusable":["c01-retired"]}')


def test_a_duplicate_pair_is_named_and_kept_checks_with_it():
    error = {'code': 'duplicate_command_content', 'pairs': [['check-a', 'c00-a']], 'keep': ['c00-a'],
             'guidance': 'model-facing prose'}

    assert discovery_module.merge_detail([error]) == (
        'duplicate_command_content {"keep":["c00-a"],"pairs":[["check-a","c00-a"]]}')


def test_the_obligation_ledger_names_what_a_correction_dropped():
    ledger = discovery_module._ObligationLedger()
    ledger.record({'install': [cmd('install-gems', ['bundle', 'install'])],
                   'checks': [cmd('check-lint', ['lint'])],
                   'requirements': [{'id': 'req-ruby', 'description': 'ruby', 'source': 'Gemfile',
                                     'checks': ['check-lint']}]})
    with pytest.raises(EnvironmentDiscoveryError) as caught:
        ledger.record({'install': [], 'checks': [cmd('check-lint', ['lint'])],
                       'requirements': [{'id': 'req-ruby', 'description': 'ruby', 'source': 'Gemfile', 'checks': []}]})

    assert caught.value.code == 'obligation_removed'
    assert caught.value.ids == ('install-gems',)
    assert discovery_module.merge_detail([{'code': 'obligation_removed'}], caught.value) == (
        'obligation_removed {"ids":["install-gems"]}')


def test_a_refused_retirement_names_the_check_and_the_criterion_it_left():
    previous = build(checks=[cmd('c00-old', ['old']), cmd('check-lint', ['lint'])], criterion_checks={'S1': ['c00-old']})
    candidate = build(checks=[cmd('c00-old', ['old'], required=False), cmd('check-lint', ['lint'])],
                      criterion_checks={'S1': ['c00-old']})

    with pytest.raises(EnvironmentDiscoveryError) as caught:
        validate_retirements(candidate, [previous], {'c00-old'}, {})
    assert caught.value.code == 'obligation_removed'
    assert caught.value.ids == ('c00-old', 'S1')


def test_a_held_detail_drops_values_that_are_not_ids_and_bounds_each_list():
    error = {'code': 'global_obligation_removed', 'unavailable': [f'check-{index:02d}' for index in range(40)]}
    shaped = json.loads(discovery_module.merge_detail([error]).removeprefix('global_obligation_removed '))
    assert shaped == {'unavailable': [f'check-{index:02d}' for index in range(16)]}

    refusal = EnvironmentDiscoveryError('required obligation removed during repair', code='obligation_removed',
                                        ids=['check-kept', 'rm -rf /', 'check-kept'])
    assert discovery_module.merge_detail([{'code': 'obligation_removed'}], refusal) == (
        'obligation_removed {"ids":["check-kept"]}')


def test_the_validation_feedback_path_keeps_the_global_records_in_a_structured_field():
    error = PydanticCustomError('global_obligation_removed', 'required records removed',
                                {'unavailable': ['check-lint'], 'retirable': ['check-lint']})
    feedback = _validation_feedback(ValidationError.from_exception_data(
        'EnvironmentManifestProposal', [{'type': error, 'loc': (), 'input': None}]))

    assert feedback[0]['unavailable'] == ['check-lint']
    assert discovery_module.merge_detail(feedback) == 'global_obligation_removed {"unavailable":["check-lint"]}'
