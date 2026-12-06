"""Dettmore resume-012j: a retirement beside the author's own -r1 replacement was converted as a rewrite.

Generation 0 failed seven checks that were wrong in themselves. The first delta author retired five of them with
their argv edited (required false) and added a replacement for each under the id the retirement guidance suggests
(env-check-ruby-r1, c00-bundle-check-r1, ...), but left each retired id in a criterion beside its replacement, in two
requirements the delta carried from its base, and in the carried depends_on of the c01 checks. retire_rewrites read a
retirement still mapped as an unfinished one and converted the edited retirement as a rewrite: a required -r2 that
ran the edited command took over the mappings. env-check-ruby-r2 ran ``ruby -e 'modules %w(yaml openssl)'``, the
NameError the retirement was for. The review rejected the delta, and its revision was held to every -r1 and every
-r2: told an -r2 it never wrote was removed, it made -r2 a copy of -r1 (duplicate_command_content), retired its own
-r1 (obligation_removed), and spent all sixteen corrections. Later, a retirement it copied exactly kept the c01
dependents on the retired ids (obligation_removed: a retired check must leave its obligations to new checks), since
only a converted rewrite moved them.

A retirement beside the author's own ``<id>-rN`` replacement is now a retirement the author made: it is put back as it
ran, and that replacement takes over every criterion, requirement and dependent still naming it. Nothing is minted.
A retirement with no replacement of the author's own is converted as before (nare-native-024).
"""
from __future__ import annotations

import json
from typing import Any

import pytest

from coordinare.services.environment_attempt import AttemptBudget
from coordinare.services.environment_delta import retire_rewrites
from tests.unit.test_353_delta_repair import delta_run

# The executed record of a failed check, as the base manifest ran it.
RAN = {"id": "env-check-tool", "argv": ["bash", "-c", "tool -v | grep -F 3.4.2; tool -e 'puts :modules-ok'"],
       "cwd": "{repo}", "env": {}, "depends_on": [], "required": True, "scope": [], "timeout_seconds": 120.0}


def _candidate(retired: dict[str, Any]) -> dict[str, Any]:
    """The applied delta's shape: the retirement, the author's own -r1, a criterion naming both, a carried requirement
    and a carried consumer that still name the retired id."""
    return {
        "checks": [
            retired,
            {"id": "env-check-tool-r1", "argv": ["bash", "-c", "tool --version | grep -F 3.4.2"], "required": True},
            {"id": "env-check-bundle", "argv": ["bash", "-c", "bundle check"], "required": True},
            {"id": "c01-lint", "argv": ["bash", "-c", "bundle exec lint"], "depends_on": ["env-check-tool"],
             "required": True},
        ],
        "criterion_checks": {"S1": ["env-check-bundle", "env-check-tool", "env-check-tool-r1"], "S2": ["c01-lint"]},
        "requirements": [{"id": "req-toolchain", "description": "tool 3.4.2", "source": "README.md",
                          "checks": ["env-check-tool", "env-check-bundle"]}],
    }


def test_an_edited_retirement_beside_the_authors_replacement_is_handed_to_it() -> None:
    edited = {"id": "env-check-tool", "argv": ["bash", "-c", "tool --version | grep -F 3.4.2; tool -e 'modules %w(a)'"],
              "timeout_seconds": 60, "required": False}
    result = retire_rewrites({"env-check-tool": RAN}, _candidate(edited), keep_retirements=True)

    checks = {item["id"]: item for item in result.candidate["checks"]}
    assert checks["env-check-tool"] == {**RAN, "required": False}
    assert not any(identifier.startswith("env-check-tool-r") and identifier != "env-check-tool-r1" for identifier in checks)
    assert result.renamed == {"env-check-tool": "env-check-tool-r1"} and result.restored == ("env-check-tool",)
    # The replacement is listed once where it already sat beside the retired check.
    assert result.candidate["criterion_checks"] == {"S1": ["env-check-bundle", "env-check-tool-r1"], "S2": ["c01-lint"]}
    assert result.candidate["requirements"][0]["checks"] == ["env-check-tool-r1", "env-check-bundle"]
    assert checks["c01-lint"]["depends_on"] == ["env-check-tool-r1"]


def test_an_exact_retirement_beside_the_authors_replacement_leaves_it_the_dependents() -> None:
    """The revision's retirement, copied exactly, was refused for the c01 checks still depending on it."""
    result = retire_rewrites({"env-check-tool": RAN}, _candidate({**RAN, "required": False}), keep_retirements=True)

    checks = {item["id"]: item for item in result.candidate["checks"]}
    assert checks["env-check-tool"] == {**RAN, "required": False} and result.restored == ()
    assert result.renamed == {"env-check-tool": "env-check-tool-r1"}
    assert checks["c01-lint"]["depends_on"] == ["env-check-tool-r1"]
    assert result.candidate["requirements"][0]["checks"] == ["env-check-tool-r1", "env-check-bundle"]


def test_a_mapped_retirement_with_no_replacement_of_its_own_is_still_converted() -> None:
    """nare-native-024: the author marked the check retired, kept every mapping and wrote no replacement; its rewrite
    is the new check."""
    candidate = _candidate({**RAN, "argv": ["bash", "-c", "tool --version"], "required": False})
    candidate["checks"] = [item for item in candidate["checks"] if item["id"] != "env-check-tool-r1"]
    candidate["criterion_checks"]["S1"] = ["env-check-bundle", "env-check-tool"]
    result = retire_rewrites({"env-check-tool": RAN}, candidate, keep_retirements=True)

    checks = {item["id"]: item for item in result.candidate["checks"]}
    assert result.renamed == {"env-check-tool": "env-check-tool-r1"}
    assert checks["env-check-tool-r1"]["argv"] == ["bash", "-c", "tool --version"]
    assert checks["env-check-tool-r1"]["required"] is True


@pytest.mark.asyncio
async def test_a_delta_retirement_left_in_carried_mappings_mints_no_second_replacement() -> None:
    """Through the delta's own admission: the base requirement the delta carries still names the retired check."""
    from tests.unit.test_353_discovery_repair import assessment, candidate

    async def chat(messages: Any) -> str:
        context = json.loads(messages[1]["content"])
        if "manifest" in context:
            return json.dumps(assessment(candidate()))
        mapping = {criterion["id"]: ["version", "version-r1"]
                   for criterion in context["scope_contract"]["definition"]["criteria"]}
        return json.dumps({"manifest_delta": {"criterion_checks": mapping, "checks": [
            {"id": "version", "argv": ["zog", "-v", "--modules"], "required": False},
            {"id": "version-r1", "argv": ["zog", "--version", "--offline"]}]}, "finding_responses": []})

    budget = AttemptBudget()
    budget.retirable_checks = frozenset({"version"})
    manifest, _review = await delta_run(chat, budget=budget, executed=True)

    assert budget.schema_repairs == 0 and budget.delta_fallback is False and budget.repair_delta is True
    checks = {check.id: check for check in manifest.checks}
    assert checks["version"].required is False and checks["version"].argv == ["zog", "--version"]
    assert "version-r2" not in checks and checks["version-r1"].argv == ["zog", "--version", "--offline"]
    assert all(ids == ["version-r1"] for ids in manifest.criterion_checks.values())
    assert [requirement.checks for requirement in manifest.requirements] == [["version-r1"]]
