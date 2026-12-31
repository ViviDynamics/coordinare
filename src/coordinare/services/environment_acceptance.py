"""Validate the daemon-owned review before any environment readiness decision."""
from __future__ import annotations

import json
import re
from typing import TYPE_CHECKING, Any, Literal

from coordinare_service_inference.environment.execution_source import ExecutionSourceIdentity
from coordinare_service_inference.environment.models import (
    CoverageAssessment,
    EnvironmentManifest,
    ExecutionCapabilities,
    VerificationReport,
    validate_current_coverage,
)
from coordinare_service_inference.environment.runner import stopped_at_limit

from coordinare.services.environment_attempt import EnvironmentDiscoveryError
from coordinare.services.environment_obligations import preserve_execution_obligations
from coordinare.services.environment_runtime_evidence import (
    validate_failed_installer_runtime,
    validate_runtime_evidence,
)

if TYPE_CHECKING:
    from coordinare_service_inference.environment.models import Command

    from coordinare.models.env_cache import EnvCacheState


_MAX_EXECUTION_EVIDENCE_BYTES = 1024 * 1024


class EnvironmentIdentityMismatchError(ValueError):
    """A known runtime identity differs from the accepted clean environment."""

    reason_code = "environment_identity_mismatch"


def accepted_environment(cache: EnvCacheState) -> EnvironmentManifest | None:
    """Return only the complete, matching independently accepted contract."""
    try:
        manifest = EnvironmentManifest.model_validate(cache.environment_manifest)
        assessment = CoverageAssessment.model_validate(cache.environment_assessment)
        validate_current_coverage(manifest, assessment)
        if cache.environment_attempt is not None:
            if not isinstance(cache.environment_attempt, dict):
                return None
            preserve_execution_obligations(manifest, cache.environment_attempt.get('rejected', []))
    except (ValueError, TypeError, EnvironmentDiscoveryError):
        return None
    if (
        not manifest.inventory_digest
        or assessment.inventory_digest != manifest.inventory_digest
        or not manifest.capabilities_digest
        or assessment.capabilities_digest != manifest.capabilities_digest
        or assessment.verdict != "accept"
        or assessment.manifest_digest != manifest.digest()
        or assessment.source_commit != manifest.source_commit
        or cache.bootstrap_commit_sha != manifest.source_commit
        or manifest.symphony_name != cache.symphony_name
        or (assessment.symphony_name and assessment.symphony_name != manifest.symphony_name)
        or any(assessment.inputs.get(path) != digest for path, digest in manifest.inputs.items())
        or not assessment.sources
        or any(path not in assessment.inputs for path in assessment.sources)
    ):
        return None
    return manifest


def immutable_verifier_image(image: str) -> str:
    """Require content identity so an image tag cannot silently invalidate evidence."""
    if not re.fullmatch(r"[^\s@]+@sha256:[0-9a-f]{64}", image):
        message = "environment verification requires an immutable image@sha256 digest"
        raise ValueError(message)
    return image


def consumer_image_matches(evidence: dict[str, Any] | None, image: str) -> bool:
    """A different consumer image needs its own clean execution evidence."""
    try:
        immutable_verifier_image(image)
    except (ValueError, TypeError):
        return False
    return evidence is not None and evidence.get("image_ref") == image


def _execution_data(text: str) -> dict[str, Any]:
    data = json.loads(text)
    if not isinstance(data, dict) or not data.get("platform"):
        message = "execution evidence must be an object"
        raise ValueError(message)
    data.pop("passed", None)  # Recompute, never trust an asserted aggregate.
    return data


def _parse_execution_report(text: str) -> VerificationReport:
    try:
        return VerificationReport.model_validate(_execution_data(text))
    except (ValueError, TypeError) as exc:
        message = "required execution evidence is malformed or missing"
        raise ValueError(message) from exc


def _required_commands(manifest: EnvironmentManifest, scope: str) -> list[Command]:
    required = [check for check in manifest.checks if check.required
                and (not scope or not check.scope or scope in check.scope)]
    for service in manifest.services:
        if service.required:
            required.extend([service.start, service.health, service.stop])
            if service.init is not None:
                required.append(service.init)
    return required


def _validate_execution_results(report: VerificationReport, manifest: EnvironmentManifest, *, installer: bool = False) -> None:
    by_id = {result.id: result for result in report.results}
    if len(by_id) != len(report.results):
        message = "required execution evidence contains duplicate checks"
        raise ValueError(message)
    required = _required_commands(manifest, report.scope)
    if installer:
        required.extend(command for command in manifest.install if command.required)
    digest = manifest.digest()
    if not required or any(
        check.id not in by_id or not by_id[check.id].required
        or by_id[check.id].manifest_digest != digest
        for check in required
    ):
        message = "required execution evidence omitted a check or its identity"
        raise ValueError(message)
    if any(
        result.status == "pass" and result.exit_code != 0
        for check in required for result in [by_id[check.id]]
    ):
        message = "required passing checks must record exit code zero"
        raise ValueError(message)


def execution_report(text: str, cache: EnvCacheState, *, publish: bool = True,
                     runtime_phase: Literal['installer', 'consumer'] = 'consumer') -> VerificationReport:
    """Validate parent-collected results; success text cannot substitute for execution."""
    return _bound_execution_report(text, cache, publish=publish, runtime_phase=runtime_phase)


def failed_installer_report(text: str, cache: EnvCacheState) -> VerificationReport:
    """Retain failed installer evidence for repair; never publish readiness or a receipt."""
    return _bound_execution_report(text, cache, publish=False, runtime_phase='installer', failed_installer=True)


def _bound_execution_report(text: str, cache: EnvCacheState, *, publish: bool,
                            runtime_phase: Literal['installer', 'consumer'],
                            failed_installer: bool = False) -> VerificationReport:
    manifest = accepted_environment(cache)
    if manifest is None:
        message = "required accepted environment contract is missing"
        raise ValueError(message)
    if len(text.encode()) > _MAX_EXECUTION_EVIDENCE_BYTES:
        message = "required execution evidence exceeds its bound"
        raise ValueError(message)
    report = _parse_execution_report(text)
    if report.scope != "":
        message = "required clean execution evidence must cover every scope"
        raise ValueError(message)
    if report.manifest_digest != manifest.digest():
        message = "required execution evidence has the wrong manifest identity"
        raise ValueError(message)
    target = ExecutionCapabilities.model_validate(cache.environment_capabilities)
    if target.digest() != manifest.capabilities_digest or report.platform != target.platform:
        message = 'required execution runtime target differs from accepted capabilities'
        raise ValueError(message)
    try:
        source = ExecutionSourceIdentity.model_validate(cache.environment_execution_source)
    except ValueError as exc:
        message = 'required execution source identity is missing; rebuild the cache'
        raise ValueError(message) from exc
    if source.source_commit != manifest.source_commit or report.execution_source_digest != source.digest():
        message = 'required execution source identity differs'
        raise ValueError(message)
    _validate_execution_results(report, manifest, installer=runtime_phase == 'installer')
    if report.reused_installs and not failed_installer:
        # Issue 376 (maintainer ruling 2026-12-05): an installer run that reused the previous repair generation's
        # installs is repair evidence only. Readiness needs one clean full run from an empty cache, then the consumer.
        message = 'an installer run that reused installs is not acceptance evidence; a clean full run must follow'
        raise ValueError(message)

    if failed_installer:
        if not any(result.required and (result.status == 'fail' or stopped_at_limit(result)) for result in report.results):
            message = 'failed installer evidence requires an actual required failure'
            raise ValueError(message)
        validate_failed_installer_runtime(report, manifest, cache)
    else:
        validate_runtime_evidence(report, manifest, cache, phase=runtime_phase)
    if publish:
        cache.environment_verification = report.model_dump(mode="json")
    return report


def saved_execution_accepted(cache: EnvCacheState) -> bool:
    """Persisted flags cannot claim readiness without complete bound execution evidence."""
    if cache.environment_source_owner is not None or (cache.environment_attempt or {}).get("source_owner") is not None:
        return False
    evidence = cache.environment_verification
    if not isinstance(evidence, dict):
        return False
    data = dict(evidence)
    try:
        image = immutable_verifier_image(data.pop("image_ref", ""))
        target = ExecutionCapabilities.model_validate(cache.environment_capabilities)
        if image != target.image_ref:
            return False
        return bool(execution_report(json.dumps(data), cache, publish=False).passed)
    except (ValueError, TypeError):
        return False
