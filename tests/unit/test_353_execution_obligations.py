"""Actual execution freezes required command definitions across environment repairs."""

from __future__ import annotations

import copy
import json

import pytest
from coordinare_service_inference.environment.models import EnvironmentManifest

from coordinare.services.environment_attempt import EnvironmentDiscoveryError
from coordinare.services.environment_obligations import preserve_execution_obligations
from tests.unit.env_manifest_fixture import reviewed_metadata, verification_output


def contract():
    return EnvironmentManifest.model_validate(
        reviewed_metadata(
            checks=[
                {"id": "suite", "argv": ["quality-runner", "suite"]},
                {"id": "assets", "argv": ["artifact-check"]},
            ],
        )["environment_manifest"],
    )


def history(manifest, *, preflight=False, install_started=False, ran=("suite",)):
    """suite fails; every other id in ran executes and passes; the rest stay not_run."""
    report = json.loads(verification_output(manifest.model_dump()))
    for result in report["results"]:
        executed = not preflight and result["id"] in ran
        result.update(
            status="fail" if result["id"] == "suite" else ("pass" if executed else "not_run"),
            exit_code=(1 if result["id"] == "suite" else 0) if executed else None,
            duration_seconds=1 if executed else 0,
        )
    if install_started:
        report["results"].append(
            {
                "id": "install",
                "status": "pass",
                "required": True,
                "exit_code": 0,
                "duration_seconds": 1,
                "manifest_digest": manifest.digest(),
            },
        )
    return [
        {
            "manifest_digest": manifest.digest(),
            "manifest": manifest.model_dump(mode="json"),
            "report": report,
        },
    ]


@pytest.mark.parametrize(
    "field,value",
    [
        ("argv", ["quality-runner", "suite", "--omit", "failed-case"]),
        ("argv", ["true"]),
        ("cwd", "{repo}/other"),
        ("env", {"QUALITY_MODE": "ignore"}),
        ("depends_on", ["assets"]),
        ("scope", ["qa"]),
        ("required", False),
        ("timeout_seconds", 1),
    ],
)
def test_executed_required_definition_cannot_be_weakened(field, value):
    previous = contract()
    data = previous.model_dump()
    data["checks"][0][field] = value
    # Exercise the frozen-command guard directly even when schema admission
    # would already reject requiredness/scope weakening.
    changed = previous.model_copy(deep=True)
    changed.checks[0] = changed.checks[0].model_copy(update={field: value})
    with pytest.raises(EnvironmentDiscoveryError) as exc:
        preserve_execution_obligations(changed, history(previous))
    # Demotion is the retirement rule's; every other change is a correctable executed-command change.
    assert exc.value.code == ("obligation_removed" if field == "required" else "execution_command_changed")


def test_a_check_that_never_ran_stays_correctable_after_another_ran():
    """Dettmore e2e-46: ruby failed to install, so every c01 check stayed not_run, yet each was pinned with the wrong
    database port it exported; the reviewer named it in all 8 coverage revisions and no repair could change it. A
    check without a result has nothing to preserve; the ledger keeps it and the independent review judges the change."""
    previous = contract()
    data = previous.model_dump()
    data["checks"][1]["argv"] = ["artifact-check", "--port", "5439"]
    preserve_execution_obligations(EnvironmentManifest.model_validate(data), history(previous))
    with pytest.raises(EnvironmentDiscoveryError):
        preserve_execution_obligations(EnvironmentManifest.model_validate(data), history(previous, ran=("suite", "assets")))


def test_installer_execution_leaves_unrun_verification_correctable():
    data = contract().model_dump()
    data["install"] = [{"id": "install", "argv": ["provision-tools"]}]
    previous = EnvironmentManifest.model_validate(data)
    data = previous.model_dump()
    data["checks"][0]["argv"] = ["corrected-check"]
    preserve_execution_obligations(
        EnvironmentManifest.model_validate(data),
        history(previous, preflight=True, install_started=True),
    )


def test_template_preflight_before_any_command_may_correct_definitions():
    previous = contract()
    data = previous.model_dump()
    data["checks"][0]["argv"] = ["corrected-check"]
    preserve_execution_obligations(
        EnvironmentManifest.model_validate(data), history(previous, preflight=True),
    )


def test_environment_repairs_and_longer_deadline_preserve_the_command():
    previous = contract()
    data = previous.model_dump()
    data["checks"][0]["timeout_seconds"] += 30
    data["activation"] = {"path": ["{cache}/tools"], "env": {"TOOL_HOME": "{cache}/tools"}}
    data["install"] = [{"id": "install-tools", "argv": ["provision-tools", "{cache}/tools"]}]
    preserve_execution_obligations(EnvironmentManifest.model_validate(data), history(previous))


@pytest.mark.parametrize("phase", ["init", "start", "health", "stop"])
def test_required_service_lifecycle_definitions_are_pinned(phase):
    data = contract().model_dump()
    data["services"] = [
        {
            "id": "backend",
            "required": True,
            **{
                p: {"id": "backend-" + p, "argv": ["backend-tool", p]}
                for p in ["init", "start", "health", "stop"]
            },
        },
    ]
    previous = EnvironmentManifest.model_validate(data)
    data = previous.model_dump()
    data["services"][0][phase]["argv"] = ["true"]
    changed = EnvironmentManifest.model_validate(data)
    # Once any of its commands ran, the whole lifecycle is fixed; a service that never started is not.
    with pytest.raises(EnvironmentDiscoveryError):
        preserve_execution_obligations(changed, history(previous, ran=("suite", "backend-start")))
    preserve_execution_obligations(changed, history(previous))


def test_every_prior_execution_remains_binding():
    previous = contract()
    records = history(previous)
    later = previous.model_dump()
    later["checks"].append({"id": "new-obligation", "argv": ["new-check"]})
    later = EnvironmentManifest.model_validate(later)
    records += history(later)
    changed = later.model_dump()
    changed["checks"][0]["argv"] = ["true"]
    with pytest.raises(EnvironmentDiscoveryError):
        preserve_execution_obligations(EnvironmentManifest.model_validate(changed), records)


@pytest.mark.parametrize(
    "mutation",
    ["manifest_digest", "source", "report_digest", "result_digest", "duplicate", "missing"],
)
def test_unknown_or_unbound_history_holds(mutation):
    previous = contract()
    records = history(previous)
    if mutation == "manifest_digest":
        records[0]["manifest_digest"] = "f" * 64
    elif mutation == "source":
        records[0]["manifest"]["source_commit"] = "f" * 40
    elif mutation == "report_digest":
        records[0]["report"]["manifest_digest"] = "f" * 64
    elif mutation == "result_digest":
        records[0]["report"]["results"][0]["manifest_digest"] = "f" * 64
    elif mutation == "duplicate":
        records[0]["report"]["results"].append(copy.deepcopy(records[0]["report"]["results"][0]))
    else:
        del records[0]["report"]
    with pytest.raises(EnvironmentDiscoveryError):
        preserve_execution_obligations(previous, records)


def test_restarted_checkpoint_retains_executed_command_pins(tmp_path):
    from types import SimpleNamespace

    from coordinare.daemon import _persist_env_cache, _rehydrate_env_cache
    from coordinare.services.environment_discovery import DiscoveryLimits
    from coordinare.services.environment_repair import (
        begin_attempt,
        prepare_repair,
        record_execution_failure,
        save_attempt,
    )
    from tests.unit.test_353_execution_repair import cache_fixture, failed_report, started

    cache = cache_fixture(tmp_path)
    started(cache)
    assert record_execution_failure(cache, failed_report(cache), cleanup_confirmed=True, now=101)
    previous, _ = prepare_repair(cache)
    restored = cache_fixture(tmp_path)
    _rehydrate_env_cache(
        {"env_cache": {"suite": restored}},
        SimpleNamespace(env_cache=_persist_env_cache({"suite": cache})),
    )
    budget = begin_attempt(restored, DiscoveryLimits(), outer_seconds=3600, now=102)
    data = previous.model_dump()
    data["checks"][0]["argv"] = ["replacement-pass"]
    budget.coverage_manifest = EnvironmentManifest.model_validate(data)
    with pytest.raises(EnvironmentDiscoveryError) as exc:
        save_attempt(restored, budget)
    assert exc.value.code == "execution_command_changed"
    assert restored.environment_attempt["execution_repairs"] == 1


def test_saved_acceptance_cannot_reuse_waived_execution(tmp_path):
    from agent.performer.tests.source_contract_fixture import current_review_fixture

    from coordinare.services.environment_acceptance import accepted_environment
    from coordinare.services.environment_repair import record_execution_failure
    from tests.unit.test_353_execution_repair import cache_fixture, failed_report, started

    cache = cache_fixture(tmp_path)
    started(cache)
    assert record_execution_failure(cache, failed_report(cache), cleanup_confirmed=True, now=101)
    data = copy.deepcopy(cache.environment_manifest)
    data["checks"][0]["argv"] = ["replacement-pass"]
    changed = EnvironmentManifest.model_validate(data)
    cache.environment_manifest = changed.model_dump()
    review = {**cache.environment_assessment, "manifest_digest": changed.digest()}
    cache.environment_assessment = current_review_fixture(changed, review)
    assert accepted_environment(cache) is None


@pytest.mark.asyncio
async def test_discovery_rejects_waiver_before_fresh_review(tmp_path):
    import hashlib

    from agent.performer.tests.source_contract_fixture import current_review_fixture
    from coordinare_service_inference.environment.models import ExecutionCapabilities

    from coordinare.services.environment_discovery import DiscoveryLimits
    from coordinare.services.environment_repair import (
        begin_attempt,
        prepare_repair,
        record_execution_failure,
    )
    from tests.unit.env_manifest_fixture import manifest_proposal
    from tests.unit.scope_chat_fixture import discover_with_fixture_scope as discover_and_review
    from tests.unit.test_353_discovery_repair import Replies
    from tests.unit.test_353_execution_repair import cache_fixture, failed_report, started

    cache = cache_fixture(tmp_path)
    from agent.performer.tests.source_contract_fixture import current_manifest_fixture

    original = current_manifest_fixture(
        {
            **cache.environment_manifest,
            "inventory_digest": hashlib.sha256(b'["tools.plan"]').hexdigest(),
        },
    )
    cache.environment_manifest = original.model_dump()
    cache.environment_assessment = current_review_fixture(
        original,
        {
            **cache.environment_assessment,
            "manifest_digest": original.digest(),
            "inventory_digest": original.inventory_digest,
        },
    )
    started(cache)
    assert record_execution_failure(cache, failed_report(cache), cleanup_confirmed=True, now=101)
    previous, _ = prepare_repair(cache)
    budget = begin_attempt(cache, DiscoveryLimits(), outer_seconds=3600, now=102)
    changed = previous.model_dump()
    changed["checks"][0]["argv"] = ["replacement-pass"]
    replies = Replies([{"manifest": manifest_proposal(changed)}])

    async def fetch(path):
        return "baseline"

    with pytest.raises(EnvironmentDiscoveryError) as exc:
        await discover_and_review(
            symphony_name=cache.symphony_name,
            commit=previous.source_commit,
            paths=["tools.plan"],
            fetch=fetch,
            chat=replies,
            budget=budget,
            previous_manifest=previous,
            capabilities=ExecutionCapabilities.model_validate(cache.environment_capabilities),
        )
    # The executed check failed and never passed, so its in-place rewrite is no waiver: the daemon keeps it as it ran,
    # retired, and the rewrite becomes a new required check (maintainer ruling 2026-11-29, nare-review-002). The fresh
    # review is told so and judges the replacement; this fixture has no review reply.
    assert exc.value.code == "request_failed"
    assert len(replies.messages) == 2
    review = json.loads(replies.messages[1][1]["content"])
    assert review["daemon_retired_checks"] == {"baseline": "baseline-r1"}
    checks = {check["id"]: check for check in review["manifest"]["checks"]}
    assert checks["baseline"]["required"] is False and checks["baseline"]["argv"] != ["replacement-pass"]
    assert checks["baseline-r1"]["required"] is True and checks["baseline-r1"]["argv"] == ["replacement-pass"]


def test_every_changed_fixed_command_is_named_in_one_correction():
    """Dettmore e2e-18: told of one changed command at a time, the author restored it and changed the next until the
    schema corrections ran out."""
    previous = contract()
    changed = previous.model_copy(deep=True)
    changed.checks[0] = changed.checks[0].model_copy(update={"argv": ["true"]})
    changed.checks[1] = changed.checks[1].model_copy(update={"argv": ["true"]})
    with pytest.raises(EnvironmentDiscoveryError) as exc:
        preserve_execution_obligations(changed, history(previous, ran=("suite", "assets")))
    assert exc.value.code == "execution_command_changed"
    assert str(exc.value).endswith(": suite, assets")
    one = previous.model_copy(deep=True)
    one.checks[0] = one.checks[0].model_copy(update={"argv": ["true"]})
    with pytest.raises(EnvironmentDiscoveryError) as single:
        preserve_execution_obligations(one, history(previous))
    assert str(single.value) == "required executable command suite changed after project execution"


def test_a_merged_candidate_gets_executed_commands_back():
    """Dettmore e2e-25: a group added a dependency to an executed check and the global author rewrote the failed mock
    service's start and health; every merge named them, the authors changed them again, and the rounds ran out."""
    from coordinare.services.environment_obligations import (
        preserve_execution_commands,
        restore_execution_commands,
    )

    data = contract().model_dump()
    data["services"] = [{"id": "mock", "required": True,
                         **{p: {"id": "mock-" + p, "argv": ["mock-tool", p]} for p in ["start", "health", "stop"]}}]
    previous = EnvironmentManifest.model_validate(data)
    candidate = previous.model_dump(mode="json")
    candidate["checks"][0]["depends_on"] = ["assets"]
    candidate["checks"][1]["timeout_seconds"] = 900
    candidate["services"][0]["health"]["argv"] = ["bash", "-c", "for i in 1 2 3; do mock-tool health && exit 0; done"]
    candidate["services"][0]["start"]["timeout_seconds"] = 900
    candidate["checks"].append({"id": "new-check", "argv": ["extra-check"]})
    assert restore_execution_commands(candidate, [previous]) == ["mock-health", "suite"]
    restored = EnvironmentManifest.model_validate(candidate)
    preserve_execution_commands(restored, previous)
    assert restored.checks[0].depends_on == [] and restored.checks[1].timeout_seconds == 900
    assert restored.services[0].health == previous.services[0].health
    assert restored.services[0].start.timeout_seconds == 900 and restored.checks[2].id == "new-check"
    # A removed executed command is not put back here; admission and preservation still report it.
    dropped = previous.model_dump(mode="json")
    dropped["checks"] = dropped["checks"][1:]
    assert restore_execution_commands(dropped, [previous]) == []
    assert [check["id"] for check in dropped["checks"]] == ["assets"]


def test_history_holds_every_execution_of_the_full_repair_budget():
    """Dettmore e2e-47: the history bound (3) sat below the execution repair budget (4), so a run stopped with a
    configured repair unused. The first execution and one per repair now fit; one more does not."""
    from coordinare.services.environment_attempt import REPAIR_LIMITS
    from coordinare.services.environment_obligations import MAX_REJECTED_EXECUTIONS
    from coordinare.services.environment_repair import RepairJournal

    assert REPAIR_LIMITS["execution"] + 1 == MAX_REJECTED_EXECUTIONS
    assert RepairJournal.model_fields["rejected"].metadata[0].max_length == MAX_REJECTED_EXECUTIONS
    previous = contract()
    preserve_execution_obligations(previous, history(previous) * MAX_REJECTED_EXECUTIONS)
    with pytest.raises(EnvironmentDiscoveryError):
        preserve_execution_obligations(previous, history(previous) * (MAX_REJECTED_EXECUTIONS + 1))
