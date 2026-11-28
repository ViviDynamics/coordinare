"""Preflight checks for a coordinare deployment (spec 145 / issue #199).

The failure this exists to prevent: an operator discovers a missing token
permission or an unreachable endpoint when a card fails halfway through a run,
having already spent model budget, and reasonably concludes coordinare is broken
rather than unconfigured.

Every check answers one question an operator can act on, and every failure names
the fix. A check that reports "something is wrong" without saying what to change
has moved the problem rather than found it.

``config validate`` proves the file parses. This proves the world it describes
actually exists. Neither substitutes for the other: a config can be structurally
perfect and point at a host that is not listening.
"""

from __future__ import annotations

import os
import re
from base64 import b64encode
from dataclasses import dataclass, field
from http import HTTPStatus
from typing import TYPE_CHECKING

import httpx

from coordinare.doctor_status import Status
from coordinare.lib.transcript_redaction import redact_text
from coordinare.metrics import _coordinare_version
from coordinare.network_probe import error_status, probe_http
from coordinare.services.stage_jobs import (
    SANDBOX_KUBERNETES_ISSUE,
    SANDBOX_RUNTIME,
    docker_runtimes,
)
from coordinare.transport.base import TransportError

__all__ = [
    "PROBE_TIMEOUT_SECONDS", "CheckResult", "DoctorReport", "Status", "check_dashboard_binding",
    "check_endpoints", "check_kubernetes_egress_enforcement", "check_models", "check_stage_providers", "run_checks",
]

if TYPE_CHECKING:  # pragma: no cover - typing only
    from coordinare.config import Endpoint, ProjectConfiguration
    from coordinare.stage_provider_config import QAreProviderConfig

#: How long to wait for an endpoint before calling it unreachable. Short on
#: purpose: this is a setup gate, and an operator waiting 30 seconds per endpoint
#: to be told something is wrong will stop running it.
PROBE_TIMEOUT_SECONDS = 5.0


@dataclass(frozen=True, slots=True)
class CheckResult:
    """One preflight answer.

    ``fix`` is required for a failure and is the whole point of the check.
    """

    name: str
    status: Status
    detail: str
    fix: str | None = None

    def __post_init__(self) -> None:
        if self.status is Status.FAIL and not self.fix:
            msg = f"check {self.name!r} failed without naming a fix"
            raise ValueError(msg)


@dataclass
class DoctorReport:
    results: list[CheckResult] = field(default_factory=list)

    @property
    def failed(self) -> list[CheckResult]:
        return [r for r in self.results if r.status is Status.FAIL]

    @property
    def ok(self) -> bool:
        return not self.failed

    def render(self) -> str:
        icons = {Status.OK: "PASS", Status.FAIL: "FAIL", Status.WARN: "WARN", Status.SKIP: "SKIP"}
        lines = ["", f"coordinare preflight ({_coordinare_version()})", "=" * 60]
        for r in self.results:
            lines.append(f"  [{icons[r.status]}] {r.name}")
            lines.append(f"         {r.detail}")
            if r.fix:
                lines.append(f"         fix: {r.fix}")
        lines.append("=" * 60)
        if self.ok:
            lines.append(
                "No blocking failures. Review the warnings above; Coordinare can start."
                if any(result.status is Status.WARN for result in self.results)
                else "All checks passed. Coordinare should be able to start.",
            )
            lines.append("")
            lines.append("These checks cover reachability, configuration and permissions.")
            lines.append("Warnings identify what could not be verified. These checks cannot prove")
            lines.append("model output quality; that is only known after the model runs.")
        else:
            lines.append(f"{len(self.failed)} check(s) failed. Each names its fix above.")
        lines.append("")
        return "\n".join(lines)


def _uses_ollama_tags(base_url: str, kind: str | None) -> bool:
    return kind == "ollama" and not httpx.URL(base_url).path.rstrip("/").endswith("/v1")


def _models_url(base_url: str, kind: str | None = None) -> str:
    url = httpx.URL(base_url)
    route = "/api/tags" if _uses_ollama_tags(base_url, kind) else "/models"
    return str(url.copy_with(path=url.path.rstrip("/") + route, username="", password="", fragment=None))


def _endpoint_headers(endpoint: Endpoint) -> dict[str, str]:
    credential = os.environ.get(getattr(endpoint, "auth_env", None) or "", "")
    if credential:
        return {"Authorization": "Bearer " + credential}
    url = httpx.URL(endpoint.base_url or "")
    if url.username or url.password:
        encoded = b64encode(f"{url.username}:{url.password}".encode()).decode("ascii")
        return {"Authorization": "Basic " + encoded}
    return {}


def _safe_endpoint_text(text: str, endpoint: Endpoint) -> str:
    """Redact known credentials and token patterns before rendering diagnostics."""
    url = httpx.URL(endpoint.base_url or "")
    secrets = [url.username, url.password, *url.params.values()]
    secrets.append(_endpoint_headers(endpoint).get("Authorization", "").partition(" ")[2])
    # Known credentials must be hidden even when shorter than the general
    # transcript redactor's minimum exact-secret length.
    for secret in sorted({secret for secret in secrets if secret}, key=len, reverse=True):
        text = text.replace(secret, "[REDACTED]")
    text = re.sub(r"(://)[^/\s@]+@", r"\1", text)
    return redact_text(text)


def _probe_endpoint(
    base_url: str, timeout: float = PROBE_TIMEOUT_SECONDS, *, headers: dict[str, str] | None = None,
    kind: str | None = None,
) -> tuple[Status, str]:
    try:
        # Credentials belong to this endpoint. Never follow a redirect to a
        # different host (including when a client's default enables redirects).
        response = probe_http(lambda: httpx.get(
            _models_url(base_url, kind), headers=headers, timeout=timeout, follow_redirects=False,
        ))
    except httpx.HTTPError as exc:
        return error_status(exc), "could not reach the endpoint after bounded retries"
    status = Status.OK if response.is_success else Status.WARN
    return status, f"responded with HTTP {response.status_code}"


def _list_models(
    base_url: str, headers: dict[str, str], timeout: float = PROBE_TIMEOUT_SECONDS, *, kind: str | None = None,
) -> list[str] | None:
    """Return served ids, including an empty catalog, or None if unavailable."""
    try:
        response = probe_http(lambda: httpx.get(
            _models_url(base_url, kind), headers=headers, timeout=timeout, follow_redirects=False,
        ))
        if not response.is_success:
            return None
        payload = response.json()
        catalog_key, id_key = ("models", "name") if _uses_ollama_tags(base_url, kind) else ("data", "id")
        if not isinstance(payload, dict) or not isinstance(payload.get(catalog_key), list):
            return None
        models = payload[catalog_key]
        if any(not isinstance(model, dict) or not isinstance(model.get(id_key), str) for model in models):
            return None
        return [model[id_key] for model in models]
    except (httpx.HTTPError, ValueError):
        return None


def check_endpoints(config: ProjectConfiguration) -> list[CheckResult]:
    """FR-009 — is each configured model endpoint actually reachable?"""
    results: list[CheckResult] = []
    for endpoint in config.endpoints:
        base_url = getattr(endpoint, "base_url", None)
        if not base_url:
            results.append(
                CheckResult(
                    name=f"endpoint '{endpoint.name}'",
                    status=Status.SKIP,
                    detail=(
                        f"kind '{endpoint.kind}' is a native provider with no base_url; "
                        "reachability is checked when a request is made"
                    ),
                ),
            )
            continue

        status, detail = _probe_endpoint(base_url, headers=_endpoint_headers(endpoint), kind=endpoint.kind)
        safe_url = str(httpx.URL(base_url).copy_with(username="", password="", query=None, fragment=None))
        route = _safe_endpoint_text(_models_url(safe_url, endpoint.kind), endpoint)
        route_hint = "" if _uses_ollama_tags(base_url, endpoint.kind) else "base_url usually ends in /v1. "
        results.append(
            CheckResult(
                name=f"endpoint '{endpoint.name}'",
                status=status,
                detail=f"{route}: {detail}",
                fix=(
                    None
                    if status is Status.OK
                    else (
                        f"Verify GET {route}; {route_hint}"
                        "Check credentials, start the service, or correct base_url for endpoint "
                        f"'{endpoint.name}'. If coordinare runs in Docker and the endpoint is on "
                        "the host, use host.docker.internal rather than localhost."
                    )
                ),
            ),
        )
    return results


def check_models(config: ProjectConfiguration) -> list[CheckResult]:
    """FR-011 — does the endpoint serve the model that is configured?

    On a mismatch the check lists what the endpoint *does* serve, because that is
    almost always the fix: the name is misspelled, or the model was never pulled.
    """
    by_name = {e.name: e for e in config.endpoints}
    results: list[CheckResult] = []

    for model_endpoint in config.model_endpoints:
        endpoint = by_name.get(model_endpoint.endpoint)
        base_url = getattr(endpoint, "base_url", None) if endpoint else None
        headers = _endpoint_headers(endpoint) if endpoint else {}
        if not base_url and endpoint and endpoint.kind == "openai" and headers:
            base_url = "https://api.openai.com/v1"
        available = _list_models(base_url, headers, kind=endpoint.kind) if base_url and endpoint else None
        if available is None or endpoint is None:
            results.append(
                CheckResult(
                    name=f"model '{model_endpoint.name}'",
                    status=Status.SKIP,
                    detail="Model enumeration is unavailable; the configured model is checked on first use.",
                ),
            )
            continue

        if model_endpoint.model in available:
            results.append(
                CheckResult(
                    name=f"model '{model_endpoint.name}'",
                    status=Status.OK,
                    detail=_safe_endpoint_text(
                        f"'{model_endpoint.model}' is served by '{model_endpoint.endpoint}'", endpoint,
                    ),
                ),
            )
        else:
            shown = ", ".join(_safe_endpoint_text(model, endpoint)[:80] for model in sorted(available)[:8]) or "(none)"
            more = "" if len(available) <= 8 else f" (+{len(available) - 8} more)"
            load_hint = (
                _safe_endpoint_text(f"pull it with `ollama pull {model_endpoint.model}`", endpoint)
                if endpoint.kind == "ollama" else "load the configured model"
            )
            results.append(
                CheckResult(
                    name=f"model '{model_endpoint.name}'",
                    status=Status.WARN,
                    detail=_safe_endpoint_text(
                        f"'{model_endpoint.model}' is not served by '{model_endpoint.endpoint}'", endpoint,
                    ),
                    fix=(
                        f"Set model_endpoints[].model to a served id, or {load_hint}. "
                        f"Served ids: {shown}{more}"
                    ),
                ),
            )
    return results


def check_dashboard_binding(config: ProjectConfiguration) -> list[CheckResult]:
    """The dashboard has no authentication (spec 144). Say so if it is exposed."""
    from coordinare.localhost_guard import is_loopback_bind

    host = config.dashboard_host
    if is_loopback_bind(host):
        return [
            CheckResult(
                name="dashboard binding",
                status=Status.OK,
                detail=f"loopback ({host}); not reachable from the network",
            ),
        ]
    return [
        CheckResult(
            name="dashboard binding",
            status=Status.WARN,
            detail=(
                f"bound to {host}, which is NOT loopback. The dashboard has no "
                "authentication: anyone who can reach it can change configuration, "
                "cancel work, and delete symphonies."
            ),
            fix=(
                "set dashboard_host to 127.0.0.1 unless the network is fully trusted. If this "
                "is deliberate, add the hostname you browse to into trusted_dashboard_hosts, or "
                "the localhost guard will refuse every request with 403. "
                "See docs/security/threat-model.md."
            ),
        ),
    ]


def check_performer_versions(config: ProjectConfiguration) -> list[CheckResult]:
    installed = _coordinare_version()
    results = []
    for endpoint in getattr(config, "performer_endpoints", []):
        if endpoint.mode != "ephemeral":
            continue
        image = endpoint.image or config.performer_image
        tagged = image.split("@", 1)[0]
        tag = tagged.rsplit("/", 1)[-1].partition(":")[2]
        matches = tag == installed
        results.append(CheckResult(
            "performer version " + endpoint.id,
            Status.OK if matches else Status.WARN,
            "Performer image tag matches the daemon version." if matches else
            f"Performer image tag differs from daemon version {installed} or is missing.",
            None if matches else "After upgrading Coordinare, rerun coordinare init --force --run-mode docker to pull and pin its release image; use --image-tag VERSION only for an intentional override.",
        ))
    return results


def run_checks(config: ProjectConfiguration) -> DoctorReport:
    """Run every preflight check and collect the results."""
    report = DoctorReport()
    report.results.extend(check_performer_versions(config))
    report.results.extend(check_endpoints(config))
    report.results.extend(check_models(config))
    report.results.extend(check_dashboard_binding(config))
    return report


def check_kubernetes_egress_enforcement(config: ProjectConfiguration) -> list[CheckResult]:
    """Issue #225 — does this cluster actually enforce NetworkPolicy egress?

    Opt-in (``--check egress``) rather than part of every run, because unlike the
    other checks this one **creates Pods**. A preflight that quietly schedules
    workloads every time somebody runs it would be a surprise.

    It runs the experiment rather than inferring from the CNI's name. Which CNI is
    installed is a poor proxy: support is frequently *partial*, and measured on
    kind, kindnet enforces ingress but not egress. A guess in the optimistic
    direction tells an operator they are contained when they are not.
    """
    import asyncio

    if config.agent_transport != "kubernetes":
        return [
            CheckResult(
                name="egress enforcement",
                status=Status.SKIP,
                detail=(
                    f"agent_transport is '{config.agent_transport}'; egress on the "
                    "Docker path is enforced in-container with iptables, not by a "
                    "NetworkPolicy"
                ),
            ),
        ]

    try:
        from kubernetes import client
        from kubernetes import config as kube_config

        from coordinare.services.kubernetes_egress import probe_network_policy_enforcement
    except ImportError as exc:  # pragma: no cover - defensive
        return [
            CheckResult(
                name="egress enforcement",
                status=Status.FAIL,
                detail=f"the Kubernetes client is unavailable: {exc}",
                fix="install coordinare with its Kubernetes extra",
            ),
        ]

    image = next(
        (ep.image for ep in config.performer_endpoints if getattr(ep, "image", None)), None,
    )
    if not image:
        return [
            CheckResult(
                name="egress enforcement",
                status=Status.SKIP,
                detail="no performer endpoint declares an image, so there is nothing to probe with",
            ),
        ]

    try:
        kube_config.load_incluster_config()
    except Exception:
        try:
            kube_config.load_kube_config()
        except Exception as exc:
            return [
                CheckResult(
                    name="egress enforcement",
                    status=Status.FAIL,
                    detail=f"no usable Kubernetes credentials: {exc}",
                    fix="set KUBECONFIG, or run this inside the cluster",
                ),
            ]

    verdict = asyncio.run(
        probe_network_policy_enforcement(
            core_v1=client.CoreV1Api(),
            networking_v1=client.NetworkingV1Api(),
            namespace=config.kubernetes_namespace,
            image=image,
        ),
    )

    if not verdict.conclusive:
        return [
            CheckResult(
                name="egress enforcement",
                status=Status.WARN,
                detail=verdict.detail,
                fix=(
                    "re-run when the cluster can schedule Pods in "
                    f"'{config.kubernetes_namespace}'. Until this answers, do not assume "
                    "performers are contained."
                ),
            ),
        ]

    if verdict.enforced:
        return [
            CheckResult(
                name="egress enforcement",
                status=Status.OK,
                detail=verdict.detail,
            ),
        ]

    return [
        CheckResult(
            name="egress enforcement",
            status=Status.WARN,
            detail=verdict.detail,
            fix=(
                "leave performers.egress.enabled off, and do not treat performers as "
                "network-restricted here. To gain the restriction, move to a CNI that "
                "enforces egress policy (Calico, Cilium) or place an egress proxy in "
                "front of them."
            ),
        ),
    ]


async def check_stage_providers(config: ProjectConfiguration) -> list[CheckResult]:
    """402: each stage provider a role uses answers, and accepts its token."""
    from coordinare.lifecycle import ROLE_TO_STAGE
    from coordinare.services.stage_providers import build_provider, provider_fix, role_provider
    from coordinare.stage_provider_config import QAreProviderConfig, ScrutareProviderConfig

    used = {
        name: role
        for role, stage in ROLE_TO_STAGE.items()
        if (name := role_provider(config, stage)) is not None
    }
    results: list[CheckResult] = []
    for name, role in sorted(used.items()):
        provider_config = config.stage_providers.get(name)
        if provider_config is None:
            continue  # config validation already names the missing entry
        if isinstance(provider_config, QAreProviderConfig):
            results.extend(await _check_qare(name, role, provider_config, config))
            continue
        if isinstance(provider_config, ScrutareProviderConfig):
            # A setup gate answers quickly: the probe timeout, not the review request timeout.
            provider_config = provider_config.model_copy(update={
                "request_timeout_seconds": min(provider_config.request_timeout_seconds, PROBE_TIMEOUT_SECONDS),
            })
        provider = build_provider(name, provider_config, config)
        label = f"stage provider '{name}' ({provider_config.kind}, {role})"
        try:
            ok, detail = await provider.health()
        except TransportError as exc:  # unreachable, or the token is not set
            ok, detail = False, str(exc)
        where = getattr(provider_config, "url", None)
        results.append(CheckResult(
            name=label,
            status=Status.OK if ok else Status.FAIL,
            detail=f"{where}: {detail}" if where else detail,
            fix=None if ok else provider_fix(name, provider_config),
        ))
    return results


async def _check_qare(
    name: str, role: str, provider_config: QAreProviderConfig, config: ProjectConfiguration,
) -> list[CheckResult]:
    """404: QAre runs at the pinned version, its work_dir is writable, the repo has a profile."""
    from coordinare.services.stage_providers import build_provider, provider_fix

    label = f"stage provider '{name}' (qare, {role})"
    provider = build_provider(name, provider_config, config)
    ok, detail = await provider.health()
    results = [CheckResult(
        name=label,
        status=Status.OK if ok else Status.FAIL,
        detail=detail,
        fix=None if ok else provider_fix(name, provider_config),
    )]
    if provider_config.sandbox == "sysbox":
        results.append(await _check_qare_sandbox(name, config))
    # 465: the profile check also says, without a sandbox, whether the profile starts an app.
    boot: list[CheckResult] = []
    results.append(await _check_qare_profile(name, provider_config, config, boot))
    results.extend(boot)
    return results


async def _check_qare_sandbox(name: str, config: ProjectConfiguration) -> CheckResult:
    """435: the host can run the QAre sandbox: ``docker info`` lists the Sysbox runtime."""
    label = f"stage provider '{name}' Docker sandbox (sysbox)"
    fix = (
        f"Install Sysbox on this Linux Docker host and register {SANDBOX_RUNTIME} with Docker (see "
        "docs/stage-providers.md, \"Docker sandbox\"), or remove "
        f"stage_providers.{name}.sandbox. macOS Docker Desktop lacks it unless Enhanced Container "
        "Isolation provides it."
    )
    if config.agent_transport == "kubernetes":
        return CheckResult(
            label, Status.FAIL,
            f"the QAre sandbox is not supported under the Kubernetes transport yet ({SANDBOX_KUBERNETES_ISSUE}).",
            f"Remove stage_providers.{name}.sandbox, or run coordinare with the Docker transport on a "
            "Linux host with Sysbox.",
        )
    try:
        runtimes = await docker_runtimes(within=30.0)
    except TransportError as exc:
        return CheckResult(label, Status.FAIL, str(exc), "Start Docker where coordinare runs, then rerun doctor.")
    if SANDBOX_RUNTIME in runtimes:
        return CheckResult(label, Status.OK, f"docker info lists {SANDBOX_RUNTIME}.", None)
    listed = ", ".join(sorted(runtimes)) or "none"
    return CheckResult(
        label, Status.FAIL,
        f"docker info does not list {SANDBOX_RUNTIME} (it lists {listed}), so the provider is unavailable.",
        fix,
    )


async def _check_qare_profile(
    name: str, provider_config: QAreProviderConfig, config: ProjectConfiguration,
    boot: list[CheckResult] | None = None,
) -> CheckResult:
    """The configured repository has QAre's profile on its default branch.

    465: with no sandbox, and ``boot`` given, it also reads the profile's ``config.yml`` and
    adds to ``boot`` a warning when the profile starts an app, or when it cannot tell.
    """
    label = f"stage provider '{name}' QA profile"
    watch_boot = boot is not None and provider_config.sandbox is None

    def boot_unknown(why: str) -> None:
        if watch_boot and boot is not None:
            boot.append(_qare_boot_unknown(name, provider_config, config, why))

    repo_name = str(getattr(config, "github_repo", "") or config.project_name or "")
    repository = f"{config.github_org}/{repo_name}" if repo_name else ""
    if not repository:
        boot_unknown("github_repo is not set")
        return CheckResult(label, Status.WARN, "github_repo is not set, so no repository to check.",
                           f"Make sure each repository QA runs on has a {provider_config.profile}/ profile.")
    try:
        from coordinare.auth import build_auth

        token = await build_auth(config).get_token()
    except Exception as exc:  # the GitHub check names credential problems
        boot_unknown(f"could not get a GitHub credential ({type(exc).__name__})")
        return CheckResult(label, Status.WARN, f"could not get a GitHub credential ({type(exc).__name__}).", None)
    api = str(config.github_graphql_url or "https://api.github.com/graphql").rstrip("/")
    api = api[: -len("/graphql")] if api.lower().endswith("/graphql") else api
    api = f"{api}/v3" if api.lower().endswith("/api") else api
    url = f"{api}/repos/{repository}/contents/{provider_config.profile}"
    try:
        async with httpx.AsyncClient(timeout=PROBE_TIMEOUT_SECONDS) as client:
            response = await client.get(url, headers={
                "Authorization": f"Bearer {token}", "Accept": "application/vnd.github+json",
            })
    except httpx.HTTPError as exc:
        boot_unknown(f"GitHub unreachable ({type(exc).__name__})")
        return CheckResult(label, Status.WARN, f"GitHub unreachable ({type(exc).__name__}).", None)
    try:
        listing = response.json()
    except ValueError:
        listing = None
    if response.status_code == HTTPStatus.OK and isinstance(listing, list):
        if watch_boot and boot is not None and _lists_config_file(listing):
            profile, why = await _read_qare_profile_config(provider_config, f"{url}/{_QARE_PROFILE_CONFIG}", token)
            boot.extend(_check_qare_boot(name, provider_config, config, repository, (profile, why)))
        return CheckResult(label, Status.OK, f"{repository} has {provider_config.profile}/", None)
    if response.status_code == HTTPStatus.NOT_FOUND:
        return CheckResult(
            label, Status.FAIL, f"{repository} has no {provider_config.profile}/ profile on its default branch.",
            "Run `qare init` in the repository and commit the profile it writes; until then every QA "
            "run on it is held for a person.",
        )
    if response.status_code == HTTPStatus.OK:
        boot_unknown(f"{provider_config.profile} is not a directory")
    else:
        boot_unknown(f"GitHub answered {response.status_code}")
    return CheckResult(label, Status.WARN, f"GitHub answered {response.status_code} for {provider_config.profile}/.", None)


#: 465: the file in a QAre profile directory that says what the run boots (QAre's
#: ``loadProfile`` reads ``<profile>/config.yml``; ``qare run --profile`` names the directory).
_QARE_PROFILE_CONFIG = "config.yml"


def _lists_config_file(listing: list[object]) -> bool:
    """Whether a contents listing of the profile directory has its ``config.yml`` file.

    A profile without one is refused by QAre itself, with its own message; there is no boot
    to judge, so the boot check adds nothing. A symlink counts: GitHub answers with its
    target's content, and QAre reads it through the checkout.
    """
    return any(
        isinstance(entry, dict) and entry.get("name") == _QARE_PROFILE_CONFIG
        and entry.get("type") in {"file", "symlink"}
        for entry in listing
    )


def _qare_boot_label(name: str) -> str:
    return f"stage provider '{name}' app boot"


def _qare_boot_fix(name: str, config: ProjectConfiguration, advice: str) -> str:
    """The boot warning's fix: ``advice``, unless the transport runs no QAre job at all.

    Under Kubernetes ``stage_jobs_for`` makes every QAre provider unavailable, sandboxed or
    not, so neither a target nor the sandbox would make a run start there.
    """
    del name
    if config.agent_transport == "kubernetes":
        return (
            "QAre stage jobs do not run under the Kubernetes transport yet, whatever the profile: "
            "they need Docker performer containers (the provider check above says so). On the "
            "Docker transport a profile that starts an app needs the sandbox, whose Kubernetes "
            f"support is tracked in {SANDBOX_KUBERNETES_ISSUE}."
        )
    return advice


def _qare_boot_unknown(
    name: str, provider_config: QAreProviderConfig, config: ProjectConfiguration, why: str,
) -> CheckResult:
    """465: the profile could not be read, so whether it needs the sandbox is unknown."""
    return CheckResult(
        _qare_boot_label(name), Status.WARN,
        f"could not read {provider_config.profile}/{_QARE_PROFILE_CONFIG} on the default branch ({why}), "
        "so doctor cannot tell whether the profile starts an app. Without a sandbox, QAre runs only "
        "profiles that start nothing (a target, an app already running); a profile with app.boot "
        "is held for a person.",
        _qare_boot_fix(
            name, config,
            f"If the profile starts the app, set stage_providers.{name}.sandbox: sysbox and use the "
            "sandbox image (docs/stage-providers.md, \"Running QAre in the performer\").",
        ),
    )


async def _read_qare_profile_config(
    provider_config: QAreProviderConfig, url: str, token: str,
) -> tuple[dict[str, object] | None, str | None]:
    """465: the profile's ``config.yml`` from GitHub as a mapping, else why it could not be read."""
    import yaml

    where = f"{provider_config.profile}/{_QARE_PROFILE_CONFIG}"
    try:
        async with httpx.AsyncClient(timeout=PROBE_TIMEOUT_SECONDS) as client:
            response = await client.get(url, headers={
                "Authorization": f"Bearer {token}", "Accept": "application/vnd.github.raw+json",
            })
    except httpx.HTTPError as exc:
        return None, f"GitHub unreachable ({type(exc).__name__})"
    if response.status_code != HTTPStatus.OK:
        return None, f"GitHub answered {response.status_code} for {where}"
    try:
        profile = yaml.safe_load(response.text)
    except yaml.YAMLError:
        return None, f"{where} is not valid YAML"
    if not isinstance(profile, dict):
        return None, f"{where} is not a YAML mapping"
    return profile, None


def _check_qare_boot(
    name: str, provider_config: QAreProviderConfig, config: ProjectConfiguration,
    repository: str, read: tuple[dict[str, object] | None, str | None],
) -> list[CheckResult]:
    """465: warn when the default branch's profile starts an app and the provider has no sandbox.

    QAre starts every ``app.boot`` profile with ``docker compose``: a compose boot runs the
    repository's compose file, and a command boot is written into a one-service compose
    project (QAre's SPEC, "Booting by command"). The performer image has no container
    runtime, so only the sandbox can run it. A ``target`` or ``client`` profile boots nothing.
    A warning, not a failure: a pull request whose base has another profile runs that one.
    ``read`` is what :func:`_read_qare_profile_config` returned.
    """
    profile, why = read
    if profile is None:
        return [_qare_boot_unknown(name, provider_config, config, why or "no reason given")]
    where = f"{provider_config.profile}/{_QARE_PROFILE_CONFIG}"
    app = profile.get("app")
    boot = app.get("boot") if isinstance(app, dict) else None
    if boot is None:
        return []
    form = "command" if isinstance(boot, dict) and "command" in boot else "compose"
    return [CheckResult(
        _qare_boot_label(name), Status.WARN,
        f"{repository}'s {where} on the default branch starts the app (app.boot, by {form}), and QAre "
        "starts every app.boot with docker compose. The performer image has no container runtime, "
        f"so without stage_providers.{name}.sandbox the run is blocked and the card held for a "
        "person. Without a sandbox, only a profile that starts nothing (a target, an app already "
        "running) runs.",
        _qare_boot_fix(
            name, config,
            f"Set stage_providers.{name}.sandbox: sysbox and use the sandbox image (docs/stage-providers.md, "
            "\"Docker sandbox\"), or point the profile at a running app with target. A warning, not a "
            "failure: a pull request whose base branch has another profile runs that one.",
        ),
    )]
