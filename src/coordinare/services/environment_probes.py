"""Ecosystem-neutral runtime observations, separate from environment acceptance."""
from __future__ import annotations

import hashlib
import json
import re
import uuid
from collections.abc import Awaitable, Callable
from typing import Any, Literal, Self

from coordinare_service_inference.environment.models import (
    UNRESOLVED_PROBE_REFERENCE,
    ExecutionCapabilities,
    ProbeCommand,
)
from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    ValidationError,
    model_serializer,
    model_validator,
)
from pydantic_core import PydanticCustomError

from coordinare.services.environment_attempt import EnvironmentDiscoveryError

MAX_PROBE_SECONDS = 30
# What an outer probe's command may reference as ${NAME} besides its own env: the observer supplies nothing else. A
# private-service probe also gets the runtime's variables, which only its guest knows, so that guest judges it.
OUTER_PROBE_VARIABLES = frozenset({"PATH", "HOME", "TMPDIR", "LANG"})
_REFERENCE = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)\}")
MAX_QUESTION_CHARS = 512
SHA256_LENGTH = 64


class ProbeBase(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, allow_inf_nan=False)


class ProbeRequest(ProbeBase):
    # A fixed constant: an omitted one is not worth a correction (v27 spent a schema repair on it).
    schema_version: Literal[1] = 1
    execution_context: Literal['outer', 'private_service'] = Field(default='outer',
        description='Use outer tools by default; private_service explicitly requests the configured platform-only runtime, never an installed project cache.')
    commands: list[ProbeCommand] = Field(min_length=1, max_length=16)
    citations: dict[str, list[str]] = Field(description="Exactly one key per commands[].id, each with nonempty inspected-source paths.")
    questions: dict[str, str] = Field(description="Exactly one key per commands[].id, each with a nonblank question of 1 to 512 characters.")

    @model_serializer(mode='wrap')
    def native_wire_identity(self, handler: Any) -> dict[str, Any]:
        data: dict[str, Any] = handler(self)
        if self.execution_context == 'outer':
            data.pop('execution_context', None)
        return data

    @model_validator(mode="after")
    def valid_commands(self) -> Self:
        ids = {command.id for command in self.commands}
        if len(ids) != len(self.commands) or set(self.citations) != ids or set(self.questions) != ids:
            raise PydanticCustomError("probe_id_maps", "commands must have unique IDs; citations and questions must each contain exactly those keys")
        for command in self.commands:
            if not self.citations[command.id] or not 1 <= len(self.questions[command.id].strip()) <= MAX_QUESTION_CHARS:
                raise PydanticCustomError("probe_cited_question", "each command requires nonempty citations and a nonblank question of 1 to 512 characters")
        if self.execution_context == "outer":
            self._references_supplied()
        return self

    def _references_supplied(self) -> None:
        """Dettmore resume-056d: dpkg-query's own ${Package} format text reached the observer, which read it as an
        environment reference and reported a probe machinery failure; the batch and the attempt were lost. Refused
        here, the author corrects the command and no batch is spent."""
        for command in self.commands:
            supplied = OUTER_PROBE_VARIABLES | command.env.keys()
            for value in (*command.argv, command.cwd, *command.env.values()):
                if missing := next((name for name in _REFERENCE.findall(value) if name not in supplied), None):
                    raise PydanticCustomError(
                        "probe_reference_unresolved", "commands[{command}]: {guidance}",
                        {"command": command.id, "guidance": UNRESOLVED_PROBE_REFERENCE.format(name="${" + missing + "}")})


# nare-native-005: a repair author called the probe tool with a question inside each command; the strict schema refused
# the call, the author returned its manifest without the required preflight, and a 3.7-hour attempt held. Each command's
# own question and citations have exactly one place to go, so the tool accepts them there too.
PER_COMMAND_KEYS = (('question', 'questions'), ('questions', 'questions'), ('citations', 'citations'))


def probe_tool_schema() -> dict[str, Any]:
    """ProbeRequest's schema, also accepting each command's question and citations inside the command itself."""
    schema = ProbeRequest.model_json_schema()
    definitions = schema.get('$defs', {})
    command = definitions.get('ProbeCommand')
    if isinstance(command, dict):
        properties = command.setdefault('properties', {})
        properties['question'] = {'type': 'string', 'description': "This command's question; may instead go in questions."}
        properties['questions'] = {'type': 'string', 'description': 'Same as question.'}
        properties['citations'] = {'type': 'array', 'items': {'type': 'string'},
                                   'description': "This command's inspected-source paths; may instead go in citations."}
    schema['required'] = [key for key in schema.get('required', []) if key not in {'questions', 'citations'}]
    return schema


def settle_probe_arguments(data: Any) -> Any:
    """Move each command's own question and citations into the keyed maps, never over a different value there."""
    if not isinstance(data, dict) or not isinstance(data.get('commands'), list):
        return data
    settled = dict(data)
    commands = []
    for command in data['commands']:
        if not isinstance(command, dict) or not isinstance(command.get('id'), str):
            commands.append(command)
            continue
        command = dict(command)
        for own, mapped in PER_COMMAND_KEYS:
            if own not in command:
                continue
            target = settled.get(mapped)
            target = dict(target) if isinstance(target, dict) else ({} if target is None else None)
            if target is None or (command['id'] in target and target[command['id']] != command[own]):
                continue  # ambiguous: strict validation reports it
            target[command['id']] = command.pop(own)
            settled[mapped] = target
        commands.append(command)
    settled['commands'] = commands
    return settled


class ProbeEnvelope(ProbeBase):
    probe: ProbeRequest


class ProbePlan(ProbeBase):
    execution_source_digest: str | None = Field(default=None, pattern=r"^[0-9a-f]{64}$")
    execution_id: str = Field(default_factory=lambda: uuid.uuid4().hex, pattern=r"^[0-9a-f]{32}$")
    request: ProbeRequest
    source_commit: str = Field(pattern=r"^[0-9a-f]{40,64}$")
    inventory_digest: str = Field(pattern=r"^[0-9a-f]{64}$")
    inputs: dict[str, str]
    capabilities: ExecutionCapabilities

    @model_validator(mode="after")
    def inspected_citations(self) -> Self:
        if self.request.execution_context == 'private_service' and self.capabilities.runtime is None:
            message = 'private-service preflight requires an explicit runtime policy'
            raise ValueError(message)
        if self.request.execution_context == 'private_service' and self.execution_source_digest is None:
            message = 'private-service preflight requires complete source identity'
            raise ValueError(message)
        if any(path not in self.inputs for paths in self.request.citations.values() for path in paths):
            raise PydanticCustomError("probe_citations_uninspected", "probe citations must be inspected source inputs")
        if any(len(value) != SHA256_LENGTH or any(c not in '0123456789abcdef' for c in value) for value in self.inputs.values()):
            message = "probe input hashes must be actual SHA-256 values"
            raise ValueError(message)
        return self

    def digest(self) -> str:
        return hashlib.sha256(json.dumps(self.model_dump(mode="json"), sort_keys=True, separators=(",", ":")).encode()).hexdigest()


class ProbeAbandonment(ProbeBase):
    """A consumed reservation with no reusable observation, retained for audit."""

    plan: ProbePlan
    plan_digest: str = Field(pattern=r"^[0-9a-f]{64}$")
    # observation_incomplete: the batch ran and was cleaned up, and a probe in it saw nothing (probe machinery failure).
    reason: Literal["authorization_interrupted", "cleanup_reconciled", "observation_incomplete"]
    error_code: str | None = Field(default=None, max_length=128)
    recorded_at: float = Field(ge=0)
    cleanup_confirmed: bool

    @model_validator(mode="after")
    def exact_plan(self) -> Self:
        if self.cleanup_confirmed is not True or self.plan_digest != self.plan.digest():
            message = "abandoned probe requires exact identity and confirmed cleanup"
            raise ValueError(message)
        return self


def probe_batch_timeout(plan: ProbePlan) -> int:
    """Fresh private guests share one batch allowance, bounded by the caller's attempt."""
    return 30 * 60 if plan.request.execution_context == 'private_service' else 120


class ProbeCommandResult(ProbeBase):
    id: str
    status: Literal["completed", "timed_out", "execution_error"]
    exit_code: int | None = None
    output: str
    truncated: bool

    @model_validator(mode="after")
    def consistent_result(self) -> Self:
        if (self.status == "completed") != (self.exit_code is not None) or len(self.output.encode()) > 16 * 1024:
            message = "probe exit status or output bound is invalid"
            raise ValueError(message)
        return self


class ProbeReport(ProbeBase):
    execution_source_digest: str | None = Field(default=None, pattern=r"^[0-9a-f]{64}$")
    schema_version: Literal[1]
    plan_digest: str = Field(pattern=r"^[0-9a-f]{64}$")
    source_commit: str
    image_ref: str
    platform: str
    results: list[ProbeCommandResult] = Field(min_length=1, max_length=16)
    cleanup_confirmed: bool
    plan: ProbePlan | None = None


ProbeExecutor = Callable[[ProbePlan], Awaitable[ProbeReport]]


def validate_saved_probe_reports(reports: list[dict[str, Any]], source_commit: str, capabilities: ExecutionCapabilities) -> None:
    try:
        parsed = [ProbeReport.model_validate(data) for data in reports]
    except ValidationError:
        message = "saved capability preflight evidence is malformed"
        raise EnvironmentDiscoveryError(message, code="probe_report_invalid") from None
    for report in parsed:
        if report.plan is None:
            message = "saved capability observations lack the executed plan; restart after confirmed cleanup"
            raise EnvironmentDiscoveryError(message, code="probe_plan_missing")
        if not report.execution_source_digest:
            message = "saved preflight lacks complete execution source; restart after cleanup"
            raise EnvironmentDiscoveryError(message, code="probe_source_identity")
        validate_probe_report(report.plan, report)
        if report.plan.capabilities.digest() != capabilities.digest():
            message = "saved capability observations differ from current execution capabilities"
            raise EnvironmentDiscoveryError(message, code="probe_report_invalid")
    if any(report.source_commit != source_commit or report.image_ref != capabilities.image_ref
           or report.platform != capabilities.platform or not report.cleanup_confirmed
           or any(item.status == "execution_error" for item in report.results) for report in parsed):
        message = "saved capability preflight is incomplete or differs from the current target"
        raise EnvironmentDiscoveryError(message, code="probe_report_invalid")


def _names_cache(plan: ProbePlan, cache_path: str) -> bool:
    """A probe command that reads the cache, by its template or its mount path, sees a relocation."""
    text = json.dumps(plan.request.model_dump(mode="json")["commands"], sort_keys=True)
    return "{cache}" in text or (bool(cache_path) and cache_path in text)


def select_current_probe_reports(reports: list[dict[str, Any]], source_commit: str,
                                 capabilities: ExecutionCapabilities, *, allow_cache_relocation: bool = False,
                                 reuse_unreferenced: bool = False) -> list[dict[str, Any]]:
    """Retain history externally, but never deliver old-cache observations as current.

    A cache-only relocation keeps an observation when ``reuse_unreferenced`` is set and no probe command names the cache.
    """
    selected = []
    for data in reports:
        try:
            report = ProbeReport.model_validate(data)
        except ValidationError:
            message = 'saved probe report is malformed'
            raise EnvironmentDiscoveryError(message, code='probe_report_invalid') from None
        if report.plan is None:
            validate_saved_probe_reports([data], source_commit, capabilities)
            continue  # validator always holds a report without its plan
        observed = report.plan.capabilities
        validate_saved_probe_reports([data], source_commit, observed)
        if observed.digest() == capabilities.digest():
            selected.append(data)
        elif (not allow_cache_relocation or observed.model_dump(exclude={'cache_mount_path'})
                != capabilities.model_dump(exclude={'cache_mount_path'})):
            message = 'saved probe runtime differs from current capabilities'
            raise EnvironmentDiscoveryError(message, code='probe_report_invalid')
        elif reuse_unreferenced and not _names_cache(report.plan, observed.cache_mount_path):
            selected.append(data)
    return selected


def validate_probe_report(plan: ProbePlan, report: ProbeReport) -> None:
    validate_probe_identity(plan, report)
    validate_probe_observations(report)


def validate_probe_identity(plan: ProbePlan, report: ProbeReport) -> None:
    """The batch ran for this plan and its guest was torn down: the external action is settled, whatever it saw."""
    if (report.execution_source_digest != plan.execution_source_digest or report.plan_digest != plan.digest() or (report.plan is not None and report.plan.digest() != plan.digest())
            or report.source_commit != plan.source_commit
            or report.image_ref != plan.capabilities.image_ref or report.platform != plan.capabilities.platform
            or [result.id for result in report.results] != [command.id for command in plan.request.commands]
            or not report.cleanup_confirmed):
        message = "probe evidence identity, completeness or cleanup is invalid"
        raise EnvironmentDiscoveryError(message, code="probe_report_invalid")


def validate_probe_observations(report: ProbeReport) -> None:
    # A probe that timed out or whose output was truncated is still an observation, carried to the author with its
    # status: Dettmore e2e-15 held a whole attempt, after 58 minutes, on one probe in a batch of seven. Only a failure
    # of the probe machinery itself leaves the batch unobserved.
    if failed := [result for result in report.results if result.status == "execution_error"]:
        # Named, since e2e-15's hold recorded nothing that said which probe it was. Probe ids are schema-validated.
        message = f"probe execution failed: {', '.join(result.id for result in failed[:16])}"
        # Dettmore e2e-27 held here with neither the probe nor the cause on record. An execution_error's output is
        # one of the observer's own fixed reasons (a guest exception class name, or the batch deadline); anything
        # else is withheld.
        detail = '; '.join(f"{result.id}: {_machinery_reason(result.output)}" for result in failed[:16])
        raise EnvironmentDiscoveryError(message, code="probe_observation_incomplete", detail=detail)


_MACHINERY_REASON = re.compile(r"(private probe guest unavailable: [A-Za-z]{1,64}"
                               r"|probe batch time ran out (?:while this probe ran|before this probe started)"
                               r"|probe process or environment could not be resolved)")


def _machinery_reason(output: str) -> str:
    return output if _MACHINERY_REASON.fullmatch(output) else "execution_error"



def bind_probe_report(plan: ProbePlan, report: ProbeReport) -> ProbeReport:
    """Attach the parent-owned executed plan after checking all reported evidence."""
    validate_probe_report(plan, report)
    return report.model_copy(update={"plan": plan.model_copy(deep=True)})
