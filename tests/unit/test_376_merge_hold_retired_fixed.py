"""Dettmore resume-012c held on executable_merge_invalid (obligation_removed) after its first execution repair.

The reviewed candidate had retired a failed executed check of group c00 (kept as it ran, required false) and mapped its
criteria to a replacement. Its coverage revision then ran three merge rounds:

1. fixed_checks gave the c00 author that check with required true, to be returned "exactly as fixed_checks gives it,
   whatever previous_part shows". The author returned it required, beside its replacement, and the merge said its
   criteria must still map the failed check.
2. The c00 redo retired the check again. This round's error went to the global author, so every group re-authored.
3. c00 was shown round 1's error again, put the failed check back as required, was told to keep one of the duplicate
   pair it now formed with its replacement, and dropped the executed check. Group admission accepted the removal, the
   merge refused it, and no round was left.

Ids below are synthetic; only the shapes are the run's.
"""
from __future__ import annotations

import json
from types import SimpleNamespace

import pytest

from coordinare.services import environment_shard_construction as construction_module
from coordinare.services.environment_attempt import AttemptBudget, EnvironmentDiscoveryError
from coordinare.services.environment_scope import _ResponseReferenceError
from coordinare.services.environment_shard_construction import (
    CheckGroup,
    DividedConstruction,
    Inheritance,
    shown_fixed,
    validate_group,
)
from coordinare.services.environment_shard_scope import AgentContext
from tests.unit.test_353_sharded_executable import (
    SUMMARY,
    BindingInspection,
    make_criterion,
    merge_with,
)

CRITERION = make_criterion(1)
GROUP = CheckGroup('c00-', (CRITERION,))
# The failed executed check, as it ran, and the replacement the reviewed part mapped in its place.
EXECUTED = {'id': 'c00-demo', 'argv': ['bash', '-c', 'demo seed'], 'cwd': '{repo}', 'env': {}, 'depends_on': [],
            'timeout_seconds': 900.0, 'required': True, 'scope': []}
PASSED = {'id': 'c00-lint', 'argv': ['bash', '-c', 'lint'], 'cwd': '{repo}', 'env': {}, 'depends_on': [],
          'timeout_seconds': 300.0, 'required': True, 'scope': []}
REPLACEMENT = {'id': 'c00-demo-prepared', 'argv': ['bash', '-c', 'demo prepare && demo seed'], 'required': True}
FIXED = {'c00-demo': EXECUTED, 'c00-lint': PASSED}
RETIRABLE = frozenset({'c00-demo'})


def _reviewed_part() -> dict:
    return {'checks': [{**EXECUTED, 'required': False}, PASSED, REPLACEMENT],
            'criterion_checks': {CRITERION.id: ['c00-lint', 'c00-demo-prepared']}}


def _inherited(part: dict) -> Inheritance:
    own = frozenset(check['id'] for check in part['checks'])
    return Inheritance(part, own, frozenset(check['id'] for check in part['checks'] if check.get('required', True)),
                       retirable=RETIRABLE)


def test_fixed_checks_show_a_retirement_the_previous_part_made():
    shown = {record['id']: record for record in shown_fixed(FIXED, _inherited(_reviewed_part()), RETIRABLE)}
    # Exactly as it ran, except required: the retirement the reviewed part made, not a demand to undo it.
    assert shown['c00-demo'] == {**EXECUTED, 'required': False}
    assert shown['c00-lint'] == PASSED
    # Not retired in previous_part, or not retirable: shown as it ran.
    unretired = {**_reviewed_part(), 'checks': [EXECUTED, PASSED, REPLACEMENT]}
    assert shown_fixed(FIXED, _inherited(unretired), RETIRABLE) == [EXECUTED, PASSED]
    assert shown_fixed(FIXED, _inherited(_reviewed_part()), frozenset()) == [EXECUTED, PASSED]


@pytest.mark.asyncio
async def test_the_check_author_brief_gives_the_retired_fixed_check_as_retired(monkeypatch):
    briefs: list[dict] = []

    async def agent(_context, _inspection, messages, task):
        briefs.append(json.loads(messages[1]['content']))
        return task.validate({'shard_checks': _reviewed_part()})

    monkeypatch.setattr(construction_module, 'SourceInspection', BindingInspection)
    monkeypatch.setattr(construction_module, 'run_agent', agent)
    budget = AttemptBudget(max_calls=1024, max_reads=8192, max_coverage_revisions=8)
    scope = SimpleNamespace(all_inputs={'src/001.md': 'b' * 64}, definition=SimpleNamespace(criteria=[CRITERION]))
    build = DividedConstruction(AgentContext(budget, None, None), [], None, scope, 4)
    build.fixed, build.retirable = dict(FIXED), RETIRABLE
    build.previous = {'c00-': _reviewed_part()}
    await build.author(GROUP, summary=SUMMARY, probes=[])
    assert briefs[-1]['fixed_checks'] == [{**EXECUTED, 'required': False}, PASSED]
    assert briefs[-1]['retirable_check_ids'] == ['c00-demo']


def test_group_admission_refuses_dropping_a_retired_fixed_check():
    inherited = _inherited(_reviewed_part())
    kept = validate_group({'shard_checks': _reviewed_part()}, group=GROUP, summary=SUMMARY, inherited=inherited,
                          frozen=FIXED)
    assert {check.id: check.required for check in kept.checks}['c00-demo'] is False
    dropped = {'checks': [PASSED, REPLACEMENT], 'criterion_checks': {CRITERION.id: ['c00-lint', 'c00-demo-prepared']}}
    with pytest.raises(_ResponseReferenceError) as caught:
        validate_group({'shard_checks': dropped}, group=GROUP, summary=SUMMARY, inherited=inherited, frozen=FIXED)
    missing = [error for error in caught.value.errors if error['code'] == 'inherited_check_missing']
    assert missing and missing[0]['missing'] == ['c00-demo']
    # An unexecuted check the previous part had already made optional may still go, as before.
    optional = {**_reviewed_part(), 'checks': [*_reviewed_part()['checks'], {'id': 'c00-extra', 'argv': ['x'],
                                                                             'required': False}]}
    validate_group({'shard_checks': _reviewed_part()}, group=GROUP, summary=SUMMARY, inherited=_inherited(optional),
                   frozen=FIXED)


@pytest.mark.asyncio
async def test_a_groups_answered_merge_errors_are_not_shown_again_after_a_global_round(monkeypatch):
    calls: list[int] = []
    first = 'required source criterion coverage removed during repair: criterion_checks for S1 must still include c00-0'

    def validate(data):
        calls.append(1)
        if len(calls) == 1:
            raise EnvironmentDiscoveryError(first, code='obligation_removed')
        if len(calls) == 2:
            raise EnvironmentDiscoveryError('required obligation coverage removed: requirement req-tool must still list '
                                            'checks toolchain', code='obligation_removed', global_owned=True)
        return data

    _merged, build, phases, _messages = await merge_with(monkeypatch, validate)
    assert build.rounds == [['c00-', 'c01-'], ['c00-'], ['c00-', 'c01-']]
    assert phases == [1, 1]
    assert build.briefs[1]['c00-']['merge_errors'][0]['guidance'] == first
    # The third round re-authors every group against the global repair; c00 already answered round 1.
    assert 'merge_errors' not in build.briefs[2].get('c00-', {})


@pytest.mark.asyncio
async def test_errors_a_group_repeated_stay_with_it_when_the_global_author_takes_them(monkeypatch):
    message = 'required source criterion coverage removed during repair: criterion_checks for S1 must still include c00-0'
    calls: list[int] = []

    def validate(data):
        calls.append(1)
        if len(calls) < 3:
            raise EnvironmentDiscoveryError(message, code='obligation_removed')
        return data

    _merged, build, phases, _messages = await merge_with(monkeypatch, validate)
    # The second round repeated the first's errors to c00, so the global author took them and every group re-authored.
    assert build.rounds == [['c00-', 'c01-'], ['c00-'], ['c00-', 'c01-']]
    assert phases == [1, 1]
    # Those errors are still current, so c00 still sees them.
    assert build.briefs[2]['c00-']['merge_errors'][0]['guidance'] == message
