"""Dettmore resume-012k: two failed checks rewritten to the same command were each minted a replacement.

Generation 0 failed env-check-bundle and c00-bundle-check. The delta author's first reply rewrote both in place to the
same ``bundle check`` from the cache root. retire_rewrites retired each and minted a replacement for each,
env-check-bundle-r1 and c00-bundle-check-r1, which ran the same argv, cwd, env and scope, so the first correction was
duplicate_command_content naming two ids the author had never written ("the daemon renames ids? Unknown", its
reasoning read). It kept env-check-bundle-r1 and retired c00-bundle-check with no replacement of its own, so the
failed manifest's criterion S9f138 and four c00 checks still named c00-bundle-check. Twelve of its remaining
corrections were scope_required_check_mapping on S9f138, or a retired check still depended on, until the delta held.

A rewrite running a command this conversion already made a replacement for now reuses that replacement: one check
takes over both retired checks' mappings and dependents, with both dependency lists and the longer timeout, as the
duplicate correction would have asked.
"""
from __future__ import annotations

from typing import Any

import pytest

from coordinare.services.environment_attempt import AttemptBudget
from coordinare.services.environment_delta import retire_rewrites
from tests.unit.test_376_full_repair_retire_in_place import Author, _check, full_run

REWRITE = {"argv": ["bash", "-c", "bundle check"], "cwd": "{cache}", "scope": [],
           "env": {"BUNDLE_GEMFILE": "{cache}/Gemfile", "BUNDLE_PATH": "{cache}/opt/bundle"}}


def _ran(identifier: str, script: str, timeout: float) -> dict[str, Any]:
    return {"id": identifier, "argv": ["bash", "-c", script], "cwd": "{repo}", "env": {}, "depends_on": [],
            "required": True, "scope": [], "timeout_seconds": timeout}


def test_two_rewrites_to_one_command_share_one_replacement() -> None:
    originals = {"env-check-bundle": _ran("env-check-bundle", "bundle check && bundle exec ruby -e 1", 300.0),
                 "c00-bundle-check": _ran("c00-bundle-check", "bundle check", 120.0)}
    candidate = {
        "checks": [
            {"id": "env-check-bundle", **REWRITE, "timeout_seconds": 120, "required": True},
            {"id": "c00-bundle-check", **REWRITE, "depends_on": ["env-check-ruby"], "timeout_seconds": 300,
             "required": True},
            {"id": "env-check-ruby", "argv": ["bash", "-c", "ruby --version"], "required": True},
            {"id": "c00-rubocop", "argv": ["bash", "-c", "bundle exec rubocop"], "depends_on": ["c00-bundle-check"],
             "required": True},
        ],
        "criterion_checks": {"S9f138e018ef62d8a": ["c00-bundle-check", "env-check-ruby"]},
        "requirements": [{"id": "req-bundle-gems", "description": "bundle", "source": "Gemfile",
                          "checks": ["env-check-bundle"]}],
    }
    result = retire_rewrites(originals, candidate, keep_retirements=True)

    checks = {item["id"]: item for item in result.candidate["checks"]}
    assert result.renamed == {"env-check-bundle": "env-check-bundle-r1", "c00-bundle-check": "env-check-bundle-r1"}
    assert "c00-bundle-check-r1" not in checks
    replacement = checks["env-check-bundle-r1"]
    assert replacement["required"] is True and replacement["argv"] == REWRITE["argv"]
    assert replacement["depends_on"] == ["env-check-ruby"] and replacement["timeout_seconds"] == 300
    assert checks["env-check-bundle"] == {**originals["env-check-bundle"], "required": False}
    # A retirement keeps a longer timeout its rewrite asked for, as before.
    assert checks["c00-bundle-check"] == {**originals["c00-bundle-check"], "required": False, "timeout_seconds": 300}
    assert result.candidate["criterion_checks"] == {"S9f138e018ef62d8a": ["env-check-bundle-r1", "env-check-ruby"]}
    assert result.candidate["requirements"][0]["checks"] == ["env-check-bundle-r1"]
    assert checks["c00-rubocop"]["depends_on"] == ["env-check-bundle-r1"]


def test_a_replacement_the_author_wrote_is_left_as_written() -> None:
    """nare-native-026 stands: an author's own copy of the rewrite takes over, unchanged."""
    originals = {"c00-bundle-check": _ran("c00-bundle-check", "bundle check", 120.0)}
    own = {"id": "c00-bundle-cache", **REWRITE, "timeout_seconds": 60, "required": True}
    candidate = {"checks": [{"id": "c00-bundle-check", **REWRITE, "depends_on": ["x"], "timeout_seconds": 300,
                             "required": True}, own]}
    result = retire_rewrites(originals, candidate, keep_retirements=True)
    assert result.renamed == {"c00-bundle-check": "c00-bundle-cache"}
    assert {item["id"]: item for item in result.candidate["checks"]}["c00-bundle-cache"] == own


@pytest.mark.asyncio
async def test_a_full_repair_rewriting_two_failed_checks_alike_is_admitted_without_a_correction() -> None:
    def reply(proposal: dict[str, Any], criteria: list[str]) -> dict[str, Any]:
        proposal["checks"] = [{**check, "argv": ["bash", "-c", "zog check --offline"]} for check in proposal["checks"]]
        proposal["criterion_checks"] = {criterion: ["version", "version-deep"] for criterion in criteria}
        return proposal

    author = Author(reply)
    budget = AttemptBudget()
    budget.retirable_checks = frozenset({"version", "version-deep"})
    manifest, _review = await full_run(author, budget=budget, failed=["version", "version-deep"],
                                       checks=[_check("version", "zog --version"),
                                               _check("version-deep", "zog --version --deep")])

    assert budget.schema_repairs == 0 and len(author.contexts) == 1
    checks = {check.id: check for check in manifest.checks}
    assert checks["version"].required is False and checks["version-deep"].required is False
    assert "version-deep-r1" not in checks and checks["version-r1"].required is True
    assert all(ids == ["version-r1"] for ids in manifest.criterion_checks.values())
    assert [requirement.checks for requirement in manifest.requirements] == [["version-r1"]]
    assert budget.retired_in_place == {"version": "version-r1", "version-deep": "version-r1"}
