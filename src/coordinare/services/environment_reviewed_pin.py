"""A single-author full execution repair keeps what review accepted (issue 376, Dettmore resume-056j).

A divided build carries every part a failure does not implicate exactly as reviewed (environment_narrow_repair,
maintainer ruling 2026-12-06). A build with one author has one part, so nothing was carried: Dettmore resume-056j's
full repair returned the whole manifest rewritten, review opened 52 findings on records it had accepted before, and
the attempt ran out of time repairing the repair.

In that repair, every install, check and service command of the failed reviewed manifest stays exactly as reviewed
unless the failure implicates it (the triage's roots and closure) or an open review finding names it, which its author
must then answer. Activation keeps its existing entries and may grow, as under a delta. A command an execution fixed is
left to the rules it already has (maintainer rulings 2026-11-29 and 2026-12-06: a passing one is put back, a failed
one retired, any other refused when changed): the records kept here are the ones nothing protected, above all every
check of a manifest whose install failed, none of which ran. A change to a kept record is
put back (its timeout may grow), the author is told which records are kept before it writes and which were put back
when a reply is refused, and review is told through daemon_restored_records. Additions are the author's, and a removed
record is judged by the obligation rules as before.

Nothing is kept for a divided build or a delta, which have their own rules, for an admission repair, or once the scope
was reviewed again: every record then answers the current criteria.
"""

from __future__ import annotations

import json
from typing import TYPE_CHECKING, Any

from coordinare.services.environment_delta import proposal_of, restore_activation
from coordinare.services.environment_obligations import (
    executed_records,
    part_records,
    releasable_paths,
    restore_execution_commands,
)
from coordinare.services.environment_repair_triage import ACTIVATION, is_admission

if TYPE_CHECKING:
    from collections.abc import Collection

    from coordinare_service_inference.environment.findings import FindingLedger
    from coordinare_service_inference.environment.models import EnvironmentManifest

    from coordinare.services.environment_repair_triage import RepairTriage

REVIEWED_RECORDS_CODE = "reviewed_record_restored"
REVIEWED_RECORDS_GUIDANCE = (
    "The daemon put each record in record_ids back exactly as the reviewed manifest has it (reviewed_records): the "
    "failed execution did not implicate it and no open finding names it, so this repair may not change it. What this "
    "reply gave under that id was discarded, and the errors beside this one judge the manifest with those records as "
    "they stand. Keep each one exactly so (only a longer timeout_seconds may differ, and activation may gain entries), "
    "and make the records you repair agree with them.")
REVIEWED_RECORDS_INSTRUCTION = (
    "The records in reviewed_record_ids stay exactly as reviewed: the failed execution did not implicate them. Return "
    "each one unchanged (only a longer timeout_seconds may differ; activation keeps its existing entries and may gain "
    "new ones); the daemon puts any other change to one back. A record an open review finding names is yours to "
    "correct as the finding asks, whether or not this list still shows it. Repair the failed records and what "
    "depends on them, and add what the repair needs.")
BRIEF_KEYS = ("reviewed_record_ids", "reviewed_records_instruction")
_PHASES = ("init", "start", "health", "stop")


def reviewed_base(attempt: Any, build: object | None) -> EnvironmentManifest | None:
    """The failed reviewed manifest whose records this attempt's author keeps; None when the rule does not apply."""
    options, triage = attempt.options, attempt.budget.repair_triage
    failed: EnvironmentManifest | None = options.previous_manifest
    if (build is not None or attempt.delta is not None or triage is None or failed is None
            or options.execution_feedback is None or is_admission(triage) or failed.digest() != triage.manifest_digest
            or failed.scope_contract_digest not in {None, attempt.construction.require_scope().digest()}):
        # The last clause: a manifest bound to another scope than the current one answers criteria reviewed again.
        return None
    return failed


def kept_ids(failed: EnvironmentManifest, triage: RepairTriage, ledger: FindingLedger | None,
             fixed: Collection[str] = ()) -> set[str]:
    """The command ids (and activation) the repair keeps as reviewed: all but the failure's roots and closure, what an
    open finding names, and the commands an execution ``fixed``, which have their own rules. A named service releases
    its lifecycle commands."""
    released = {*triage.closure_ids, *triage.roots, *fixed}
    if "activation_path" in triage.roots.values():
        released.add(ACTIVATION)
    if ledger is not None:
        open_ids = set(ledger.open_ids())
        released.update(identifier for record in ledger.records if record.id in open_ids
                        for identifier in record.proposal.affected_ids)
    for service in failed.services:
        if service.id in released:
            released |= {command.id for phase in _PHASES if (command := getattr(service, phase)) is not None}
    return record_ids(failed) - released


def record_ids(failed: EnvironmentManifest) -> set[str]:
    """Every record the rule can keep: the install, check and service command ids, and activation."""
    phases = (getattr(service, phase) for service in failed.services for phase in _PHASES)
    return {ACTIVATION, *(command.id for command in (*failed.install, *failed.checks, *phases) if command is not None)}


def _keep_activation(data: dict[str, Any], failed: EnvironmentManifest, kept: Collection[str]) -> bool:
    """Put activation's reviewed entries back where the candidate dropped, reordered or changed one. A reply without
    a PATH is left to the rule that asks for it."""
    submitted = data.get("activation")
    if ACTIVATION not in kept or not isinstance(submitted, dict) or not isinstance(path := submitted.get("path"), list):
        return False
    old = failed.activation
    before = part_records(proposal_of(failed))
    releasable = releasable_paths(before, set(before.commands) - set(kept))
    stay = [entry for entry in old.path if entry not in releasable or entry in path]
    env: dict[str, Any] = values if isinstance(values := submitted.get("env"), dict) else {}
    if path[:len(stay)] == stay and all(env.get(key) == value for key, value in old.env.items()):
        return False
    data["activation"] = restore_activation(old.model_dump(mode="json"), submitted, releasable)
    return True


def restore_reviewed(data: dict[str, Any], failed: EnvironmentManifest, kept: Collection[str],
                     retirable: Collection[str] = ()) -> list[str]:
    """Put back, in place, every kept record the candidate changed; the ids put back."""
    restored = restore_execution_commands(data, [failed], retirable, only=kept, installs=True)
    if _keep_activation(data, failed, kept):
        restored.append(ACTIVATION)
    return sorted(restored)


def reviewed_feedback(failed: EnvironmentManifest, restored: Collection[str]) -> dict[str, Any]:
    """The correction entry naming the kept records a refused candidate's admission put back, each as reviewed."""
    records = executed_records([failed], restored)
    if ACTIVATION in restored:
        records[ACTIVATION] = failed.activation.model_dump(mode="json")
    return {"location": [], "code": REVIEWED_RECORDS_CODE, "record_ids": sorted(restored)[:64],
            "guidance": REVIEWED_RECORDS_GUIDANCE, "reviewed_records": records}


def show_kept(messages: list[dict[str, str]], kept: Collection[str] | None) -> None:
    """The repair brief names the kept records, or no longer does (``kept`` None); rewritten only when that changes."""
    brief = json.loads(messages[1]["content"])
    wanted: dict[str, Any] = {} if kept is None else {
        "reviewed_record_ids": sorted(kept), "reviewed_records_instruction": REVIEWED_RECORDS_INSTRUCTION}
    if {key: brief[key] for key in BRIEF_KEYS if key in brief} == wanted:
        return
    kept_brief = {key: value for key, value in brief.items() if key not in BRIEF_KEYS}
    messages[1]["content"] = json.dumps({**kept_brief, **wanted}, ensure_ascii=False, separators=(",", ":"), sort_keys=True)
