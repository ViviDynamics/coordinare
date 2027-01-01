"""Opt-in private field validation; run with python -m scripts.validate_environment_repositories.

Inputs are existing pinned snapshots, not a deployment configuration. Accepted
proposals wait for a local operator scope marker before project commands run.
No live daemon or outer automatic retry loop is implied by these direct calls.
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import functools
import hashlib
import inspect
import json
import os
import re
import shutil
import subprocess
import sys
import time
import uuid
from dataclasses import asdict, dataclass, field
from pathlib import Path
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any, cast

from coordinare_service_inference.environment.execution_source import read_source_reference
from coordinare_service_inference.environment.runtime import RuntimePolicy
from scripts import environment_validation_cleanup
from scripts.environment_validation_image import candidate_image, verify_image_code
from scripts.environment_validation_resume import (
    ResumeRefusedError,
    ResumeSource,
    admission_repair_held_record,
    apply_operator_edit,
    archived_attempt,
    load_source,
    rebind,
    resumed_from_record,
    reviewed_from_record,
)

from coordinare.config import ConductingConfig, EnvCacheConfig, TranscriptsConfig
from coordinare.models.env_cache import EnvCacheState
from coordinare.services.activity_log import ActivityLog
from coordinare.services.agent_runtime.configuration import resolve_conducting
from coordinare.services.conductor_calls import ConductorCallLog
from coordinare.services.env_cache import (
    ContractTarget,
    EnvCacheService,
    ResumeReviewer,
    SavedContract,
    sanitise_symphony_name,
    verify_env_cache_clean,
)
from coordinare.services.environment_acceptance import (
    accepted_environment,
    execution_report,
    failed_installer_report,
    immutable_verifier_image,
    saved_execution_accepted,
)
from coordinare.services.environment_attempt import (
    REPAIR_LIMITS,
    DiscoveryChatReply,
    EnvironmentDiscoveryError,
)
from coordinare.services.environment_carrier import carrier_isolation_options
from coordinare.services.environment_install_reuse import (
    CarriedInstall,
    carry_receipt,
    reusable_installs,
    reuse_contract,
)
from coordinare.services.environment_repair import (
    journal_for,
    provenance_refusal_evidence,
    remaining_seconds,
    resumable_attempt,
)
from coordinare.services.environment_repair_trial import TrialUnavailable
from coordinare.services.environment_resume_review import review_rebound_manifest
from coordinare.services.environment_runtime import (
    admit_installer_runtime,
    guest_expiry,
    runtime_verifier_options,
)
from coordinare.services.environment_runtime_evidence import require_runtime_target
from coordinare.services.environment_scope_reuse import (
    AUTHORED_SEED,
    UNREVIEWED_SEED,
    load_authored_scope,
    unreviewed_scope,
)
from coordinare.services.run_transcript import TranscriptCollector

if TYPE_CHECKING:
    from collections.abc import Callable

    from coordinare_service_inference.environment.execution_source import ExecutionSourceBundle
    from coordinare_service_inference.environment.models import (
        EnvironmentManifest,
        VerificationReport,
    )
    from coordinare_service_inference.environment.runtime import TrialReceipt

    from coordinare.services.environment_discovery import ChatJson
    from coordinare.services.environment_probes import ProbePlan
    from coordinare.services.environment_repair_trial import TrialRequest


@dataclass(frozen=True)
class Profile:
    model: str
    base_url: str
    api_key_env: str = "OPENAI_API_KEY"
    structured_transport: str = "json_schema"
    max_tokens: int = 32768
    effort: str | None = None
    request_timeout: float | None = None
    # OpenAI route only: read each reply as a stream, so request_timeout bounds each wait for bytes.
    streaming: bool = False
    # A second model at the same gateway for the independent review seats; None seats `model` everywhere.
    reviewer_model: str | None = None
    # The review phases it seats; empty seats every review.
    reviewer_phases: tuple[str, ...] = ()
    # The native agent runtime's transport: openai (Chat Completions at base_url) or anthropic (the Messages API at
    # the same gateway's root). The chat route is OpenAI-compatible either way.
    native_provider: str = "openai"
    phase_timeout: float = 120
    repair_phase_timeout: float | None = None
    attempt_timeout: float | None = None
    execute: bool = False
    # Unattended runs take the daemon's path: no operator gate on probes or execution (Jason, 2026-11-01).
    unattended: bool = False
    approval_timeout: float = 600
    installer_timeout: float = 900
    save_transcripts: bool = False
    keep_caches: bool = False
    max_schema_repairs: int = 2
    max_coverage_revisions: int = 2
    max_scope_revisions: int = 8
    max_execution_repairs: int = REPAIR_LIMITS["execution"]
    max_review_context_bytes: int = 1024 * 1024
    max_total_reads: int | None = None
    max_model_calls: int | None = None
    context_tokens: int | None = None
    agent_concurrency: int = 12
    private_service_runtime: dict[str, Any] | None = None
    # An earlier run's output directory: its accepted scope is offered to a fresh independent review.
    reuse_scope_from: Path | None = None
    # An earlier (crashed) run's output directory: its authored, unreviewed scope seeds this run, which reviews it in
    # full from round 1 with no earlier review state (maintainer ruling, issue 376). Not combinable with the above.
    reuse_authored_scope_from: Path | None = None
    # An earlier finished run whose accepted contract is rebound to this run's target and executed without discovery.
    # resume_attempt picks its attempt-00N (default: the last). resume_mode "debug" (never gate evidence) executes it
    # with no review or model call; "reviewed" accepts it only through a fresh independent review in this run.
    resume_from: Path | None = None
    resume_attempt: int | None = None
    resume_mode: str = "debug"
    # A debug resume only: an operator edit replacing existing command records (apply_operator_edit); never reviewed.
    resume_edit: Path | None = None
    # Issue 376 (maintainer ruling 2026-12-05): a repair generation reuses the previous generation's unchanged passing
    # installs; a generation that passes that way is ready only after a clean full run. Never in a resumed run.
    install_reuse: bool = True


def reuse_allowed(profile: Profile) -> bool:
    """Whether repair generations may reuse the previous generation's unchanged passing installs."""
    return profile.install_reuse and (profile.resume_from is None or profile.resume_mode == "debug")


def _profile_record(profile: Profile) -> dict[str, Any]:
    """The profile as JSON: paths are recorded as strings."""
    return {key: str(value) if isinstance(value, Path) else value for key, value in asdict(profile).items()}


def env_cache_settings(profile: Profile) -> EnvCacheConfig:
    """The daemon's env-cache settings for a validation run."""
    return EnvCacheConfig(
        manifest_phase_timeout_seconds=profile.phase_timeout,
        manifest_repair_phase_timeout_seconds=profile.repair_phase_timeout,
        manifest_max_schema_repairs=profile.max_schema_repairs,
        manifest_max_coverage_revisions=profile.max_coverage_revisions,
        manifest_max_scope_revisions=profile.max_scope_revisions,
        manifest_max_execution_repairs=profile.max_execution_repairs,
        manifest_max_review_context_bytes=profile.max_review_context_bytes,
        manifest_shard_context_tokens=profile.context_tokens,
        manifest_agent_concurrency=profile.agent_concurrency,
        private_service_runtime=profile.private_service_runtime,
        # Unset budgets take product defaults: the sharded budget when sharding is enabled.
        **{name: value for name, value in (("manifest_attempt_timeout_seconds", profile.attempt_timeout),
            ("manifest_max_total_reads", profile.max_total_reads), ("manifest_max_model_calls", profile.max_model_calls))
           if value is not None},
    )


def native_conducting(profile: Profile) -> ConductingConfig:
    """Bind the native runtime to the requested model and answer encoding.

    The anthropic route reaches the same gateway through its Anthropic Messages endpoint, which the Anthropic client
    addresses as <root>/v1/messages, so base_url (the OpenAI-compatible <root>/v1) loses its /v1. Its answers are
    encoded as a tool call (structured output cannot carry the schemas holding maps), and it takes no effort: nare's
    Anthropic rail sends effort with adaptive thinking, which required reads refuse, so the model's default applies.
    """
    if profile.native_provider == "anthropic":
        return ConductingConfig(backend="anthropic_api", model=profile.model,
            base_url=profile.base_url.rstrip("/").removesuffix("/v1"), api_key_env=profile.api_key_env,
            max_tokens=profile.max_tokens, discovery_max_tokens=profile.max_tokens, effort=None,
            request_timeout=profile.request_timeout,
            structured_transport="tool_call", reviewer_model=profile.reviewer_model,
            reviewer_phases=profile.reviewer_phases)
    return ConductingConfig(backend='openai_api',
        model=profile.model, base_url=profile.base_url, api_key_env=profile.api_key_env,
        max_tokens=profile.max_tokens, discovery_max_tokens=profile.max_tokens, effort=profile.effort,
        request_timeout=profile.request_timeout, streaming=profile.streaming,
        structured_transport=profile.structured_transport, reviewer_model=profile.reviewer_model,
        reviewer_phases=profile.reviewer_phases)


def load_runtime_policy(path: Path) -> dict[str, Any]:
    """Load an explicit platform policy; capability discovery still measures the image."""
    with path.open('rb') as stream:
        raw = stream.read(16385)
    if len(raw) > 16384:
        raise ValueError('private runtime policy exceeds byte bound')
    return RuntimePolicy.model_validate_json(raw).model_dump(mode='json')


@dataclass
class Snapshot:
    source: Path
    commit: str
    org: str
    name: str
    modes: dict[str, str] = field(default_factory=dict, init=False, repr=False)

    async def git(self, *arguments: str, max_bytes: int = 4 * 1024 * 1024) -> bytes:
        """Bound output and reap cancelled reads without touching the snapshot index."""
        env = dict(
            os.environ,
            GIT_OPTIONAL_LOCKS="0",
            GIT_NO_REPLACE_OBJECTS="1",
            GIT_CONFIG_NOSYSTEM="1",
            GIT_CONFIG_GLOBAL=os.devnull,
        )
        proc = await asyncio.create_subprocess_exec(
            "git",
            "-C",
            str(self.source),
            "-c",
            "core.fsmonitor=false",
            "--no-pager",
            *arguments,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
            env=env,
        )
        output = bytearray()
        try:
            async with asyncio.timeout(30):
                if proc.stdout is None:
                    raise ValueError("snapshot Git output unavailable")
                while True:
                    chunk = await proc.stdout.read(min(65536, max_bytes + 1 - len(output)))
                    if not chunk:
                        break
                    output.extend(chunk)
                    if len(output) > max_bytes:
                        raise EnvironmentDiscoveryError(
                            "snapshot source byte limit exceeded", code="snapshot_byte_limit",
                        )
                await proc.wait()
            if proc.returncode:
                raise EnvironmentDiscoveryError(
                    "pinned snapshot object is unavailable", code="snapshot_unavailable",
                )
            return bytes(output)
        finally:
            if proc.returncode is None:
                proc.kill()
                await proc.wait()

    async def verify(self) -> None:
        if not re.fullmatch(r"(?:[0-9a-f]{40}|[0-9a-f]{64})", self.commit):
            raise ValueError("snapshot requires an immutable commit")
        if (await self.git("rev-parse", "HEAD")).decode().strip() != self.commit:
            raise ValueError("snapshot checkout differs from selected commit")
        if await self.git("status", "--porcelain=v1", "--untracked-files=all"):
            raise ValueError("snapshot contains local modifications")

    async def prepare_execution_source(
        self, owner: str, repo: str, *, commit: str, destination: Path, deadline: float,
    ) -> ExecutionSourceBundle:
        from scripts.environment_validation_source import prepare_snapshot_source

        if owner != self.org or repo != self.name:
            raise ValueError('snapshot repository identity differs')
        return await prepare_snapshot_source(self, commit=commit, destination=destination, deadline=deadline)

    async def get_branch_head_sha(self, branch_name: str = 'main') -> str:
        return self.commit

    async def get_file_blob_sha(self, org: str, repo: str, path: str, *, ref: str | None = None) -> str | None:
        from coordinare_service_inference.environment.models import source_path

        source_path(path)
        if org != self.org or repo != self.name or (ref is not None and ref != self.commit):
            raise ValueError('snapshot object identity differs')
        raw = await self.git('--literal-pathspecs', 'ls-tree', '-z', self.commit, '--', path)
        records = [record for record in raw.split(b'\0') if record]
        if len(records) != 1:
            return None
        metadata, name = records[0].split(b'\t', 1)
        _mode, kind, oid = metadata.decode('ascii').split()
        return oid if name.decode() == path and kind == 'blob' else None

    async def get_repository_paths(
        self, owner: str, repo: str, *, ref: str, max_entries: int = 100_000,
    ) -> list[str]:
        if ref != self.commit:
            raise ValueError("snapshot identity differs")
        entries = (await self.git("ls-tree", "-rz", "--full-tree", ref)).split(b"\0")
        self.modes = {}
        for entry in entries:
            if not entry:
                continue
            metadata, path = entry.split(b"\t", 1)
            mode, kind, _digest = metadata.decode("ascii").split()
            if kind == "blob":
                self.modes[path.decode("utf-8")] = mode
        if len(self.modes) > max_entries:
            raise EnvironmentDiscoveryError("snapshot inventory entry limit exceeded")
        return sorted(self.modes)

    async def get_file_content(self, org: str, repo: str, path: str, *, ref: str = "HEAD") -> str | None:
        from coordinare_service_inference.environment.models import source_path

        if ref == 'HEAD':
            ref = self.commit
        if ref != self.commit:
            raise ValueError("snapshot identity differs")
        source_path(path)

        async def fetch(current: str) -> str | None:
            if current not in self.modes:
                return None
            raw = await self.git("show", ref + ":" + current, max_bytes=256 * 1024)
            try:
                return raw.decode("utf-8")
            except UnicodeError:
                return None

        return cast("str | None", await read_source_reference(
            path, {name for name, mode in self.modes.items() if mode == "120000"}, fetch,
        ))


def new_profile_directory(path: Path) -> None:
    """Never overwrite baseline evidence or chmod an unrelated existing directory."""
    path.mkdir(mode=0o700, parents=True, exist_ok=False)


def execution_authorized(
    path: Path, *, manifest_digest: str, source_commit: str, image: str,
) -> bool:
    try:
        if path.is_symlink() or path.stat().st_size > 4096:
            return False
        approval = json.loads(path.read_text())
    except (OSError, ValueError):
        return False
    return (
        isinstance(approval, dict)
        and approval.get("approved") is True
        and approval.get("scope") == "environment_validation"
        and approval.get("manifest_digest") == manifest_digest
        and approval.get("source_commit") == source_commit
        and approval.get("image_ref") == image
    )


def probe_authorized(path: Path, plan: ProbePlan) -> bool:
    try:
        if path.is_symlink() or path.stat().st_size > 4096:
            return False
        approval = json.loads(path.read_text())
    except (OSError, ValueError):
        return False
    return (isinstance(approval, dict) and approval.get("approved") is True
        and approval.get("scope") == "environment_probe" and approval.get("plan_digest") == plan.digest()
        and approval.get("source_commit") == plan.source_commit and approval.get("image_ref") == plan.capabilities.image_ref
        and approval.get("platform") == plan.capabilities.platform)


async def await_probe_approval(target: Path, plan: ProbePlan, *, seconds: float) -> None:
    _write(target / "probe-proposal.json", plan.model_dump(mode="json"))
    async with asyncio.timeout(seconds):
        while not probe_authorized(target / "probe-approved.json", plan):
            await asyncio.sleep(0.25)


def final_readiness(*, installer_passed: bool, clean_passed: bool | None, frozen: bool) -> bool:
    return installer_passed is True and clean_passed is True and frozen is True


def _write(path: Path, value: Any) -> None:
    path.write_text(json.dumps(value, indent=2, ensure_ascii=False) + "\n")


def _event(**fields: Any) -> None:
    sys.stdout.write(json.dumps(fields) + "\n")
    sys.stdout.flush()


def command_timing(phase: str, repository: str, evidence: Any) -> float:
    """Emit each executed command's guest wall clock as an event; returns the phase total in seconds."""
    total = 0.0
    for item in evidence.get("results", []) if isinstance(evidence, dict) else []:
        if item.get("status") == "not_run":
            continue
        seconds = float(item.get("duration_seconds") or 0)
        total += seconds
        _event(repository=repository, stage=f"{phase}_command", command=item.get("id"),
               status=item.get("status"), seconds=round(seconds, 3))
    return round(total, 3)


async def _bounded_wait(process: asyncio.subprocess.Process, timeout: float) -> int:
    try:
        return await asyncio.wait_for(process.wait(), timeout)
    finally:
        if process.returncode is None:
            process.kill()
            await process.wait()


async def _remove_container(name: str) -> bool:
    proc = await asyncio.create_subprocess_exec(
        "docker", "rm", "-f", name,
        stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.PIPE,
    )
    try:
        _, error = await asyncio.wait_for(proc.communicate(), 30)
        return proc.returncode == 0 or b"No such container" in error
    finally:
        if proc.returncode is None:
            proc.kill()
            await proc.wait()


INSTALLER_TAIL_BYTES = 2000


def _time_left(cache: EnvCacheState) -> bool:
    try:
        return remaining_seconds(cache) > 0
    except (ValueError, RuntimeError):
        return False


# Each discovery call already rides out a thirty-minute provider outage; a longer one resumes the same attempt from
# its journal this many times, within its original deadline, as the daemon's next bootstrap cycle would.
MAX_PROVIDER_RESUMES = 2


async def _clone_pinned(snapshot: Snapshot, workspace: Path, time_left: Callable[[], float]) -> None:
    """A private local clone of the pinned commit; it carries no host credential configuration into the image."""
    git_environment = dict(os.environ, GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull,
                           GIT_NO_REPLACE_OBJECTS="1")
    clone_timeout = min(60, time_left())
    cloned = await asyncio.create_subprocess_exec(
        "git",
        "-c",
        "core.hooksPath=" + os.devnull,
        "clone",
        "--quiet",
        "--no-hardlinks",
        "--no-checkout",
        str(snapshot.source),
        str(workspace),
        stdout=asyncio.subprocess.DEVNULL,
        stderr=asyncio.subprocess.DEVNULL,
        env=git_environment,
    )
    if await _bounded_wait(cloned, clone_timeout):
        raise RuntimeError("private installer snapshot clone failed")
    checkout_timeout = min(60, time_left())
    checkout = await asyncio.create_subprocess_exec(
        "git",
        "-C",
        str(workspace),
        "-c",
        "core.hooksPath=" + os.devnull,
        "checkout",
        "--quiet",
        "--detach",
        snapshot.commit,
        stdout=asyncio.subprocess.DEVNULL,
        stderr=asyncio.subprocess.DEVNULL,
        env=git_environment,
    )
    if await _bounded_wait(checkout, checkout_timeout):
        raise RuntimeError("private installer snapshot checkout failed")


def _carrier_report(output: bytes, diagnostics: bytes, log: Path) -> bytes:
    """Only stdout can supply a report. A carrier warning on stderr must not corrupt its JSON."""
    if not diagnostics:
        return output
    from coordinare.lib.redaction import redact_command_text

    detail = redact_command_text(diagnostics.decode(errors="replace"))[-INSTALLER_TAIL_BYTES:]
    log.write_text(detail)
    # Retain a useful crash tail without ever accepting JSON from the diagnostic channel.
    return output if output.strip() else b"No report on stdout\n" + detail.encode()


async def _install(
    snapshot: Snapshot, cache: EnvCacheState, image: str, target: Path, timeout: float, *,
    carried: CarriedInstall | None = None, reuse: dict[str, Any] | None = None, keep_carry: bool = False,
) -> tuple[int, bytes]:
    """A private local clone carries no host credential configuration into the image.

    ``carried`` and ``reuse`` (issue 376): the installer runs in the previous generation's carried cache, mounted where
    its content was built, and skips the installs ``reuse`` names. ``keep_carry``: a failed run keeps its guest disk.
    """
    manifest = accepted_environment(cache)
    if manifest is None:
        raise ValueError("accepted environment disappeared before installation")
    if immutable_verifier_image(image) != (cache.environment_capabilities or {}).get('image_ref'):
        raise ValueError('installer image differs from accepted capabilities')
    expires_at = time.time()+timeout
    if cache.environment_attempt is not None:
        expires_at = min(expires_at, time.time()+remaining_seconds(cache))
    options = [*carrier_isolation_options(), '--cpus', '2', '--memory', '4g', '--pids-limit', '512']
    if manifest.runtime is not None:
        require_runtime_target(manifest, cache)
        if cache.environment_attempt is None or journal_for(cache).status != 'executing':
            raise ValueError('private runtime installer requires an executing original attempt')
        expires_at = min(expires_at, time.time()+manifest.runtime.policy.resources.max_seconds)
        options = runtime_verifier_options(manifest)
        options.extend(['-e', 'COORDINARE_ENV_RUNTIME_EXPIRES_AT='+str(guest_expiry(expires_at, time.time()))])
    phase_deadline = time.monotonic()+timeout

    def time_left() -> float:
        left = min(expires_at-time.time(), phase_deadline-time.monotonic())
        if left <= 0:
            raise TimeoutError('installer original deadline exhausted')
        return left

    workspace = target / ("installer-reuse-source" if carried is not None else "installer-source")
    await _clone_pinned(snapshot, workspace, time_left)
    cache_dir, mount = ((carried.cache_dir, carried.mount) if carried is not None
                        else (cache.cache_dir, "/devenv/" + cache.sanitised_name))
    contract: dict[str, Any] = {"manifest": manifest.model_dump(mode="json"),
                                "execution_source": cache.environment_execution_source}
    if reuse is not None:
        contract["reuse"] = reuse
    if keep_carry:
        contract["keep_carry"] = True
    name = "coordinare-env-validation-" + uuid.uuid4().hex[:12]
    remaining = time_left()
    process = await asyncio.create_subprocess_exec(
        "docker",
        "run",
        "--rm",
        "-i",
        "--name",
        name,
        *options,
        "-e",
        "BASH_ENV=",
        "-e",
        "ENV=",
        "-e",
        "_DEVENV_SOURCED=1",
        "-e",
        "_DEVENV_SKIP_SERVICES=1",
        "-v",
        str(cache_dir) + ":" + mount,
        "-v",
        str(workspace) + ":/repo",
        "--entrypoint",
        "/usr/local/bin/python",
        image,
        "-I",
        "-m",
        "coordinare_service_inference.environment.execution_source_install",
        "--cache",
        mount,
        "--repo",
        "/repo",
        "--scratch",
        "/tmp",
        "--install",
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    try:
        output, diagnostics = await asyncio.wait_for(
            process.communicate(json.dumps(contract, ensure_ascii=False).encode()), remaining,
        )
        assert process.returncode is not None
        stem = "installer-reuse" if carried is not None else "installer"
        return process.returncode, _carrier_report(output, diagnostics, target / f"{stem}-stderr.log")
    finally:
        try:
            removed = await _remove_container(name)
        finally:
            if process.returncode is None:
                process.kill()
                await process.wait()
        if not removed:
            raise RuntimeError("installer cleanup could not be confirmed")


# A trial is a diagnostic run of a few services and checks; it gets far less than an execution.
TRIAL_SECONDS = 900.0


@dataclass
class KeptGeneration:
    """A failed generation kept for repair trials until the repaired generation executes (repair-trial-amendment.md)."""

    cache_dir: Path
    target: Path
    mount: str
    manifest: EnvironmentManifest
    execution_source: dict[str, Any]
    receipt: TrialReceipt
    trials: int = 0


def trial_manifest(base: EnvironmentManifest, request: TrialRequest) -> EnvironmentManifest:
    """The trial manifest exactly as the trial entrypoint composes it from the request."""
    from coordinare_service_inference.environment.runtime_execution import trial_manifest as compose

    return compose(base, request.services, request.checks, request.local_credentials)


async def run_repair_trial(snapshot: Snapshot, kept: KeptGeneration, image: str, cache: EnvCacheState,
                           request: TrialRequest) -> VerificationReport:
    """One trial on the kept generation's trial disk: pinned source, cache read-only, no outer network."""
    from coordinare_service_inference.environment.models import VerificationReport

    kept.trials += 1
    root = kept.target / f"trial-{kept.trials:02}"
    root.mkdir()
    expires_at = time.time() + min(TRIAL_SECONDS, remaining_seconds(cache),
                                   kept.manifest.runtime.policy.resources.max_seconds if kept.manifest.runtime else 0)
    phase_deadline = time.monotonic() + TRIAL_SECONDS

    def time_left() -> float:
        left = min(expires_at - time.time(), phase_deadline - time.monotonic())
        if left <= 0:
            raise TimeoutError("repair trial deadline exhausted")
        return left

    name = "coordinare-env-trial-" + uuid.uuid4().hex[:12]
    process = None
    started = time.monotonic()
    output, timed_out = b"", False
    try:
        await _clone_pinned(snapshot, root / "source", time_left)
        options = [*runtime_verifier_options(kept.manifest), "--network", "none",
                   "-e", "COORDINARE_ENV_RUNTIME_EXPIRES_AT=" + str(guest_expiry(expires_at, time.time()))]
        process = await asyncio.create_subprocess_exec(
            "docker", "run", "--rm", "-i", "--name", name, *options,
            "-e", "BASH_ENV=", "-e", "ENV=", "-e", "_DEVENV_SOURCED=1", "-e", "_DEVENV_SKIP_SERVICES=1",
            "-v", f"{kept.cache_dir}:{kept.mount}:ro", "-v", f"{root / 'source'}:/repo",
            "--entrypoint", "/usr/local/bin/python", image, "-I", "-m",
            "coordinare_service_inference.environment.execution_source_trial",
            "--cache", kept.mount, "--repo", "/repo", "--scratch", "/tmp",
            stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
        )
        payload = {"base": kept.manifest.model_dump(mode="json"), "request": request.model_dump(mode="json"),
                   "execution_source": kept.execution_source, "trial": kept.receipt.model_dump(mode="json")}
        try:
            output, diagnostics = await asyncio.wait_for(process.communicate(json.dumps(payload).encode()), time_left())
            output = _carrier_report(output, diagnostics, root / "trial-stderr.log")
        except TimeoutError:
            timed_out = True
    finally:
        removed = await _remove_container(name)
        if process is not None and process.returncode is None:
            process.kill()
            await process.wait()
        cleaned = await _cleanup_roots([root / "source", root / "runtime-scratch"], image)
        if not (removed and cleaned):
            raise RuntimeError("repair trial cleanup could not be confirmed")
    (root / "trial-output.json").write_bytes(_redact_report_detail(output))
    _event(repository=snapshot.name, stage="repair_trial", trial=kept.trials,
           seconds=round(time.monotonic() - started, 1))
    # Cleanup is confirmed past this point, so a trial without a report is settled: TrialUnavailable answers the
    # author instead of leaving its reservation pending (dettmore-native-017).
    if timed_out:
        raise TrialUnavailable("it ran out of time")
    try:
        data = json.loads(output)
        data.pop("passed", None)  # recomputed, never trusted
        return VerificationReport.model_validate(data)
    except (ValueError, TypeError, AttributeError):
        lines = [line for line in output.decode(errors="replace").splitlines() if line.strip()]
        raise TrialUnavailable(trial_failure_reason(lines)) from None


def trial_failure_reason(lines: list[str]) -> str:
    """The runtime's own refusal, when the trial process ended on one; never project output."""
    for line in reversed(lines[-8:]):
        if match := re.fullmatch(r"(?:RuntimeError|ValueError|TimeoutError): (private runtime [a-z0-9 ;:()_-]{1,120})",
                                 line.strip()):
            return "the runtime refused it (" + match.group(1) + ")"
    return "it produced no report"


def _keep_for_trials(snapshot: Snapshot, service: EnvCacheService, cache: EnvCacheState, target: Path, image: str,
                     result: dict[str, Any], last: CarriedInstall | None = None) -> KeptGeneration | None:
    """Keep a failed generation that sealed a trial disk, and offer its trials to the next repair. ``last`` is where
    its last installer run happened, when that was a carried cache (issue 376 install reuse)."""
    from coordinare_service_inference.environment.runtime import TrialReceipt

    manifest = accepted_environment(cache)
    if not result.get("trial_receipt") or manifest is None or manifest.runtime is None:
        return None
    cache_dir, mount = ((last.cache_dir, last.mount) if last is not None
                        else (cache.cache_dir, "/devenv/" + cache.sanitised_name))
    kept = KeptGeneration(cache_dir=cache_dir, target=target, mount=mount,
                          manifest=manifest, execution_source=dict(cache.environment_execution_source or {}),
                          receipt=TrialReceipt.model_validate(result["trial_receipt"]))
    service.repair_trials[snapshot.name] = functools.partial(run_repair_trial, snapshot, kept, image, cache)
    return kept


async def _release_kept(service: EnvCacheService, name: str, kept: KeptGeneration | None, image: str,
                        result: dict[str, Any], carried: CarriedInstall | None = None) -> None:
    """End a kept generation's trials and remove its cache, unless the next installer reuses it (``carried``); an
    unconfirmed removal holds the run."""
    service.repair_trials.pop(name, None)
    if kept is not None and (carried is None or carried.cache_dir != kept.cache_dir) \
            and not await _cleanup_roots([kept.cache_dir], image):
        result.update(status="held", reason_code="cleanup_unconfirmed")
        message = "kept repair-trial generation cleanup could not be confirmed"
        raise RuntimeError(message)
    return


def _redact_report_detail(output: bytes) -> bytes:
    """Redact runtime text before installer output reaches disk: a report's failure detail and command outputs,
    or all of a crash traceback (it can carry guest console text)."""
    from coordinare.lib.redaction import redact_command_text

    try:
        raw = json.loads(output)
    except ValueError:
        return redact_command_text(output.decode(errors='replace')).encode()
    if not isinstance(raw, dict):
        return redact_command_text(output.decode(errors='replace')).encode()
    if isinstance(raw.get('runtime_incomplete_detail'), str):
        raw['runtime_incomplete_detail'] = _redacted_detail(raw['runtime_incomplete_detail'])
    for item in raw.get('results', []) if isinstance(raw.get('results'), list) else []:
        if isinstance(item, dict) and isinstance(item.get('output'), str):
            # The runner removes known secret values; a value generated during the run needs pattern redaction.
            item['output'] = redact_command_text(item['output'])
    return json.dumps(raw).encode()


def _redacted_evidence(evidence: dict[str, Any]) -> dict[str, Any]:
    """A copy for result.json whose command outputs are pattern-redacted; the original is left untouched."""
    from coordinare.lib.redaction import redact_command_text

    copy = json.loads(json.dumps(evidence))
    for item in copy.get('results', []) if isinstance(copy.get('results'), list) else []:
        if isinstance(item, dict) and isinstance(item.get('output'), str):
            item['output'] = redact_command_text(item['output'])
    return copy


def _redacted_detail(value: object) -> str | None:
    """A runtime failure message can carry guest console text; keep it bounded and redacted."""
    if not isinstance(value, str):
        return None
    from coordinare.lib.redaction import redact_command_text

    return redact_command_text(value)[:600]


def _last_run(cache: EnvCacheState, manifest: EnvironmentManifest, report: VerificationReport, image: str,
              carried: CarriedInstall | None = None) -> CarriedInstall:
    """Where this generation's last installer run left its cache, for the next generation's reuse and trials."""
    cache_dir, mount = ((carried.cache_dir, carried.mount) if carried is not None
                        else (cache.cache_dir, "/devenv/" + cache.sanitised_name))
    return CarriedInstall(cache_dir=cache_dir, mount=mount, manifest=manifest, report=report, image_ref=image,
                          carry=carry_receipt(report))


def _worth_carrying(last: CarriedInstall | None) -> bool:
    """Whether a failed generation's last installer run left anything the next generation could reuse: some passing
    install, and for a private runtime the guest disk its output lives on. Otherwise its cache is removed as before."""
    if last is None or (last.manifest.runtime is not None and last.carry is None):
        return False
    installs = {command.id for command in last.manifest.install}
    return any(result.id in installs and result.status == "pass" for result in last.report.results)


def _reuse_plan(cache: EnvCacheState, manifest: EnvironmentManifest, image: str,
                carried: CarriedInstall | None) -> list[str]:
    """The installs this generation may reuse from ``carried``, the previous generation's last installer run."""
    if carried is None or cache.environment_attempt is None:
        return []
    rejected = journal_for(cache).rejected
    # Only the immediately preceding generation's state is carried: it must be the run the latest rejection judged.
    if not rejected or rejected[-1].get("manifest_digest") != carried.manifest.digest():
        return []
    from coordinare_service_inference.environment.execution_source import ExecutionSourceIdentity

    try:
        source = ExecutionSourceIdentity.model_validate(cache.environment_execution_source)
    except ValueError:
        return []
    return reusable_installs(carried, manifest, source_digest=source.digest(),
                             platform=(cache.environment_capabilities or {}).get("platform", ""), image_ref=image)


async def _run_reusing(snapshot: Snapshot, service: EnvCacheService, state: dict[str, Any], carried: CarriedInstall,
                       reused: list[str], *, image: str, target: Path, profile: Profile, result: dict[str, Any],
                       keep_carry: bool) -> tuple[bool, CarriedInstall | None]:
    """One installer run reusing the previous generation's unchanged passing installs (issue 376). Its failure is
    this generation's ordinary execution failure for repair; its pass only earns the clean full run."""
    from coordinare_service_inference.environment.models import VerificationReport

    cache = state["env_cache"][snapshot.name]
    manifest = accepted_environment(cache)
    if manifest is None:
        raise ValueError("independent acceptance is required before execution")
    record = result["install_reuse"] = {"reused": reused, "base_manifest_digest": carried.manifest.digest(),
                                        "cache_mount": carried.mount, "run_passed": False}
    result.update(stage="installer_reuse", installer_ran=True, installer_passed=False)
    started = time.monotonic()
    try:
        code, output = await _install(snapshot, cache, image, target, profile.installer_timeout, carried=carried,
                                      reuse=reuse_contract(carried, manifest, reused), keep_carry=keep_carry)
    except TimeoutError:
        result.update(status="held", reason_code="installer_timeout",
                      installer_seconds=round(time.monotonic() - started, 1))
        service.on_bootstrap_complete(snapshot.name, False, state)
        return False, None
    record["seconds"] = round(time.monotonic() - started, 1)
    _event(repository=snapshot.name, stage="installer_reuse", seconds=record["seconds"], reused=len(reused))
    (target / "installer-reuse-output.json").write_bytes(_redact_report_detail(output))
    try:
        raw = json.loads(output)
        report = VerificationReport.model_validate({key: value for key, value in raw.items() if key != "passed"})
    except (ValueError, TypeError, AttributeError):
        from coordinare.lib.redaction import redact_command_text

        tail = redact_command_text(output.decode(errors="replace"))[-INSTALLER_TAIL_BYTES:]
        result.update(status="held", reason_code="installer_crashed", installer_output_tail=tail)
        service.on_bootstrap_complete(snapshot.name, False, state)
        return False, None
    record["command_seconds"] = command_timing("installer_reuse", snapshot.name, raw)
    if report.runtime_incomplete or report.runtime_cleanup is False:
        result.update(status="held", reason_code="runtime_incomplete", runtime_incomplete=report.runtime_incomplete,
                      runtime_incomplete_detail=_redacted_detail(report.runtime_incomplete_detail))
        service.on_bootstrap_complete(snapshot.name, False, state)
        return False, None
    if (code == 0 and report.passed and report.reused_installs == sorted(reused)
            and report.manifest_digest == manifest.digest()):
        record["run_passed"] = True
        return True, None
    report = failed_installer_report(output.decode(), cache)
    evidence = {**report.model_dump(mode="json"), "image_ref": image}
    result.update(status="held", reason_code="installer_failed", installer_evidence=_redacted_evidence(evidence),
                  installer_seconds=record["seconds"], installer_command_seconds=record["command_seconds"],
                  trial_receipt=raw.get("trial_artifacts"), execution_source=cache.environment_execution_source)
    service.record_bootstrap_execution(snapshot.name, state, evidence, cleanup_confirmed=True)
    service.on_bootstrap_complete(snapshot.name, False, state)
    return False, _last_run(cache, manifest, report, image, carried)


async def execute_accepted(
    snapshot: Snapshot,
    service: EnvCacheService,
    state: dict[str, Any],
    *,
    image: str,
    target: Path,
    profile: Profile,
    result: dict[str, Any],
    carried: CarriedInstall | None = None,
    keep_carry: bool = False,
) -> CarriedInstall | None:
    """Execute the accepted generation. ``carried``: the previous generation's last installer run, whose unchanged
    passing installs this one reuses (issue 376); ``keep_carry``: a failed run keeps its guest disk for the next one.
    Returns where this generation's last installer run left its cache when the generation failed, else None."""
    cache = state["env_cache"][snapshot.name]
    manifest = accepted_environment(cache)
    if manifest is None:
        raise ValueError("independent acceptance is required before execution")
    for key in ('installer_evidence', 'clean_evidence', 'clean_consumer_detail', 'install_reuse'):
        result.pop(key, None)
    result.update(stage='execution_scope', installer_ran=False, installer_passed=False,
        clean_consumer_ran=False, clean_consumer_passed=None, ready_at_validation=False)
    marker = target / "execution-approved.json"
    remaining = remaining_seconds(cache) if cache.environment_attempt is not None else profile.approval_timeout
    deadline = time.monotonic() + min(profile.approval_timeout, remaining)
    result["execution_authorization"] = "unattended" if profile.unattended else "operator"
    while not profile.unattended and not execution_authorized(
        marker, manifest_digest=manifest.digest(), source_commit=snapshot.commit, image=image,
    ):
        if time.monotonic() >= deadline:
            result.update(
                status="held", stage="execution_scope", reason_code="execution_scope_not_approved",
            )
            return None
        await asyncio.sleep(1)
    await snapshot.verify()
    result.pop("installer_evidence", None)
    result.pop("clean_evidence", None)
    result.pop("clean_consumer_detail", None)
    result.pop("clean_consumer_passed", None)
    reused = _reuse_plan(cache, manifest, image, carried)
    if carried is not None and reused:
        passed, last = await _run_reusing(snapshot, service, state, carried, reused, image=image, target=target,
                                          profile=profile, result=result, keep_carry=keep_carry)
        if not passed:
            return last
        # Maintainer ruling 2026-12-05: a generation that passed using reused installs is not yet accepted. It gets
        # one clean full run from its own empty cache generation, then the clean consumer, as any first run does.
        result["install_reuse"]["clean_confirmation_ran"] = True
    result.update(stage="installer", installer_ran=True, installer_passed=False, clean_consumer_ran=False)
    started = time.monotonic()
    try:
        code, output = await (_install(snapshot, cache, image, target, profile.installer_timeout, keep_carry=True)
                              if keep_carry else _install(snapshot, cache, image, target, profile.installer_timeout))
    except TimeoutError:
        # v39's install outlived the private guest's lifetime; name it instead of an unexplained stage failure.
        result.update(status="held", reason_code="installer_timeout",
                      installer_seconds=round(time.monotonic() - started, 1))
        service.on_bootstrap_complete(snapshot.name, False, state)
        return None
    result["installer_seconds"] = round(time.monotonic() - started, 1)
    _event(repository=snapshot.name, stage="installer", seconds=result["installer_seconds"])
    (target / "installer-output.json").write_bytes(_redact_report_detail(output))
    try:
        raw = json.loads(output)
    except ValueError:
        # The installer crashed before it could report (v30: the private runtime guest exited). Keep a redacted tail
        # as evidence and hold, instead of failing the whole stage with nothing recorded.
        from coordinare.lib.redaction import redact_command_text

        tail = redact_command_text(output.decode(errors="replace"))[-INSTALLER_TAIL_BYTES:]
        result.update(status="held", reason_code="installer_crashed", installer_output_tail=tail)
        service.on_bootstrap_complete(snapshot.name, False, state)
        return None
    if isinstance(raw, dict) and (raw.get('runtime_incomplete') or raw.get('runtime_cleanup') is False):
        # An incomplete run (deadline, seal or teardown) holds without repair; the report keeps what each command
        # did and why the run could not be accepted.
        results = [item for item in raw.get('results', []) if isinstance(item, dict)]
        statuses = [str(item.get('status')) for item in results]
        result.update(status="held", reason_code="runtime_incomplete",
                      runtime_incomplete=raw.get('runtime_incomplete'),
                      runtime_incomplete_detail=_redacted_detail(raw.get('runtime_incomplete_detail')),
                      installer_result_counts={status: statuses.count(status) for status in dict.fromkeys(statuses)},
                      installer_failed_ids=[str(item.get('id')) for item in results
                                            if item.get('status') in ('fail', 'indeterminate')],
                      installer_command_seconds=command_timing("installer", snapshot.name, raw))
        service.on_bootstrap_complete(snapshot.name, False, state)
        return None
    # Failed installer evidence cannot carry a sealed success receipt. Validate it
    # for bounded repair before applying the successful installer admission gate.
    if code != 0 or any(item.get('required') and item.get('status') == 'fail' for item in raw.get('results', [])):
        from coordinare.services.environment_acceptance import failed_installer_report

        report = failed_installer_report(output.decode(), cache)
    else:
        report = execution_report(output.decode(), cache, publish=False, runtime_phase='installer')
    result["installer_passed"] = (
        code == 0
        and report.passed
        and report.platform == cache.environment_capabilities["platform"]
    )
    evidence = {**report.model_dump(mode='json'), 'image_ref':image}
    # A failed run whose installs all passed sealed a trial disk for the next repair (repair-trial-amendment.md).
    result['trial_receipt'] = raw.get('trial_artifacts') if not result["installer_passed"] else None
    result['installer_evidence'] = _redacted_evidence(evidence)
    result['installer_command_seconds'] = command_timing("installer", snapshot.name, evidence)
    result['execution_source'] = cache.environment_execution_source
    if not result["installer_passed"]:
        evidence = {**report.model_dump(mode="json"), "image_ref": image}
        result.update(status="held", reason_code="installer_failed", installer_evidence=_redacted_evidence(evidence))
        service.record_bootstrap_execution(snapshot.name, state, evidence, cleanup_confirmed=True)
        service.on_bootstrap_complete(snapshot.name, False, state)
        return _last_run(cache, manifest, report, image)
    # _install returns only after the outer writer's removal is confirmed.
    admit_installer_runtime(cache, report.model_dump(mode='json'), cleanup_confirmed=True)
    result.update(stage="clean_consumer", clean_consumer_ran=True)
    clean_started = time.monotonic()
    passed, detail = await verify_env_cache_clean(
        state,
        snapshot.name,
        SimpleNamespace(_config=SimpleNamespace(image=image)),
        performer_mounts=(target,),
    )
    result["clean_consumer_seconds"] = round(time.monotonic() - clean_started, 1)
    result["clean_consumer_command_seconds"] = command_timing("clean_consumer", snapshot.name, cache.environment_verification)
    _event(repository=snapshot.name, stage="clean_consumer", seconds=result["clean_consumer_seconds"])
    result.update(
        clean_consumer_passed=passed,
        clean_consumer_detail=detail,
        clean_evidence=cache.environment_verification,
    )
    if passed is not True:
        result.update(status="held", reason_code="clean_consumer_held")
        service.record_bootstrap_execution(snapshot.name, state, cache.environment_verification,
            cleanup_confirmed=passed is False)
        service.on_bootstrap_complete(snapshot.name, False, state)
        return _last_run(cache, manifest, report, image)
    frozen, reason = await service.freeze_provenance(snapshot.name, state)
    result.update(provenance_frozen=frozen, provenance_detail=reason)
    if not frozen and reason and (evidence := provenance_refusal_evidence(cache, reason)) is not None:
        # The clean execution passed and its runtime was confirmed removed; a refusal is a repairable failure.
        service.record_bootstrap_execution(snapshot.name, state, evidence, cleanup_confirmed=True)
    service.on_bootstrap_complete(
        snapshot.name,
        final_readiness(
            installer_passed=result["installer_passed"], clean_passed=passed, frozen=frozen,
        ),
        state,
    )
    result["ready_at_validation"] = cache.cache_dir_ready and saved_execution_accepted(cache)
    result.update(status="ready" if result["ready_at_validation"] else "held", stage="readiness")
    return None if result["ready_at_validation"] else _last_run(cache, manifest, report, image)


def _source_roots(target: Path) -> list[Path]:
    """A generation's private installer source clones (a reusing run clones its own) and runtime scratch."""
    return [target / "installer-source", target / "installer-reuse-source", target / "runtime-scratch"]


async def _cleanup_case(target: Path, cache: EnvCacheState, image: str) -> bool:
    """Remove only private case contents, including files created with container ownership."""
    return await _cleanup_roots([cache.cache_dir, *_source_roots(target)], image)


# Cache roots hold multi-gigabyte installs and guest disks, removed through Docker Desktop's file sharing.
CLEANUP_SECONDS = 600


async def _cleanup_roots(roots: list[Path], image: str) -> bool:
    existing = [root for root in roots if root.is_dir() and not root.is_symlink()]
    if not existing:
        return True
    program = inspect.getsource(environment_validation_cleanup) + "\nremove_contents(Path('/cleanup'))"
    for root in existing:
        name = "coordinare-env-validation-cleanup-" + uuid.uuid4().hex[:12]
        proc = await asyncio.create_subprocess_exec(
            "docker",
            "run",
            "--rm",
            "--name", name,
            "--network",
            "none",
            "-v",
            str(root) + ":/cleanup",
            "--entrypoint",
            "/usr/local/bin/python",
            image,
            "-I",
            "-c",
            program,
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.DEVNULL,
        )
        try:
            if await _bounded_wait(proc, CLEANUP_SECONDS):
                return False
        except TimeoutError:
            # Dettmore e2e-88: removing a kept 1.2 GB trial generation outlasted a 60 s bound, and the raised
            # TimeoutError aborted the run as validation_stage_failed. An unfinished removal is unconfirmed cleanup.
            return False
        finally:
            removed = await _remove_container(name)
        if not removed:
            return False
        root.rmdir()
    return True


RESUME_MODES = {"debug": "resume_debug", "reviewed": "resume_reviewed"}


def _never_ready(result: dict[str, Any]) -> None:
    """A debug resume is debug evidence: a pass is "resume_ready", never "ready", and never ready at validation."""
    result["gate_eligible"] = False
    if result.get("status") == "ready" or result.get("ready_at_validation"):
        result.update(status="resume_ready", resume_passed=True, ready_at_validation=False)


def _unreviewed_adoption(resume: ResumeSource, journal: dict[str, Any], commit: str,
                         ) -> tuple[dict[str, Any] | None, EnvironmentDiscoveryError | None]:
    """A debug resume's source scope for its repair generations to adopt unreviewed, or why it is refused."""
    try:
        raw = (resume.source_dir / resume.repo / "environment-attempt.json").read_bytes()
        return unreviewed_scope(journal, commit, contract_digest=resume.manifest.scope_contract_digest, provenance={
            "source_run": resume.source_dir.name, "source_attempt": resume.attempt,
            "journal_digest": hashlib.sha256(raw).hexdigest()}), None
    except OSError:
        return None, EnvironmentDiscoveryError("scope adoption refused: the source journal is unreadable",
                                               code="scope_adoption_unavailable")
    except EnvironmentDiscoveryError as exc:
        return None, exc


async def _adopt_resumed(service: EnvCacheService, snapshot: Snapshot, cache: EnvCacheState, resume: ResumeSource, *,
                         output: Path, result: dict[str, Any]) -> None:
    """Generation 0 of a resumed run: adopt the saved accepted contract, rebound to this run's target."""
    from coordinare_service_inference.environment.models import CoverageAssessment
    from coordinare_service_inference.environment.models import EnvironmentManifest as Manifest

    _event(repository=snapshot.name, stage="resume", status="adopting", source=str(resume.attempt_dir))
    target = ContractTarget(symphony_name=snapshot.name, repo=snapshot.name, github_org=snapshot.org,
        github_service=snapshot, cache_state=cache, cache_dir=cache.cache_dir,
        cache_mount_path="/devenv/" + cache.sanitised_name, performer_mounts=(output,))
    # Maintainer ruling 2026-12-07: a debug resume's reviewers are shown its operator edit and judge it out of scope.
    saved = SavedContract(manifest=resume.manifest, assessment=resume.assessment,
                          source_execution=resume.execution_source, operator_edit=result.get("resume_operator_edit"))
    changed = await service.adopt_accepted_artifacts(target, saved, rebind)
    result["resumed_from"] = resumed_from_record(
        resume, manifest=Manifest.model_validate(cache.environment_manifest),
        assessment=CoverageAssessment.model_validate(cache.environment_assessment),
        capabilities=cache.environment_capabilities, changed=changed,
    )
    _event(repository=snapshot.name, stage="resume", status="adopted", changed_binding_fields=changed)


async def _review_resumed(service: EnvCacheService, snapshot: Snapshot, cache: EnvCacheState, resume: ResumeSource, *,
                          output: Path, result: dict[str, Any], reviewer: ResumeReviewer) -> None:
    """Generation 0 of a reviewed resume: the saved manifest, rebound to this run, accepted only by a fresh review.

    gate_eligible becomes true only here, after current admission passed and this run's fresh scope and executable
    reviews accepted; every refusal or non-accepting verdict raises before it. A saved manifest current admission
    refuses starts an admission repair when the profile allows an execution repair (maintainer ruling 2026-11-29): the
    authored replacement meets the same gate, and resumed_from records the repair, held or accepted.
    """
    from coordinare_service_inference.environment.models import CoverageAssessment
    from coordinare_service_inference.environment.models import EnvironmentManifest as Manifest

    _event(repository=snapshot.name, stage="resume_review", status="reviewing", source=str(resume.attempt_dir))
    target = ContractTarget(symphony_name=snapshot.name, repo=snapshot.name, github_org=snapshot.org,
        github_service=snapshot, cache_state=cache, cache_dir=cache.cache_dir,
        cache_mount_path="/devenv/" + cache.sanitised_name, performer_mounts=(output,))
    saved = SavedContract(manifest=resume.manifest, assessment=resume.assessment,
                          source_execution=resume.execution_source)
    try:
        await service.review_saved_contract(target, saved, reviewer)
    except EnvironmentDiscoveryError:
        if (held := admission_repair_held_record(resume, cache.environment_attempt)) is not None:
            result["resumed_from"] = held
        raise
    result["resumed_from"] = reviewed_from_record(
        resume, manifest=Manifest.model_validate(cache.environment_manifest),
        assessment=CoverageAssessment.model_validate(cache.environment_assessment),
        capabilities=cache.environment_capabilities, attempt=cache.environment_attempt,
    )
    result["gate_eligible"] = True
    _event(repository=snapshot.name, stage="resume_review", status="accepted",
           assessment_digest=result["resumed_from"]["fresh_review"]["assessment_digest"],
           admission_repair=result["resumed_from"]["began_with_admission_repair"])


async def validate_repository(
    snapshot: Snapshot, *, image: str, output: Path, profile: Profile, chat: ChatJson | None = None,
) -> dict[str, Any]:
    new_profile_directory(output)
    started = time.monotonic()
    resume: ResumeSource | None = None
    resume_refusal = None
    operator_edit: dict[str, Any] | None = None
    reviewed = profile.resume_from is not None and profile.resume_mode == "reviewed"
    if profile.resume_from is not None:
        if profile.resume_mode not in RESUME_MODES:
            resume_refusal = "unknown resume mode"
        elif profile.reuse_scope_from is not None:
            resume_refusal = "a resumed run cannot also reuse a scope for review"
        elif not profile.execute:
            resume_refusal = "a resumed run exists only to execute; it requires execution"
        else:
            try:
                resume = load_source(profile.resume_from, snapshot.name, profile.resume_attempt)
                if profile.resume_edit is not None:
                    resume, operator_edit = apply_operator_edit(resume, profile.resume_edit)
            except ResumeRefusedError as exc:
                resume_refusal = str(exc)
        if resume is not None and reviewed and archived_attempt(resume) is None:
            resume_refusal = "a reviewed resume reviews the source run's scope afresh; its environment-attempt.json is missing"
            resume = None
    cache = EnvCacheState(
        symphony_name=snapshot.name,
        sanitised_name=sanitise_symphony_name(snapshot.name),
        cache_dir=output / "cache",
        bootstrap_commit_sha=snapshot.commit,
        readme_sha=snapshot.commit,
    )
    if profile.reuse_scope_from is not None:
        prior = profile.reuse_scope_from / snapshot.name / "environment-attempt.json"
        if prior.is_file():
            # As after an operator restart: the earlier attempt is archived, and begin_attempt offers its
            # accepted scope for a fresh review when the commit and protocol match.
            cache.environment_attempt_archive = [json.loads(prior.read_text())]
    seed: dict[str, Any] | None = None
    seed_refusal: EnvironmentDiscoveryError | None = None
    if profile.reuse_authored_scope_from is not None:
        if profile.reuse_scope_from is not None or profile.resume_from is not None:
            seed_refusal = EnvironmentDiscoveryError(
                "authored scope refused: it cannot be combined with --reuse-scope-from or --resume-from",
                code="authored_scope_refused")
        else:
            try:
                seed = load_authored_scope(profile.reuse_authored_scope_from, snapshot.name, snapshot.commit)
            except EnvironmentDiscoveryError as exc:
                seed_refusal = exc
        if seed is not None:
            # begin_attempt offers it to the new attempt in place of an archived accepted scope.
            cache.environment_attempt_archive = [{AUTHORED_SEED: seed}]
    adoption: dict[str, Any] | None = None
    adoption_refusal: EnvironmentDiscoveryError | None = None
    if (resume is not None and (reviewed or profile.max_execution_repairs)
            and (journal := archived_attempt(resume)) is not None):
        if reviewed:
            # As with --reuse-scope-from, the source run's accepted scope is offered for a fresh review.
            cache.environment_attempt_archive = [journal]
        else:
            # A debug resume's repairs adopt it as it stands, unreviewed (maintainer ruling 2026-12-06).
            adoption, adoption_refusal = _unreviewed_adoption(resume, journal, snapshot.commit)
            if adoption is not None:
                cache.environment_attempt_archive = [{UNREVIEWED_SEED: adoption}]
    settings = env_cache_settings(profile)
    global_config = SimpleNamespace(
        performer_image=image,
        performer_endpoints=[],
        performer_log_dir=None,
        env_cache_root=output,
        state_file_path=output.parent / "daemon-state" / (snapshot.name + ".json"),
        env_cache=settings,
        # The outer wall clock never undercuts a sharded attempt's longer ceiling.
        bootstrap_max_seconds=int(max(3600, settings.manifest_attempt_timeout_seconds)),
        github_org=snapshot.org,
        project_name=snapshot.name,
        env_bootstrap_max_attempts=3,
    )
    config = SimpleNamespace(
        agent_transport="subprocess", global_config=global_config, symphonies=[],
    )
    service = EnvCacheService(config)
    state = {
        "coordinare_config": config,
        "config": global_config,
        "env_cache": {snapshot.name: cache},
        "github_service": snapshot,
        "env_cache_service": service,
    }
    calls = 0
    review_starts = 0
    source_review_starts = 0
    result = {
        "repository": snapshot.name,
        "source_commit": snapshot.commit,
        "image_ref": image,
        "status": "held",
        "stage": "discovery",
        "independent_review_reached": False,
        "installer_ran": False,
        "clean_consumer_ran": False,
        "ready_at_validation": False,
        "live_daemon_exercised": False,
        "outer_retry_loop_exercised": False,
        "profile": _profile_record(profile),
    }
    if seed is not None:
        # Gate eligibility is unchanged (the scope still meets a full fresh review here), but the reuse is stated.
        result.update(scope_authoring_reused=True, seeded_from=seed["from"])
    if adoption is not None:
        # Never gate evidence (a debug resume); whether a repair generation adopted it is settled at the end.
        result.update(scope_adopted_unreviewed=False, scope_adopted_from=adoption["from"])
    if profile.resume_from is not None:
        # Not gate evidence unless a reviewed resume's fresh review accepts the rebound contract in this run.
        result.update(gate_eligible=False, mode=RESUME_MODES.get(profile.resume_mode, "resume_debug"),
                      stage="resume_review" if reviewed else "resume",
                      **({"resume_operator_edit": operator_edit} if operator_edit is not None else {}))
    native_model = None
    native_calls = None
    # A debug resume without repairs makes no model call, so it needs no model credential.
    if chat is None and (profile.resume_from is None or reviewed or profile.max_execution_repairs):
        native_model = resolve_conducting(native_conducting(profile), environ=os.environ)
        native_calls = ConductorCallLog(TranscriptCollector(output.parent / 'daemon-transcripts',
            enabled=profile.save_transcripts, max_bytes_per_run=TranscriptsConfig().max_bytes_per_run,
            ambient_secrets=os.environ))
        state['conductor_calls'] = native_calls
        activity = ActivityLog()
        def progress(entries: Any) -> None:
            with (output / 'agent-activity.jsonl').open('a') as stream:
                for entry in entries:
                    stream.write(json.dumps(entry.to_dict()) + '\n')
                    _event(repository=snapshot.name, stage='native_agent', progress=entry.text)
        activity.sink = progress
        state['activity_log'] = activity

    selected_chat = chat
    async def recorded(messages: list[dict[str, str]], *, response_schema: dict[str, Any] | None = None,
                       max_context_bytes: int | None = None, context_phase: str = "discovery") -> str | DiscoveryChatReply:
        nonlocal calls, review_starts, source_review_starts
        calls += 1
        call_number = calls
        reviewing = context_phase == 'review'
        source_reviewing = context_phase in {'scope_review', 'scope_shard_review', 'scope_merge_review'}
        source_review_starts += int(source_reviewing and len(messages) == 2)
        review_starts += int(reviewing and len(messages) == 2)
        if selected_chat is None:
            raise ValueError("validation chat unavailable")
        from coordinare.services.environment_response_schema import invoke_chat

        started = time.monotonic()
        response = await invoke_chat(selected_chat, messages, schema=response_schema or {},
                                     max_context_bytes=max_context_bytes, context_phase=context_phase)
        seconds = round(time.monotonic() - started, 3)
        text = response.text if isinstance(response, DiscoveryChatReply) else response
        if profile.save_transcripts:
            _write(
                output / f"chat-{call_number:03}.json",
                {
                    "call": call_number,
                    "phase": context_phase,
                    "messages": messages,
                    "response_schema": response_schema,
                    "wire_response": response.wire_text if isinstance(response, DiscoveryChatReply) else None,
                    "response": text,
                    "usage": dict(response.usage or {})
                    if isinstance(response, DiscoveryChatReply)
                    else None,
                    "finish_reason": response.finish_reason
                    if isinstance(response, DiscoveryChatReply)
                    else None,
                },
            )
        _event(
            repository=snapshot.name,
            stage="review" if reviewing else "discovery",
            call=call_number,
            phase=context_phase,
            seconds=seconds,
            response_bytes=len(text.encode()),
            **({"usage": dict(response.usage or {}), "finish_reason": response.finish_reason}
               if isinstance(response, DiscoveryChatReply) else {}),
        )
        return response

    async def persist_attempt() -> None:
        _write(output / "environment-attempt.json", cache.environment_attempt)
        for index, report in enumerate((cache.environment_attempt or {}).get("probe_reports", [])):
            _write(output / f"probe-{index:03}" / "probe-report.json", report)

    async def approve_probe(plan: ProbePlan) -> None:
        if not profile.execute:
            raise EnvironmentDiscoveryError("probe execution is disabled for this profile", code="probe_execution_disabled")
        index = (cache.environment_attempt or {}).get("probe_batches", 1) - 1
        target = output / f"probe-{index:03}"
        new_profile_directory(target)
        _event(repository=snapshot.name, stage="probe_scope", plan_digest=plan.digest(),
               authorization="unattended" if profile.unattended else "operator")
        if profile.unattended:
            # The plan is still recorded; independent review and the guest's isolation are the gates, as in the daemon.
            _write(target / "probe-proposal.json", plan.model_dump(mode="json"))
            return
        await await_probe_approval(target, plan, seconds=min(profile.approval_timeout, remaining_seconds(cache)))

    state["snapshot_save_fn"] = persist_attempt
    state["environment_probe_authorize"] = approve_probe
    service.bind_kubernetes_state(state)
    attempts = []
    provider_resumes: list[dict[str, Any]] = []
    attempt_target = output
    kept: KeptGeneration | None = None
    # Issue 376 install reuse: the previous generation's last installer run, whose unchanged passing installs the next
    # generation reuses. A debug resume's repair generations reuse too: it is never gate evidence, and a generation
    # that passes with reuse still gets the clean full run (testing approach, 2026-12-05). A reviewed resume, which
    # may be gate evidence, keeps every generation installing from an empty cache.
    reuse_enabled = reuse_allowed(profile)
    carried: CarriedInstall | None = None
    try:
        if resume_refusal is not None:
            raise EnvironmentDiscoveryError("resume refused: " + resume_refusal, code="resume_refused")
        if seed_refusal is not None:
            raise seed_refusal
        if adoption_refusal is not None:
            raise adoption_refusal
        await snapshot.verify()
        # One generation per execution repair the daemon's budget allows, plus the first; the journal's status ends it.
        # Dettmore e2e-47 stopped after a fixed three with one configured repair unused.
        for generation in range(1 + profile.max_execution_repairs):
            service.prepare_bootstrap_generation(cache, carried is not None)
            attempt_target = output / f"attempt-{generation:03}"
            new_profile_directory(attempt_target)
            result["stage"] = "repair_discovery" if generation else "discovery"
            if resume is not None and generation == 0 and not reviewed:
                result["stage"] = "resume"
                await _adopt_resumed(service, snapshot, cache, resume, output=output, result=result)
            else:
                agent_model = (lambda: native_model) if native_model is not None else None
                llm_chat = recorded if native_model is None else None
                for provider_resume in range(MAX_PROVIDER_RESUMES + 1):
                    try:
                        if resume is not None and generation == 0:
                            result["stage"] = "resume_review"
                            await _review_resumed(service, snapshot, cache, resume, output=output, result=result,
                                reviewer=ResumeReviewer(review=review_rebound_manifest, llm_chat=llm_chat,
                                                        agent_model=agent_model))
                            break
                        await service._build_manifest_artifacts(
                            performer_mounts=(output,), symphony_name=snapshot.name, repo=snapshot.name,
                            github_org=snapshot.org, github_service=snapshot, readme_contents={},
                            current_sha=snapshot.commit, cache_dir=cache.cache_dir,
                            cache_mount_path="/devenv/" + cache.sanitised_name,
                            llm_chat=llm_chat, cache_state=cache, agent_model=agent_model,
                        )
                        break
                    except EnvironmentDiscoveryError as exc:
                        if (provider_resume == MAX_PROVIDER_RESUMES or not resumable_attempt(cache)
                                or not _time_left(cache)):
                            raise
                        await persist_attempt()
                        result["outer_retry_loop_exercised"] = True
                        # What the provider said (resume-056i resumed twice into a spent account budget, unnamed).
                        said = {"reason_detail": exc.detail} if exc.detail else {}
                        provider_resumes.append({"generation": generation, "reason_code": exc.code, **said,
                                                 "at": time.time()})
                        result["provider_resumes"] = provider_resumes
                        _event(repository=snapshot.name, stage=result["stage"], status="resuming",
                               generation=generation, reason_code=exc.code, **said)
            # The repaired generation is accepted: its trials are over, and the kept one is removed before it runs,
            # unless it is the carried cache this generation's installer reuses.
            await _release_kept(service, snapshot.name, kept, image, result, carried)
            kept = None
            for name, data in (("accepted-manifest.json", cache.environment_manifest),
                               ("accepted-assessment.json", cache.environment_assessment),
                               ("execution-capabilities.json", cache.environment_capabilities),
                               ("execution-source.json", cache.environment_execution_source)):
                _write(attempt_target / name, data)
                _write(output / name, data)
            result.update(status="accepted_not_executed", stage="coverage",
                manifest_digest=(cache.environment_assessment or {})["manifest_digest"], generation=generation,
                execution_source=cache.environment_execution_source)
            _write(attempt_target / "discovery-result.json", result)
            _write(output / "discovery-result.json", result)
            _event(repository=snapshot.name, stage="coverage", status="accepted",
                generation=generation, manifest_digest=result["manifest_digest"])
            last: CarriedInstall | None = None
            if profile.execute:
                async with asyncio.timeout(remaining_seconds(cache)):
                    last = await execute_accepted(snapshot, service, state, image=image,
                        target=attempt_target, profile=profile, result=result, carried=carried,
                        keep_carry=reuse_enabled and generation < profile.max_execution_repairs)
            if resume is not None and not reviewed:
                _never_ready(result)
            attempts.append(dict(result))
            _write(attempt_target / "result.json", result)
            await persist_attempt()
            if journal_for(cache).status != "repair_pending":
                break
            # All executor cleanup was confirmed before admitting the rejected report. Remove private source/cache
            # contents before preparing another generation, except a cache kept for the repair's trials or carried
            # into the next generation's install reuse.
            kept = _keep_for_trials(snapshot, service, cache, attempt_target, image, result, last)
            previous, carried = carried, (last if reuse_enabled and _worth_carrying(last) else None)
            retained = {path for path in (kept and kept.cache_dir, carried and carried.cache_dir) if path is not None}
            stale = [path for path in dict.fromkeys([cache.cache_dir, *([previous.cache_dir] if previous else [])])
                     if path not in retained]
            cleaned = (await _cleanup_case(attempt_target, cache, image) if stale == [cache.cache_dir]
                       else await _cleanup_roots([*stale, *_source_roots(attempt_target)], image))
            if not cleaned:
                result.update(status="held", reason_code="cleanup_unconfirmed")
                break
    except EnvironmentDiscoveryError as exc:
        result.update(status="held", reason_code=exc.code, reason=str(exc),
                      **({"reason_detail": exc.detail} if exc.detail else {}))
    except Exception as exc:
        result.update(
            status="held", reason_code="validation_stage_failed", error_type=type(exc).__name__,
        )
    finally:
        if native_calls is not None:
            await native_calls.drain()
            journal = cache.environment_attempt or {}
            calls = journal.get('calls', 0)
            identities = [ref.get('identity', {}) for ref in journal.get('agent_checkpoints', {}).values()]
            source_review_starts = sum(identity.get('phase') in {'scope_review', 'scope_shard_review', 'scope_merge_review'}
                                      for identity in identities)
            review_starts = sum(identity.get('role') == 'reviewer' and not str(identity.get('phase', '')).startswith('scope_')
                                for identity in identities)
            result['agent_runtime'] = 'nare'
            if profile.reviewer_model:
                result['reviewer_model'] = profile.reviewer_model
                if profile.reviewer_phases:
                    result['reviewer_phases'] = list(profile.reviewer_phases)
            _write(output / 'agent-activity.json', state['activity_log'].snapshot())
        with contextlib.suppress(RuntimeError):  # an unconfirmed removal already holds the result
            await _release_kept(service, snapshot.name, kept, image, result)
        if carried is not None and not profile.keep_caches and carried.cache_dir != cache.cache_dir:
            # A carried cache is private run state like any generation's; it never outlives the run.
            result["carried_cache_removed"] = await _cleanup_roots([carried.cache_dir], image)
        if isinstance(cache.environment_attempt, dict):
            if seed is not None:
                result["seeded_scope_adopted"] = cache.environment_attempt.get("scope_reused_from") == seed["from"]
            if adoption is not None:
                result["scope_adopted_unreviewed"] = (
                    cache.environment_attempt.get("scope_reused_from") == adoption["from"])
            diagnostics = cache.environment_attempt.get("diagnostics", {})
            result["diagnostics"] = diagnostics
            if (result["stage"] in {"discovery", "repair_discovery", "resume", "resume_review"}
                    and diagnostics.get("stage")):
                result["stage"] = diagnostics["stage"]
        result.update(
            seconds=round(time.monotonic() - started, 2),
            model_calls=calls,
            independent_source_review_reached=source_review_starts > 0,
            independent_source_review_invocations=source_review_starts,
            independent_executable_review_invocations=review_starts,
            independent_review_reached=review_starts > 0,
            independent_review_invocations=review_starts,
            attempts=attempts,
        )
        if not profile.keep_caches and (result["installer_ran"] or result["clean_consumer_ran"]):
            result["private_runtime_contents_removed"] = await _cleanup_case(attempt_target, cache, image)
        try:
            await snapshot.verify()
            result["snapshot_unchanged"] = True
        except Exception:
            result.update(snapshot_unchanged=False, status="held", ready_at_validation=False,
                          reason_code="snapshot_integrity_changed")
        if profile.resume_from is not None and not reviewed:
            _never_ready(result)
        _write(output / "result.json", result)
        _event(
            repository=snapshot.name,
            status=result["status"],
            stage=result["stage"],
            seconds=result["seconds"],
        )
    return result


async def _batch(args: argparse.Namespace, image: str, profile: Profile) -> list[dict[str, Any]]:
    results = []
    if len(set(args.repositories)) != len(args.repositories):
        raise ValueError("duplicate repository selections")
    for name in args.repositories:
        if not re.fullmatch(r"[A-Za-z0-9_.-]+", name) or name in {".", ".."}:
            raise ValueError("invalid repository name")
        entry = args.snapshots / name
        inventory = json.loads((entry / "inventory.json").read_text())
        snapshot = Snapshot(entry / "source", inventory["commit"], args.org, name)
        results.append(
            await validate_repository(
                snapshot, image=image, output=args.output / name, profile=profile,
            ),
        )
        _write(args.output / "results.json", results)
    return results


def _aggregate_read_allowance(value: str) -> int:
    """Use the existing product limits before profile/image/model side effects."""
    try:
        return EnvCacheConfig(manifest_max_total_reads=int(value)).manifest_max_total_reads
    except ValueError:
        message = 'aggregate read allowance must satisfy the configured finite product bounds'
        raise argparse.ArgumentTypeError(message) from None


def _config_value(field: str, value: str) -> Any:
    try:
        return getattr(EnvCacheConfig(**{field: int(value)}), field)
    except ValueError:
        message = f'{field} must satisfy the configured finite product bounds'
        raise argparse.ArgumentTypeError(message) from None


def _model_call_allowance(value: str) -> int:
    return int(_config_value('manifest_max_model_calls', value))


def _context_tokens(value: str) -> int:
    return int(_config_value('manifest_shard_context_tokens', value))


def _agent_concurrency(value: str) -> int:
    return int(_config_value('manifest_agent_concurrency', value))


RESUME_PASSED_EXIT = 3


def exit_status(results: list[dict[str, Any]]) -> int:
    """0 only for gate-eligible readiness. A debug resume never exits 0: 3 when every resumed repository passed.

    A reviewed resume is gate evidence only with gate_eligible true (its fresh review accepted in this run); it then
    exits as a fresh run does.
    """
    if any(result.get("gate_eligible") is False or result.get("mode") == "resume_debug"
           or ("resumed_from" in result and result.get("gate_eligible") is not True) for result in results):
        return RESUME_PASSED_EXIT if results and all(result.get("status") == "resume_ready" for result in results) else 1
    return 0 if results and all(result["ready_at_validation"] for result in results) else 1


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("repositories", nargs="+")
    parser.add_argument("--snapshots", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--org", default="ViviDynamics")
    images = parser.add_mutually_exclusive_group(required=True)
    images.add_argument("--image")
    images.add_argument("--base-image")
    parser.add_argument("--model", required=True)
    parser.add_argument("--reviewer-model", default=None,
                        help="model at the same --base-url for every independent review; authors keep --model")
    parser.add_argument("--reviewer-phases", default=None,
                        help="comma-separated review phases --reviewer-model seats (review is the manifest review); "
                             "default every review")
    parser.add_argument("--base-url", required=True)
    parser.add_argument("--api-key-env", default="OPENAI_API_KEY")
    parser.add_argument("--max-tokens", type=int, default=32768)
    parser.add_argument("--effort")
    parser.add_argument("--request-timeout", type=float, default=None,
                        help="per-request model read timeout in seconds (default: the transport's 600)")
    parser.add_argument("--stream-requests", action="store_true",
                        help="read each native reply as a stream (openai route only): --request-timeout then bounds "
                             "each wait for bytes, so a long reply is never cut off and a silent request is resent")
    parser.add_argument("--structured-transport", choices=["json_schema", "tool_call", "json_object"], default="json_schema")
    parser.add_argument("--native-provider", choices=["openai", "anthropic"], default="openai",
                        help="native agent transport: openai (Chat Completions at --base-url, the default) or anthropic "
                             "(the Anthropic Messages API at the same gateway's root; needs --structured-transport "
                             "tool_call and no --effort)")
    parser.add_argument("--phase-timeout", type=float, default=120)
    parser.add_argument("--repair-phase-timeout", type=float, default=None,
                        help="phase timeout once an execution repair is under way (default: --phase-timeout)")
    parser.add_argument("--attempt-timeout", type=float, default=None)
    parser.add_argument("--installer-timeout", type=int, default=None,
                        help="seconds per installer execution, including its checks (1 to 7200; default: the "
                             "profile's own, 900)")
    parser.add_argument("--max-schema-repairs", type=int, choices=range(REPAIR_LIMITS["schema"] + 1), default=2)
    parser.add_argument("--max-coverage-revisions", type=int, choices=range(REPAIR_LIMITS["coverage"] + 1), default=2,
                        help="executable review revisions")
    parser.add_argument("--max-scope-revisions", type=int, choices=range(REPAIR_LIMITS["scope"] + 1), default=8,
                        help="source scope review revisions, counted separately from executable revisions")
    parser.add_argument("--max-execution-repairs", type=int, choices=range(REPAIR_LIMITS["execution"] + 1), default=None,
                        help=f"default {REPAIR_LIMITS['execution']}, or 0 with --resume-from")
    parser.add_argument("--max-review-context-bytes", type=int, default=1024 * 1024)
    parser.add_argument("--max-total-reads", type=_aggregate_read_allowance, default=None)
    parser.add_argument("--max-model-calls", type=_model_call_allowance, default=None)
    parser.add_argument("--context-tokens", type=_context_tokens, default=None,
                        help="Model context size; enables sharded source discovery for repositories larger than one share")
    parser.add_argument("--agent-concurrency", type=_agent_concurrency, default=12)
    parser.add_argument("--execute", action="store_true")
    parser.add_argument("--approval-timeout", type=float, default=600)
    parser.add_argument("--unattended", action="store_true",
                        help="Run probes and execution without operator approval, as the daemon does; requires --execute")
    parser.add_argument("--save-transcripts", action="store_true")
    parser.add_argument("--keep-caches", action="store_true")
    parser.add_argument("--no-install-reuse", dest="install_reuse", action="store_false",
                        help="install every repair generation from an empty cache (issue 376 install reuse is on by "
                             "default; a generation that passes with reused installs is ready only after a clean "
                             "full run)")
    parser.add_argument("--reuse-scope-from", type=Path, default=None,
                        help="Earlier run output whose accepted scope is reviewed afresh instead of authored again")
    parser.add_argument("--reuse-authored-scope-from", type=Path, default=None,
                        help="Earlier (crashed) run output whose authored, unreviewed scope seeds this run; it is "
                             "reviewed in full from round 1 and no earlier review state is reused")
    parser.add_argument('--runtime-policy', type=Path, help='Explicit private-service platform policy JSON; image contents are verified')
    parser.add_argument("--resume-from", type=Path, default=None,
                        help="a finished run's output whose accepted contract is rebound to this run's target and "
                             "executed with no discovery; see --resume-mode")
    parser.add_argument("--resume-mode", choices=sorted(RESUME_MODES), default="debug",
                        help="debug (default; never gate evidence): no review and no model call. reviewed: gate "
                             "evidence only if a fresh independent review of the rebound manifest and its reused scope "
                             "accepts it in this run; no revision is authored")
    parser.add_argument("--resume-attempt", type=int, default=None,
                        help="the source run's attempt-00N to resume from (default: its last accepted attempt)")
    parser.add_argument("--resume-edit", type=Path, default=None,
                        help="debug resume only: JSON {reason, replace: [command records]} replacing existing commands "
                             "by id before execution; recorded in result.json, never reviewed, never gate evidence")
    args = parser.parse_args(argv)
    if args.installer_timeout is not None and not 1 <= args.installer_timeout <= 7200:
        parser.error("--installer-timeout must be between 1 and 7200 seconds")
    if args.unattended and not args.execute:
        parser.error("--unattended requires --execute")
    if args.native_provider == "anthropic":
        if args.effort is not None:
            parser.error("--effort has no effect on --native-provider anthropic; omit it (the model's default applies)")
        if args.structured_transport != "tool_call":
            parser.error("--native-provider anthropic answers by tool call: pass --structured-transport tool_call")
    if args.reuse_authored_scope_from is not None and (args.reuse_scope_from is not None
                                                       or args.resume_from is not None):
        parser.error("--reuse-authored-scope-from cannot be combined with --reuse-scope-from or --resume-from")
    if args.resume_from is not None:
        if args.reuse_scope_from is not None:
            parser.error("--resume-from cannot be combined with --reuse-scope-from")
        if not args.execute:
            parser.error("--resume-from requires --execute: a resumed run exists only to execute")
        if args.resume_edit is not None and args.resume_mode != "debug":
            parser.error("--resume-edit is for a debug resume only: an edited manifest was never reviewed")
    elif args.resume_attempt is not None or args.resume_mode != "debug" or args.resume_edit is not None:
        parser.error("--resume-attempt, --resume-mode and --resume-edit require --resume-from")
    if args.max_execution_repairs is None:
        # A resumed run's failure holds with its real reason code unless repairs are asked for.
        args.max_execution_repairs = 0 if args.resume_from is not None else REPAIR_LIMITS["execution"]
    new_profile_directory(args.output)
    profile = Profile(
        model=args.model,
        base_url=args.base_url,
        api_key_env=args.api_key_env,
        max_tokens=args.max_tokens,
        effort=args.effort,
        request_timeout=args.request_timeout,
        streaming=args.stream_requests,
        reviewer_model=args.reviewer_model,
        reviewer_phases=tuple(phase for phase in (args.reviewer_phases or '').split(',') if phase),
        native_provider=args.native_provider,
        structured_transport=args.structured_transport,
        phase_timeout=args.phase_timeout,
        repair_phase_timeout=args.repair_phase_timeout,
        attempt_timeout=args.attempt_timeout,
        execute=args.execute,
        unattended=args.unattended,
        approval_timeout=args.approval_timeout,
        # Unset, the profile keeps its own budget: a launcher's Profile subclass sets a longer one (resume-056a's
        # installer was cut at 900 s, mid-build, under a launcher that grants two hours).
        **({} if args.installer_timeout is None else {"installer_timeout": args.installer_timeout}),
        save_transcripts=args.save_transcripts,
        keep_caches=args.keep_caches,
        install_reuse=args.install_reuse,
        max_schema_repairs=args.max_schema_repairs,
        max_coverage_revisions=args.max_coverage_revisions,
        max_scope_revisions=args.max_scope_revisions,
        max_execution_repairs=args.max_execution_repairs,
        max_review_context_bytes=args.max_review_context_bytes,
        max_total_reads=args.max_total_reads,
        max_model_calls=args.max_model_calls,
        context_tokens=args.context_tokens,
        agent_concurrency=args.agent_concurrency,
        private_service_runtime=load_runtime_policy(args.runtime_policy) if args.runtime_policy else None,
        reuse_scope_from=args.reuse_scope_from,
        reuse_authored_scope_from=args.reuse_authored_scope_from,
        resume_from=args.resume_from,
        resume_attempt=args.resume_attempt,
        resume_mode=args.resume_mode,
        resume_edit=args.resume_edit,
    )
    revision = subprocess.check_output([shutil.which("git") or "/usr/bin/git", "rev-parse", "HEAD"], text=True).strip()
    _write(
        args.output / "profile.json",
        {
            "coordinare_commit": revision,
            "profile": _profile_record(profile),
            "snapshots": str(args.snapshots),
            "repositories": args.repositories,
            "org": args.org,
        },
    )
    _event(stage="image_preparation", status="started")
    context = (
        candidate_image(args.base_image, args.output / "image")
        if args.base_image
        else contextlib.nullcontext(args.image)
    )
    with context as image:
        _write(args.output / "image-identity.json", verify_image_code(image))
        results = asyncio.run(_batch(args, image, profile))
    return exit_status(results)


if __name__ == "__main__":
    raise SystemExit(main())
