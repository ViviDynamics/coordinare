"""465: doctor warns when a QAre provider without a sandbox would run a profile that starts an app.

QAre 2026.11.45 starts every ``app.boot`` profile (a compose file, or a command it writes into a
one-service compose project) with ``docker compose``. The full performer image has no
container runtime, so without ``sandbox: sysbox`` such a run is blocked and the card held.
Only profiles that start nothing (``target``, ``client``) run there. Doctor reads the
profile's ``config.yml`` on the default branch and warns; it never fails, because a pull
request whose base has another profile runs that one.
"""
from __future__ import annotations

from typing import TYPE_CHECKING, Any

import httpx
import pytest

from coordinare import doctor
from coordinare.config import PerformerRoleConfig, PerformersConfig, ProjectConfiguration
from coordinare.doctor import CheckResult, Status, check_stage_providers
from coordinare.services.qare import QAreProvider

if TYPE_CHECKING:
    from collections.abc import Callable

pytestmark = pytest.mark.asyncio

_LISTING_URL = "https://api.github.com/repos/acme/widgets/contents/.qa"
_CONFIG_URL = f"{_LISTING_URL}/config.yml"

_COMMAND_BOOT = """\
app:
  boot: { command: "npm --prefix script-app start", image: "node:22-alpine", port: 3000 }
  health: { http: "http://localhost:{{run.app_port}}/up", timeout: 120s }
stubs: []
"""
_COMPOSE_BOOT = """\
app:
  boot: { compose: docker-compose.yml, service: web }
  health: { http: "http://localhost:{{run.app_port}}/up", timeout: 120s }
stubs: []
"""
_TARGET = """\
target:
  url: https://staging.example.com
  health: { http: /up, timeout: 30s }
"""
_CLIENT = """\
client:
  driver: electron
"""


def _config(*, sandbox: str | None = None, **kw: Any) -> ProjectConfiguration:
    provider: dict[str, Any] = {"kind": "qare", "version": "2026.11.45", "image": "coordinare-performer:full"}
    if sandbox is not None:
        provider["sandbox"] = sandbox
    base: dict[str, Any] = {
        "project_name": "widgets", "github_org": "acme", "github_project_number": 1,
        "github_token": "token", "human_reviewers": ["alice"],
        "performers": PerformersConfig(implementer=PerformerRoleConfig(), qa=PerformerRoleConfig(provider="qare")),
        "stage_providers": {"qare": provider},
    }
    base.update(kw)
    return ProjectConfiguration(**base)


def _github(
    monkeypatch: pytest.MonkeyPatch, answer: Callable[[httpx.Request], httpx.Response],
) -> list[str]:
    """GitHub answered by ``answer``; QAre's version check and the sandbox check answer OK."""
    seen: list[str] = []

    class _Auth:
        async def get_token(self) -> str:
            return "t"

    async def health(self: QAreProvider) -> tuple[bool, str]:
        del self
        return True, "qare 2026.11.45"

    async def sandbox(name: str, config: ProjectConfiguration) -> CheckResult:
        del config
        return CheckResult(f"stage provider '{name}' Docker sandbox (sysbox)", Status.OK, "ok", None)

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(str(request.url))
        return answer(request)

    real = httpx.AsyncClient
    monkeypatch.setattr(QAreProvider, "health", health)
    monkeypatch.setattr(doctor, "_check_qare_sandbox", sandbox)
    monkeypatch.setattr("coordinare.auth.build_auth", lambda config: _Auth())
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: real(transport=httpx.MockTransport(handler), **kw))
    return seen


def _profile(config_yml: str | None, *, config_status: int = 200) -> Callable[[httpx.Request], httpx.Response]:
    """A ``.qa/`` profile on the default branch whose ``config.yml`` is ``config_yml``."""
    def answer(request: httpx.Request) -> httpx.Response:
        if str(request.url) == _LISTING_URL:
            entries = [{"name": "QA.md", "type": "file"}]
            if config_yml is not None:
                entries.insert(0, {"name": "config.yml", "type": "file", "url": _CONFIG_URL})
            return httpx.Response(200, json=entries)
        if str(request.url) == _CONFIG_URL and config_yml is not None:
            return httpx.Response(config_status, text=config_yml if config_status == 200 else '{"message": "no"}')
        return httpx.Response(404, json={"message": "Not Found"})
    return answer


def _boot(results: list[CheckResult]) -> list[CheckResult]:
    return [r for r in results if r.name == "stage provider 'qare' app boot"]


@pytest.mark.parametrize("config_yml", [_COMMAND_BOOT, _COMPOSE_BOOT])
async def test_warns_when_the_default_branch_profile_starts_an_app_and_there_is_no_sandbox(
    monkeypatch: pytest.MonkeyPatch, config_yml: str,
) -> None:
    seen = _github(monkeypatch, _profile(config_yml))

    results = await check_stage_providers(_config())

    (boot,) = _boot(results)
    assert boot.status is Status.WARN
    assert "app.boot" in boot.detail
    assert "docker compose" in boot.detail
    assert "target" in boot.detail
    assert boot.fix is not None
    assert "sandbox: sysbox" in boot.fix
    assert not [r for r in results if r.status is Status.FAIL]
    assert seen == [_LISTING_URL, _CONFIG_URL]
    # The profile check itself is unchanged: it still passes and reads as before.
    (profile,) = [r for r in results if r.name == "stage provider 'qare' QA profile"]
    assert profile.status is Status.OK
    assert profile.detail == "acme/widgets has .qa/"


async def test_names_which_form_of_boot_the_profile_uses(monkeypatch: pytest.MonkeyPatch) -> None:
    _github(monkeypatch, _profile(_COMMAND_BOOT))
    (boot,) = _boot(await check_stage_providers(_config()))
    assert "command" in boot.detail


async def test_no_warning_with_the_sandbox(monkeypatch: pytest.MonkeyPatch) -> None:
    seen = _github(monkeypatch, _profile(_COMMAND_BOOT))

    results = await check_stage_providers(_config(sandbox="sysbox"))

    assert _boot(results) == []
    assert seen == [_LISTING_URL]


@pytest.mark.parametrize("config_yml", [_TARGET, _CLIENT])
async def test_no_warning_for_a_profile_that_starts_nothing(
    monkeypatch: pytest.MonkeyPatch, config_yml: str,
) -> None:
    _github(monkeypatch, _profile(config_yml))

    results = await check_stage_providers(_config())

    assert _boot(results) == []
    assert not [r for r in results if r.status is not Status.OK]


@pytest.mark.parametrize(
    ("answer", "why"),
    [
        (_profile(_COMMAND_BOOT, config_status=403), "GitHub answered 403 for .qa/config.yml"),
        (_profile("app: [unclosed"), "not valid YAML"),
        (_profile("- just\n- a list\n"), "not a YAML mapping"),
        (lambda request: httpx.Response(403, json={"message": "Resource not accessible"}), "GitHub answered 403"),
    ],
)
async def test_an_unreadable_profile_is_explained_in_a_warning_not_a_failure(
    monkeypatch: pytest.MonkeyPatch, answer: Callable[[httpx.Request], httpx.Response], why: str,
) -> None:
    _github(monkeypatch, answer)

    results = await check_stage_providers(_config())

    (boot,) = _boot(results)
    assert boot.status is Status.WARN
    assert why in boot.detail
    assert "cannot tell whether the profile starts an app" in boot.detail
    assert "target" in boot.detail
    assert boot.fix is not None
    assert "sandbox: sysbox" in boot.fix
    assert not [r for r in results if r.status is Status.FAIL]


async def test_an_unreachable_github_is_explained_in_a_warning(monkeypatch: pytest.MonkeyPatch) -> None:
    def answer(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("down", request=request)

    _github(monkeypatch, answer)

    (boot,) = _boot(await check_stage_providers(_config()))
    assert boot.status is Status.WARN
    assert "GitHub unreachable" in boot.detail


async def test_a_missing_credential_is_explained_in_a_warning(monkeypatch: pytest.MonkeyPatch) -> None:
    _github(monkeypatch, _profile(_COMMAND_BOOT))

    class _NoAuth:
        async def get_token(self) -> str:
            raise RuntimeError("no token")

    monkeypatch.setattr("coordinare.auth.build_auth", lambda config: _NoAuth())

    (boot,) = _boot(await check_stage_providers(_config()))
    assert boot.status is Status.WARN
    assert "GitHub credential" in boot.detail


async def test_a_profile_without_config_yml_adds_no_warning_of_its_own(monkeypatch: pytest.MonkeyPatch) -> None:
    """QAre refuses a profile with no config.yml itself; there is no boot to judge."""
    seen = _github(monkeypatch, _profile(None))

    results = await check_stage_providers(_config())

    assert _boot(results) == []
    assert seen == [_LISTING_URL]


async def test_a_missing_profile_keeps_its_failure_and_adds_no_warning(monkeypatch: pytest.MonkeyPatch) -> None:
    _github(monkeypatch, lambda request: httpx.Response(404, json={"message": "Not Found"}))

    results = await check_stage_providers(_config())

    assert _boot(results) == []
    (profile,) = [r for r in results if r.name == "stage provider 'qare' QA profile"]
    assert profile.status is Status.FAIL


async def test_the_startup_preflight_runs_the_same_check() -> None:
    from coordinare import launch_preflight

    assert launch_preflight.check_stage_providers is check_stage_providers


async def test_a_symlinked_config_yml_is_read_too(monkeypatch: pytest.MonkeyPatch) -> None:
    def answer(request: httpx.Request) -> httpx.Response:
        if str(request.url) == _LISTING_URL:
            return httpx.Response(200, json=[{"name": "config.yml", "type": "symlink", "url": _CONFIG_URL}])
        return httpx.Response(200, text=_COMMAND_BOOT)

    seen = _github(monkeypatch, answer)

    (boot,) = _boot(await check_stage_providers(_config()))
    assert boot.status is Status.WARN
    assert "app.boot" in boot.detail
    assert seen == [_LISTING_URL, _CONFIG_URL]


async def test_a_profile_path_that_is_a_file_is_named_as_such(monkeypatch: pytest.MonkeyPatch) -> None:
    _github(monkeypatch, lambda request: httpx.Response(200, json={"name": ".qa", "type": "file"}))

    (boot,) = _boot(await check_stage_providers(_config()))
    assert ".qa is not a directory" in boot.detail
    assert "GitHub answered 200" not in boot.detail


@pytest.mark.parametrize("answer", [_profile(_COMMAND_BOOT), _profile(_COMMAND_BOOT, config_status=403)])
async def test_under_kubernetes_the_warning_says_no_qare_job_runs_there(
    monkeypatch: pytest.MonkeyPatch, answer: Callable[[httpx.Request], httpx.Response],
) -> None:
    """Under Kubernetes every QAre stage job is unavailable, so neither a target nor the sandbox helps."""
    _github(monkeypatch, answer)

    (boot,) = _boot(await check_stage_providers(_config(agent_transport="kubernetes")))
    assert boot.status is Status.WARN
    assert boot.fix is not None
    assert "QAre stage jobs do not run under the Kubernetes transport yet" in boot.fix
    assert "whatever the profile" in boot.fix
    assert "point the profile at a running app" not in boot.fix.lower()
    assert "#443" in boot.fix
