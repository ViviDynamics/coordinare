"""Dettmore resume-012k: the full repair was told twelve times to keep sixteen passing commands "as it was".

The delta held and fell back to the full repair, whose author re-authored every record, passing ones included
(env-check-node, env-check-helm, c00-qa-seed, the postgres-pg17 lifecycle, ...). Each correction was
execution_command_changed naming the sixteen ids with "keep each as it was". Nine compactions had elided the packet
that held the executed records; the author's reasoning read "I don't know their executed argv" and "I can't see the
original", and it alternated between variants from its own earlier answers until its sixteen corrections ran out.

The correction now carries fixed_records: each named command exactly as preservation accepts it (as it ran, with the
longest timeout an execution gave it). The rule is unchanged: a changed executed command is still refused.
"""
from __future__ import annotations

from types import SimpleNamespace

import pytest
from coordinare_service_inference.environment.models import EnvironmentManifest

from coordinare.services.environment_attempt import EnvironmentDiscoveryError
from coordinare.services.environment_discovery import FIXED_RECORDS_GUIDANCE, _declaration_feedback
from coordinare.services.environment_obligations import (
    EXECUTION_COMMAND_CHANGED,
    executed_manifests,
    preserve_execution_obligations,
)
from tests.unit.test_353_execution_obligations import contract, history


def _refusal(changed: dict[str, list[str]]) -> tuple[EnvironmentDiscoveryError, EnvironmentManifest]:
    """suite failed and assets passed; the candidate rewrites the named checks' argv."""
    previous = contract()
    ran = history(previous, ran=('suite', 'assets'))
    data = previous.model_dump(mode='json')
    data['checks'] = [{**check, 'argv': changed.get(check['id'], check['argv'])} for check in data['checks']]
    with pytest.raises(EnvironmentDiscoveryError) as refused:
        preserve_execution_obligations(EnvironmentManifest.model_validate(data), ran)
    [executed] = executed_manifests(ran, source_commit=previous.source_commit)
    return refused.value, executed


def test_a_changed_passing_command_is_refused_with_its_record_as_it_ran() -> None:
    refused, executed = _refusal({'assets': ['bash', '-lc', 'artifact-check --quick']})
    assert refused.code == EXECUTION_COMMAND_CHANGED and refused.ids == ('assets',)

    [feedback] = _declaration_feedback(refused, SimpleNamespace(),  # type: ignore[arg-type]
                                       SimpleNamespace(retirable_checks=frozenset(), executed_manifests=[executed]))
    ran = {check.id: check.model_dump(mode='json') for check in executed.checks}
    assert feedback['fixed_records'] == {'assets': ran['assets']}
    assert feedback['fixed_records']['assets']['argv'] == ['artifact-check']
    assert feedback['guidance'].endswith(FIXED_RECORDS_GUIDANCE)


def test_every_named_command_is_given_and_nothing_else() -> None:
    refused, executed = _refusal({'assets': ['true'], 'suite': ['quality-runner', 'suite', '--fast']})
    assert set(refused.ids) == {'assets', 'suite'}

    [feedback] = _declaration_feedback(refused, SimpleNamespace(),  # type: ignore[arg-type]
                                       SimpleNamespace(retirable_checks=frozenset(), executed_manifests=[executed]))
    assert set(feedback['fixed_records']) == {'assets', 'suite'}


def test_a_refusal_naming_no_ids_carries_no_records() -> None:
    error = EnvironmentDiscoveryError('required executable command c-lint changed after project execution',
                                      code=EXECUTION_COMMAND_CHANGED)
    [feedback] = _declaration_feedback(error, SimpleNamespace(),  # type: ignore[arg-type]
                                       SimpleNamespace(retirable_checks=frozenset(), executed_manifests=[]))
    assert 'fixed_records' not in feedback and FIXED_RECORDS_GUIDANCE not in feedback['guidance']
