"""Dettmore native-014: repair 7's global delta declared a local credential, SECRET_KEY_BASE, that no command
referenced. The merge refused the delta (local_credential_unused), it fell back to the full repair at once, and the full
repair rebuilt every part until the attempt's deadline, about 2.5 hours later. A delta's merge error now goes back to
the delta's own authors while merge rounds remain, and falls back only when they cannot correct it."""
from __future__ import annotations

import json
from types import SimpleNamespace
from typing import Any

import pytest
from pydantic import BaseModel, ValidationError, model_validator
from pydantic_core import PydanticCustomError

from coordinare.services import environment_discovery as discovery_module
from coordinare.services.environment_attempt import AttemptBudget, EnvironmentDiscoveryError
from coordinare.services.environment_findings import FindingValidationError
from coordinare.services.environment_shard_construction import (
    CheckGroup,
    ShardChecks,
    delta_part_key,
)

C00, C01 = CheckGroup('c00-', ()), CheckGroup('c01-', ())
PARTS = {'c00-': (C00, ShardChecks.model_validate({'checks': [], 'criterion_checks': {}})),
         'c01-': (C01, ShardChecks.model_validate({'checks': [], 'criterion_checks': {}}))}


class _Manifest(BaseModel):
    """Raises the refusal native-014's merge raised, as the manifest validator raises it."""

    @model_validator(mode='after')
    def unused(self) -> _Manifest:
        raise PydanticCustomError('local_credential_unused', 'every local credential must be referenced as ${NAME}',
                                  {'command_id': '', 'unavailable': ['SECRET_KEY_BASE']})


def unused_credential() -> ValidationError:
    with pytest.raises(ValidationError) as caught:
        _Manifest()
    return caught.value


def setup(*, global_touched: bool = True) -> tuple[Any, Any]:
    plan = SimpleNamespace(group_touched=lambda group: group.prefix == 'c00-', global_touched=global_touched)
    build = SimpleNamespace(groups=[C00, C01], feedback={})
    attempt = SimpleNamespace(delta=plan, budget=AttemptBudget(), obligation_ledger=SimpleNamespace(fixed=set()),
                              messages=[{'role': 'system', 'content': 's'}, {'role': 'user', 'content': '{}'}],
                              delta_reply={'manifest_delta': {'local_credentials': ['SECRET_KEY_BASE']},
                                           'finding_responses': []})
    return build, attempt


def redo(build: Any, attempt: Any, exc: Exception, merge_round: int = 0) -> list[CheckGroup] | None:
    """The groups that correct, or None when the delta falls back to the full repair."""
    try:
        return discovery_module._delta_merge_redo(build, attempt, discovery_module.MergeRefusal(exc, PARTS, {}, set()),
                                                  merge_round)
    except EnvironmentDiscoveryError as fell_back:
        assert fell_back.code == 'repair_delta_rejected'
        return None


def test_the_global_delta_author_corrects_an_error_that_names_no_group() -> None:
    build, attempt = setup()
    assert redo(build, attempt, unused_credential()) == []
    # The global author sees its own delta, then the refusal with the credential it names.
    assistant, correction = attempt.messages[-2:]
    assert assistant['role'] == 'assistant' and 'SECRET_KEY_BASE' in assistant['content']
    sent = json.loads(correction['content'])
    assert sent['expected_envelope'] == 'manifest_delta'
    assert sent['validation_errors'][0]['code'] == 'local_credential_unused'
    assert 'SECRET_KEY_BASE' in json.dumps(sent['validation_errors'])
    assert attempt.budget.delta_merge_corrections == {'global': 1}
    assert attempt.budget.repair_rounds[-1]['path'] == 'delta'
    assert attempt.budget.repair_rounds[-1]['stage'] == 'merge-0'
    assert attempt.budget.summary()['delta_merge_corrections'] == {'global': 1}


def test_a_touched_group_named_by_the_error_corrects_it() -> None:
    build, attempt = setup()
    refused = FindingValidationError('check c00-seed duplicates another', code='duplicate_command_content',
                                     location=('checks',))
    assert redo(build, attempt, refused) == [C00]
    assert build.feedback['c00-']['merge_errors'][0]['code'] == 'duplicate_command_content'
    assert attempt.budget.delta_merge_corrections == {'c00-': 1}
    assert len(attempt.messages) == 2


def test_the_delta_falls_back_when_its_authors_cannot_correct_the_error() -> None:
    # Only an untouched group is named: no author in the delta may change it.
    build, attempt = setup()
    assert redo(build, attempt, FindingValidationError('check c01-lint duplicates another',
                                                       code='duplicate_command_content', location=('checks',))) is None
    # The global part is pinned, and the error names no group.
    build, attempt = setup(global_touched=False)
    assert redo(build, attempt, unused_credential()) is None
    # The last merge round has no round left to verify a correction.
    build, attempt = setup()
    assert redo(build, attempt, unused_credential(), merge_round=discovery_module.MERGE_ROUNDS - 1) is None
    # A daemon refusal no correction answers.
    build, attempt = setup()
    assert redo(build, attempt, EnvironmentDiscoveryError('base changed', code='repair_triage_stale')) is None
    assert attempt.budget.delta_merge_corrections == {}


def test_a_corrected_part_is_never_replayed_from_the_part_the_merge_refused() -> None:
    for policy in (None, {'mode': 'x'}):
        first, corrected = delta_part_key('d', policy), delta_part_key('d', policy, 0, 1)
        assert first != corrected != delta_part_key('d', policy, 0, 2)
        # A part with no correction keeps the key it was saved under before corrections existed.
        assert delta_part_key('d', policy, 0, 0) == first


# --- the merge loop ---------------------------------------------------------------------------------------------------

def _refusing(times: int, exc: Any) -> Any:
    seen: list[int] = []

    def validate(data: dict[str, Any]) -> dict[str, Any]:
        seen.append(1)
        if len(seen) <= times:
            raise exc() if callable(exc) else exc
        return data

    return validate


@pytest.mark.asyncio
async def test_a_global_delta_corrected_once_merges_without_the_full_repair(monkeypatch: pytest.MonkeyPatch) -> None:
    from coordinare.services.environment_delta import DeltaPlan
    from tests.unit.test_376_narrow_repair import (
        GROUPS,
        NarrowBuild,
        failed,
        global_of,
        reviewed,
        run,
    )

    manifest = reviewed()
    plan = DeltaPlan(manifest, failed(manifest, ['toolchain']))
    assert plan.global_touched and not any(plan.group_touched(group) for group in GROUPS)
    build = NarrowBuild(manifest, narrow=None)
    merged, budget, calls = await run(monkeypatch, build, manifest, plan=plan,
                                      globals_=[global_of(manifest), global_of(manifest)],
                                      validate=_refusing(1, unused_credential))
    assert merged and calls == [1, 1]
    assert budget.delta_merge_corrections == {'global': 1}
    assert [entry['stage'] for entry in budget.repair_rounds] == ['construction', 'merge-0', 'construction']
    assert {entry['path'] for entry in budget.repair_rounds} == {'delta'}


@pytest.mark.asyncio
async def test_a_group_delta_corrects_its_merge_error_then_falls_back_when_it_cannot(monkeypatch: pytest.MonkeyPatch) -> None:
    from coordinare.services.environment_delta import DeltaPlan
    from tests.unit.test_376_narrow_repair import NarrowBuild, failed, reviewed, run

    manifest = reviewed()
    removed = lambda: EnvironmentDiscoveryError('required obligation removed during repair: c00-0',  # noqa: E731
                                                code='obligation_removed')
    plan = DeltaPlan(manifest, failed(manifest, ['c00-0']))
    build = NarrowBuild(manifest, narrow=None)
    merged, budget, calls = await run(monkeypatch, build, manifest, plan=plan, validate=_refusing(1, removed))
    assert merged and calls == [] and build.rounds == [['c00-'], ['c00-']]
    assert budget.delta_merge_corrections == {'c00-': 1}
    assert build.briefs[-1]['c00-']['merge_errors'][0]['code'] == 'obligation_removed'

    # An error its author never corrects falls back to the full repair after the last merge round.
    build = NarrowBuild(manifest, narrow=None)
    with pytest.raises(EnvironmentDiscoveryError) as fell_back:
        await run(monkeypatch, build, manifest, plan=DeltaPlan(manifest, failed(manifest, ['c00-0'])),
                  validate=_refusing(99, removed))
    assert fell_back.value.code == 'repair_delta_rejected'
    assert len(build.rounds) == discovery_module.MERGE_ROUNDS
