"""Dettmore resume-012t: the full repair re-authored every passing install, and review accepted it.

The generation 2 delta fell back to the full repair, whose author rewrote all eleven installs, though each had run and
passed in both earlier generations. install-images lost the digest that pinned its mailpit image, and
install-build-app-image went back to a real image build, undoing the operator's edit. The checks and service commands
it changed were put back as they ran, but installs were not.

Maintainer ruling (2026-12-06): in the full repair, a passing executed command, "install, check or service command",
whose content the author changed is put back exactly as it ran. Installs are now restored too, keeping a longer
timeout, and recorded like the rest (execution_command_restored, restored_commands, daemon_restored_records). An
install that never passed may still change, a new install may still be added, and the delta keeps its closure guard.
All ids below are synthetic.
"""
from __future__ import annotations

from typing import Any

import pytest

from coordinare.services.environment_attempt import AttemptBudget
from tests.unit.test_376_full_repair_retire_in_place import Author, _check, full_run

PINNED = "zog-images pull mail@sha256:74d609a42ec279aa63c6b4622a6fa9b5408d1ad5b1d76a1c4be40a265ce0863d --into {cache}"
INSTALL = [_check("install-images", PINNED, timeout_seconds=900),
           _check("install-tools", "zog-tools fetch --into {cache}", timeout_seconds=300)]
CHECKS = [_check("version", "zog --version")]


def _reauthor(*, add: bool = False) -> Any:
    """The full repair's reply: both installs re-authored (mail unpinned), the failed check rewritten in place."""
    def reply(proposal: dict[str, Any], criteria: list[str]) -> dict[str, Any]:
        proposal["install"] = [
            {**INSTALL[0], "argv": ["bash", "-c", "zog-images pull mail --into {cache}"], "timeout_seconds": 1800},
            {**INSTALL[1], "argv": ["bash", "-c", "zog-tools fetch --latest --into {cache}"]},
            *([_check("install-extra", "zog-extra fetch --into {cache}")] if add else [])]
        proposal["checks"] = [{**check, "argv": ["bash", "-c", "zog --version --offline"]} for check in proposal["checks"]]
        proposal["criterion_checks"] = {criterion: ["version"] for criterion in criteria}
        return proposal
    return reply


def _budget(passed: frozenset[str]) -> AttemptBudget:
    budget = AttemptBudget()
    budget.retirable_checks = frozenset({"version"})
    budget.passed_commands = passed
    return budget


@pytest.mark.asyncio
async def test_a_changed_passing_install_is_put_back_as_it_ran_keeping_a_longer_timeout() -> None:
    author = Author(_reauthor(add=True))
    budget = _budget(frozenset({"install-images", "install-tools"}))
    manifest, _review = await full_run(author, budget=budget, checks=CHECKS, failed=["version"],
                                       passed=("install-images", "install-tools"), install=INSTALL)

    assert len(author.contexts) == 1 and budget.schema_repairs == 0
    install = {command.id: command.model_dump(mode="json") for command in manifest.install}
    assert install["install-images"] == {**INSTALL[0], "timeout_seconds": 1800}
    assert install["install-tools"] == INSTALL[1]
    # A new install is the author's to add.
    assert "install-extra" in install
    assert budget.restored_commands == {"install-images", "install-tools"}
    assert "execution_command_restored" in budget.validation_codes
    [review] = author.reviews
    assert {"install-images", "install-tools"} <= set(review["daemon_restored_records"])


@pytest.mark.asyncio
async def test_an_install_that_never_passed_may_still_change() -> None:
    author = Author(_reauthor())
    budget = _budget(frozenset({"install-tools"}))
    manifest, _review = await full_run(author, budget=budget, checks=CHECKS, failed=["version"],
                                       passed=("install-tools",), install=INSTALL)

    install = {command.id: command for command in manifest.install}
    assert install["install-images"].argv == ["bash", "-c", "zog-images pull mail --into {cache}"]
    assert install["install-tools"].model_dump(mode="json") == INSTALL[1]
    assert budget.restored_commands == {"install-tools"}
