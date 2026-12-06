"""Dettmore resume-012k: the full repair was refused twelve times for rewriting sixteen passing commands.

The delta held and fell back to the full repair, whose author re-authored every record: env-check-node became
``bash -lc 'node --version && npm --version'``, the postgres-pg17 health check a different loop, c00-qa-seed another
command, and so on, though each had run and passed. Each correction was execution_command_changed naming them; the
author guessed at variants from its own earlier answers until its sixteen corrections ran out.

Maintainer ruling (2026-12-06): in the full repair, a passing executed check or service command whose content the
author changed is put back exactly as it ran, as the divided merge already does (restore_execution_commands,
e2e-25), and recorded (execution_command_restored, restored_commands, daemon_restored_records for review). It
supersedes the 2026-11-29 clause that any other fixed command is still refused, for passing commands only: a failed
retirable check follows the retirement rules, and any other executed command (one that never passed) is still
refused. A removed passing record is not put back: the obligation rules still refuse it, as the merge's restore does.
"""
from __future__ import annotations

import json
from typing import Any

import pytest
from coordinare_service_inference import environment as env

from coordinare.services.environment_attempt import AttemptBudget
from coordinare.services.environment_obligations import passed_command_ids
from tests.unit.env_manifest_fixture import reviewed_metadata, verification_output
from tests.unit.test_376_full_repair_retire_in_place import Author, _check, full_run

NODE = "set -euo pipefail; node -v | grep -E '^v22'; npm -v; tailwindcss --help > /dev/null && echo tailwind-ok"


def _reauthor(*, drop: str | None = None, change: tuple[str, ...] = ("env-check-node",)) -> Any:
    """The full repair's reply: every named passing check re-authored (bash -lc), the failed check rewritten in place."""
    def reply(proposal: dict[str, Any], criteria: list[str]) -> dict[str, Any]:
        checks = []
        for check in proposal["checks"]:
            if check["id"] == drop:
                continue
            if check["id"] in change:
                check = {**check, "argv": ["bash", "-lc", "node --version && npm --version"], "timeout_seconds": 60}
            elif check["id"] == "version":
                check = {**check, "argv": ["bash", "-c", "zog --version --offline"]}
            checks.append(check)
        proposal["checks"] = checks
        proposal["criterion_checks"] = {criterion: ["version"] for criterion in criteria}
        return proposal
    return reply


def _budget() -> AttemptBudget:
    budget = AttemptBudget()
    budget.retirable_checks = frozenset({"version"})
    budget.passed_commands = frozenset({"env-check-node"})
    return budget


CHECKS = [_check("version", "zog --version"), _check("env-check-node", NODE, timeout_seconds=120)]


@pytest.mark.asyncio
async def test_a_changed_passing_check_is_put_back_as_it_ran() -> None:
    author = Author(_reauthor())
    budget = _budget()
    manifest, _review = await full_run(author, budget=budget, checks=CHECKS, failed=["version"],
                                       passed=("env-check-node",))

    assert len(author.contexts) == 1 and budget.schema_repairs == 0
    checks = {check.id: check for check in manifest.checks}
    assert checks["env-check-node"].model_dump(mode="json") == {**CHECKS[1], "required": True}
    # The failed check is still retired and replaced by its rewrite, not restored.
    assert checks["version"].required is False and checks["version-r1"].argv == ["bash", "-c", "zog --version --offline"]
    assert "execution_command_restored" in budget.validation_codes and budget.restored_commands == {"env-check-node"}
    assert budget.summary()["restored_commands"] == ["env-check-node"]
    [review] = author.reviews
    assert "env-check-node" in review["daemon_restored_records"]


@pytest.mark.asyncio
async def test_a_removed_passing_check_is_still_refused() -> None:
    author = Author(_reauthor(drop="env-check-node"), _reauthor())
    budget = _budget()
    manifest, _review = await full_run(author, budget=budget, checks=CHECKS, failed=["version"],
                                       passed=("env-check-node",))

    assert len(author.contexts) == 2 and budget.schema_repairs == 1
    assert "env-check-node" in author.corrections[0]
    assert "env-check-node" in {check.id for check in manifest.checks}


@pytest.mark.asyncio
async def test_an_executed_check_that_never_passed_is_still_refused_when_changed() -> None:
    """The rule restores passing commands only: without a pass on record the change is refused, as before."""
    author = Author(_reauthor(), _reauthor(change=()))
    budget = _budget()
    budget.passed_commands = frozenset()
    await full_run(author, budget=budget, checks=CHECKS, failed=["version"], passed=("env-check-node",))

    assert len(author.contexts) == 2 and "execution_command_changed" in author.corrections[0]
    assert not budget.restored_commands


def _history(results: dict[str, str]) -> tuple[list[dict[str, Any]], str]:
    manifest = env.EnvironmentManifest.model_validate(reviewed_metadata(checks=[
        {"id": identifier, "argv": ["bash", "-c", identifier]} for identifier in results])["environment_manifest"])
    report = json.loads(verification_output(manifest.model_dump()))
    for result in report["results"]:
        status = results[result["id"]]
        result.update(status=status, exit_code={"pass": 0, "fail": 1}.get(status), duration_seconds=1)
    entry = {"manifest_digest": manifest.digest(), "manifest": manifest.model_dump(mode="json"), "report": report}
    return [entry], manifest.source_commit


def test_passing_commands_are_those_that_passed_and_never_failed() -> None:
    first, commit = _history({"env-check-node": "pass", "c00-bundle-check": "fail", "c00-qa-seed": "pass"})
    assert passed_command_ids(first, source_commit=commit) == {"env-check-node", "c00-qa-seed"}
    second, _commit = _history({"env-check-node": "pass", "c00-bundle-check": "fail", "c00-qa-seed": "fail"})
    assert passed_command_ids([*first, *second], source_commit=commit) == {"env-check-node"}
