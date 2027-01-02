"""Dettmore resume-012u: a resent manifest lost its activation path, and the attempt held one finding short.

The full repair's first answer kept activation.path ({cache}/ruby/bin, {cache}/opt/helm, ...). A schema correction
named one missing criterion key, and the author resent the manifest with activation holding env only. The schema's
default read the missing path as no entries, nothing objected, and the reviewer raised F0028 ("activation sets path to
[]"). It was the last open finding when the review loop held as not converging.

An answer that leaves activation.path out, while the last admitted candidate had entries, is now corrected
(activation_path_omitted), naming those entries. Writing [] explicitly is still the author's choice. All ids below
are synthetic.
"""
from __future__ import annotations

from typing import Any

import pytest
from pydantic import ValidationError

from coordinare.services import environment_discovery as discovery_module
from coordinare.services.environment_admission import GRAPH_GUIDANCE, _validation_feedback
from coordinare.services.environment_attempt import AttemptBudget
from tests.unit.test_376_full_repair_retire_in_place import Author, _check, full_run

INSTALL = [_check("install-tools", "mkdir -p {cache}/bin && cp tools/zog {cache}/bin/zog", timeout_seconds=300)]
ACTIVATION = {"path": ["{cache}/bin"], "env": {"ZOG_HOME": "{cache}"}}
CHECKS = [_check("version", "zog --version")]


def _reply(activation: dict[str, Any]) -> Any:
    def reply(proposal: dict[str, Any], criteria: list[str]) -> dict[str, Any]:
        proposal["activation"] = activation
        proposal["checks"] = [{**check, "argv": ["bash", "-c", "zog --version --offline"]} for check in proposal["checks"]]
        proposal["criterion_checks"] = {criterion: ["version"] for criterion in criteria}
        return proposal
    return reply


async def _run(*replies: Any) -> tuple[Any, Author, AttemptBudget]:
    author = Author(*replies)
    budget = AttemptBudget()
    budget.retirable_checks = frozenset({"version"})
    manifest, _review = await full_run(author, budget=budget, checks=CHECKS, failed=["version"], install=INSTALL,
                                       activation=ACTIVATION)
    return manifest, author, budget


@pytest.mark.asyncio
async def test_a_resent_manifest_without_its_activation_path_is_corrected() -> None:
    manifest, author, budget = await _run(_reply({"env": ACTIVATION["env"]}), _reply(ACTIVATION))

    assert len(author.contexts) == 2 and budget.schema_repairs == 1
    assert "activation_path_omitted" in author.corrections[0] and "{cache}/bin" in author.corrections[0]
    assert manifest.activation.path == ["{cache}/bin"]


@pytest.mark.asyncio
async def test_an_explicit_empty_path_is_the_authors_choice() -> None:
    manifest, author, budget = await _run(_reply({"path": [], "env": ACTIVATION["env"]}))

    assert len(author.contexts) == 1 and budget.schema_repairs == 0
    assert manifest.activation.path == []


def test_the_correction_names_the_earlier_entries_and_the_global_author_gets_it_too() -> None:
    from tests.unit.test_353_execution_obligations import contract
    from tests.unit.test_353_sharded_executable import global_part
    from tests.unit.test_376_runtime_endpoint_kept import merge

    validator = merge()
    validator.prior_manifests = [contract().model_copy(update={
        "activation": contract().activation.model_copy(update={"path": ["{cache}/bin", "{cache}/opt/helm"]})})]
    with pytest.raises(ValidationError) as caught:
        discovery_module._global_rules(validator)(global_part(activation={"env": {}}))
    [feedback] = _validation_feedback(caught.value)
    assert feedback["code"] == "activation_path_omitted"
    assert feedback["activation_path"] == ["{cache}/bin", "{cache}/opt/helm"]
    assert feedback["guidance"] == GRAPH_GUIDANCE["activation_path_omitted"]
    kept = global_part(activation={"path": ["{cache}/bin"], "env": {}}, install=INSTALL)
    assert discovery_module._global_rules(validator)(kept) == kept


def test_before_any_admitted_candidate_nothing_is_judged() -> None:
    assert discovery_module._omitted_activation_path([], {"activation": {"env": {}}}) == []
