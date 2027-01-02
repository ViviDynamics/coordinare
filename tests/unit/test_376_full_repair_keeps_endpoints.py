"""Dettmore resume-012t: the single-author full repair dropped a forward its services still used, and review accepted it.

Generation 1 declared the postgres forward (guest 5432, outer 5439). The generation 2 full repair's candidate had no
runtime endpoints, while the postgres start it kept still published 5432 and its health still probed 127.0.0.1:5439.
The runtime_endpoint_removed correction (dettmore-scope-004) ran only in a divided construction's global phase, so the
single author was never told, and the reviewers judged the forward as if it were still declared.

A repair's candidate validator now applies the same correction before it locks the candidate. A forward whose port no
container command names may still go, and a first discovery (no earlier manifest) is unchanged.
"""
from __future__ import annotations

from types import SimpleNamespace

import pytest
from pydantic import ValidationError

from coordinare.services import environment_discovery as discovery_module
from coordinare.services.environment_admission import GRAPH_GUIDANCE, _validation_feedback
from tests.unit.test_353_execution_obligations import contract
from tests.unit.test_353_sharded_executable import global_part
from tests.unit.test_376_runtime_endpoint_kept import database

FORWARD = {'id': 'postgres', 'bind_address': '127.0.0.1', 'guest_port': 5432, 'outer_port': 5439}


def _validator(*, prior: bool = True, delta: bool = False) -> discovery_module._CandidateValidator:
    validator = discovery_module._CandidateValidator.__new__(discovery_module._CandidateValidator)
    validator.prior_manifests = [contract()] if prior else []
    validator.endpoints = {5432: dict(FORWARD)}
    validator.budget = SimpleNamespace(  # type: ignore[assignment]
        repair_delta=delta, retirable_checks=frozenset(), executed_manifests=[], passed_commands=frozenset(),
        validation_codes=[])
    return validator


def test_a_full_repair_that_drops_a_forward_its_container_still_publishes_is_corrected() -> None:
    validator = _validator()
    with pytest.raises(ValidationError) as caught:
        validator._admit(global_part(services=[database(name='postgres-pg17')], runtime_endpoints=[]))
    [feedback] = _validation_feedback(caught.value)
    assert feedback['code'] == 'runtime_endpoint_removed'
    assert feedback['unavailable'] == ['postgres'] and feedback['runtime_endpoints'] == [FORWARD]
    assert feedback['guidance'] == GRAPH_GUIDANCE['runtime_endpoint_removed']
    # The refused reply leaves the forwards to judge the next one by.
    assert validator.endpoints == {5432: FORWARD}


def test_a_forward_may_go_with_its_port_and_a_kept_forward_passes() -> None:
    validator = _validator()
    validator.refuse_removed_endpoints(global_part(services=[database(6543, 'postgres-pg17')], runtime_endpoints=[]))
    validator.refuse_removed_endpoints(global_part(services=[database(name='postgres-pg17')],
                                                   runtime_endpoints=[FORWARD]))


@pytest.mark.parametrize(('prior', 'delta'), [(False, False), (True, True)])
def test_a_first_discovery_and_a_delta_are_not_judged_here(prior: bool, delta: bool) -> None:
    """A first discovery has no earlier forwards to keep; a delta keeps its base's forwards (proposal_of)."""
    _validator(prior=prior, delta=delta).refuse_removed_endpoints(
        global_part(services=[database(name='postgres-pg17')], runtime_endpoints=[]))


def test_a_refused_reply_does_not_change_the_forwards_the_validator_tracks() -> None:
    validator = _validator()
    validator.obligation_ledger = discovery_module._ObligationLedger()
    validator.required_ids = {}

    def refuse(data: dict) -> None:
        validator.endpoints = {}
        raise ValueError('refused after the lock')

    validator._admit = refuse  # type: ignore[method-assign]
    with pytest.raises(ValueError, match='refused after the lock'):
        validator(global_part())
    assert validator.endpoints == {5432: FORWARD}
