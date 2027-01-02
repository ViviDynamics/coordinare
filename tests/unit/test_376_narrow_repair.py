"""Narrow execution repair (issue 376, maintainer ruling 2026-12-06).

A small execution repair re-authors only the parts that hold failed checks, or the global part when a failed record or
its root cause is global. Every other part stays pinned exactly as reviewed. A replay of two held repairs showed the
trouble came from re-authoring parts with nothing failed in them: a full repair and a merge round sent to the global
author re-authored every group, and each extra author was one more chance to drop or rewrite a reviewed record.

Synthetic shapes: a global part with one environment check, and two check groups of one criterion each.
"""
from __future__ import annotations

import json
from types import SimpleNamespace
from typing import Any

import pytest
from coordinare_service_inference.environment.models import ShardChecks

from coordinare.services import environment_discovery as discovery_module
from coordinare.services.environment_attempt import AttemptBudget, EnvironmentDiscoveryError
from coordinare.services.environment_delta import DeltaPlan, proposal_of
from coordinare.services.environment_repair import RepairJournal, _save_delta
from coordinare.services.environment_repair_triage import repair_parts, triage_failure
from coordinare.services.environment_scope import _ResponseReferenceError
from coordinare.services.environment_shard_construction import (
    CheckGroup,
    parts_from_manifest,
    validate_group,
)
from tests.unit.test_353_repair_triage import build as build_manifest
from tests.unit.test_353_repair_triage import cmd, report
from tests.unit.test_353_sharded_executable import FakeBuild, make_criterion

C00, C01 = make_criterion(1), make_criterion(2)
GROUPS = [CheckGroup('c00-', (C00,)), CheckGroup('c01-', (C01,))]


def reviewed(*, c01_maps_toolchain: bool = False) -> Any:
    """The reviewed manifest. Each group's check runs a command its re-author (FakeBuild: ``check <id>``) would not
    write, so a re-authored part is told apart from a carried one."""
    mapping = {C00.id: ['c00-0'], C01.id: ['c01-0', 'toolchain'] if c01_maps_toolchain else ['c01-0']}
    return build_manifest(install=[cmd('install-tool', ['make', 'tool'])],
                          checks=[cmd('toolchain', ['tool', '--version']),
                                  cmd('c00-0', ['check', 'c00-0', '--reviewed']),
                                  cmd('c01-0', ['check', 'c01-0', '--reviewed'])],
                          criterion_checks=mapping)


class NarrowBuild(FakeBuild):
    """FakeBuild with the reviewed parts as obligations and, optionally, the real group admission."""

    def __init__(self, manifest: Any, *, narrow: frozenset[str] | None, real_admission: bool = False) -> None:
        super().__init__(GROUPS)
        self.obligations = parts_from_manifest(manifest, GROUPS)
        self.previous = parts_from_manifest(manifest, GROUPS)
        self.narrow = narrow
        self.real_admission = real_admission

    def admits(self, group: CheckGroup, part: ShardChecks, *, summary: Any) -> bool:
        if not self.real_admission:
            return True
        try:
            validate_group({'shard_checks': part.model_dump(mode='json')}, group=group, summary=summary)
        except _ResponseReferenceError:
            return False
        return True


def global_of(manifest: Any, **changes: Any) -> dict[str, Any]:
    data = proposal_of(manifest)
    data['checks'] = [check for check in data['checks'] if not check['id'].startswith('c0')]
    data['criterion_checks'] = {}
    return {**data, **changes}


def retired_toolchain(manifest: Any) -> dict[str, Any]:
    """A global part that retired the toolchain check (required false) and replaced it under a new id."""
    return global_of(manifest, checks=[cmd('toolchain', ['tool', '--version'], required=False),
                                       cmd('toolchain-usable', ['tool', 'build', '--dry-run'])])


async def run(monkeypatch: pytest.MonkeyPatch, build: NarrowBuild, manifest: Any, *, plan: DeltaPlan | None = None,
              globals_: list[dict[str, Any]] | None = None, validate: Any = None) -> tuple[dict[str, Any], AttemptBudget, list[int]]:
    """One divided candidate; the global author returns ``globals_`` in turn and records each call."""
    calls: list[int] = []
    queue = list(globals_ or [])

    async def global_part(_attempt: Any, _merge: Any = None, _delta_base: Any = None) -> dict[str, Any]:
        calls.append(1)
        return json.loads(json.dumps(queue.pop(0)))

    async def observe(_inputs: Any) -> None:
        return None

    monkeypatch.setattr(discovery_module, '_global_part', global_part)
    budget = AttemptBudget(max_calls=1024, max_reads=8192, max_coverage_revisions=8, max_schema_repairs=8)
    attempt = SimpleNamespace(budget=budget, required_ids={}, obligation_ledger=discovery_module._ObligationLedger(),
                              discovery=SimpleNamespace(budget=budget, inputs={}, finding_responses=[]),
                              messages=[{'role': 'system', 'content': ''}, {'role': 'user', 'content': '{}'}],
                              chat=None, delta=plan, prior_manifests=[manifest],
                              construction=SimpleNamespace(observe_sources=observe))
    merged = await discovery_module._divided_candidate(build, attempt, validate or (lambda data: data))
    return merged, budget, calls


def records(data: dict[str, Any], prefix: str) -> str:
    """A part's checks and mappings, serialized: byte-identical means the same string."""
    checks = [check for check in data['checks'] if check['id'].startswith(prefix)]
    mapping = {criterion: ids for criterion, ids in data['criterion_checks'].items()
               if criterion == (C00.id if prefix == 'c00-' else C01.id)}
    return json.dumps({'checks': checks, 'criterion_checks': mapping}, sort_keys=True)


def global_records(data: dict[str, Any]) -> str:
    return json.dumps({key: data.get(key) for key in ('requirements', 'install', 'services', 'activation')}
                      | {'checks': [check for check in data['checks'] if not check['id'].startswith('c0')]},
                      sort_keys=True)


def reviewed_part(manifest: Any, prefix: str) -> str:
    part = parts_from_manifest(manifest, GROUPS)[prefix]
    return json.dumps({'checks': part['checks'], 'criterion_checks': part['criterion_checks']}, sort_keys=True)


def failed(manifest: Any, ids: list[str], *, not_run: tuple[str, ...] = (), output: dict[str, str] | None = None) -> Any:
    return triage_failure(manifest, report(manifest, ids, not_run=not_run, output=output))


# --- which parts re-author ------------------------------------------------------------------------------------------

def test_the_failed_records_owners_re_author_not_the_groups_that_only_depend_on_them() -> None:
    """The held repairs' shape: failed checks in c00 and in the global part, and c01 checks that never ran because they
    depend on the failed global check. The closure owns all three parts; only c00 and global re-author."""
    manifest = build_manifest(checks=[cmd('env-check-ruby', ['ruby', '-v']), cmd('c00-a', ['a']), cmd('c00-b', ['b']),
                                      cmd('c01-x', ['x'], depends_on=['env-check-ruby'])])
    triage = failed(manifest, ['env-check-ruby', 'c00-a'], not_run=('c01-x',))
    assert triage.touched_parts == ('c00-', 'c01-', 'global')
    assert repair_parts(triage) == ('c00-', 'global')


def test_a_group_check_failure_re_authors_its_group_and_global_only_when_the_cause_is_global() -> None:
    manifest = reviewed()
    assert repair_parts(failed(manifest, ['c00-0'])) == ('c00-',)
    # A command the shell could not find is the global part's to install.
    assert repair_parts(failed(manifest, ['c00-0'], output={'c00-0': 'bash: tool: command not found'})) == ('c00-', 'global')
    assert repair_parts(failed(manifest, ['install-tool'])) == ('global',)


@pytest.mark.asyncio
async def test_a_full_repair_with_failures_in_one_group_re_authors_only_that_group(monkeypatch: pytest.MonkeyPatch) -> None:
    manifest = reviewed()
    build = NarrowBuild(manifest, narrow=frozenset(repair_parts(failed(manifest, ['c00-0']))))
    merged, budget, calls = await run(monkeypatch, build, manifest)

    assert build.rounds == [['c00-']]
    assert calls == []  # no global author: the global part is pinned
    assert records(merged, 'c00-') != reviewed_part(manifest, 'c00-')
    assert records(merged, 'c01-') == reviewed_part(manifest, 'c01-')
    assert global_records(merged) == global_records(proposal_of(manifest))
    assert budget.repair_rounds == [{'execution_repair': 0, 'path': 'full', 'stage': 'construction',
                                     'reauthored': ['c00-'], 'pinned': ['c01-', 'global']}]
    assert budget.summary()['repair_rounds'] == budget.repair_rounds


@pytest.mark.asyncio
async def test_a_full_repair_with_a_global_cause_also_re_authors_the_global_part(monkeypatch: pytest.MonkeyPatch) -> None:
    manifest = reviewed()
    triage = failed(manifest, ['c00-0'], output={'c00-0': 'bash: tool: command not found'})
    build = NarrowBuild(manifest, narrow=frozenset(repair_parts(triage)))
    merged, budget, calls = await run(monkeypatch, build, manifest, globals_=[global_of(manifest)])

    assert build.rounds == [['c00-']] and calls == [1]
    assert records(merged, 'c01-') == reviewed_part(manifest, 'c01-')
    assert budget.repair_rounds[-1]['reauthored'] == ['c00-', 'global']
    assert budget.repair_rounds[-1]['pinned'] == ['c01-']


@pytest.mark.asyncio
async def test_a_delta_with_failures_in_one_group_re_authors_only_that_group(monkeypatch: pytest.MonkeyPatch) -> None:
    manifest = reviewed()
    plan = DeltaPlan(manifest, failed(manifest, ['c00-0']))
    assert [group.prefix for group in GROUPS if plan.group_touched(group)] == ['c00-'] and not plan.global_touched
    build = NarrowBuild(manifest, narrow=None)
    merged, budget, calls = await run(monkeypatch, build, manifest, plan=plan)

    assert build.rounds == [['c00-']] and calls == []
    assert records(merged, 'c01-') == reviewed_part(manifest, 'c01-')
    assert global_records(merged) == global_records(proposal_of(manifest))
    assert budget.repair_rounds == [{'execution_repair': 0, 'path': 'delta', 'stage': 'construction',
                                     'reauthored': ['c00-'], 'pinned': ['c01-', 'global']}]


def test_a_full_repair_reads_its_parts_from_the_triage_and_only_an_execution_repair_narrows() -> None:
    manifest = reviewed()
    triage = failed(manifest, ['c00-0'])
    attempt = SimpleNamespace(delta=None, budget=SimpleNamespace(repair_triage=triage),
                              options=SimpleNamespace(execution_feedback={'results': []}))
    assert discovery_module._narrow_parts(attempt) == frozenset({'c00-'})  # type: ignore[arg-type]
    attempt.options.execution_feedback = None
    assert discovery_module._narrow_parts(attempt) is None  # type: ignore[arg-type]


# --- global author repairs ------------------------------------------------------------------------------------------

def _refuse_once(message: str) -> Any:
    seen: list[int] = []

    def validate(data: dict[str, Any]) -> dict[str, Any]:
        seen.append(1)
        if len(seen) == 1:
            raise EnvironmentDiscoveryError(message, code='obligation_removed')
        return data

    return validate


@pytest.mark.asyncio
async def test_a_round_two_global_correction_does_not_re_author_unaffected_groups(monkeypatch: pytest.MonkeyPatch) -> None:
    manifest = reviewed()
    build = NarrowBuild(manifest, narrow=frozenset({'c00-', 'global'}), real_admission=True)
    merged, budget, calls = await run(monkeypatch, build, manifest, globals_=[global_of(manifest), global_of(manifest)],
                                      validate=_refuse_once('required obligation removed during repair: install-tool'))

    assert calls == [1, 1]  # the global author corrected its part
    assert build.rounds == [['c00-']]  # and no group was authored again: each still admits
    assert records(merged, 'c01-') == reviewed_part(manifest, 'c01-')
    assert budget.repair_rounds[-1] == {'execution_repair': 0, 'path': 'full', 'stage': 'merge-1',
                                        'reauthored': ['global'], 'pinned': ['c00-', 'c01-']}


@pytest.mark.asyncio
async def test_a_global_correction_that_invalidates_a_group_re_authors_that_group(monkeypatch: pytest.MonkeyPatch) -> None:
    """c01 maps the toolchain check; the corrected global part retires it, so c01's reviewed part no longer admits."""
    manifest = reviewed(c01_maps_toolchain=True)
    build = NarrowBuild(manifest, narrow=frozenset({'c00-', 'global'}), real_admission=True)
    merged, budget, _calls = await run(monkeypatch, build, manifest, globals_=[global_of(manifest), retired_toolchain(manifest)],
                                       validate=_refuse_once('required obligation removed during repair: install-tool'))

    assert build.rounds == [['c00-'], ['c01-']]
    assert records(merged, 'c01-') != reviewed_part(manifest, 'c01-')
    assert budget.repair_rounds[-1] == {'execution_repair': 0, 'path': 'full', 'stage': 'merge-1',
                                        'reauthored': ['c01-', 'global'], 'pinned': ['c00-'], 'expanded': {'c01-': 'stale'}}
    assert build.narrow == frozenset({'c00-', 'c01-', 'global'})


@pytest.mark.asyncio
async def test_a_global_repair_that_invalidates_a_pinned_group_re_authors_it_in_the_same_round(monkeypatch: pytest.MonkeyPatch) -> None:
    manifest = reviewed(c01_maps_toolchain=True)
    build = NarrowBuild(manifest, narrow=frozenset({'c00-', 'global'}), real_admission=True)
    _merged, budget, _calls = await run(monkeypatch, build, manifest, globals_=[retired_toolchain(manifest)])

    assert build.rounds[-1] == ['c01-']
    assert budget.repair_rounds == [{'execution_repair': 0, 'path': 'full', 'stage': 'construction',
                                     'reauthored': ['c00-', 'c01-', 'global'], 'pinned': [], 'expanded': {'c01-': 'stale'}}]


@pytest.mark.asyncio
async def test_a_delta_global_change_that_invalidates_a_group_re_authors_it_as_a_delta(monkeypatch: pytest.MonkeyPatch) -> None:
    manifest = reviewed(c01_maps_toolchain=True)
    plan = DeltaPlan(manifest, failed(manifest, ['toolchain']))
    assert plan.parts == frozenset({'global'})
    build = NarrowBuild(manifest, narrow=None, real_admission=True)
    build.delta = plan
    attempt_plan: list[Any] = []
    original = build.author_all

    async def author_all(**kwargs: Any) -> Any:
        attempt_plan.append(build.delta)
        return await original(**kwargs)

    build.author_all = author_all  # type: ignore[method-assign]
    _merged, budget, calls = await run(monkeypatch, build, manifest, plan=plan, globals_=[retired_toolchain(manifest)])

    assert calls == [1] and build.rounds == [['c01-']]
    # The stale group joined the delta before it was authored, so its author is the delta author of its closure.
    assert attempt_plan[-1].expanded == frozenset({'c01-'}) and attempt_plan[-1].group_touched(GROUPS[1])
    assert budget.repair_rounds == [{'execution_repair': 0, 'path': 'delta', 'stage': 'construction',
                                     'reauthored': ['c01-', 'global'], 'pinned': ['c00-'], 'expanded': {'c01-': 'stale'}}]


# --- merge round errors ---------------------------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_a_merge_error_naming_only_a_pinned_group_expands_to_it_and_records_why(monkeypatch: pytest.MonkeyPatch) -> None:
    manifest = reviewed()
    build = NarrowBuild(manifest, narrow=frozenset({'c00-'}))
    _merged, budget, _calls = await run(monkeypatch, build, manifest,
                                        validate=_refuse_once('required obligation removed during repair: c01-0'))

    assert build.rounds == [['c00-'], ['c01-']]
    assert budget.repair_rounds[-1] == {'execution_repair': 0, 'path': 'full', 'stage': 'merge-1',
                                        'reauthored': ['c01-'], 'pinned': ['c00-', 'global'],
                                        'expanded': {'c01-': 'merge_error'}}


@pytest.mark.asyncio
async def test_a_merge_error_naming_a_re_authored_and_a_pinned_group_goes_to_the_re_authored_one(monkeypatch: pytest.MonkeyPatch) -> None:
    manifest = reviewed()
    build = NarrowBuild(manifest, narrow=frozenset({'c00-'}))
    merged, budget, _calls = await run(monkeypatch, build, manifest,
                                       validate=_refuse_once('required obligation removed during repair: c00-0, c01-0'))

    assert build.rounds == [['c00-'], ['c00-']]
    assert records(merged, 'c01-') == reviewed_part(manifest, 'c01-')
    assert 'expanded' not in budget.repair_rounds[-1] and budget.repair_rounds[-1]['reauthored'] == ['c00-']


@pytest.mark.asyncio
async def test_a_merge_error_no_group_owns_brings_a_pinned_global_part_in_as_a_recorded_expansion(monkeypatch: pytest.MonkeyPatch) -> None:
    manifest = reviewed()
    build = NarrowBuild(manifest, narrow=frozenset({'c00-'}))
    _merged, budget, calls = await run(monkeypatch, build, manifest, globals_=[global_of(manifest)],
                                       validate=_refuse_once('required obligation removed during repair: install-tool'))

    assert calls == [1] and build.rounds == [['c00-']]
    assert budget.repair_rounds[-1]['expanded'] == {'global': 'merge_error'}
    assert budget.repair_rounds[-1]['reauthored'] == ['global']


# --- record and review ----------------------------------------------------------------------------------------------

def test_open_findings_owe_the_global_author_and_the_groups_they_name() -> None:
    """The global author answers every open finding (validate_finding_responses), so a pinned global part joins the
    repair while one is open; a group a finding names joins it too."""
    record = SimpleNamespace(id='F0001', proposal=SimpleNamespace(affected_ids=['c01-0']))
    ledger = SimpleNamespace(open_ids=lambda: ['F0001'], records=[record])
    build = SimpleNamespace(groups=GROUPS)
    attempt = SimpleNamespace(budget=SimpleNamespace(finding_ledger=ledger), delta=None)
    owed = discovery_module._owed_parts(attempt, build, frozenset({'c00-'}))  # type: ignore[arg-type]
    assert owed == {'c01-': 'review_finding', 'global': 'review_finding'}
    ledger.open_ids = list
    assert discovery_module._owed_parts(attempt, build, frozenset({'c00-'})) == {}  # type: ignore[arg-type]


def test_the_journal_keeps_each_rounds_parts() -> None:
    budget = AttemptBudget(max_calls=8, max_reads=8)
    budget.repair_rounds = [{'execution_repair': 1, 'path': 'full', 'stage': 'construction', 'reauthored': ['c00-'],
                             'pinned': ['c01-', 'global']}]
    journal = SimpleNamespace(delta_fallback=False, fallback_started_at=None, delta_revisions=0, repair_rounds=[])
    _save_delta(journal, budget)  # type: ignore[arg-type]
    assert journal.repair_rounds == budget.repair_rounds and journal.repair_rounds is not budget.repair_rounds
    assert RepairJournal.model_fields['repair_rounds'].default_factory is list
