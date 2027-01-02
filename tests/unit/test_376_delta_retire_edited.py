"""nare-native-024: a delta author rewrote a failed check in place ten times, though each correction said to retire it.

Five checks had failed because they were wrong. Retiring one means keeping it exactly as it ran, no longer required,
and adding a new required check for its obligations; the author kept editing the check itself until the attempt ran
out of schema corrections. A rewrite of a check that failed and never passed can only be that retirement, so the
daemon makes it: the executed record stays, retired, and the rewrite becomes a new required check that takes over its
mappings and dependents. The independent review still judges the replacement.
"""
from __future__ import annotations

import copy
import json
from typing import Any

import pytest

from coordinare.services.environment_attempt import AttemptBudget
from tests.unit.test_353_delta_repair import delta_run


def _rewrite_in_place(*, required: bool) -> tuple[list[str], Any]:
    from tests.unit.test_353_discovery_repair import assessment, candidate

    kinds: list[str] = []

    async def chat(messages: Any) -> str:
        context = json.loads(messages[1]["content"])
        if "manifest" in context:
            return json.dumps(assessment(candidate()))
        kinds.append("delta" if "repair_delta" in context else "full")
        mapping = {criterion["id"]: ["version"] for criterion in context["scope_contract"]["definition"]["criteria"]}
        return json.dumps({"manifest_delta": {"criterion_checks": mapping, "checks": [
            {"id": "version", "argv": ["zog", "--version", "--quiet"], "required": required}]}, "finding_responses": []})

    return kinds, chat


@pytest.mark.asyncio
@pytest.mark.parametrize("required", [False, True], ids=["marked-retired", "kept-required"])
async def test_a_failed_check_rewritten_in_place_is_retired_and_replaced(required: bool) -> None:
    kinds, chat = _rewrite_in_place(required=required)
    budget = AttemptBudget()
    budget.retirable_checks = frozenset({"version"})
    manifest, _review = await delta_run(chat, budget=budget, executed=True)

    assert kinds == ["delta"] and budget.schema_repairs == 0 and budget.delta_fallback is False
    checks = {check.id: check for check in manifest.checks}
    previous = checks["version"]
    assert previous.required is False and previous.argv != ["zog", "--version", "--quiet"]
    replacement = checks["version-r1"]
    assert replacement.required is True and replacement.argv == ["zog", "--version", "--quiet"]
    assert all("version" not in ids and "version-r1" in ids for ids in manifest.criterion_checks.values())
    assert all("version" not in requirement.checks for requirement in manifest.requirements)


@pytest.mark.asyncio
async def test_a_check_that_may_not_be_retired_is_not_converted() -> None:
    """Without a failed execution the check is not retirable: its rewrite is still refused, never converted."""
    from coordinare.services.environment_attempt import EnvironmentDiscoveryError

    kinds, chat = _rewrite_in_place(required=True)
    budget = AttemptBudget()
    with pytest.raises(EnvironmentDiscoveryError) as held:
        await delta_run(chat, budget=budget, executed=True)
    assert held.value.code == "attempt_schema_limit"
    assert kinds[0] == "delta" and budget.schema_repairs == budget.max_schema_repairs


@pytest.mark.asyncio
async def test_a_rewrite_the_author_also_added_under_its_own_id_reuses_that_replacement() -> None:
    """nare-native-026: the author rewrote the check in place and added the same command as its own replacement; a
    second copy under a derived id was refused as duplicate content until the corrections ran out."""
    from tests.unit.test_353_discovery_repair import assessment, candidate

    async def chat(messages: Any) -> str:
        context = json.loads(messages[1]["content"])
        if "manifest" in context:
            return json.dumps(assessment(candidate()))
        mapping = {criterion["id"]: ["version"] for criterion in context["scope_contract"]["definition"]["criteria"]}
        fixed = ["zog", "--version", "--quiet"]
        return json.dumps({"manifest_delta": {"criterion_checks": mapping, "checks": [
            {"id": "version", "argv": fixed, "required": False},
            {"id": "version-quiet", "argv": fixed, "required": False}]}, "finding_responses": []})

    budget = AttemptBudget()
    budget.retirable_checks = frozenset({"version"})
    manifest, _review = await delta_run(chat, budget=budget, executed=True)

    assert budget.schema_repairs == 0 and budget.delta_fallback is False
    checks = {check.id: check for check in manifest.checks}
    assert "version-r1" not in checks and checks["version"].required is False
    assert checks["version-quiet"].required is True
    assert all("version-quiet" in ids and "version" not in ids for ids in manifest.criterion_checks.values())


@pytest.mark.asyncio
async def test_a_retirement_with_changed_content_is_put_back_as_it_ran_beside_the_authors_replacement() -> None:
    """Maintainer ruling (2026-11-29), as in the full repair: a delta author that retires a failed check but changes
    it (nare-review-002 dropped check-uv-build's env) beside a mapped replacement of its own gets the retirement put
    back exactly as it ran. No derived replacement is minted, which would run the edited command, unmapped."""
    from tests.unit.test_353_discovery_repair import assessment, candidate

    async def chat(messages: Any) -> str:
        context = json.loads(messages[1]["content"])
        if "manifest" in context:
            return json.dumps(assessment(candidate()))
        mapping = {criterion["id"]: ["version-offline"] for criterion in context["scope_contract"]["definition"]["criteria"]}
        return json.dumps({"manifest_delta": {"criterion_checks": mapping, "checks": [
            {"id": "version", "argv": ["zog", "--version"], "env": {"ZOG_HOME": "{cache}"}, "required": False},
            {"id": "version-offline", "argv": ["zog", "--version", "--offline"]}],
            "requirements": [{"id": "tool", "description": "zog version 7", "source": context["scope_contract"][
                "definition"]["criteria"][0]["sources"][0], "checks": ["version-offline"]}]},
            "finding_responses": []})

    budget = AttemptBudget()
    budget.retirable_checks = frozenset({"version"})
    manifest, _review = await delta_run(chat, budget=budget, executed=True)

    assert budget.schema_repairs == 0 and budget.delta_fallback is False and budget.repair_delta is True
    checks = {check.id: check for check in manifest.checks}
    assert checks["version"].required is False and checks["version"].argv == ["zog", "--version"]
    assert checks["version"].env == {}
    assert not any(identifier.startswith("version-r") for identifier in checks)
    assert checks["version-offline"].required is True
    assert all(ids == ["version-offline"] for ids in manifest.criterion_checks.values())
    assert "retirement_restored" in budget.validation_codes


def test_the_global_part_keeps_a_retired_check_without_counting_it_removed() -> None:
    """nare-native-026: the divided build's global rules counted a retired, still declared check as a removed
    required record, though the candidate validator's lock keeps it; every global retirement was refused."""
    from types import SimpleNamespace

    from pydantic import ValidationError

    from coordinare.services import environment_discovery as discovery_module
    from coordinare.services.environment_admission import _validation_feedback
    from tests.unit.test_353_sharded_executable import global_part, make_criterion, scope_of

    merge = discovery_module._CandidateValidator.__new__(discovery_module._CandidateValidator)
    merge.discovery = SimpleNamespace(finding_responses=[])  # type: ignore[assignment]
    merge.construction = SimpleNamespace(budget=SimpleNamespace(scope_contract=scope_of([make_criterion(1)])),
                                         capabilities=SimpleNamespace(runtime=None, platform='linux/aarch64'))
    merge.required_ids = {'requirements': set(), 'checks': {'toolchain'}, 'install': set(), 'services': set()}
    merge.obligation_ledger = discovery_module._ObligationLedger()
    retired = global_part(checks=[{'id': 'toolchain', 'argv': ['true'], 'required': False},
                                  {'id': 'toolchain-r1', 'argv': ['true', 'fixed']}])
    merge.budget = SimpleNamespace(finding_ledger=None, executed_manifests=[], retirable_checks=frozenset({'toolchain'}))
    discovery_module._global_rules(merge)(copy.deepcopy(retired))
    # A check that may not be retired is still a removed obligation when it stops being required.
    merge.budget = SimpleNamespace(finding_ledger=None, executed_manifests=[], retirable_checks=frozenset())
    with pytest.raises(ValidationError) as caught:
        discovery_module._global_rules(merge)(copy.deepcopy(retired))
    assert {item['code'] for item in _validation_feedback(caught.value)} == {'global_obligation_removed'}


def test_a_retirement_resent_without_its_timeout_keeps_the_timeout_it_ran_with() -> None:
    """nare-native-031: after a correction the c00- author resent two retirements without timeout_seconds; the 180 s
    default replaced 1800 s and 300 s, retirement refused it at the merge, and the delta fell back. Both the author's
    own phase (retire_edited) and the merge's restoration now keep at least the executed timeout."""
    from types import SimpleNamespace

    from coordinare_service_inference.environment.models import EnvironmentManifest

    from coordinare.services.environment_delta import DeltaPlan
    from coordinare.services.environment_obligations import restore_execution_commands
    from tests.unit.test_351_environment_discovery import candidate

    ran = {"id": "c00-docker-sample", "argv": ["runner", "-m", "docker"], "required": True, "timeout_seconds": 1800}
    resent = {key: value for key, value in ran.items() if key != "timeout_seconds"} | {"required": False}
    plan = DeltaPlan(base=None, triage=SimpleNamespace(closure_ids=["c00-docker-sample"]),  # type: ignore[arg-type]
                     fixed=frozenset({"c00-docker-sample"}), retirable=frozenset({"c00-docker-sample"}))
    [kept] = plan.retire_edited({"checks": [ran]}, {"checks": [resent]})["checks"]
    assert kept == {**resent, "timeout_seconds": 1800}

    data = candidate()
    data["checks"] = [{**ran, "id": "version"}]
    executed = EnvironmentManifest.model_validate({**candidate(), "checks": [{**ran, "id": "version"}]})
    merged = {"checks": [{**resent, "id": "version"}]}
    assert restore_execution_commands(merged, [executed], frozenset({"version"})) == ["version"]
    assert merged["checks"] == [{**resent, "id": "version", "timeout_seconds": 1800}]
    # A longer timeout is the one change preservation allows, and it stays.
    longer = {"checks": [{**resent, "id": "version", "timeout_seconds": 2400}]}
    assert restore_execution_commands(longer, [executed], frozenset({"version"})) == []
