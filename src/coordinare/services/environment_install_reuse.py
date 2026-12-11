"""Install reuse across execution-repair generations (issue 376, maintainer ruling 2026-12-05).

Without it every repair generation installed everything again from an empty cache. In dettmore-scope-012 each spent
40 to 50 minutes executing, about 40 of them rebuilding a container image that passed every time and had nothing to
do with the failure.

The rule: a passing install from the previous generation is reused, not run, when its own command record and its whole
depends_on closure (full record content, transitively) are unchanged, and the execution source tree, the runtime
(guest base, carrier image and platform) and the platform are the same, and no activation change can reach it
(``activation_touches``). A changed or failed install runs again, and so does everything that depends on it. Services
and checks always run.

Design: the reused installs' output is carried forward, not restored. The previous generation's last installer run
left its cache directory and, for a private runtime, its guest disk (``CarryReceipt``); the reusing run boots that disk
and runs the invalidated installs in that cache, at the mount path its content was built for. Restoring single
installs' output is not possible: nothing records which files or guest images an install wrote. The carried state is
disposable diagnostic state. It is never frozen or published, and a run that reuses anything is never acceptance
evidence (``environment_acceptance`` refuses it). A generation whose reusing run passes gets one clean full run from
an empty, never used cache generation, then the clean consumer, and only that can make it ready. So the cache link
checks and the provenance freeze keep their full meaning: they only ever judge a cache built from nothing. The cost of
carrying forward is residue: a re-run install meets what its earlier run left. A false pass that causes is caught by
the clean full run; a false failure goes to repair as ordinary failure evidence, which names the reused installs.
"""
from __future__ import annotations

import json
import re
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from coordinare_service_inference.environment.runtime import CarryReceipt

from coordinare.services.environment_delta import dependency_digest
from coordinare.services.environment_repair_triage import depends_on_closure

if TYPE_CHECKING:
    from collections.abc import Mapping
    from pathlib import Path

    from coordinare_service_inference.environment.models import (
        EnvironmentManifest,
        VerificationReport,
    )


@dataclass(frozen=True)
class CarriedInstall:
    """What the previous repair generation's last installer run left, and how it was built."""

    cache_dir: Path
    mount: str
    manifest: EnvironmentManifest
    report: VerificationReport
    image_ref: str
    # Its guest disk, for a private runtime; None for a native manifest.
    carry: CarryReceipt | None


def carry_receipt(report: VerificationReport) -> CarryReceipt | None:
    """The guest disk a finished installer run left for the next generation: the disk it sealed for that purpose, its
    trial disk (installs passed, a service or check failed) or its installed disk (a later stage failed)."""
    if report.carry_artifacts is not None:
        return report.carry_artifacts
    if report.trial_artifacts is not None:
        trial = report.trial_artifacts
        binding = (trial.manifest_digest, trial.source_digest, trial.runtime_digest, trial.artifact)
    elif report.runtime_artifacts is not None and len(report.runtime_artifacts.artifacts) == 1:
        sealed = report.runtime_artifacts
        binding = (sealed.manifest_digest, sealed.source_digest, sealed.runtime_digest, sealed.artifacts[0])
    else:
        return None
    manifest_digest, source_digest, runtime_digest, artifact = binding
    return CarryReceipt(schema_version=1, carry=True, manifest_digest=manifest_digest, source_digest=source_digest,
                        runtime_digest=runtime_digest, artifact=artifact)


def _same_identity(carried: CarriedInstall, manifest: EnvironmentManifest, *, source_digest: str, platform: str,
                   image_ref: str) -> bool:
    previous, report = carried.manifest, carried.report
    if report.runtime_incomplete or report.manifest_digest != previous.digest():
        return False
    if (report.execution_source_digest, report.platform, carried.image_ref) != (source_digest, platform, image_ref):
        return False
    if previous.source_commit != manifest.source_commit or previous.activation.path != manifest.activation.path:
        return False
    if previous.runtime != manifest.runtime:
        return False
    if manifest.runtime is None:
        return carried.carry is None
    carry = carried.carry
    return (carry is not None and carry.manifest_digest == previous.digest() and carry.source_digest == source_digest
            and carry.runtime_digest == manifest.runtime.digest())


def reusable_installs(carried: CarriedInstall, manifest: EnvironmentManifest, *, source_digest: str, platform: str,
                      image_ref: str) -> list[str]:
    """The installs of ``manifest`` the next run may reuse from ``carried``, in manifest order; empty when none."""
    if manifest.digest() == carried.manifest.digest() or not _same_identity(
            carried, manifest, source_digest=source_digest, platform=platform, image_ref=image_ref):
        return []
    previous = carried.manifest
    changed = changed_activation_env(previous.activation.env, manifest.activation.env)
    passed = {result.id for result in carried.report.results if result.status == 'pass' and result.exit_code == 0}
    previous_installs = {command.id for command in previous.install}
    reused = []
    for command in manifest.install:
        closure = depends_on_closure(manifest, [command.id])
        if (command.id in previous_installs and set(closure) <= passed & previous_installs
                and dependency_digest(manifest, [command.id]) == dependency_digest(previous, [command.id])
                and not activation_touches(changed, closure)):
            reused.append(command.id)
    return reused


# Installs run under the activation, so an activation change can reach any of them, and a tool may read a variable its
# command never names (bundler reads BUNDLE_GEMFILE). Dettmore native-011: repair 1 added BUNDLER_AUDIT_DB, which
# invalidated every install, and the next generation rebuilt an app image (about 42 minutes) that cannot read it.
# These variables reach every install whatever its command says: process-wide settings, the build toolchain's, proxies
# and certificates, and the XDG base directories many tools keep their state under.
EVERY_INSTALL = frozenset({
    'HOME', 'TMPDIR', 'TMP', 'TEMP', 'LANG', 'LANGUAGE', 'TZ', 'SHELL', 'USER', 'LOGNAME', 'BASH_ENV', 'ENV', 'CDPATH',
    'CC', 'CXX', 'CPP', 'CFLAGS', 'CXXFLAGS', 'CPPFLAGS', 'LDFLAGS', 'LIBS', 'MAKE', 'MAKEFLAGS', 'MAKEOPTS',
    'PKG_CONFIG_PATH', 'PKG_CONFIG_LIBDIR', 'HTTP_PROXY', 'HTTPS_PROXY', 'NO_PROXY', 'ALL_PROXY', 'SSL_CERT_FILE',
    'SSL_CERT_DIR', 'CURL_CA_BUNDLE', 'REQUESTS_CA_BUNDLE', 'NODE_EXTRA_CA_CERTS', 'GIT_SSL_CAINFO',
})
EVERY_INSTALL_PREFIXES = ('LC_', 'LD_', 'DYLD_', 'XDG_', 'GIT_', 'DOCKER_', 'BUILDKIT_')
# A tool prefix shorter than this (GO_, JS_) is too common a word to trust as a name match, so the variable is treated as
# reaching every install.
MIN_TOOL_PREFIX = 3


def changed_activation_env(previous: Mapping[str, str], current: Mapping[str, str]) -> set[str]:
    """Activation variables added, removed or changed, with every variable whose value expands one of them."""
    changed = {key for key in previous.keys() | current.keys() if previous.get(key) != current.get(key)}
    values = {**previous, **current}
    while grown := {key for key, value in values.items() if key not in changed
                    and any(f'${{{name}}}' in value or f'${name}' in value for name in changed)}:
        changed |= grown
    return changed


def activation_touches(changed: set[str], closure: Mapping[str, Any]) -> bool:
    """Whether a changed activation variable can reach an install with this depends_on closure.

    Conservative where it cannot know: a variable in EVERY_INSTALL, with an EVERY_INSTALL_PREFIXES prefix, or with a
    one-word or short tool prefix reaches every install. Any other reaches an install whose closure names the variable
    or its tool, the text before its first underscore, as a word (BUNDLER_AUDIT_DB reaches `gem install bundler`, not
    `docker build`). A false pass this lets through is caught by the clean full run every reusing generation needs."""
    text = json.dumps(closure, sort_keys=True)
    for name in changed:
        upper = name.upper()
        tool = upper.split('_', 1)[0]
        if upper in EVERY_INSTALL or upper.startswith(EVERY_INSTALL_PREFIXES) or '_' not in upper or len(tool) < MIN_TOOL_PREFIX:
            return True
        if re.search(rf'\b{re.escape(name)}\b', text) or re.search(rf'(?i)\b{re.escape(tool)}\b', text):
            return True
    return False


def reuse_contract(carried: CarriedInstall, manifest: EnvironmentManifest, reused: list[str]) -> dict[str, Any]:
    """The installer contract's ``reuse`` field (coordinare_service_inference install_reuse.InstallReuse)."""
    records = {command.id: command.model_dump(mode='json') for command in manifest.install if command.id in reused}
    results = {result.id: result.model_dump(mode='json') for result in carried.report.results if result.id in records}
    return {'base_manifest_digest': carried.manifest.digest(), 'records': records, 'results': results,
            'carry': carried.carry.model_dump(mode='json') if carried.carry is not None else None}
