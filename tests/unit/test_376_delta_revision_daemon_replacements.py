"""Dettmore resume-012j: a delta revision was held to replacements the daemon made, which it had never seen.

The first delta's retire_edited converted retirements into required checks under derived ids (env-check-ruby-r2,
c00-bundle-check-r2, env-check-bundle-r1, ...) that took over the retired checks' criteria, requirements and
dependents. The admitted candidate's obligations held those ids. The review rejected the delta, and the revision
continued the author's conversation after the delta it had returned, which named none of them. Its first reply was
told "required obligation removed during repair: c00-bundle-check-r2, ..., env-check-ruby-r2" and "requirement
req-ruby-toolchain must keep checks env-check-ruby-r2"; it had no record of either. Unlike the full repair's, a delta's
conversions were also never recorded, so the review was not told which retirements the daemon made.

A delta's conversions are now recorded as the full repair's are (retired_in_place, daemon_retired_checks in review),
and the revision is shown each retirement as the daemon applied it, with the record of every replacement its own
delta did not write.
"""
from __future__ import annotations

import json
from typing import Any

import pytest

from coordinare.services.environment_attempt import AttemptBudget
from tests.unit.test_353_delta_repair import delta_run
from tests.unit.test_353_discovery_repair import assessment, candidate, finding_responses

REWRITE = ["zog", "--version", "--offline"]


@pytest.mark.asyncio
async def test_a_revision_is_shown_the_replacement_the_daemon_made_of_its_rewrite() -> None:
    reviews = ["revise", "accept"]
    revisions: list[dict[str, Any]] = []
    packets: list[dict[str, Any]] = []

    async def chat(messages: list[dict[str, str]]) -> str:
        context = json.loads(messages[1]["content"])
        if "manifest" in context:
            packets.append(context)
            verdict = reviews.pop(0)
            return json.dumps(assessment(candidate(), verdict, retained=verdict == "accept"))
        last = json.loads(messages[-1]["content"])
        criteria = [criterion["id"] for criterion in context["scope_contract"]["definition"]["criteria"]]
        if "delta_revision" not in last:
            # The failed check rewritten in place: the daemon retires it and mints version-r1 from the rewrite.
            return json.dumps({"manifest_delta": {"criterion_checks": {criterion: ["version"] for criterion in criteria},
                "checks": [{"id": "version", "argv": REWRITE, "required": True}]}, "finding_responses": []})
        revisions.append(last)
        record = last["delta_revision"]["daemon_replacement_records"]["version-r1"]
        return json.dumps({"manifest_delta": {"criterion_checks": {criterion: ["version-r1"] for criterion in criteria},
            "checks": [{"id": "version", "argv": ["zog", "--version"], "required": False}, record]},
            "finding_responses": finding_responses()})

    budget = AttemptBudget()
    budget.retirable_checks = frozenset({"version"})
    manifest, _review = await delta_run(chat, budget=budget, executed=True)

    assert budget.delta_revisions == 1 and budget.delta_fallback is False and budget.schema_repairs == 0
    assert "retired_in_place" in budget.validation_codes and budget.retired_in_place == {"version": "version-r1"}
    assert packets[0]["daemon_retired_checks"] == {"version": "version-r1"}
    [revision] = revisions
    shown = revision["delta_revision"]
    assert shown["daemon_retired_checks"] == {"version": "version-r1"}
    assert shown["daemon_replacement_records"]["version-r1"]["argv"] == REWRITE
    assert shown["daemon_replacement_records"]["version-r1"]["required"] is True
    assert "daemon_retired_checks maps each failed check" in revision["instruction"]
    checks = {check.id: check for check in manifest.checks}
    assert checks["version"].required is False and checks["version-r1"].argv == REWRITE


@pytest.mark.asyncio
async def test_a_revision_of_a_delta_that_converted_nothing_is_shown_no_replacements() -> None:
    reviews = ["revise", "accept"]
    revisions: list[dict[str, Any]] = []

    async def chat(messages: list[dict[str, str]]) -> str:
        context = json.loads(messages[1]["content"])
        if "manifest" in context:
            verdict = reviews.pop(0)
            return json.dumps(assessment(candidate(), verdict, retained=verdict == "accept"))
        last = json.loads(messages[-1]["content"])
        if "delta_revision" in last:
            revisions.append(last)
        mapping = {criterion["id"]: ["version"] for criterion in context["scope_contract"]["definition"]["criteria"]}
        return json.dumps({"manifest_delta": {"criterion_checks": mapping, "checks": [
            {"id": "version", "argv": ["zog", "--version"], "required": True, "timeout_seconds": 600}]},
            "finding_responses": finding_responses() if "delta_revision" in last else []})

    await delta_run(chat, budget=AttemptBudget())

    [revision] = revisions
    assert "daemon_retired_checks" not in revision["delta_revision"]
    assert "daemon_retired_checks" not in revision["instruction"]
