"""nare-review-002: the full repair's author rewrote failed executed checks in place until its corrections ran out.

A reviewed resume passed scope, both reviews and the installer, then the clean consumer failed two executed required
checks (check-bench-verify and check-uv-build). The delta repair fell back to the full repair, whose author rewrote
those checks in place (refused: execution_command_changed, since an executed required check is fixed), retired them
with their content changed or removed them (refused: obligation_removed), alternating until it spent its sixteen
schema corrections. Maintainer ruling (2026-11-29): the full repair converts an in-place rewrite of a failed,
retirable executed check exactly as the delta repair does. The executed record stays as it ran with required false,
and the rewrite becomes a new required check under a derived id that takes over its mappings and dependents. Review
still judges the replacement. A plain removal is still refused, with guidance that names how to retire instead.
"""
from __future__ import annotations

import hashlib
import json
from typing import Any

import pytest
from coordinare_service_inference import environment as env

from coordinare.services.environment_attempt import AttemptBudget, EnvironmentDiscoveryError
from coordinare.services.environment_delta import proposal_of
from coordinare.services.environment_repair_triage import triage_failure


def _check(identifier: str, script: str, **extra: Any) -> dict[str, Any]:
    return {"id": identifier, "argv": ["bash", "-c", script], "cwd": "{repo}", "env": {}, "depends_on": [],
            "required": True, "scope": [], "timeout_seconds": 600, **extra}


async def full_run(chat: Any, *, budget: AttemptBudget, checks: list[dict[str, Any]], failed: list[str],
                   passed: tuple[str, ...] = (), install: list[dict[str, Any]] | None = None,
                   activation: dict[str, Any] | None = None) -> tuple[env.EnvironmentManifest, Any]:
    """A full repair (the delta already fell back) of an executed manifest whose ``failed`` checks failed."""
    from tests.unit.scope_chat_fixture import discover_with_fixture_scope
    from tests.unit.test_351_environment_discovery import candidate as previous_candidate
    from tests.unit.test_353_discovery_repair import CAPABILITIES, COMMIT, PATH, SOURCE

    files = {PATH: SOURCE, **{f"evidence/{i}": f"required evidence {i}" for i in range(17)}}
    data = previous_candidate()
    data["inputs"] = {path: hashlib.sha256(text.encode()).hexdigest() for path, text in files.items()}
    data["inventory_digest"] = hashlib.sha256(json.dumps(sorted(files), separators=(",", ":")).encode()).hexdigest()
    data["checks"] = checks
    data["install"] = install or []
    if activation is not None:
        data["activation"] = activation
    data["requirements"] = [{"id": "tool", "description": "zog version 7", "source": PATH,
                             "checks": [check["id"] for check in checks], "required": True}]
    previous = env.EnvironmentManifest.model_validate(data)
    report = env.VerificationReport(manifest_digest=previous.digest(), results=[
        *(env.CheckResult(id=identifier, status="fail", required=True, exit_code=1, duration_seconds=1,
                          output="network unavailable") for identifier in failed),
        *(env.CheckResult(id=identifier, status="pass", required=True, exit_code=0, duration_seconds=1)
          for identifier in passed)])
    budget.repair_triage = triage_failure(previous, report)
    budget.executed_manifests = [previous]
    budget.delta_fallback = True

    async def fetch(path: str) -> str | None:
        return files.get(path)

    return await discover_with_fixture_scope(symphony_name="suite", commit=COMMIT, paths=sorted(files),
        capabilities=CAPABILITIES, fetch=fetch, chat=chat, budget=budget, previous_manifest=previous,
        execution_feedback={"failed": True})


class Author:
    """The full repair's author replies in turn (the last repeats); the reviewer accepts what it is shown."""

    def __init__(self, *replies: Any) -> None:
        self.replies = list(replies)
        self.contexts: list[dict[str, Any]] = []
        self.reviews: list[dict[str, Any]] = []

    async def __call__(self, messages: Any) -> str:
        from tests.unit.test_353_discovery_repair import assessment, candidate

        context = json.loads(messages[1]["content"])
        if "manifest" in context:
            self.reviews.append(context)
            return json.dumps(assessment(candidate()))
        self.contexts.append(context)
        self.corrections = [message["content"] for message in messages[2:] if message["role"] == "user"]
        criteria = [criterion["id"] for criterion in context["scope_contract"]["definition"]["criteria"]]
        reply = self.replies[min(len(self.contexts), len(self.replies)) - 1]
        return json.dumps({"manifest": reply(proposal_of(_previous(context)), criteria), "finding_responses": []})


def _previous(context: dict[str, Any]) -> env.EnvironmentManifest:
    return env.EnvironmentManifest.model_validate(context["previous_manifest"])


def _rewrite(identifier: str, script: str, *, mapped: tuple[str, ...] = (), **extra: Any) -> Any:
    """A reply that rewrites ``identifier`` in place, keeping its id, and maps every criterion to it and ``mapped``."""
    def reply(proposal: dict[str, Any], criteria: list[str]) -> dict[str, Any]:
        proposal["checks"] = [{**check, "argv": ["bash", "-c", script], **extra} if check["id"] == identifier else check
                              for check in proposal["checks"]]
        proposal["criterion_checks"] = {criterion: [identifier, *mapped] for criterion in criteria}
        return proposal
    return reply


def _remove(identifier: str, replacement: dict[str, Any]) -> Any:
    """A reply that drops ``identifier`` and maps a new check of its own in its place."""
    def reply(proposal: dict[str, Any], criteria: list[str]) -> dict[str, Any]:
        proposal["checks"] = [check for check in proposal["checks"] if check["id"] != identifier] + [replacement]
        proposal["requirements"] = [{**requirement, "checks": [replacement["id"] if item == identifier else item
                                                                for item in requirement["checks"]]}
                                    for requirement in proposal["requirements"]]
        proposal["criterion_checks"] = {criterion: [replacement["id"]] for criterion in criteria}
        return proposal
    return reply


@pytest.mark.asyncio
async def test_a_failed_check_rewritten_in_place_is_retired_and_replaced_by_the_full_repair() -> None:
    author = Author(_rewrite("version", "zog --version --offline"))
    budget = AttemptBudget()
    budget.retirable_checks = frozenset({"version"})
    manifest, _review = await full_run(author, budget=budget, checks=[_check("version", "zog --version")],
                                       failed=["version"])

    assert budget.repair_delta is False and len(author.contexts) == 1 and budget.schema_repairs == 0
    checks = {check.id: check for check in manifest.checks}
    # The executed record stays exactly as it ran, retired; the rewrite is the new required check.
    assert checks["version"].required is False and checks["version"].argv == ["bash", "-c", "zog --version"]
    assert checks["version-r1"].required is True and checks["version-r1"].argv == ["bash", "-c", "zog --version --offline"]
    assert all(ids == ["version-r1"] for ids in manifest.criterion_checks.values())
    assert [requirement.checks for requirement in manifest.requirements] == [["version-r1"]]
    assert "retired_in_place" in budget.validation_codes and budget.retired_in_place == {"version": "version-r1"}
    # Review still judges the replacement, and is told the daemon made the retirement.
    [review] = author.reviews
    assert review["daemon_retired_checks"] == {"version": "version-r1"}
    assert "rewrote in place" in review["daemon_retired_checks_note"]


@pytest.mark.asyncio
async def test_a_fixed_check_that_may_not_be_retired_is_never_converted() -> None:
    """Only a check that failed and never passed is converted. One that passed is not: without a passing record (no
    passed_commands) its rewrite is refused; with one it is put back as it ran (test_376_full_repair_restores_passing,
    maintainer ruling 2026-12-06, superseding this test's earlier "keeps today's refusal")."""
    author = Author(_rewrite("lint", "zog lint --strict", mapped=("version",)),
                    _rewrite("version", "zog --version --offline", mapped=("lint",)))
    budget = AttemptBudget()
    budget.retirable_checks = frozenset({"version"})
    manifest, _review = await full_run(author, budget=budget, failed=["version"], passed=("lint",),
                                       checks=[_check("version", "zog --version"), _check("lint", "zog lint")])

    assert len(author.contexts) == 2 and budget.schema_repairs == 1
    assert "execution_command_changed" in author.corrections[0] and "lint" in author.corrections[0]
    assert "retired_in_place" not in budget.validation_codes[:budget.validation_codes.index("execution_command_changed")]
    checks = {check.id: check for check in manifest.checks}
    assert checks["lint"].required is True and checks["lint"].argv == ["bash", "-c", "zog lint"]
    assert checks["version"].required is False and checks["version-r1"].required is True


@pytest.mark.asyncio
async def test_without_a_failed_execution_a_rewrite_is_not_converted() -> None:
    author = Author(_rewrite("version", "zog --version --offline"))
    budget = AttemptBudget()
    with pytest.raises(EnvironmentDiscoveryError) as held:
        await full_run(author, budget=budget, checks=[_check("version", "zog --version")], failed=["version"])
    assert held.value.code == "attempt_schema_limit"
    assert "retired_in_place" not in budget.validation_codes
    assert budget.validation_codes.count("execution_command_changed") == budget.max_schema_repairs + 1


@pytest.mark.asyncio
async def test_a_plain_removal_is_refused_with_guidance_naming_how_to_retire() -> None:
    author = Author(_remove("version", _check("version-new", "zog --version --offline")),
                    _rewrite("version", "zog --version --offline"))
    budget = AttemptBudget()
    budget.retirable_checks = frozenset({"version"})
    manifest, _review = await full_run(author, budget=budget, checks=[_check("version", "zog --version")],
                                       failed=["version"])

    assert len(author.contexts) == 2 and budget.validation_codes[0] == "obligation_removed"
    [correction] = author.corrections
    assert "required obligation removed during repair: version. version failed in an execution and never passed" in correction
    assert "keep it in checks exactly as it ran with required false" in correction
    assert "(such as version-r1)" in correction
    checks = {check.id: check for check in manifest.checks}
    assert checks["version"].required is False and checks["version-r1"].required is True


@pytest.mark.asyncio
async def test_a_retirement_with_changed_content_is_put_back_as_it_ran_beside_the_authors_replacement() -> None:
    """nare-review-002: most replies retired check-uv-build with its env dropped beside a mapped replacement of the
    author's own; each was refused because a retirement keeps exactly what ran."""
    def retire(proposal: dict[str, Any], criteria: list[str]) -> dict[str, Any]:
        proposal = _remove("version", _check("version-offline", "zog --version --offline"))(proposal, criteria)
        proposal["checks"].append({**_check("version", "zog --version"), "env": {"ZOG_HOME": "{cache}"},
                                   "required": False, "timeout_seconds": 60})
        return proposal

    author = Author(retire)
    budget = AttemptBudget()
    budget.retirable_checks = frozenset({"version"})
    manifest, _review = await full_run(author, budget=budget, checks=[_check("version", "zog --version")],
                                       failed=["version"])

    assert len(author.contexts) == 1 and budget.schema_repairs == 0
    checks = {check.id: check for check in manifest.checks}
    assert checks["version"].model_dump(mode="json") == {**_check("version", "zog --version"), "required": False}
    assert "version-r1" not in checks and checks["version-offline"].required is True
    assert "retirement_restored" in budget.validation_codes and "retired_in_place" not in budget.validation_codes
    assert "daemon_retired_checks" not in author.reviews[0]


NARE_REVIEW_002 = [
    _check("check-bench-verify", "bin/bench verify --tier full --case read-only-question", timeout_seconds=900,
           env={"UV_NO_SYNC": "1", "UV_PROJECT_ENVIRONMENT": "{cache}/venv"}),
    _check("check-uv-build", "uv build --out-dir {scratch}/dist",
           env={"UV_NO_SYNC": "1", "UV_PROJECT_ENVIRONMENT": "{cache}/venv"}),
    _check("check-build-gate", "uv run ruff format --check src && uv run ruff check src"),
]


@pytest.mark.asyncio
async def test_replay_nare_review_002_the_first_in_place_rewrite_is_admitted() -> None:
    """The author's first reply rewrote both failed checks in place (one with its env dropped, beside an offline
    variant of its own); its next would have removed them. The first reply is now admitted."""
    def rewrite(proposal: dict[str, Any], criteria: list[str]) -> dict[str, Any]:
        offline = _check("check-uv-build-offline", "UV_OFFLINE=1 uv build --out-dir {scratch}/dist")
        proposal["checks"] = [
            {**check, "env": {}} if check["id"] == "check-uv-build"
            else {**check, "argv": ["bash", "-c", "bin/bench verify --tier full --offline"]}
            if check["id"] == "check-bench-verify" else check
            for check in proposal["checks"]] + [offline]
        proposal["requirements"] = [{**requirement, "checks": [*requirement["checks"], offline["id"]]}
                                    for requirement in proposal["requirements"]]
        proposal["criterion_checks"] = {criterion: [check["id"] for check in proposal["checks"]] for criterion in criteria}
        return proposal

    def remove(proposal: dict[str, Any], criteria: list[str]) -> dict[str, Any]:
        proposal["checks"] = [check for check in proposal["checks"] if check["id"] == "check-build-gate"]
        proposal["requirements"] = [{**requirement, "checks": ["check-build-gate"]} for requirement in proposal["requirements"]]
        proposal["criterion_checks"] = {criterion: ["check-build-gate"] for criterion in criteria}
        return proposal

    author = Author(rewrite, remove)
    budget = AttemptBudget()
    budget.retirable_checks = frozenset({"check-bench-verify", "check-uv-build"})
    manifest, _review = await full_run(author, budget=budget, checks=NARE_REVIEW_002,
                                       failed=["check-bench-verify", "check-uv-build"], passed=("check-build-gate",))

    assert len(author.contexts) == 1 and budget.schema_repairs == 0
    assert "execution_command_changed" not in budget.validation_codes
    assert "obligation_removed" not in budget.validation_codes
    checks = {check.id: check.model_dump(mode="json") for check in manifest.checks}
    for executed in NARE_REVIEW_002[:2]:
        assert checks[executed["id"]] == {**executed, "required": False}
        assert checks[executed["id"] + "-r1"]["required"] is True
    assert checks["check-uv-build-r1"]["env"] == {} and checks["check-build-gate"] == NARE_REVIEW_002[2]
    mapped = {identifier for ids in manifest.criterion_checks.values() for identifier in ids}
    assert mapped == {"check-bench-verify-r1", "check-uv-build-r1", "check-build-gate", "check-uv-build-offline"}
    assert budget.retired_in_place == {"check-bench-verify": "check-bench-verify-r1",
                                       "check-uv-build": "check-uv-build-r1"}


def test_a_delta_candidate_is_left_to_the_delta_conversion() -> None:
    """A delta repair converts only inside its closure (DeltaPlan.retire_edited); the validator leaves it alone."""
    from types import SimpleNamespace

    from coordinare.services.environment_discovery import _CandidateValidator

    executed = env.EnvironmentManifest.model_validate({**_minimal(), "checks": [_check("version", "zog --version")]})
    validator = _CandidateValidator.__new__(_CandidateValidator)
    rewritten = {"checks": [_check("version", "zog --version --offline")], "criterion_checks": {"S1": ["version"]}}
    for delta, converted in ((True, False), (False, True)):
        validator.budget = SimpleNamespace(retirable_checks=frozenset({"version"}), executed_manifests=[executed],  # type: ignore[assignment]
                                           repair_delta=delta, validation_codes=[], retired_in_place={})
        data = json.loads(json.dumps(rewritten))
        validator.retire_rewrites(data)
        assert (data != rewritten) is converted
        if converted:
            assert data["criterion_checks"] == {"S1": ["version-r1"]}


def _minimal() -> dict[str, Any]:
    from tests.unit.test_351_environment_discovery import candidate

    return candidate()


@pytest.mark.asyncio
async def test_a_divided_full_repair_converts_a_global_rewrite_before_the_merge_restores_executed_commands(
        monkeypatch: pytest.MonkeyPatch) -> None:
    """The merge put every changed executed command back as it ran, so a global author's rewrite of a failed check
    would silently run the failing record again; it is converted first, as in the single-author full repair."""
    import copy
    from types import SimpleNamespace

    from coordinare.services import environment_discovery as discovery_module
    from coordinare.services.environment_shard_construction import CheckGroup
    from tests.unit.test_353_sharded_executable import FakeBuild, global_part, make_criterion

    executed = env.EnvironmentManifest.model_validate({**_minimal(), "checks": [{"id": "toolchain", "argv": ["true"]}],
                                                       "requirements": [{**_minimal()["requirements"][0],
                                                                         "checks": ["toolchain"]}]})
    budget = AttemptBudget(max_calls=1024, max_reads=8192, max_coverage_revisions=8, max_schema_repairs=8)
    budget.executed_manifests, budget.retirable_checks = [executed], frozenset({"toolchain"})

    class Merge(discovery_module._CandidateValidator):
        def __init__(self) -> None:
            self.budget, self.merged = budget, []

        def __call__(self, data: dict[str, Any]) -> Any:
            self.merged.append(copy.deepcopy(data))
            return data

    async def phase(**_kwargs: Any) -> Any:
        return global_part(checks=[{"id": "toolchain", "argv": ["true", "--fixed"]}]), {}

    async def observe(_inputs: Any) -> None:
        return None

    monkeypatch.setattr(discovery_module, "_phase", phase)
    inspection = SimpleNamespace(budget=budget, inputs={}, finding_responses=[])
    attempt = SimpleNamespace(budget=budget, required_ids={}, discovery=inspection,
                              obligation_ledger=discovery_module._ObligationLedger(), chat=None, delta=None,
                              messages=[{"role": "system", "content": ""}, {"role": "user", "content": "{}"}],
                              prior_manifests=[], construction=SimpleNamespace(observe_sources=observe))
    merge = Merge()
    build = FakeBuild([CheckGroup("c00-", (make_criterion(1),))])
    await discovery_module._divided_candidate(build, attempt, merge)  # type: ignore[arg-type]

    [merged] = merge.merged
    checks = {check["id"]: check for check in merged["checks"]}
    assert checks["toolchain"] == {**executed.checks[0].model_dump(mode="json"), "required": False}
    assert checks["toolchain-r1"]["argv"] == ["true", "--fixed"] and checks["toolchain-r1"]["required"] is True
    assert budget.retired_in_place == {"toolchain": "toolchain-r1"}
