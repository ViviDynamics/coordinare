"""Dettmore resume-012t: the full repair undid the operator's edit, and review accepted it.

The debug resume's operator replaced install-build-app-image, a container image build that passed every time and took
most of each execution, with an echo stub. The generation 2 full repair put the real build back (docker build -t
dettmore-platform:local . && docker image inspect ...). Operator edits were review-scoped only (2026-12-07), so nothing
stopped the author.

Maintainer ruling (2026-12-08): in a debug resume with an operator edit, an author's change to an operator-edited
record is put back exactly as edited, whether it passed, failed or never ran, and recorded (operator_edit_restored in
validation_codes and the summary, restored_ids in the review packet). Removing one is refused as removing a locked
record is (obligation_removed). Every candidate is admitted through the candidate validator, so this holds in the
delta, the full repair and the divided merge. Fresh and reviewed runs carry no operator edit and are unchanged.
"""
from __future__ import annotations

from typing import Any

import pytest

from coordinare.services.environment_attempt import AttemptBudget
from coordinare.services.environment_operator_edit import (
    operator_edit_packet,
    restore_operator_edits,
)
from tests.unit.test_376_full_repair_retire_in_place import Author, _check, full_run

STUB = _check("install-build-app-image", "echo app-image-build-skipped-by-operator", timeout_seconds=60)
BUILD = ["bash", "-c", "docker build -t dettmore-platform:local . && docker image inspect dettmore-platform:local"]
CHECKS = [_check("version", "zog --version")]
EDIT = {"edited_ids": ["install-build-app-image"], "reason": "skip the app image build in this debug run",
        "records": {"install-build-app-image": STUB}}


def _reauthor(*, drop: bool = False) -> Any:
    """The generation 2 reply: the real image build back in place of the stub, the failed check rewritten in place."""
    def reply(proposal: dict[str, Any], criteria: list[str]) -> dict[str, Any]:
        proposal["install"] = [] if drop else [{**STUB, "argv": BUILD, "timeout_seconds": 3600}]
        proposal["checks"] = [{**check, "argv": ["bash", "-c", "zog --version --offline"]} for check in proposal["checks"]]
        proposal["criterion_checks"] = {criterion: ["version"] for criterion in criteria}
        return proposal
    return reply


def _budget(*, edit: dict[str, Any] | None = EDIT) -> AttemptBudget:
    budget = AttemptBudget()
    budget.retirable_checks = frozenset({"version"})
    budget.operator_edit = edit
    return budget


@pytest.mark.asyncio
@pytest.mark.parametrize("ran", ["never_ran", "failed"])
async def test_the_full_repair_puts_the_operator_stub_back_whatever_it_ran(ran: str) -> None:
    author = Author(_reauthor())
    budget = _budget()
    failed = ["version", "install-build-app-image"] if ran == "failed" else ["version"]
    manifest, _review = await full_run(author, budget=budget, checks=CHECKS, failed=failed, install=[STUB])

    assert len(author.contexts) == 1 and budget.schema_repairs == 0
    [install] = manifest.install
    assert install.model_dump(mode="json") == STUB
    assert "operator_edit_restored" in budget.validation_codes
    assert budget.summary()["operator_edit_restored"] == ["install-build-app-image"]
    [review] = author.reviews
    assert review["operator_edits"]["restored_ids"] == ["install-build-app-image"]


@pytest.mark.asyncio
async def test_removing_an_operator_edited_record_is_refused() -> None:
    author = Author(_reauthor(drop=True), _reauthor())
    budget = _budget()
    manifest, _review = await full_run(author, budget=budget, checks=CHECKS, failed=["version"], install=[STUB])

    assert len(author.contexts) == 2 and budget.schema_repairs == 1
    assert "install-build-app-image" in author.corrections[0] and "obligation_removed" in author.corrections[0]
    assert [command.model_dump(mode="json") for command in manifest.install] == [STUB]


@pytest.mark.asyncio
async def test_without_an_operator_edit_the_authors_change_stands() -> None:
    author = Author(_reauthor())
    budget = _budget(edit=None)
    manifest, _review = await full_run(author, budget=budget, checks=CHECKS, failed=["version"], install=[STUB])

    assert manifest.install[0].argv == BUILD
    assert not budget.operator_edit_restored and "operator_edit_restored" not in budget.validation_codes


def test_service_commands_and_checks_are_put_back_and_a_missing_record_is_named() -> None:
    health = {"id": "db-health", "argv": ["pg-ready-stub"], "cwd": "{repo}", "env": {}, "depends_on": [],
              "required": True, "scope": [], "timeout_seconds": 30}
    edit = {"edited_ids": ["db-health", "env-check-app-image", "install-build-app-image"], "reason": "debug",
            "records": {"db-health": health, "env-check-app-image": _check("env-check-app-image", "echo stub"),
                        "install-build-app-image": STUB}}
    candidate: dict[str, Any] = {
        "install": [],
        "checks": [_check("env-check-app-image", "docker image inspect dettmore-platform:local")],
        "services": [{"id": "db", "health": {**health, "argv": ["pg_isready", "-h", "127.0.0.1"]}}]}
    restored, missing = restore_operator_edits(candidate, edit)
    assert restored == ["db-health", "env-check-app-image"] and missing == ["install-build-app-image"]
    assert candidate["services"][0]["health"] == health
    assert candidate["checks"] == [edit["records"]["env-check-app-image"]]
    assert restore_operator_edits(candidate, None) == ([], [])


def test_the_validator_puts_the_stub_back_in_a_delta_too() -> None:
    """The delta's applied candidate and the divided merge's candidate are admitted by the same validator entry."""
    from types import SimpleNamespace

    from coordinare.services import environment_discovery as discovery_module

    validator = discovery_module._CandidateValidator.__new__(discovery_module._CandidateValidator)
    validator.budget = SimpleNamespace(operator_edit=EDIT, operator_edit_restored=set(),  # type: ignore[assignment]
                                       validation_codes=[], repair_delta=True)
    data: dict[str, Any] = {"install": [{**STUB, "argv": BUILD}], "checks": [], "services": []}
    validator.restore_operator_edits(data)
    assert data["install"] == [STUB] and validator.budget.operator_edit_restored == {"install-build-app-image"}


def test_the_packet_names_restored_ids_only_when_there_are_some() -> None:
    assert "restored_ids" not in operator_edit_packet(EDIT)["operator_edits"]
    assert operator_edit_packet(EDIT, {"install-build-app-image", "other"})["operator_edits"]["restored_ids"] == [
        "install-build-app-image"]
    assert operator_edit_packet(None, {"x"}) == {}
