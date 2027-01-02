"""Deterministic preservation of established environment obligations."""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from coordinare_service_inference.environment.models import (
    Activation,
    CheckResult,
    Command,
    EnvironmentManifest,
    Requirement,
    Service,
    VerificationReport,
    content_key,
)
from coordinare_service_inference.environment.runner import COMMAND_CUT_SHORT, stopped_at_limit
from coordinare_service_inference.environment.static_rules import (
    CHECK_TIMEOUT_CEILING,
    activation_path_sources,
)
from pydantic import ValidationError
from pydantic_core import PydanticCustomError

from coordinare.services.environment_admission import retirement_guidance
from coordinare.services.environment_attempt import REPAIR_LIMITS, EnvironmentDiscoveryError
from coordinare.services.environment_repair_triage import ACTIVATION, is_admission
from coordinare.services.environment_repeated_failure import runs_statement
from coordinare.services.environment_scope import preserve_scope, released_criteria

if TYPE_CHECKING:
    from collections.abc import Collection, Mapping, Sequence

    from coordinare.services.environment_repair_triage import RepairTriage
    from coordinare.services.environment_repeated_failure import RepeatedFailure


# An image reference: an optional registry host (with port), then lowercase path components (Docker's grammar).
_IMAGE = r"(?:[a-z0-9][a-z0-9.-]*(?::[0-9]+)?/)?[a-z0-9]+(?:[._-][a-z0-9]+)*(?:/[a-z0-9]+(?:[._-][a-z0-9]+)*)*"
_TAG = r"(?::[A-Za-z0-9_][A-Za-z0-9_.-]{0,127})?"
_PINNED_IMAGE = re.compile(rf"(?<![\w./:@-])({_IMAGE}){_TAG}@sha256:([0-9a-f]{{64}})(?![0-9a-f])")


def _image_commands(manifest: Any) -> list[Command]:
    """Every install, check and service command of a manifest or proposal."""
    return [*manifest.install, *manifest.checks,
            *(command for service in manifest.services
              for command in (service.init, service.start, service.health, service.stop) if command is not None)]


def _unpinned(texts: Sequence[str], images: Collection[str]) -> set[str]:
    """The images the texts name without a digest: bare or with a tag, never followed by @sha256. An image without a
    registry or namespace (postgres) counts only with a tag, since its bare name is an ordinary word (-U postgres)."""
    named: set[str] = set()
    for image in images:
        tag = _TAG if "/" in image else _TAG.replace(")?", ")")
        pattern = re.compile(rf"(?<![\w./:@-]){re.escape(image)}{tag}(?![\w./:@-])")
        if any(pattern.search(text) for text in texts):
            named.add(image)
    return named


def dropped_digest_pins(candidate: Any, earlier: Sequence[EnvironmentManifest]) -> dict[str, list[str]]:
    """Each candidate command that names, without a digest, an image an earlier manifest pinned by digest, with the
    pins it dropped (maintainer ruling 2026-12-08).

    Dettmore resume-012t: the generation 2 full repair wrote docker pull axllent/mailpit where install-images had
    pulled axllent/mailpit@sha256:74d6..., and review accepted it. A different pinned digest is not a dropped pin, an
    image no earlier manifest pinned need not be pinned, and a command that already named the image without a digest
    in an earlier manifest may keep doing so."""
    pins: dict[str, str] = {}
    for manifest in earlier:
        for command in _image_commands(manifest):
            for text in [*command.argv, *command.env.values()]:
                for match in _PINNED_IMAGE.finditer(text):
                    pins.setdefault(match.group(1), f"{match.group(1)}@sha256:{match.group(2)}")
    if not pins:
        return {}
    unpinned_before: dict[str, set[str]] = {}
    for manifest in earlier:
        for command in _image_commands(manifest):
            unpinned_before.setdefault(command.id, set()).update(
                _unpinned([*command.argv, *command.env.values()], pins))
    dropped: dict[str, list[str]] = {}
    for command in _image_commands(candidate):
        if images := _unpinned([*command.argv, *command.env.values()], pins) - unpinned_before.get(command.id, set()):
            dropped[command.id] = sorted(pins[image] for image in images)
    return dropped


def refuse_dropped_digest_pins(candidate: Any, earlier: Sequence[EnvironmentManifest]) -> None:
    """The correctable image_digest_dropped refusal, naming each dropped pin and the command that dropped it."""
    if dropped := dropped_digest_pins(candidate, earlier):
        ids = sorted(dropped)
        raise PydanticCustomError("image_digest_dropped", "a repair dropped an image digest pin", {
            "command_id": ids[0], "command_ids": ids,
            "dropped_pins": [{"command_id": identifier, "pin": pin} for identifier in ids for pin in dropped[identifier]]})


def _required_execution_commands(manifest: EnvironmentManifest) -> list[Command]:
    commands = [command for command in manifest.checks if command.required]
    for service in manifest.services:
        if service.required:
            commands.extend(
                command
                for command in (service.init, service.start, service.health, service.stop)
                if command is not None
            )
    return commands


def _executed_manifest(entry: Any, source_commit: str) -> EnvironmentManifest | None:
    manifest = EnvironmentManifest.model_validate(entry["manifest"])
    data = dict(entry["report"])
    data.pop("passed", None)
    report = VerificationReport.model_validate(data)
    digest = manifest.digest()
    by_id = {result.id: result for result in report.results}
    if (
        manifest.source_commit != source_commit
        or entry["manifest_digest"] != digest
        or report.manifest_digest != digest
        or len(by_id) != len(report.results)
        or any(
            result.manifest_digest != digest or result.duration_seconds < 0
            for result in report.results
        )
        or not any(result.required and (result.status == "fail" or stopped_at_limit(result)) for result in report.results)
    ):
        message = "execution history identity or results differ"
        raise ValueError(message)
    ran = {result.id for result in report.results if result.exit_code is not None or result.duration_seconds > 0}
    if not ran:
        return None  # Trusted preflight stopped every project command before execution.
    required = [
        command
        for command in _required_execution_commands(manifest)
        if not report.scope or not command.scope or report.scope in command.scope
    ]
    if any(command.id not in by_id or not by_id[command.id].required for command in required):
        message = "execution history omits required commands"
        raise ValueError(message)
    failed = {result.id for result in report.results if result.id in ran and result.status != "pass"}
    return _ran(manifest, ran, failed)


def _ran(manifest: EnvironmentManifest, ran: set[str], failed: Collection[str] = ()) -> EnvironmentManifest:
    """The executed manifest as far as it ran: only a command that executed (an exit code or a duration) is fixed.

    Dettmore e2e-46: ruby failed to install, so every c01 check stayed not_run, yet each was fixed with the wrong
    database port it exported. The reviewer named that port in all 8 coverage revisions and no repair could change it.
    A check that never ran has no result to protect; the obligation ledger still keeps it from being dropped, and the
    independent review judges its revision like any unexecuted check. A service stays fixed once its commands ran and
    passed. One whose lifecycle command ran and did not pass stays editable, since that execution established no result
    for it: Dettmore e2e-62's postgres health command was itself a Ruby syntax error, and fixing it would have repaired
    the attempt, but it was frozen, so every repair kept the broken command. An execution where the service passed
    still fixes it, and preservation still keeps the service required with its lifecycle ids.
    """
    def fixed(service: Service) -> bool:
        commands = [command.id for command in (service.init, service.start, service.health, service.stop)
                    if command is not None]
        return any(identifier in ran for identifier in commands) and not any(identifier in failed for identifier in commands)

    services = [service if fixed(service) else service.model_copy(update={"required": False})
                for service in manifest.services]
    return manifest.model_copy(update={"checks": [check for check in manifest.checks if check.id in ran],
                                       "services": services})


# Every execution of a fully used repair budget: the first and one per execution repair (was 3, below that budget).
MAX_REJECTED_EXECUTIONS = 1 + REPAIR_LIMITS["execution"]
# Dettmore e2e-47 journaled 0.8-1.1 MB per rejected execution; 4 MiB held only three.
_MAX_EXECUTION_HISTORY_BYTES = MAX_REJECTED_EXECUTIONS * 2 * 1024 * 1024


def _bounded_history(history: object) -> list[Any]:
    if (
        not isinstance(history, list)
        or len(history) > MAX_REJECTED_EXECUTIONS
        or len(json.dumps(history, allow_nan=False).encode()) > _MAX_EXECUTION_HISTORY_BYTES
    ):
        message = "execution history exceeds its bound"
        raise ValueError(message)
    return history


def executed_manifests(history: object, *, source_commit: str) -> list[EnvironmentManifest]:
    """Derive pins from bounded existing evidence, including after daemon restart."""
    try:
        return [
            manifest
            for entry in _bounded_history(history)
            if (manifest := _executed_manifest(entry, source_commit)) is not None
        ]
    except (KeyError, TypeError, ValueError):
        message = "execution history is malformed or unbound"
        raise EnvironmentDiscoveryError(message, code="execution_history_invalid") from None


def fixed_command_ids(manifests: Sequence[EnvironmentManifest]) -> frozenset[str]:
    """Every command execution preservation fixes: the required checks that ran and the lifecycle commands of each
    required service that started, in each executed manifest (see _ran). Only their timeouts may grow."""
    return frozenset(command.id for manifest in manifests for command in _required_execution_commands(manifest))


def fixed_commands(manifests: Sequence[EnvironmentManifest]) -> dict[str, dict[str, Any]]:
    """Each fixed command as preservation accepts it: as executed, with the longest timeout any execution gave it.
    Authors are given these records, never their own last proposal, which may be the rejected change."""
    fixed: dict[str, dict[str, Any]] = {}
    for manifest in manifests:
        for command in _required_execution_commands(manifest):
            record = command.model_dump(mode="json")
            if command.id in fixed:
                earlier = fixed[command.id]
                if {**record, "timeout_seconds": 0} != {**earlier, "timeout_seconds": 0}:
                    # No candidate could preserve both; preservation itself would never have let them diverge.
                    message = f"executions fixed {_id(command.id)} differently; no repair can preserve both"
                    raise EnvironmentDiscoveryError(message, code="execution_history_invalid")
                record["timeout_seconds"] = max(record["timeout_seconds"], earlier["timeout_seconds"])
            fixed[command.id] = record
    return fixed


# Dettmore e2e-58: three required checks were wrong in themselves (an advisory audit required to find nothing,
# `ruby -e 'require "rspec"'` outside Bundler, a jq call on multi-line output). Once they ran they were fixed, so no
# repair could correct them, and the attempt spent its remaining coverage revisions until it held. A check that failed
# and never passed may be retired: kept exactly as it ran but no longer required, its criteria and requirements served
# by new checks the independent review judges. A check that ever passed stays fixed.
# Maintainer ruling 2026-12-06 (Dettmore resume-012j): a required check the runner stopped at the check ceiling is
# retirable exactly like a failed one. c00-rspec-sample ran its seeds spec to the 900 s ceiling; executed, it was fixed,
# it could not be lengthened past the ceiling and, never having failed, it could not be retired, so F0018's smaller
# sample had no legal form and the check would only time out again.
RETIRE_FAILED_CHECK = (
    f'A check in retirable_check_ids failed in an execution, or the runner stopped it at the '
    f'{int(CHECK_TIMEOUT_CEILING)} second check ceiling, and it never passed. When its failure output shows the check '
    'itself is wrong (not the environment), or that it is too large a sample to finish within the ceiling, retire it: '
    'keep it exactly as it ran but set required to false, remove it from criterion_checks and from every requirement, '
    'map each of its criteria and requirements to a new required check with a new id that verifies the same obligation '
    'and is no weaker (for a check stopped at the ceiling, a smaller sample through the same runner with timeout_seconds '
    f'at most {int(CHECK_TIMEOUT_CEILING)}), and make no required command depend on it. Never retire a check the '
    'environment failed: repair installation, activation or a service instead.')
RETIREMENT_REVIEW = (
    'A retired check (a check in retirable_check_ids the candidate keeps with required false) is a blocking finding '
    'unless its failure_output shows the check itself was wrong rather than the environment, or that the runner stopped '
    f'it at the {int(CHECK_TIMEOUT_CEILING)} second check ceiling and its replacement runs a smaller sample of the same '
    'obligation, and the new checks now mapped to its criteria verify the same obligation and are no weaker.')


def stopped_at_ceiling(result: CheckResult, check: Command) -> bool:
    """A required check the runner stopped at its own timeout when that timeout is the check ceiling (maintainer ruling
    2026-12-06): retirable like a failed check. A shorter timeout can be lengthened instead, and a check cut short by
    the session deadline, or left indeterminate any other way, says nothing about the check itself."""
    return (result.required and check.timeout_seconds >= CHECK_TIMEOUT_CEILING and stopped_at_limit(result)
            and not (result.output or '').rstrip().endswith(COMMAND_CUT_SHORT))


def retirable_check_ids(history: object, *, source_commit: str) -> frozenset[str]:
    """Required checks that failed after running, or that the runner stopped at the check ceiling (stopped_at_ceiling),
    in some execution and passed in none while required: only these may be retired. Every rule that judges a retirement reads this
    set (the budget's retirable_checks)."""
    failed: set[str] = set()
    passed: set[str] = set()
    try:
        for entry in _bounded_history(history):
            if _executed_manifest(entry, source_commit) is None:
                continue
            checks = {check.id: check for check in EnvironmentManifest.model_validate(entry["manifest"]).checks}
            data = dict(entry["report"])
            data.pop("passed", None)
            for result in VerificationReport.model_validate(data).results:
                if result.id not in checks:
                    continue
                # Dettmore resume-012o: c00-skills-wiring, retired in place by a reviewed repair, passed as the retired
                # (not required) record once install-gh existed; that pass made it unretirable, so its reviewed
                # retirement read as a changed executed command and the attempt held before its next repair. Only a
                # pass while required fixes a check; a retired record's pass leaves its retirement standing.
                if result.status == "pass" and result.required:
                    passed.add(result.id)
                elif (result.required and result.status == "fail" and (
                        result.exit_code is not None or result.duration_seconds > 0)) or stopped_at_ceiling(
                        result, checks[result.id]):
                    failed.add(result.id)
    except (KeyError, TypeError, ValueError):
        message = "execution history is malformed or unbound"
        raise EnvironmentDiscoveryError(message, code="execution_history_invalid") from None
    return frozenset(failed - passed)


def passed_command_ids(history: object, *, source_commit: str) -> frozenset[str]:
    """Installs, required checks and service commands that passed in some execution and never failed or stopped in any:
    the passing executed records a full repair puts back as they ran (restore_execution_commands, maintainer ruling
    2026-12-06). A check that also failed somewhere is judged by the retirement rules instead."""
    passed: set[str] = set()
    other: set[str] = set()
    try:
        for entry in _bounded_history(history):
            if _executed_manifest(entry, source_commit) is None:
                continue
            data = dict(entry["report"])
            data.pop("passed", None)
            for result in VerificationReport.model_validate(data).results:
                (passed if result.status == "pass" else other).add(result.id)
    except (KeyError, TypeError, ValueError):
        message = "execution history is malformed or unbound"
        raise EnvironmentDiscoveryError(message, code="execution_history_invalid") from None
    return frozenset(passed - other)


def retired_checks(manifest: EnvironmentManifest, retirable: Collection[str]) -> frozenset[str]:
    """The retirable checks this manifest keeps but no longer requires."""
    return frozenset(check.id for check in manifest.checks if check.id in retirable and not check.required)


def _served_when_ran(identifier: str, old: Sequence[str], ran: Sequence[Sequence[str]] | None) -> set[str]:
    """The checks a retired check's replacement must differ from: those beside it in ``old``, or, given ``ran`` (the
    same criterion's or requirement's checks in each executed manifest), those that served it when it executed.

    Only the executions in which the retired check itself served it count. Dettmore resume-012t: generation 1 retired
    c00-ci-entrypoint and its replacement ran and passed; reading generation 1 as "when it executed" counted that
    replacement as serving beside it, so generation 2 could keep the reviewed retirement only by inventing another
    check. With no such execution, every executed list counts, as before."""
    if ran is None:
        return set(old)
    serving = [ids for ids in ran if identifier in ids] or list(ran)
    return {identifier, *(item for ids in serving for item in ids)}


def _retirement_errors(manifest: EnvironmentManifest, previous: Sequence[EnvironmentManifest],
                       retired: frozenset[str], fixed: Mapping[str, Mapping[str, Any]],
                       executed: Sequence[EnvironmentManifest] = ()) -> list[tuple[str, tuple[str, ...]]]:
    """Each refused retirement's message with the record and criterion ids it names."""
    errors: list[tuple[str, tuple[str, ...]]] = []
    checks = {check.id: check for check in manifest.checks}
    commands = [*manifest.install, *manifest.checks,
                *(command for service in manifest.services if service.required
                  for command in (service.init, service.start, service.health, service.stop) if command is not None)]
    for identifier in sorted(retired):
        record = fixed.get(identifier)
        if record is not None and ({**checks[identifier].model_dump(mode="json"), "required": True, "timeout_seconds": 0}
                                   != {**record, "timeout_seconds": 0}
                                   or checks[identifier].timeout_seconds < record["timeout_seconds"]):
            errors.append((f"{_id(identifier)} must keep exactly what it ran (only required may become false)",
                           (identifier,)))
        if dependents := {command.id for command in commands if command.required and identifier in command.depends_on}:
            errors.append((f"required {_ids(dependents)} still depend on {_id(identifier)}",
                           (*sorted(dependents), identifier)))
        if any(identifier in ids for ids in manifest.criterion_checks.values()) or any(
                identifier in requirement.checks for requirement in manifest.requirements):
            errors.append((f"{_id(identifier)} must leave criterion_checks and every requirement", (identifier,)))
        current = {requirement.id: requirement for requirement in manifest.requirements}
        for old in previous:
            errors.extend((f"criterion {_id(criterion)} needs a new required check in place of {_id(identifier)}",
                           (criterion, identifier))
                          for criterion, ids in old.criterion_checks.items()
                          if identifier in ids and not set(manifest.criterion_checks.get(criterion, [])) - _served_when_ran(
                              identifier, ids, [ran.criterion_checks.get(criterion, []) for ran in executed]
                              if executed else None))
            errors.extend((f"requirement {_id(requirement.id)} needs a new check in place of {_id(identifier)}",
                           (requirement.id, identifier))
                          for requirement in old.requirements
                          if identifier in requirement.checks and (
                              requirement.id not in current
                              or not set(current[requirement.id].checks) - _served_when_ran(
                                  identifier, requirement.checks,
                                  [item.checks for ran in executed for item in ran.requirements
                                   if item.id == requirement.id] if executed else None)))
    return sorted(set(errors))


def validate_retirements(manifest: EnvironmentManifest, previous: Sequence[EnvironmentManifest],
                         retirable: Collection[str], fixed: Mapping[str, Mapping[str, Any]],
                         executed: Sequence[EnvironmentManifest] = ()) -> frozenset[str]:
    """The checks this manifest retires, refusing a retirement that keeps any of its obligation unserved.

    With ``executed``, a replacement is any required check that did not serve the criterion or requirement when the
    retired check executed, including one an earlier unexecuted candidate already mapped beside it. Dettmore
    resume-012d: a reviewed candidate kept a failed check required beside the replacement its author had added, and
    the revision that then retired it was told each criterion "needs a new required check". A copy of the replacement
    under another id was refused as a duplicate, and the merge held on its last round. Retiring and replacing in one
    candidate was admitted all along; the order the author did it in no longer decides. Review still judges the
    retirement (RETIREMENT_REVIEW)."""
    retired = retired_checks(manifest, retirable)
    if errors := _retirement_errors(manifest, previous, retired, fixed, executed):
        shown = sorted({text for text, _named in errors})[:16]
        message = f"a retired check must leave its obligations to new checks: {'; '.join(shown)}"
        raise EnvironmentDiscoveryError(message, code="obligation_removed",
                                        ids=[identifier for text, named in errors if text in shown for identifier in named])
    return retired


def preservation_view(manifest: EnvironmentManifest, previous: EnvironmentManifest,
                      retired: Collection[str]) -> EnvironmentManifest:
    """The manifest as preservation judges it against ``previous``: each retired check required as ``previous`` had it
    and still mapped where ``previous`` mapped it. Its replacements were judged by validate_retirements; nothing else
    changes. nare-native-023: a check ``previous`` had already retired was viewed as required again, so an unchanged
    copy of it read as changed and every delta repair after a retirement was refused."""
    retired = set(retired)
    if not retired:
        return manifest
    was_required = {check.id: check.required for check in previous.checks}
    checks = [check.model_copy(update={"required": was_required.get(check.id, True)}) if check.id in retired else check
              for check in manifest.checks]
    mapping = {criterion: [*ids, *(item for item in previous.criterion_checks.get(criterion, [])
                                   if item in retired and item not in ids)]
               for criterion, ids in manifest.criterion_checks.items()}
    before = {requirement.id: requirement for requirement in previous.requirements}
    requirements = [requirement.model_copy(update={"checks": [*requirement.checks, *(
                        item for item in before[requirement.id].checks if item in retired and item not in requirement.checks)]})
                    if requirement.id in before else requirement for requirement in manifest.requirements]
    return manifest.model_copy(update={"checks": checks, "criterion_checks": mapping, "requirements": requirements})


def _restored(item: dict[str, Any], old: Command, restored: list[str], retirable: Collection[str] = ()) -> dict[str, Any]:
    """The executed record, keeping a longer timeout (the one change preservation allows), or the item if unchanged.
    A retirable check the item retires stays retired: only its content is put back."""
    try:
        current = Command.model_validate(item)
    except ValidationError:
        current = None
    retiring = old.id in retirable and current is not None and not current.required
    excluded = {"timeout_seconds", "required"} if retiring else {"timeout_seconds"}
    if current is not None and current.model_dump(exclude=excluded) == old.model_dump(exclude=excluded):
        if current.timeout_seconds >= old.timeout_seconds:
            return item
        # nare-native-031: a check author resent its retirements without timeout_seconds, so two retired checks fell to
        # the 180 s default; retirement keeps what ran, and the delta was discarded at the merge.
        restored.append(old.id)
        return {**item, "timeout_seconds": old.timeout_seconds}
    record: dict[str, Any] = old.model_dump(mode="json")
    if retiring:
        record["required"] = False
    timeout = item.get("timeout_seconds")
    if type(timeout) in {int, float} and timeout > old.timeout_seconds:
        record["timeout_seconds"] = timeout
    restored.append(old.id)
    return record


# How much of the restored records one correction shows; every restored id is always named.
RESTORED_RECORDS_SHOWN = 32
RESTORED_RECORD_CHARS = 32768


def executed_records(executed: Sequence[EnvironmentManifest], ids: Collection[str]) -> dict[str, dict[str, Any]]:
    """Each named install, check or service command as the latest execution holding it ran it, installs first, within
    RESTORED_RECORDS_SHOWN records and RESTORED_RECORD_CHARS of JSON."""
    installs: dict[str, dict[str, Any]] = {}
    others: dict[str, dict[str, Any]] = {}
    for manifest in executed:
        installs.update({command.id: command.model_dump(mode="json") for command in manifest.install if command.id in ids})
        phases = [getattr(service, phase) for service in manifest.services for phase in ("init", "start", "health", "stop")]
        others.update({command.id: command.model_dump(mode="json")
                       for command in [*manifest.checks, *phases] if command is not None and command.id in ids})
    shown: dict[str, dict[str, Any]] = {}
    room = RESTORED_RECORD_CHARS
    for identifier, record in [*sorted(installs.items()), *sorted(others.items())]:
        size = len(json.dumps(record))
        if len(shown) < RESTORED_RECORDS_SHOWN and size <= room:
            shown[identifier] = record
            room -= size
    return shown


def restore_execution_commands(data: dict[str, Any], executed: Sequence[EnvironmentManifest],
                               retirable: Collection[str] = (), *, only: Collection[str] | None = None,
                               installs: bool = False) -> list[str]:
    """Put back every executed required check or service command a merged candidate changed; return their ids.

    Dettmore e2e-25: after the first execution, a check group added a dependency to an executed check and the global
    author rewrote the failed mock service's start and health commands. Each merge named all three and asked for them
    back, the authors changed them again, and the merge rounds ran out. A changed executed command can only be
    rejected, so restoring it is exactly the correction; a removed one is still reported by preservation.

    ``only`` limits it to those ids: the full repair restores the passing ones alone (passed_command_ids), and every
    other executed command is still judged by preservation and the retirement rules. With ``only``, ``installs`` puts
    back those installs too (maintainer ruling 2026-12-06 names install, check and service commands). Dettmore
    resume-012t: the full repair rewrote all eleven passing installs, unpinning an image digest and undoing an operator
    edit, and review accepted it. The divided merge leaves installs alone: it restores failed records as well.
    """
    restored: list[str] = []
    for previous in executed:
        pinned = {command.id: command for command in previous.install
                  if installs and only is not None and command.id in only}
        if pinned and isinstance(install := data.get("install"), list):
            data["install"] = [_restored(item, pinned[item["id"]], restored)
                               if isinstance(item, dict) and item.get("id") in pinned else item for item in install]
        frozen = {check.id: check for check in previous.checks if check.required and (only is None or check.id in only)}
        if isinstance(checks := data.get("checks"), list):
            data["checks"] = [_restored(item, frozen[item["id"]], restored, retirable)
                              if isinstance(item, dict) and item.get("id") in frozen else item for item in checks]
        services = {service.id: service for service in previous.services if service.required}
        for service in data.get("services") or []:
            if not isinstance(service, dict) or (old := services.get(service.get("id"))) is None:
                continue
            for phase in ("init", "start", "health", "stop"):
                command = getattr(old, phase)
                if (command is not None and (only is None or command.id in only) and isinstance(service.get(phase), dict)
                        and service[phase].get("id") == command.id):
                    service[phase] = _restored(service[phase], command, restored)
    return sorted(set(restored))


def preserve_execution_commands(
    manifest: EnvironmentManifest,
    previous: EnvironmentManifest,
) -> None:
    """Repair the environment around established checks, never rewrite their result.

    Every changed command is named at once: Dettmore e2e-18's author, told of one at a time, restored it and changed
    the next, until the schema corrections ran out.
    """
    current = {command.id: command for command in _required_execution_commands(manifest)}
    changed = [old.id for old in _required_execution_commands(previous)
               if (new := current.get(old.id)) is None
               or new.model_dump(exclude={"timeout_seconds"}) != old.model_dump(exclude={"timeout_seconds"})
               or new.timeout_seconds < old.timeout_seconds]
    if len(changed) == 1:
        message = f"required executable command {_id(changed[0])} changed after project execution"
        raise EnvironmentDiscoveryError(message, code=EXECUTION_COMMAND_CHANGED, ids=changed)
    if changed:
        message = (f"required executable commands changed after project execution; keep each as it was: "
                   f"{', '.join(_id(identifier) for identifier in changed[:16])}")
        raise EnvironmentDiscoveryError(message, code=EXECUTION_COMMAND_CHANGED, ids=changed[:16])


def preserve_execution_obligations(manifest: EnvironmentManifest, history: object) -> None:
    executed = executed_manifests(history, source_commit=manifest.source_commit)
    retired = validate_retirements(manifest, executed, retirable_check_ids(history, source_commit=manifest.source_commit),
                                   fixed_commands(executed))
    for previous in executed:
        preserve_execution_commands(preservation_view(manifest, previous, retired), previous)


SAFE_ID = re.compile(r'[A-Za-z0-9_.:-]{1,128}')


def _id(identifier: str) -> str:
    """Only id-shaped values are named, so a free-form id the model wrote is never echoed."""
    return identifier if SAFE_ID.fullmatch(identifier) else '(unnamed)'


def _ids(identifiers: set[str]) -> str:
    return ', '.join(sorted(_id(identifier) for identifier in identifiers))


def duplicate_aliases(previous: EnvironmentManifest, candidate: EnvironmentManifest) -> dict[str, str]:
    """Dropped command id -> the kept command that replaces it: an identical argv, cwd, env and scope under another id.

    The kept copy must take over the dropped one's obligations: required if the dropped one was, every dependency it had,
    and at least its timeout. A correction that merges duplicates this way keeps every obligation.
    """
    before, after = _commands(previous), _commands(candidate)
    previous_checks, candidate_checks = {check.id for check in previous.checks}, {check.id for check in candidate.checks}
    aliases: dict[str, str] = {}
    for identifier, old in before.items():
        if identifier in after:
            continue
        # A replacement of the same kind first: only a check can keep a dropped check's criterion coverage, so an
        # identical install command must never be chosen over the kept check (a merge fold keeps the check).
        same_kind = identifier in previous_checks
        for new in sorted(after.values(), key=lambda command: (command.id in candidate_checks) != same_kind):
            if (content_key(new) == content_key(old) and (new.required or not old.required)
                    and set(old.depends_on) <= set(new.depends_on) and new.timeout_seconds >= old.timeout_seconds):
                aliases[identifier] = new.id
                break
    return aliases


def _preserve_criterion_checks(manifest: EnvironmentManifest, previous: EnvironmentManifest, released: set[str],
                               aliases: Mapping[str, str] | None = None, retirable: Collection[str] = ()) -> None:
    # Every lost mapping at once: one per merge round left v24's author fixing them one criterion at a time.
    aliases = aliases or {}
    lost = {identifier: missing for identifier, ids in sorted(previous.criterion_checks.items())
            if identifier not in released and (missing := {item for item in ids if item not in _mapped(manifest, identifier)
                                                         and aliases.get(item) not in _mapped(manifest, identifier)})}
    if lost:
        shown = list(lost.items())[:16]
        message = ("required source criterion coverage removed during repair: criterion_checks for "
                   + '; '.join(f'{_id(identifier)} must still include {_ids(missing)}' for identifier, missing in shown))
        # Dettmore resume-012c: the correction said only to map a failed check back, never that it may be retired
        # with its criteria mapped to a replacement, as every other correction about such a check says.
        if retire := sorted({item for _identifier, missing in shown for item in missing if item in retirable}):
            message += '. ' + retirement_guidance(retire, 'instead of mapping it back, each may be retired')
        raise EnvironmentDiscoveryError(message, code='obligation_removed', ids=[
            identifier for criterion, missing in shown for identifier in (criterion, *sorted(missing))])


def _released_checks(previous: EnvironmentManifest, released: set[str]) -> set[str]:
    """Checks whose every criterion mapping is released: a release retires them with their criteria, and no other."""
    mapped: dict[str, set[str]] = {}
    for criterion, identifiers in previous.criterion_checks.items():
        for identifier in identifiers:
            mapped.setdefault(identifier, set()).add(criterion)
    return {identifier for identifier, criteria in mapped.items() if criteria <= released}


def _mapped(manifest: EnvironmentManifest, criterion: str) -> list[str]:
    return list(manifest.criterion_checks.get(criterion, []))


def preserve_obligations(manifest: EnvironmentManifest, previous: EnvironmentManifest,
                         retired: Collection[str] = (), retirable: Collection[str] = ()) -> None:
    """A fresh judgment can add coverage, never waive a previously required obligation (a retired check's obligations
    are judged by validate_retirements, so it is judged here as still required). ``retirable`` are the checks that may
    be retired instead (failed in an execution, never passed), which a lost coverage correction offers as well."""
    manifest = preservation_view(manifest, previous, retired)
    aliases = duplicate_aliases(previous, manifest)
    if previous.scope_contract is not None and manifest.scope_contract is None:
        message = 'required source scope removed during repair'
        raise EnvironmentDiscoveryError(message, code='obligation_removed')
    # Released criteria, and those a reviewed in-place correction replaced: the corrected criterion must be covered
    # instead (maintainer ruling 2026-12-02). An unrecorded disappearance still holds.
    released = (released_criteria(manifest.scope_contract.finding_ledger) | set(manifest.scope_contract.definition.replacements)
                if manifest.scope_contract is not None else set())
    if previous.scope_contract is not None and manifest.scope_contract is not None:
        preserve_scope(previous.scope_contract.definition, manifest.scope_contract.definition, released=released)
    _preserve_criterion_checks(manifest, previous, released, aliases, retirable)
    retired = _released_checks(previous, released)
    for group in ("requirements", "install", "checks", "services"):
        current = {item.id: item for item in getattr(manifest, group) if item.required}
        for old in getattr(previous, group):
            if not old.required:
                continue
            new = current.get(old.id)
            # A check retired with the released criterion it alone served may leave.
            if new is None and aliases.get(old.id) not in current and not (group == "checks" and old.id in retired):
                message = f"required obligation removed during repair: restore required {group} entry {_id(old.id)}"
                raise EnvironmentDiscoveryError(message, code="obligation_removed", global_owned=group != "checks",
                                                ids=(old.id,))
            if new is None:
                continue  # Merged into an identical kept command, which the alias rule already checked.
            if group == "requirements" and (lost := {item for item in old.checks if item not in new.checks
                                                     and aliases.get(item) not in new.checks and item not in retired}):
                message = f"required obligation coverage removed: requirement {_id(old.id)} must still list checks {_ids(lost)}"
                raise EnvironmentDiscoveryError(message, code="obligation_removed", global_owned=True,
                                                ids=(old.id, *sorted(lost)))
            if group in {"checks", "install"} and old.scope != new.scope:
                message = f"required obligation scope changed: {group} entry {_id(old.id)} must keep its previous scope"
                raise EnvironmentDiscoveryError(message, code="obligation_removed", global_owned=group != "checks",
                                                ids=(old.id,))
            if group == "services":
                for phase in ("init", "start", "health", "stop"):
                    before, after = getattr(old, phase), getattr(new, phase)
                    if before is not None and (
                        after is None
                        or (before.id != after.id and aliases.get(before.id) != after.id)
                        or before.scope != after.scope
                        or (before.required and not after.required)
                    ):
                        message = (f"required service obligation changed: service {_id(old.id)} must keep its required "
                                   f"{phase} command {_id(before.id)} with its previous scope")
                        raise EnvironmentDiscoveryError(message, code="obligation_removed", global_owned=True,
                                                        ids=(old.id, before.id))


REPAIR_OUTSIDE_CLOSURE = "repair_outside_closure"
EXECUTION_COMMAND_CHANGED = "execution_command_changed"
REPAIR_TRIAGE_STALE = "repair_triage_stale"
# Dettmore e2e-73: a delta author rewrote three failed checks in place, which execution preservation refuses (a check
# that ran is fixed; a failed one is retired and replaced). The refusal was fatal, with no correction and no fallback,
# and held the attempt after two calls. The author can act on the named ids, so it is a correction.
# nare-native-029: both delta rounds left a failed install exactly as it ran, and review spent a round each time saying
# so before the full repair took over. The daemon refuses it in the author's own phase instead.
REPAIR_ROOT_UNCHANGED = "repair_root_unchanged"
REPAIR_CORRECTABLE = frozenset({REPAIR_OUTSIDE_CLOSURE, EXECUTION_COMMAND_CHANGED, REPAIR_ROOT_UNCHANGED})
_PHASES = ("init", "start", "health", "stop")


def _commands(manifest: EnvironmentManifest) -> dict[str, Command]:
    commands = {command.id: command for command in [*manifest.install, *manifest.checks]}
    for service in manifest.services:
        commands.update({command.id: command for command in (getattr(service, phase) for phase in _PHASES) if command is not None})
    return commands


def _service_shape(service: Any) -> dict[str, Any]:
    """A service's own declaration; its lifecycle commands are compared as command records."""
    phases = {phase: (command.id if (command := getattr(service, phase)) is not None else None) for phase in _PHASES}
    return {**service.model_dump(mode="json", exclude=set(_PHASES)), **phases}


def _grown(old: Sequence[str], new: Sequence[str], added: set[str]) -> bool:
    """Entries may be added, and only added records may be the additions; nothing established may leave."""
    return set(old) <= set(new) and set(new) - set(old) <= added


@dataclass(frozen=True)
class RecordSet:
    """The records a repair guard compares: a whole manifest, or the part one delta author owns."""

    commands: dict[str, Command] = field(default_factory=dict)
    services: list[Service] = field(default_factory=list)
    requirements: list[Requirement] = field(default_factory=list)
    criterion_checks: dict[str, list[str]] = field(default_factory=dict)
    activation: Activation | None = None
    install_ids: frozenset[str] = frozenset()


def manifest_records(manifest: EnvironmentManifest) -> RecordSet:
    return RecordSet(_commands(manifest), list(manifest.services), list(manifest.requirements),
                     {key: list(value) for key, value in manifest.criterion_checks.items()}, manifest.activation,
                     frozenset(command.id for command in manifest.install))


def part_records(part: Mapping[str, Any]) -> RecordSet:
    """A delta part's records, parsed into the models the merge guard compares."""
    services = [Service.model_validate(item) for item in part.get('services') or []]
    commands = {command.id: command for command in (Command.model_validate(item) for item in
                                                     [*(part.get('install') or []), *(part.get('checks') or [])])}
    for service in services:
        commands.update({command.id: command for command in (getattr(service, phase) for phase in _PHASES)
                         if command is not None})
    activation = part.get('activation')
    return RecordSet(commands, services, [Requirement.model_validate(item) for item in part.get('requirements') or []],
                     {key: list(value) for key, value in (part.get('criterion_checks') or {}).items()},
                     Activation.model_validate(activation) if activation is not None else None,
                     frozenset(item['id'] for item in part.get('install') or [] if isinstance(item, dict) and 'id' in item))


def releasable_paths(before: RecordSet, closure: Collection[str]) -> frozenset[str]:
    """Activation PATH entries that only closure installs create: a repair may drop them while activation is frozen.

    Dettmore scope-007: the repair moved install-ruby's prefix from {cache}/ruby-3.4.2 to {cache}/ruby. Frozen
    activation kept the old entry, which no install created any more, and activation_path_uncreated told the author to
    remove it sixteen times while the merge put it back each time, until the schema allowance ran out. An entry only
    closure installs create belongs to them; one an install outside the closure creates, or one that rule never judges,
    stays frozen.
    """
    if before.activation is None:
        return frozenset()
    install = [command for identifier, command in before.commands.items() if identifier in before.install_ids]
    owned = set(closure)
    return frozenset(path for path in before.activation.path
                     if (sources := activation_path_sources(path, install)) and sources <= owned)


def frozen_records(before: RecordSet, after: RecordSet, triage: RepairTriage,
                   aliases: Mapping[str, str] | None = None) -> set[str]:
    """Records of ``before`` outside the triage closure whose established content changed or vanished in ``after``.

    Growth stays allowed: a requirement's or criterion's check list may gain added checks, and activation may gain
    PATH entries and environment keys while keeping its existing ones. Only records ``before`` holds are judged.

    An admission closure (issue 376, maintainer ruling 2026-11-29) allows no growth: every record, mapping and
    activation entry outside it stays exactly as ``before`` has it, and an added install, check, service, requirement
    or criterion mapping is frozen too.
    """
    aliases = aliases or {}
    closure = set(triage.closure_ids)
    added = set(after.commands) - set(before.commands)
    if is_admission(triage):
        return _admission_frozen(before, after, triage, aliases)
    # A dropped command that an identical kept one replaces is not a frozen record that changed or vanished.
    frozen = {identifier for identifier, command in before.commands.items() if identifier not in closure and (
        (identifier not in after.commands and aliases.get(identifier) not in after.commands)
        or (identifier in after.commands
            and after.commands[identifier].model_dump(mode="json") != command.model_dump(mode="json")))}
    current_services = {service.id: service for service in after.services}
    for service in before.services:
        members = {c.id for c in (getattr(service, phase) for phase in _PHASES) if c is not None}
        if members & closure:
            continue
        if service.id not in current_services or _service_shape(current_services[service.id]) != _service_shape(service):
            frozen.add(service.id)
    current_requirements = {requirement.id: requirement for requirement in after.requirements}
    for requirement in before.requirements:
        if requirement.id in triage.requirement_ids:
            continue
        new = current_requirements.get(requirement.id)
        if (new is None or new.model_dump(mode="json", exclude={"checks"}) != requirement.model_dump(mode="json", exclude={"checks"})
                or not _grown([aliases.get(item, item) for item in requirement.checks], new.checks, added)):
            frozen.add(requirement.id)
    for criterion, identifiers in before.criterion_checks.items():
        if criterion in triage.criterion_ids:
            continue
        if criterion not in after.criterion_checks or not _grown([aliases.get(item, item) for item in identifiers],
                                                                 after.criterion_checks[criterion], added):
            frozen.add(criterion)
    if ACTIVATION not in closure and before.activation is not None:
        old, new_activation = before.activation, after.activation
        releasable = releasable_paths(before, closure)
        kept = [path for path in old.path if path not in releasable or (new_activation and path in new_activation.path)]
        if (new_activation is None or new_activation.path[:len(kept)] != kept
                or any(new_activation.env.get(key) != value for key, value in old.env.items())):
            frozen.add(ACTIVATION)
    return frozen


def _admission_frozen(before: RecordSet, after: RecordSet, triage: RepairTriage, aliases: Mapping[str, str]) -> set[str]:
    """frozen_records for an admission closure: no growth, and every addition (a renamed copy included) is frozen."""
    frozen = frozen_records(before, after, triage.model_copy(update={"roots": {}}), aliases)
    frozen |= set(after.commands) - set(before.commands)
    services = {service.id for service in before.services}
    frozen |= {service.id for service in after.services if service.id not in services}
    requirements = {requirement.id: requirement for requirement in before.requirements}
    # A closure requirement may change its check list only: what it requires is the saved manifest's.
    frozen |= {requirement.id for requirement in after.requirements if requirement.id not in requirements or (
        requirement.model_dump(mode="json", exclude={"checks"})
        != requirements[requirement.id].model_dump(mode="json", exclude={"checks"})) or (
        requirement.id not in triage.requirement_ids and set(requirement.checks) != set(requirements[requirement.id].checks))}
    frozen |= {criterion for criterion, identifiers in after.criterion_checks.items()
               if criterion not in before.criterion_checks or (
                   criterion not in triage.criterion_ids and set(identifiers) != set(before.criterion_checks[criterion]))}
    if ACTIVATION not in triage.closure_ids and before.activation is not None and after.activation != before.activation:
        frozen.add(ACTIVATION)
    return frozen


def refuse_frozen(frozen: set[str]) -> None:
    if frozen:
        message = (f"repair may change only its failure closure; frozen records were changed or removed: "
                   f"{_ids(set(sorted(frozen)[:16]))}. Restore each listed record exactly as it was; a consequence "
                   "re-runs unchanged once its prerequisites pass. Add new records for any new obligation.")
        raise EnvironmentDiscoveryError(message, code=REPAIR_OUTSIDE_CLOSURE)


@dataclass(frozen=True)
class PartView:
    """What a repair part can see: the base part's install ids, the candidate's, and whether anything outside the part
    may change."""

    installs: frozenset[str]
    candidate_installs: frozenset[str]
    environment_changed: bool = False
    # Records that failed the same way in the last two executions and that this repair may change (repeated_roots).
    repeated: tuple[RepeatedFailure, ...] = ()


def unrepaired_roots(before: RecordSet, after: RecordSet, triage: RepairTriage, view: PartView) -> list[str]:
    """Failed commands a repair part leaves exactly as they ran while nothing they could rely on changes, and each
    repeated failure it does not repair (repeated_roots). Each would fail the same way again."""
    return sorted({*_unchanged_roots(before, after, triage, view), *repeated_roots(before, after, triage, view)})


def repeated_roots(before: RecordSet, after: RecordSet, triage: RepairTriage, view: PartView) -> list[str]:
    """Records that failed the same way in the last two executions which this part leaves exactly as they ran, or whose
    failing statement it still runs (issue 376, maintainer ruling 2026-12-05).

    No change elsewhere excuses one: Dettmore scope-012 rebuilt Ruby, the install's prerequisite, for three repairs
    while install-bundle's own trailing ``ruby -e 'require ...'`` line failed identically. A retired check runs its
    failing statement through a record the repair added, such as the required check that replaces it.
    """
    added = [command for identifier, command in after.commands.items() if identifier not in before.commands and command.required]
    found: list[str] = []
    for failure in view.repeated:
        old, new = before.commands.get(failure.id), after.commands.get(failure.id)
        if old is None or new is None or not old.required or failure.id not in triage.roots:
            continue
        holders = [new, *added] if new.required else added
        if (new.model_dump(mode="json") == old.model_dump(mode="json")
                or any(runs_statement(command, failure.statement) for command in holders)):
            found.append(failure.id)
    return found


def service_repairs(before: RecordSet, after: RecordSet) -> dict[str, set[str]]:
    """Changes that can explain each lifecycle failure, including an earlier step on the same service.

    Dropping nonexistent PATH directories cannot make a service load a missing dependency. A new search
    directory, reordered search path, referenced variable or rebuilt install can, subject to independent review.
    """
    changed = {key for key, command in after.commands.items() if before.commands.get(key) != command}
    environment = changed & set(after.install_ids)
    variables: set[str] = set()
    if before.activation and after.activation:
        retained = [path for path in before.activation.path if path in after.activation.path]
        variables = {key for key in before.activation.env.keys() | after.activation.env.keys()
                     if before.activation.env.get(key) != after.activation.env.get(key)}
        if retained != after.activation.path:
            environment.add(ACTIVATION)
    repairs: dict[str, set[str]] = {}
    old_services = {service.id: service for service in before.services}
    for service in after.services:
        earlier = set(environment)
        old = old_services.get(service.id)
        if old and _service_shape(old) != _service_shape(service):
            earlier.add(service.id)
        for phase in _PHASES:
            command = getattr(service, phase)
            if command is not None:
                if variables:
                    references = ' '.join([*command.argv, *command.env.values()])
                    if variables.intersection(re.findall(r'\$(?:\{)?([A-Za-z_][A-Za-z0-9_]*)', references)):
                        earlier.add(ACTIVATION)
                earlier.update(changed & {command.id, *command.depends_on})
                repairs[command.id] = earlier.copy()
    return repairs


def _unchanged_roots(before: RecordSet, after: RecordSet, triage: RepairTriage, view: PartView) -> list[str]:
    """Failed commands a repair part leaves exactly as they ran while nothing they could rely on changes.

    Service steps have their own lifecycle dependencies. For ordinary commands, an install or activation
    change may supply a missing prerequisite. A check group cannot judge work still in progress outside it.
    """
    fixes = service_repairs(before, after)
    unresolved = {key for key, kind in triage.roots.items() if kind == 'service' and key in fixes
                  and not fixes[key] and key in before.commands and before.commands[key].required}
    changed = {identifier for identifier, command in before.commands.items() if identifier not in after.commands
               or after.commands[identifier].model_dump(mode="json") != command.model_dump(mode="json")}
    installs = view.installs
    if (view.environment_changed or view.candidate_installs - installs
            or (after.activation is not None and after.activation != before.activation)):
        return sorted(unresolved)
    services = ([service.model_dump(mode="json") for service in before.services]
                != [service.model_dump(mode="json") for service in after.services])
    environment = services or bool(changed & installs)
    # nare-native-032: replay-done-verified was already retired (not required) and still failed, so it was a root. Its
    # only legal form is the retired record as it ran (retire_edited puts any rewrite back to exactly that), so every
    # reply read as unchanged and fourteen corrections spent the delta's schema budget. A retired command obliges
    # nothing: only a required one is judged.
    return sorted(unresolved | {identifier for identifier, root in triage.roots.items()
                  if root == "command" and identifier in before.commands and before.commands[identifier].required
                  and identifier not in changed
                  and not set(before.commands[identifier].depends_on) & changed
                  and (identifier in installs or not environment)})


def refuse_unrepaired_roots(before: RecordSet, after: RecordSet, triage: RepairTriage, view: PartView) -> None:
    """One correction for both kinds of unrepaired root; ids only, never output or command text."""
    repeated = set(repeated_roots(before, after, triage, view))
    unchanged = set(_unchanged_roots(before, after, triage, view)) - repeated
    parts = []
    if unchanged:
        parts.append(f"repair leaves failed commands exactly as they ran, and nothing they rely on changed: "
                     f"{_ids(unchanged)}. Each would fail the same way again: change it, or what it relies on, to "
                     "address its failure in the execution feedback. For an implicit service dependency, make the "
                     "environment binding explicit on its command. A timeout that expired may only be increased, up to "
                     f"the {int(CHECK_TIMEOUT_CEILING)} second check ceiling; a failed check, or one stopped at that "
                     "ceiling, is retired and replaced by rewriting it.")
    if repeated:
        parts.append(_repeated_message(repeated))
    if parts:
        raise EnvironmentDiscoveryError(" ".join(parts), code=REPAIR_ROOT_UNCHANGED)


def _repeated_message(repeated: Collection[str]) -> str:
    return (f"repair does not change the failing statement of records that failed the same way in the last two "
            f"executions: {_ids(set(repeated))}. Each is left exactly as it ran or still runs the failing_statement "
            "that repeated_failures in the execution feedback quotes beside its error_line. Change or remove that "
            "statement in the record itself; rebuilding a prerequisite or changing other records does not repair it. "
            "Remove an assertion only where that entry's statement_removable is true.")


def refuse_repeated_roots(candidate: EnvironmentManifest, previous: EnvironmentManifest, triage: RepairTriage,
                          repeated: Sequence[RepeatedFailure], locked: Collection[str] = ()) -> None:
    """The repeat rule over a whole repaired manifest: a full repair, including one a delta fell back to, is held to it
    as each delta part is (issue 376, maintainer ruling 2026-12-05). ``locked`` are commands an execution fixed and the
    repair may not change (fixed and not retirable), which are never demanded. Ids only in the correction."""
    view = PartView(frozenset(), frozenset(), repeated=tuple(failure for failure in repeated if failure.id not in locked))
    if found := repeated_roots(manifest_records(previous), manifest_records(candidate), triage, view):
        raise EnvironmentDiscoveryError(_repeated_message(found), code=REPAIR_ROOT_UNCHANGED)


def guard_repair_diff(candidate: EnvironmentManifest, previous: EnvironmentManifest, triage: RepairTriage) -> None:
    """Every record outside the triage closure keeps its established content; added records are judged by review.

    Freezing is by the failure closure, not by execution: a record a preflight stopped before it ran is frozen too.
    Corrections name only safe ids, never model text.
    """
    if previous.digest() != triage.manifest_digest:
        message = "repair triage was computed for another manifest"
        raise EnvironmentDiscoveryError(message, code=REPAIR_TRIAGE_STALE)
    frozen = frozen_records(manifest_records(previous), manifest_records(candidate), triage,
                            duplicate_aliases(previous, candidate))
    if is_admission(triage):
        frozen |= _admission_fields(previous, candidate)
    refuse_frozen(frozen)


def _admission_fields(previous: EnvironmentManifest, candidate: EnvironmentManifest) -> set[str]:
    """The model-owned fields outside every record an admission closure keeps exactly: forwards, local credentials and
    the empty reason."""
    def endpoints(manifest: EnvironmentManifest) -> list[Any]:
        return [endpoint.model_dump(mode="json") for endpoint in manifest.runtime.endpoints] if manifest.runtime is not None else []

    changed = {name for name in ("local_credentials", "empty_reason")
               if candidate.model_dump(mode="json", include={name}) != previous.model_dump(mode="json", include={name})}
    return changed | ({"runtime_endpoints"} if endpoints(candidate) != endpoints(previous) else set())
