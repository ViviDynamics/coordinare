"""Failure triage for an execution repair: the closure a delta repair may change, computed by the daemon without a model.

Pure and deterministic: the same failed manifest and report always give the same triage and digest. Roots are the
failed or indeterminate results; not_run results are consequences and never roots. The closure is the roots, the
service lifecycle units they belong to, their depends_on ancestors and their transitive dependents, plus the criteria
and requirements linked to any of those records. Every other record is frozen by the repair guard.

Criterion ownership is not recorded in the manifest (groups come from the reviewed scope), so ``touched_parts`` names
the owners of the closure's records only; a linked criterion belongs to the group that owns it in the scope.

Clean-phase roots (checks, services, activation) and roots of class capability, service or activation_path cannot
depend on install commands, so depends_on never names the installer that produced what they read. For those roots every
install command joins the closure as a candidate producer. Any other install-rooted failure keeps the depends_on closure.

An admission closure (issue 376, maintainer ruling 2026-11-29) is the same shape built from no execution: a reviewed
resume's saved manifest that current admission refuses is repaired closure-limited. Its roots are only the records the
refusal names (class ``admission``), with their service lifecycle units and the criteria and requirements that list
them; no dependency is followed and nothing is a consequence, because nothing ran. Every other record stays exactly as
the saved, previously reviewed manifest has it, and nothing may be added.
"""

from __future__ import annotations

import hashlib
import json
import re
from collections import defaultdict
from itertools import pairwise
from typing import TYPE_CHECKING, Any, Literal

from coordinare_service_inference.environment.static_rules import connectivity_probe
from pydantic import BaseModel, ConfigDict

if TYPE_CHECKING:
    from collections.abc import Iterable, Mapping

    from coordinare_service_inference.environment.models import (
        CheckResult,
        Command,
        EnvironmentManifest,
        VerificationReport,
    )

RootClass = Literal["command", "activation_path", "service", "capability", "network_gate", "provenance", "admission"]
GLOBAL = "global"
ACTIVATION = "activation"
# The daemon's provenance freeze refused the passed cache (Dettmore e2e-92): its installs wrote what it refused.
PROVENANCE = "provenance"
LIFECYCLE = ("init", "start", "health", "stop")
WIDENING = frozenset({"capability", "service", "activation_path", "provenance"})
_CHECK_GROUP = re.compile(r"^(c[0-9]{2,3})[a-z]*-")
COMMAND_NOT_FOUND = 127  # the shell's exit status for a command it could not find
_MISSING_EXECUTABLE = re.compile(r"not found|No such file or directory", re.IGNORECASE)
# An install's own output names missing files of the thing it builds (Dettmore e2e-54: "ls: cannot access
# .../pg_config: No such file or directory"); only a command the shell could not find is a missing capability there.
_MISSING_COMMAND = re.compile(r"command not found|^\S+: (?:\d+: )?\S+: not found\s*$|^env: \S+: No such file or directory\s*$",
                              re.IGNORECASE | re.MULTILINE)


class RepairTriage(BaseModel):
    """What one failed execution implicates, as the daemon persists it before any author is called."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    manifest_digest: str
    roots: dict[str, RootClass]
    consequences: tuple[str, ...]
    closure_ids: tuple[str, ...]
    criterion_ids: tuple[str, ...]
    requirement_ids: tuple[str, ...]
    touched_parts: tuple[str, ...]
    digest: str


def part_of(identifier: str) -> str:
    """The check group owning a check id by prefix; checks outside every prefix are the global author's."""
    match = _CHECK_GROUP.match(identifier)
    return f"{match[1]}-" if match else GLOBAL


def _records(manifest: EnvironmentManifest) -> dict[str, tuple[Command, str | None, str]]:
    """Every executable command by id: (command, service id or None, kind)."""
    records: dict[str, tuple[Command, str | None, str]] = {}
    records.update({command.id: (command, None, "install") for command in manifest.install})
    records.update({command.id: (command, None, "check") for command in manifest.checks})
    for service in manifest.services:
        for phase in LIFECYCLE:
            if (command := getattr(service, phase)) is not None:
                records[command.id] = (command, service.id, "service")
    return records


def _prerequisites(manifest: EnvironmentManifest, records: dict[str, tuple[Command, str | None, str]]) -> dict[str, set[str]]:
    edges = {identifier: {item for item in command.depends_on if item in records}
             for identifier, (command, _service, _kind) in records.items()}
    for service in manifest.services:
        lifecycle = [command for command in (service.init, service.start, service.health) if command is not None]
        for previous, current in pairwise(lifecycle):
            edges[current.id].add(previous.id)
    return edges


def _root_class(command: Command, kind: str, service: str | None, output: str, exit_code: int | None = None) -> RootClass:
    if service is not None:
        return "service"
    if kind == "install" and connectivity_probe(command):
        return "network_gate"
    if kind == "install":
        return "capability" if exit_code == COMMAND_NOT_FOUND or _MISSING_COMMAND.search(output) else "command"
    if _MISSING_EXECUTABLE.search(output):
        return "capability"
    return "command"


def _reach(seeds: set[str], neighbours: dict[str, set[str]]) -> set[str]:
    """Every node reachable from the seeds along one edge direction, seeds included."""
    reached = set(seeds)
    frontier = list(seeds)
    while frontier:
        for node in neighbours.get(frontier.pop(), set()):
            if node not in reached:
                reached.add(node)
                frontier.append(node)
    return reached


def _closure(seeds: set[str], edges: dict[str, set[str]]) -> set[str]:
    """Seeds, their prerequisites, and what depends on the seeds. Prerequisites of dependents are not pulled in, and neither
    are dependents of prerequisites: a part that reads a shared prerequisite is re-judged through its dependency digest."""
    dependents: dict[str, set[str]] = defaultdict(set)
    for child, parents in edges.items():
        for parent in parents:
            dependents[parent].add(child)
    return _reach(seeds, edges) | _reach(seeds, dependents)


def depends_on_closure(manifest: EnvironmentManifest, identifiers: Iterable[str]) -> dict[str, dict[str, Any]]:
    """Full records of the given commands and every command they transitively depend on, by id."""
    records = _records(manifest)
    reached = _reach({identifier for identifier in identifiers if identifier in records}, _prerequisites(manifest, records))
    return {identifier: records[identifier][0].model_dump(mode="json") for identifier in sorted(reached)}


def _result_root(result: CheckResult, manifest: EnvironmentManifest, records: Mapping[str, Any]) -> RootClass | None:
    """A failed result's root class; None for a result no record or daemon step owns."""
    if result.id == ACTIVATION and manifest.activation.path:
        return "activation_path"
    if result.id == PROVENANCE:
        return "provenance"
    if result.id in records:
        command, service, kind = records[result.id]
        return _root_class(command, kind, service, result.output, result.exit_code)
    return None


def triage_failure(manifest: EnvironmentManifest, report: VerificationReport) -> RepairTriage:
    """Triage one failed execution. Raises ValueError when the report has no failed or indeterminate result."""
    records = _records(manifest)
    results = {result.id: result for result in report.results}
    roots: dict[str, RootClass] = {}
    for result in report.results:
        if result.status in {"fail", "indeterminate"} and (root := _result_root(result, manifest, records)) is not None:
            roots[result.id] = root
    if not roots:
        message = "execution failure has no failed result to triage"
        raise ValueError(message)

    members: dict[str, set[str]] = defaultdict(set)
    for identifier, (_command, service, _kind) in records.items():
        if service is not None:
            members[service].add(identifier)
    seeds = set(roots)
    for identifier in roots:
        service = records[identifier][1] if identifier in records else None
        if service is not None:
            seeds |= members[service]
    closure = _closure(seeds, _prerequisites(manifest, records))
    # A capability, service or activation root may be an install's missing product, which no depends_on edge names.
    # Beside a failed install, a missing activation path is taken as that install's missing product (Dettmore e2e-54),
    # so it no longer pulls every install into the closure.
    install_root = any(identifier in records and records[identifier][2] == "install" for identifier in roots)
    clean_root = any((root_class in WIDENING and not (identifier == ACTIVATION and install_root))
                     or (identifier in records and records[identifier][2] != "install")
                     for identifier, root_class in roots.items())
    if clean_root:
        closure |= {identifier for identifier, (_command, _service, kind) in records.items() if kind == "install"}
        closure = _closure(closure, _prerequisites(manifest, records))
    if ACTIVATION in roots:
        closure.add(ACTIVATION)

    criteria = sorted(criterion for criterion, identifiers in manifest.criterion_checks.items() if set(identifiers) & closure)
    requirements = sorted(requirement.id for requirement in manifest.requirements if set(requirement.checks) & closure)
    touched = sorted({part_of(identifier) if identifier in records and records[identifier][2] == "check" else GLOBAL
                      for identifier in closure})
    consequences = sorted(result.id for result in report.results if result.status == "not_run")
    closed_records = {identifier: records[identifier][0].model_dump(mode="json") for identifier in sorted(closure) if identifier in records}
    if ACTIVATION in closure:
        closed_records[ACTIVATION] = manifest.activation.model_dump(mode="json")
    payload = {"manifest_digest": manifest.digest(), "roots": dict(sorted(roots.items())), "consequences": consequences,
               "closure": closed_records, "criteria": criteria, "requirements": requirements, "touched": touched,
               "root_results": {identifier: results[identifier].status for identifier in sorted(roots)}}
    digest = hashlib.sha256(json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode()).hexdigest()
    return RepairTriage(manifest_digest=manifest.digest(), roots=dict(sorted(roots.items())), consequences=tuple(consequences),
                        closure_ids=tuple(sorted(closure)), criterion_ids=tuple(criteria), requirement_ids=tuple(requirements),
                        touched_parts=tuple(touched), digest=digest)


# Root classes whose cause the global part owns even when a check group's record failed: a command the shell could not
# find, a service, an activation path or the cache the installs wrote (WIDENING), and an install's network gate.
GLOBAL_CAUSES = WIDENING | {"network_gate"}


def repair_parts(triage: RepairTriage) -> tuple[str, ...]:
    """The parts a small execution repair re-authors (maintainer ruling 2026-12-06): the owner of each failed record,
    and the global part when a failed record is global or its root class puts the cause there. Every other part stays
    pinned exactly as reviewed.

    ``touched_parts`` is wider: it names the owner of every closure record, so it includes the check groups whose
    checks only depend on a root (consequences that never ran) and, for a clean root, the global part that owns the
    candidate producer installs. Dettmore resume-012c and resume-012d re-authored a group with no failed check, and each
    extra author was one more chance to drop or rewrite a reviewed record before the merge."""
    parts = {part_of(identifier) for identifier in triage.roots}
    if any(root in GLOBAL_CAUSES for root in triage.roots.values()):
        parts.add(GLOBAL)
    return tuple(sorted(parts))


def is_admission(triage: RepairTriage) -> bool:
    """An admission closure (admission_closure): no execution, only refused records; every other record is frozen
    exactly, additions included. Read from the roots alone, which every triage carries."""
    roots = triage.roots
    return bool(roots) and all(root == "admission" for root in roots.values())


def admission_closure(manifest: EnvironmentManifest, refusal: Mapping[str, Any]) -> RepairTriage:
    """The closure of a saved manifest's admission refusal (issue 376): the refused records, never what they relate to.

    ``refusal`` is the reviewed resume's admission repair record (its ``record_ids``, ``codes`` and the refused
    manifest's digest). Roots are the named records the manifest holds, of class ``admission``; a named service
    command brings its lifecycle unit, so the service may change with it. The criteria and requirements that list a
    closure record may change their mappings, so a refused check can be narrowed under its own id. No depends_on edge
    is followed and there are no consequences: nothing executed. The digest binds the refused manifest, the refused
    codes and the closure. Raises ValueError when the refusal names no record of ``manifest`` (nothing a
    closure-limited repair could change) or was recorded for another manifest.
    """
    if refusal.get("refused_manifest_digest") != manifest.digest():
        message = "admission refusal was recorded for another manifest"
        raise ValueError(message)
    records = _records(manifest)
    named = {str(identifier) for identifier in refusal.get("record_ids") or [] if str(identifier) in records}
    if not named:
        message = "admission refusal names no record of the refused manifest"
        raise ValueError(message)
    closure = set(named)
    for identifier in named:
        if (service := records[identifier][1]) is not None:
            closure |= {member for member, (_command, owner, _kind) in records.items() if owner == service}
    roots: dict[str, RootClass] = dict.fromkeys(sorted(named), "admission")
    criteria = sorted(criterion for criterion, identifiers in manifest.criterion_checks.items() if set(identifiers) & closure)
    requirements = sorted(requirement.id for requirement in manifest.requirements if set(requirement.checks) & closure)
    touched = sorted({part_of(identifier) if records[identifier][2] == "check" else GLOBAL for identifier in closure})
    payload = {"source": "admission", "manifest_digest": manifest.digest(), "roots": roots,
               "codes": sorted(str(code) for code in refusal.get("codes") or []),
               "closure": {identifier: records[identifier][0].model_dump(mode="json") for identifier in sorted(closure)},
               "criteria": criteria, "requirements": requirements, "touched": touched}
    digest = hashlib.sha256(json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode()).hexdigest()
    return RepairTriage(manifest_digest=manifest.digest(), roots=roots, consequences=(), closure_ids=tuple(sorted(closure)),
                        criterion_ids=tuple(criteria), requirement_ids=tuple(requirements), touched_parts=tuple(touched),
                        digest=digest)


def install_only_failure(triage: RepairTriage, manifest: EnvironmentManifest) -> bool:
    """Every root is an install command that failed on its own (not a missing capability), or the activation path
    beside one: nothing but installation needs repair."""
    installs = {command.id for command in manifest.install}
    roots = triage.roots
    return (any(identifier in installs for identifier in roots)
            and all((identifier in installs and root_class in {"command", "network_gate"})
                    or (identifier == ACTIVATION and root_class == "activation_path")
                    for identifier, root_class in roots.items()))
