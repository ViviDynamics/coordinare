"""A check author that leaves out a check it was told to keep gets it back, rather than a correction.

Dettmore native-008: the c01 author revising its part after review dropped kept checks and their criterion mappings,
and its two corrections (inherited_check_missing, inherited_mapping_missing) ran out the attempt. Dropping a kept check
is never allowed, so the daemon restores what a compliant answer would have kept.
"""
from __future__ import annotations

import copy
import json
from types import SimpleNamespace
from typing import cast

import pytest

from coordinare.services.environment_scope import _ResponseReferenceError
from coordinare.services.environment_shard_construction import (
    CheckGroup,
    Inheritance,
    restore_kept,
    validate_group,
)

FIRST, SECOND = 'S0000000000000001', 'S0000000000000002'
GROUP = cast('CheckGroup', SimpleNamespace(prefix='c01', ids={FIRST, SECOND}))
SUMMARY = {'checks': [{'id': 'check-boot'}, {'id': 'check-old', 'required': False}], 'readiness_ids': []}
PREVIOUS = {'checks': [{'id': 'c01-qa-boot', 'argv': ['bin/qa', 'boot']},
                       {'id': 'c01-ran', 'argv': ['bin/qa', 'ran-as-edited']},
                       {'id': 'c01-extra', 'argv': ['true'], 'required': False}],
            'criterion_checks': {FIRST: ['c01-qa-boot', 'check-boot'], SECOND: ['c01-ran']}}
FIXED = {'c01-ran': {'id': 'c01-ran', 'argv': ['bin/qa', 'ran']}}
INHERITED = Inheritance(part=PREVIOUS, own=frozenset({'c01-qa-boot', 'c01-ran', 'c01-extra'}),
                        required=frozenset({'c01-qa-boot', 'c01-ran'}),
                        mapped={FIRST: frozenset({'c01-qa-boot', 'check-boot'}), SECOND: frozenset({'c01-ran'})})


def _dropped() -> dict:
    return {'shard_checks': {'checks': [{'id': 'c01-new', 'argv': ['bin/qa', 'new']}],
                             'criterion_checks': {FIRST: ['c01-new'], SECOND: ['c01-new']}}}


def test_native_008s_dropped_checks_and_mappings_come_back_and_the_part_is_admitted():
    reply = _dropped()
    with pytest.raises(_ResponseReferenceError) as refused:
        validate_group(copy.deepcopy(reply), group=GROUP, summary=SUMMARY, inherited=INHERITED, frozen=FIXED)
    assert {'inherited_check_missing', 'inherited_mapping_missing'} <= {e['code'] for e in refused.value.errors}

    assert restore_kept(reply, inherited=INHERITED, fixed=FIXED, retirable=(), summary=SUMMARY) == ['c01-qa-boot', 'c01-ran']
    checks = {check['id']: check for check in reply['shard_checks']['checks']}
    # The fixed check exactly as it ran, the other as previous_part had it; an unrequired check is not forced back.
    assert checks['c01-ran'] == FIXED['c01-ran'] and checks['c01-qa-boot'] == PREVIOUS['checks'][0]
    assert 'c01-extra' not in checks
    assert reply['shard_checks']['criterion_checks'] == {FIRST: ['c01-new', 'c01-qa-boot', 'check-boot'],
                                                        SECOND: ['c01-new', 'c01-ran']}
    validate_group(reply, group=GROUP, summary=SUMMARY, inherited=INHERITED, frozen=FIXED)


def test_a_retired_check_stays_retired_and_unmapped_and_an_unanswered_criterion_is_still_refused():
    inherited = Inheritance(part=PREVIOUS, own=INHERITED.own, required=INHERITED.required,
                            mapped={**INHERITED.mapped, FIRST: frozenset({'c01-qa-boot', 'check-old'})},
                            retirable=frozenset({'c01-qa-boot', 'check-old'}))
    reply = _dropped()
    reply['shard_checks']['checks'].append({'id': 'c01-qa-boot', 'argv': ['bin/qa', 'boot'], 'required': False})
    restore_kept(reply, inherited=inherited, fixed=FIXED, retirable=inherited.retirable, summary=SUMMARY)
    assert reply['shard_checks']['criterion_checks'][FIRST] == ['c01-new']
    assert {check['id']: check.get('required', True) for check in reply['shard_checks']['checks']}['c01-qa-boot'] is False
    validate_group(reply, group=GROUP, summary=SUMMARY, inherited=inherited, frozen=FIXED)

    # Leaving a whole criterion out is the author's to answer: nothing is invented for it.
    partial = _dropped()
    del partial['shard_checks']['criterion_checks'][SECOND]
    restore_kept(partial, inherited=INHERITED, fixed=FIXED, retirable=(), summary=SUMMARY)
    assert SECOND not in partial['shard_checks']['criterion_checks']
    with pytest.raises(_ResponseReferenceError) as refused:
        validate_group(partial, group=GROUP, summary=SUMMARY, inherited=INHERITED, frozen=FIXED)
    assert 'criterion_mapping_incomplete' in {e['code'] for e in refused.value.errors}


@pytest.mark.asyncio
async def test_the_check_author_returns_a_part_with_the_dropped_fixed_check_restored(monkeypatch):
    from coordinare.services import environment_shard_construction as construction_module
    from coordinare.services.environment_attempt import AttemptBudget
    from coordinare.services.environment_shard_construction import DividedConstruction
    from coordinare.services.environment_shard_scope import AgentContext
    from tests.unit.test_376_merge_hold_retired_fixed import (
        CRITERION,
        PASSED,
        REPLACEMENT,
        RETIRABLE,
        BindingInspection,
        _reviewed_part,
    )
    from tests.unit.test_376_merge_hold_retired_fixed import (
        FIXED as REVIEWED_FIXED,
    )
    from tests.unit.test_376_merge_hold_retired_fixed import (
        GROUP as REVIEWED_GROUP,
    )
    from tests.unit.test_376_merge_hold_retired_fixed import (
        SUMMARY as REVIEWED_SUMMARY,
    )

    async def agent(_context, _inspection, _messages, task):
        # The retired executed check left out entirely, as native-008's c01 author left its kept checks out.
        return task.validate({'shard_checks': {'checks': [PASSED, REPLACEMENT],
                                               'criterion_checks': {CRITERION.id: ['c00-lint', 'c00-demo-prepared']}}})

    monkeypatch.setattr(construction_module, 'SourceInspection', BindingInspection)
    monkeypatch.setattr(construction_module, 'run_agent', agent)
    budget = AttemptBudget(max_calls=1024, max_reads=8192, max_coverage_revisions=8)
    scope = SimpleNamespace(all_inputs={'src/001.md': 'b' * 64}, definition=SimpleNamespace(criteria=[CRITERION]))
    build = DividedConstruction(AgentContext(budget, None, None), [], None, scope, 4)
    build.fixed, build.retirable = dict(REVIEWED_FIXED), RETIRABLE
    build.previous = {'c00-': _reviewed_part()}
    part = await build.author(REVIEWED_GROUP, summary=REVIEWED_SUMMARY, probes=[])
    # Restored as fixed_checks shows it: as it ran, still retired.
    assert {check.id: check.required for check in part.checks} == {'c00-lint': True, 'c00-demo-prepared': True,
                                                                  'c00-demo': False}


@pytest.mark.asyncio
@pytest.mark.parametrize('explicit', [False, True], ids=['omitted', 'supplied'])
async def test_reviewed_mapping_follows_a_criterion_across_check_authors(monkeypatch, explicit):
    from coordinare.services import environment_shard_construction as construction
    from coordinare.services.environment_attempt import AttemptBudget
    from coordinare.services.environment_obligations import _preserve_criterion_checks
    from coordinare.services.environment_shard_scope import AgentContext
    from tests.unit.test_353_sharded_executable import (
        BindingInspection,
        global_part,
        group_reply,
        make_criterion,
    )

    # A new required criterion sorts ahead of the first 25. The last one moves to the second author.
    criteria = [make_criterion(i) for i in range(1, 27)]
    moved = criteria[24].id
    scope = SimpleNamespace(definition=SimpleNamespace(criteria=criteria), finding_ledger=None, all_inputs={})
    previous = {g.prefix: group_reply(g)['shard_checks'] for g in construction.check_groups(scope)}
    before = copy.deepcopy(previous)
    scope.definition.criteria = [make_criterion(0), *criteria]
    build = construction.DividedConstruction(AgentContext(AttemptBudget(max_calls=64), None, None), [], None,
                                             scope, 1, previous=previous, obligations=dict(previous))
    first, second = build.groups
    assert moved in second.ids
    packets = {}

    async def agent(_context, _inspection, messages, task):
        packet = json.loads(messages[1]['content'])
        prefix = packet['check_id_prefix']
        packets[prefix] = packet
        part = copy.deepcopy(previous[prefix])
        mapping = part['criterion_checks']
        if prefix == first.prefix:
            del mapping[moved]
            mapping[first.criteria[0].id] = ['c00-0']
        else:
            part['checks'].append({'id': 'c01-new', 'argv': ['verify', 'worker']})
            mapping[moved] = ['c01-new', 'c00-24'] if explicit else ['c01-new']
        return task.validate({'shard_checks': part})

    monkeypatch.setattr(construction, 'SourceInspection', BindingInspection)
    monkeypatch.setattr(construction, 'run_agent', agent)
    parts = [await build.author(g, summary=SUMMARY, probes=[]) for g in build.groups]
    combined = construction.merge_parts(global_part(), parts)
    old = {k: ids for part in previous.values() for k, ids in part['criterion_checks'].items()}
    _preserve_criterion_checks(SimpleNamespace(**combined), SimpleNamespace(criterion_checks=old), set())
    assert combined['criterion_checks'][moved] == ['c01-new', 'c00-24']
    assert moved not in packets[first.prefix]['previous_part']['criterion_checks']
    assert packets[second.prefix]['previous_part']['criterion_checks'][moved] == ['c00-24']
    assert packets[second.prefix]['sibling_check_ids'] == ['c00-24']
    assert 'c00-24' not in packets[second.prefix]['keep_check_ids']
    assert previous == before
    assert build.admits(second, parts[1], summary=SUMMARY)
    # Future revisions store mappings by the new criterion owner and retain command declarations by prefix.
    build.obligations = build.previous = construction.parts_from_manifest(
        SimpleNamespace(checks=[check for part in parts for check in part.checks],
                        criterion_checks=combined['criterion_checks']), build.groups)
    assert build.admits(second, parts[1], summary=SUMMARY)
    foreign = parts[1].model_copy(deep=True)
    foreign.criterion_checks[moved].append('c00-23')
    assert not build.admits(second, foreign, summary=SUMMARY)
    foreign = parts[1].model_copy(deep=True)
    foreign.checks.append(parts[0].checks[-1])
    assert not build.admits(second, foreign, summary=SUMMARY)
