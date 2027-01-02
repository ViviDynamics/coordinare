"""Dettmore resume-056h: a correction did not say the daemon had put a passing install back.

The delta fell back to the full repair. Its author moved a passing install's tools from one cache directory to
another and pointed activation at the new one. The daemon put the install back as it ran (a passing command may not
change), so nothing created the new directory, and the candidate was refused with activation_path_uncreated. The
correction named the directory and nothing else. The author's own reply still showed an install creating it, so it sent
the same reply again, and the repeat ended an attempt that had run for almost five hours.

A correction for a candidate whose admission restored commands now names them and shows each as it ran. All ids below
are synthetic.
"""
from __future__ import annotations

import json
from typing import Any

import pytest
from coordinare_service_inference import environment as env

from coordinare.services.environment_attempt import AttemptBudget
from coordinare.services.environment_obligations import (
    RESTORED_RECORD_CHARS,
    RESTORED_RECORDS_SHOWN,
    executed_records,
)
from tests.unit.test_376_full_repair_retire_in_place import Author, _check, full_run

TOOLS = _check("install-tools", "mkdir -p {cache}/bin && zog-tools fetch --into {cache}/bin", timeout_seconds=300)
CHECKS = [_check("version", "zog --version")]
ACTIVATION = {"path": ["{cache}/bin"], "env": {}}


def _move_tools(*, activation: str) -> Any:
    """The full repair's reply: the passing install now writes to tools/bin, and activation names ``activation``."""
    def reply(proposal: dict[str, Any], criteria: list[str]) -> dict[str, Any]:
        moved = "mkdir -p {cache}/tools/bin && zog-tools fetch --into {cache}/tools/bin"
        proposal["install"] = [{**TOOLS, "argv": ["bash", "-c", moved]}]
        proposal["activation"] = {"path": [activation], "env": {}}
        proposal["checks"] = [{**check, "argv": ["bash", "-c", "zog --version --offline"]} for check in proposal["checks"]]
        proposal["criterion_checks"] = {criterion: ["version"] for criterion in criteria}
        return proposal
    return reply


def _budget() -> AttemptBudget:
    budget = AttemptBudget()
    budget.retirable_checks = frozenset({"version"})
    budget.passed_commands = frozenset({"install-tools"})
    return budget


@pytest.mark.asyncio
async def test_the_correction_names_the_install_the_daemon_put_back_and_shows_it_as_it_ran() -> None:
    author = Author(_move_tools(activation="{cache}/tools/bin"), _move_tools(activation="{cache}/bin"))
    budget = _budget()
    manifest, _review = await full_run(author, budget=budget, checks=CHECKS, failed=["version"],
                                       passed=("install-tools",), install=[TOOLS], activation=ACTIVATION)

    # One correction was enough: the second reply keeps the install's own directory in activation.
    assert len(author.contexts) == 2 and budget.schema_repairs == 1
    [correction] = author.corrections
    errors = {error["code"]: error for error in json.loads(correction)["validation_errors"]}
    assert errors["activation_path_uncreated"]["activation_path"] == ["{cache}/tools/bin"]
    restored = errors["passing_command_restored"]
    assert restored["command_ids"] == ["install-tools"]
    assert restored["fixed_records"] == {"install-tools": TOOLS}
    assert "put each command in command_ids back exactly as it ran" in restored["guidance"]
    assert "must name a directory these commands create" in restored["guidance"]
    [install] = manifest.install
    assert install.model_dump(mode="json") == TOOLS and manifest.activation.path == ["{cache}/bin"]
    assert "passing_command_restored" in budget.validation_codes


@pytest.mark.asyncio
async def test_an_admitted_candidate_carries_no_restored_note_into_a_later_correction() -> None:
    """The restoration is named with the refusal it led to, and not again after a candidate was admitted."""
    author = Author(_move_tools(activation="{cache}/bin"))
    budget = _budget()
    await full_run(author, budget=budget, checks=CHECKS, failed=["version"], passed=("install-tools",),
                   install=[TOOLS], activation=ACTIVATION)

    assert len(author.contexts) == 1 and budget.schema_repairs == 0
    assert budget.restored_commands == {"install-tools"}
    assert "passing_command_restored" not in budget.validation_codes


def _manifest(install: list[dict[str, Any]], checks: list[dict[str, Any]]) -> env.EnvironmentManifest:
    from tests.unit.test_351_environment_discovery import candidate

    data = candidate()
    data["install"], data["checks"] = install, checks
    data["requirements"] = [{**data["requirements"][0], "checks": [check["id"] for check in checks]}]
    return env.EnvironmentManifest.model_validate(data)


def test_restored_records_are_the_latest_execution_installs_first_and_bounded() -> None:
    first = _manifest([_check("install-b", "zog-b --old")], [_check("a-check", "zog a")])
    second = _manifest([_check("install-b", "zog-b --new")], [_check("a-check", "zog a")])
    shown = executed_records([first, second], {"install-b", "a-check", "unknown"})
    assert list(shown) == ["install-b", "a-check"]
    assert shown["install-b"]["argv"] == ["bash", "-c", "zog-b --new"]

    many = _manifest([_check(f"install-{index:02}", f"zog {index}") for index in range(RESTORED_RECORDS_SHOWN + 4)],
                     [_check("a-check", "zog a")])
    ids = {command.id for command in many.install}
    assert len(executed_records([many], ids)) == RESTORED_RECORDS_SHOWN

    long = _manifest([_check("install-long", "x" * (RESTORED_RECORD_CHARS // 8)), _check("install-short", "zog")],
                     [_check("a-check", "zog a")])
    assert "install-short" in executed_records([long], {"install-long", "install-short"})


def _merge_validator(executed: env.EnvironmentManifest) -> Any:
    """A candidate validator whose first admission restores an install and refuses for the global author."""
    from coordinare.services import environment_discovery as discovery_module
    from coordinare.services.environment_attempt import EnvironmentDiscoveryError

    class Refusing(discovery_module._CandidateValidator):
        calls = 0

        def retire_rewrites(self, data: dict[str, Any]) -> None:
            return None

        def __call__(self, data: dict[str, Any]) -> Any:
            type(self).calls += 1
            if type(self).calls == 1:
                self.restored_now.add("install-tools")
                message = "required obligation coverage removed: requirement req-tool must still list checks toolchain"
                raise EnvironmentDiscoveryError(message, code="obligation_removed", global_owned=True)
            self.restored_now = set()
            return data

    validator = object.__new__(Refusing)
    validator.restored_now, validator.group_sources = set(), {}
    validator.reviewed, validator.kept_restored = None, set()
    validator.budget = AttemptBudget()
    validator.budget.executed_manifests = [executed]
    return validator


@pytest.mark.asyncio
async def test_the_divided_merge_names_restored_commands_to_the_global_author(monkeypatch: pytest.MonkeyPatch) -> None:
    """The run's own path: the merged candidate was refused for the global author to correct."""
    from tests.unit.test_353_sharded_executable import merge_with

    validator = _merge_validator(_manifest([TOOLS], [_check("a-check", "zog a")]))
    _merged, _build, phases, messages = await merge_with(monkeypatch, validator)

    assert phases == [1, 1]
    corrections = [json.loads(message["content"]) for message in messages[2:] if message["role"] == "user"]
    [correction] = [item for item in corrections if "validation_errors" in item]
    errors = {error["code"]: error for error in correction["validation_errors"]}
    assert errors["passing_command_restored"]["command_ids"] == ["install-tools"]
    assert errors["passing_command_restored"]["fixed_records"] == {"install-tools": TOOLS}
    # Taken with the refusal it explains.
    assert validator.restored_feedback() == []


def test_a_merge_refusal_keeps_what_the_merge_itself_put_back() -> None:
    from coordinare.services import environment_discovery as discovery_module

    executed = _manifest([TOOLS], [_check("a-check", "zog a")])
    validator = _merge_validator(executed)
    budget = AttemptBudget()
    budget.executed_manifests = [executed]
    merged = {"install": [TOOLS], "checks": [{**_check("a-check", "zog a --changed")}], "services": []}
    with pytest.raises(Exception, match="required obligation coverage removed"):
        discovery_module._merge_admit(merged, budget, validator)
    assert merged["checks"] == [_check("a-check", "zog a")]
    [note] = validator.restored_feedback()
    assert note["command_ids"] == ["a-check", "install-tools"]
    assert list(note["fixed_records"]) == ["install-tools", "a-check"]
