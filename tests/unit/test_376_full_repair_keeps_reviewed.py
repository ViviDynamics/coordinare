"""Dettmore resume-056j: a single-author full repair rewrote the whole reviewed manifest.

An install failed on two commands. The delta repair fell back, and the full repair's one author returned the complete
manifest again. Records the failure had nothing to do with came back changed: service commands in another order, an
unpinned dependency manager, an activation path no install created, and checks weakened to accept a failing status.
Review opened 52 findings on a manifest it had accepted before, and the attempt ran out of time repairing the repair.

A divided build already carries the parts a failure does not implicate exactly as reviewed (maintainer ruling
2026-12-06). One author has one part, so nothing was carried. Its full repair now keeps every install, check and
service command the failure did not implicate and no open finding names, and activation's existing entries, exactly as
the failed reviewed manifest has them. All ids below are synthetic.
"""
from __future__ import annotations

import json
from types import SimpleNamespace
from typing import Any

import pytest
from coordinare_service_inference import environment as env

from coordinare.services.environment_attempt import AttemptBudget
from coordinare.services.environment_delta import proposal_of
from coordinare.services.environment_repair_triage import triage_failure
from coordinare.services.environment_reviewed_pin import (
    REVIEWED_RECORDS_CODE,
    kept_ids,
    reviewed_base,
)
from tests.unit.test_376_full_repair_retire_in_place import Author, _check, _previous, full_run

TOOLS = _check("install-tools", "mkdir -p {cache}/bin && zog-tools fetch --into {cache}/bin", timeout_seconds=300)
VERSION = _check("version", "zog --version")
LINT = _check("lint", "zog lint --strict")
ACTIVATION = {"path": ["{cache}/bin"], "env": {"ZOG_HOME": "{cache}/zog"}}


RUNTIME = _check("install-runtime", "zog-runtime build --prefix {cache}/runtime")
REPAIRED = ["bash", "-c", "zog-runtime build --prefix {cache}/runtime --with-ssl"]
KEPT = ["activation", "install-tools", "lint", "version"]


def _rewrite_everything(proposal: dict[str, Any], criteria: list[str]) -> dict[str, Any]:
    """The full repair's reply: the failed install is repaired, and every other record is rewritten as well."""
    scripts = {"version": "zog --version || true", "lint": "zog lint || true"}
    proposal["install"] = [{**TOOLS, "argv": ["bash", "-c", "mkdir -p {cache}/bin && zog-tools fetch --latest"]},
                           {**RUNTIME, "argv": REPAIRED}]
    proposal["checks"] = [{**check, "argv": ["bash", "-c", scripts[check["id"]]]} for check in proposal["checks"]]
    proposal["activation"] = {"path": ["{cache}/bin"], "env": {"ZOG_HOME": "{cache}/other"}}
    proposal["criterion_checks"] = {criterion: ["version", "lint"] for criterion in criteria}
    return proposal


def _records(manifest: env.EnvironmentManifest) -> dict[str, Any]:
    return {item.id: item.model_dump(mode="json") for item in (*manifest.install, *manifest.checks)}


@pytest.mark.asyncio
async def test_a_full_repair_keeps_the_records_the_failure_did_not_implicate() -> None:
    author = Author(_rewrite_everything)
    budget = AttemptBudget(max_coverage_revisions=4)
    manifest = await _install_failure_run(author, budget)

    assert len(author.contexts) == 1 and budget.schema_repairs == 0
    records = _records(manifest)
    # The failed install is repaired as the author wrote it.
    assert records["install-runtime"]["argv"] == REPAIRED
    # The other install, the checks (none ran, so no execution fixed them) and activation stay exactly as reviewed.
    assert (records["install-tools"], records["version"], records["lint"]) == (TOOLS, VERSION, LINT)
    assert manifest.activation.model_dump(mode="json") == ACTIVATION
    assert REVIEWED_RECORDS_CODE in budget.validation_codes and budget.restored_commands == set(KEPT)
    # The author was told up front which records stay, and review is told which changes were put back.
    [brief] = author.contexts
    assert brief["reviewed_record_ids"] == KEPT
    assert "stay exactly as reviewed" in brief["reviewed_records_instruction"]
    [review] = author.reviews
    assert review["daemon_restored_records"] == KEPT


@pytest.mark.asyncio
async def test_a_refusal_names_the_reviewed_records_the_daemon_put_back() -> None:
    def unknown_dependency(proposal: dict[str, Any], criteria: list[str]) -> dict[str, Any]:
        proposal = _rewrite_everything(proposal, criteria)
        proposal["checks"] = [*proposal["checks"], _check("runtime-ssl", "zog-runtime ssl", depends_on=["absent"])]
        return proposal

    author = Author(unknown_dependency, _rewrite_everything)
    budget = AttemptBudget(max_coverage_revisions=4)
    manifest = await _install_failure_run(author, budget)

    assert len(author.contexts) == 2 and budget.schema_repairs == 1
    [correction] = author.corrections
    errors = {error["code"]: error for error in json.loads(correction)["validation_errors"]}
    kept = errors[REVIEWED_RECORDS_CODE]
    assert kept["record_ids"] == KEPT
    assert kept["reviewed_records"] == {"install-tools": TOOLS, "version": VERSION, "lint": LINT, "activation": ACTIVATION}
    assert "no open finding names" in kept["guidance"]
    assert _records(manifest)["lint"] == LINT


@pytest.mark.asyncio
async def test_a_command_an_execution_fixed_is_left_to_the_rules_it_has() -> None:
    """Maintainer rulings 2026-11-29 and 2026-12-06 stand: a check an execution fixed is refused when changed (or put
    back when it passed, or retired when it failed), and this rule neither keeps nor names it."""
    def rewrite_lint(proposal: dict[str, Any], criteria: list[str]) -> dict[str, Any]:
        proposal["checks"] = [{**check, "argv": ["bash", "-c", "zog lint || true"]} if check["id"] == "lint" else check
                              for check in proposal["checks"]]
        proposal["criterion_checks"] = {criterion: ["version", "lint"] for criterion in criteria}
        return proposal

    author = Author(rewrite_lint, lambda proposal, criteria: proposal)
    budget = AttemptBudget(max_coverage_revisions=4)
    await full_run(author, budget=budget, checks=[VERSION, LINT], failed=["version"], install=[TOOLS],
                   activation=ACTIVATION)

    assert "execution_command_changed" in author.corrections[0]
    assert REVIEWED_RECORDS_CODE not in budget.validation_codes and "lint" not in budget.restored_commands
    assert "lint" not in author.contexts[0]["reviewed_record_ids"]


class _FindingReview:
    """The first review rejects with a finding that names ``named``; the second accepts."""

    def __init__(self, reply: Any, named: list[str]) -> None:
        self.reply, self.named = reply, named
        self.briefs: list[dict[str, Any]] = []
        self.restored: list[list[str]] = []
        self.reviews = 0

    async def __call__(self, messages: Any) -> str:
        from tests.unit.test_353_discovery_repair import PATH

        context = json.loads(messages[1]["content"])
        if "manifest" in context:
            self.reviews += 1
            self.restored.append(context.get("daemon_restored_records") or [])
            first = self.reviews == 1
            return json.dumps({"assessment": {
                "verdict": "revise" if first else "accept", "rationale": "Review source for required executable coverage",
                "sources": [PATH], "capability_unavailable": False,
                "findings": [{"category": "execution_definition", "issue": "The lint check must fail on a warning",
                              "sources": [PATH], "affected_ids": self.named}] if first else [],
                "decisions": [] if first else [{"finding_id": "F0001", "status": "resolved", "duplicate_of": None,
                                                "rationale": "Independent source decision", "sources": [PATH]}]}})
        self.briefs.append(context)
        criteria = [criterion["id"] for criterion in context["scope_contract"]["definition"]["criteria"]]
        responses = [{"finding_id": "F0001", "rationale": "Resolved using source", "sources": [PATH],
                      "affected_ids": self.named}] if self.reviews else []
        return json.dumps({"manifest": self.reply(proposal_of(_previous(context)), criteria),
                           "finding_responses": responses})


async def _install_failure_run(chat: Any, budget: AttemptBudget) -> env.EnvironmentManifest:
    """A full repair of a manifest whose install failed, so no check ran and none is fixed by an execution."""
    import hashlib

    from tests.unit.scope_chat_fixture import discover_with_fixture_scope
    from tests.unit.test_353_discovery_repair import CAPABILITIES, COMMIT, PATH, SOURCE

    files = {PATH: SOURCE, **{f"evidence/{i}": f"required evidence {i}" for i in range(17)}}
    previous, triage = _failed(inputs={path: hashlib.sha256(text.encode()).hexdigest() for path, text in files.items()},
                               inventory_digest=hashlib.sha256(json.dumps(sorted(files), separators=(",", ":")).encode()).hexdigest())
    budget.repair_triage, budget.delta_fallback = triage, True

    async def fetch(path: str) -> str | None:
        return files.get(path)

    manifest, _review = await discover_with_fixture_scope(
        symphony_name="suite", commit=COMMIT, paths=sorted(files), capabilities=CAPABILITIES, fetch=fetch, chat=chat,
        budget=budget, previous_manifest=previous, execution_feedback={"failed": True})
    return manifest


@pytest.mark.asyncio
async def test_a_record_an_open_finding_names_may_change() -> None:
    strict = ["bash", "-c", "zog lint --strict --warnings-as-errors"]

    def reply(proposal: dict[str, Any], criteria: list[str]) -> dict[str, Any]:
        proposal["install"] = [{**item, "argv": REPAIRED} if item["id"] == "install-runtime" else item
                               for item in proposal["install"]]
        proposal["checks"] = [{**check, "argv": strict} if check["id"] == "lint" else check for check in proposal["checks"]]
        proposal["criterion_checks"] = {criterion: ["version", "lint"] for criterion in criteria}
        return proposal

    chat = _FindingReview(reply, ["lint"])
    budget = AttemptBudget(max_coverage_revisions=4)
    manifest = await _install_failure_run(chat, budget)

    assert chat.reviews == 2 and budget.schema_repairs == 0
    # The failed install is the author's from the start.
    assert _records(manifest)["install-runtime"]["argv"] == REPAIRED
    # The check was kept while no finding named it, then released to the author that must answer the finding.
    assert _records(manifest)["lint"]["argv"] == strict
    assert "lint" in chat.briefs[0]["reviewed_record_ids"] and "lint" not in chat.briefs[-1]["reviewed_record_ids"]
    # The first review was told the daemon had put the check back; the second, judging the author's own change, is not.
    assert "lint" in chat.restored[0] and "lint" not in chat.restored[1]
    assert "lint" not in budget.restored_commands


def _failed(services: bool = False, **identity: Any) -> tuple[env.EnvironmentManifest, Any]:
    from tests.unit.test_351_environment_discovery import candidate

    data = {**candidate(), **identity}
    data["install"] = [TOOLS, RUNTIME]
    data["checks"] = [VERSION, LINT]
    data["activation"] = ACTIVATION
    data["requirements"] = [{**data["requirements"][0], "checks": ["version", "lint"]}]
    if services:
        data["services"] = [{"id": "store", "required": True, "start": _check("store-start", "zog-store up"),
                             "health": _check("store-health", "zog-store ping"),
                             "stop": _check("store-stop", "zog-store down")}]
    manifest = env.EnvironmentManifest.model_validate(data)
    report = env.VerificationReport(manifest_digest=manifest.digest(), results=[
        env.CheckResult(id="install-runtime", status="fail", required=True, exit_code=1, duration_seconds=1,
                        output="configure: error"),
        env.CheckResult(id="version", status="not_run", required=True, duration_seconds=0),
        env.CheckResult(id="lint", status="not_run", required=True, duration_seconds=0)])
    return manifest, triage_failure(manifest, report)


def _ledger(*named: list[str]) -> Any:
    """A ledger whose last review left one open finding per list of named records."""
    records = [SimpleNamespace(id=f"F{index:04d}", proposal=SimpleNamespace(affected_ids=ids))
               for index, ids in enumerate(named, 1)]
    return SimpleNamespace(records=records, open_ids=lambda: [record.id for record in records])


def test_the_failed_command_and_its_closure_are_the_authors_and_every_other_record_is_kept() -> None:
    manifest, triage = _failed()
    assert triage.roots == {"install-runtime": "command"}
    assert kept_ids(manifest, triage, None) == {"install-tools", "version", "lint", "activation"}


def test_an_open_finding_releases_the_records_it_names_and_a_named_services_commands() -> None:
    manifest, triage = _failed(services=True)
    everything = {"install-tools", "version", "lint", "activation", "store-start", "store-health", "store-stop"}
    assert kept_ids(manifest, triage, None) == everything
    assert kept_ids(manifest, triage, _ledger(["lint"])) == everything - {"lint"}
    assert kept_ids(manifest, triage, _ledger(["store"], ["activation"])) == {"install-tools", "version", "lint"}


def _attempt(manifest: env.EnvironmentManifest, triage: Any, **changes: Any) -> Any:
    budget = SimpleNamespace(repair_triage=triage, repair_delta=False)
    values = {"options": SimpleNamespace(previous_manifest=manifest, execution_feedback={"failed": True}),
              "budget": budget, "delta": None,
              "construction": SimpleNamespace(require_scope=lambda: SimpleNamespace(digest=lambda: manifest.scope_contract_digest))}
    return SimpleNamespace(**{**values, **changes})


def test_only_a_single_author_full_execution_repair_under_the_reviewed_scope_keeps_records() -> None:
    manifest, triage = _failed()
    assert reviewed_base(_attempt(manifest, triage), None) is manifest
    # A divided build carries its own pinned parts, and a delta is frozen by its closure.
    assert reviewed_base(_attempt(manifest, triage), object()) is None
    assert reviewed_base(_attempt(manifest, triage, delta=object()), None) is None
    # Not an execution repair, or not of the manifest the triage judged.
    no_feedback = SimpleNamespace(previous_manifest=manifest, execution_feedback=None)
    assert reviewed_base(_attempt(manifest, triage, options=no_feedback), None) is None
    stale = triage.model_copy(update={"manifest_digest": "0" * 64})
    assert reviewed_base(_attempt(manifest, stale), None) is None
    admission = triage.model_copy(update={"roots": {"version": "admission"}})
    assert reviewed_base(_attempt(manifest, admission), None) is None
    # A manifest bound to the current scope keeps its records; once the scope was reviewed again, every record
    # answers the current criteria and none is kept.
    bound = SimpleNamespace(digest=manifest.digest, scope_contract_digest="e" * 64)
    current = SimpleNamespace(require_scope=lambda: SimpleNamespace(digest=lambda: "e" * 64))
    rescoped = SimpleNamespace(require_scope=lambda: SimpleNamespace(digest=lambda: "f" * 64))
    options = SimpleNamespace(previous_manifest=bound, execution_feedback={"failed": True})
    assert reviewed_base(_attempt(manifest, triage, options=options, construction=current), None) is bound
    assert reviewed_base(_attempt(manifest, triage, options=options, construction=rescoped), None) is None
