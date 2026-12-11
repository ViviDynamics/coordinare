"""Dettmore native-010: a correction named an uncreated activation entry only by its position.

The delta author dropped the clone that created {cache}/rbenv, so {cache}/rbenv/bin (activation.path[1]) was no longer
created by any install. activation_path_uncreated said only "activation-path-1"; the author searched its packet for the
activation record, guessed, and created other directories in each of four corrections until the delta budget ran out.
The correction now carries the entry itself. All ids below are synthetic.
"""
from __future__ import annotations

from typing import Any

import pytest

from tests.unit.test_376_activation_path_omitted import (
    CHECKS,
    INSTALL,
    AttemptBudget,
    Author,
    full_run,
)

ACTIVATION = {"path": ["{cache}/bin"], "env": {"ZOG_HOME": "{cache}"}}


def _reply(activation: dict[str, Any]) -> Any:
    def reply(proposal: dict[str, Any], criteria: list[str]) -> dict[str, Any]:
        proposal["activation"] = activation
        proposal["checks"] = [{**check, "argv": ["bash", "-c", "zog --version --offline"]} for check in proposal["checks"]]
        proposal["criterion_checks"] = {criterion: ["version"] for criterion in criteria}
        return proposal
    return reply


@pytest.mark.asyncio
async def test_an_uncreated_activation_entry_is_named_in_the_correction() -> None:
    uncreated = {"path": ["{cache}/bin", "{cache}/zog/shims"], "env": ACTIVATION["env"]}
    author = Author(_reply(uncreated), _reply(ACTIVATION))
    budget = AttemptBudget()
    budget.retirable_checks = frozenset({"version"})
    manifest, _review = await full_run(author, budget=budget, checks=CHECKS, failed=["version"], install=INSTALL,
                                       activation=ACTIVATION)

    assert len(author.contexts) == 2
    correction = author.corrections[0]
    assert "activation_path_uncreated" in correction and "activation-path-1" in correction
    assert "{cache}/zog/shims" in correction
    assert manifest.activation.path == ["{cache}/bin"]
