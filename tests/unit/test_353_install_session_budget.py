"""The emulated guest must not starve native install work, and authors see the session's real budget.

A diagnostic install gave the guest every CPU of the container quota: while the guest emulated container image
builds, native compiles of a language runtime and a database got almost no CPU and were unfinished at the
60-minute session limit.
"""
from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest
from coordinare_service_inference.environment.runtime import RuntimeResources
from coordinare_service_inference.environment.runtime_guest import guest_cpus, qemu_arguments
from pydantic import ValidationError

from coordinare.services.environment_capabilities import carrier_process_policy


@pytest.mark.parametrize(('cpus', 'guest'), [(8, 4), (2, 1), (1, 1), (5, 2)])
def test_the_guest_gets_half_the_cpus(cpus, guest):
    assert guest_cpus(SimpleNamespace(cpus=cpus)) == guest


def test_qemu_is_started_with_the_guest_share_of_cpus():
    resources = SimpleNamespace(memory_mib=4096, cpus=8)
    spec = SimpleNamespace(policy=SimpleNamespace(control_port=2222, resources=resources), endpoints=[])
    bundle = SimpleNamespace(emulator='/usr/bin/qemu-system-aarch64', firmware='/fw', guest_platform='linux/aarch64')
    paths = {name: Path('/' + name) for name in ('disk', 'seed', 'repo', 'cache', 'scratch', 'control')}
    arguments = qemu_arguments(spec, bundle, install=True, **paths)
    assert arguments[arguments.index('-smp') + 1] == '4'


def _resources(**changes):
    values = {'cpus': 8, 'memory_mib': 4096, 'cache_bytes': 8 * 1024**3, 'scratch_bytes': 16 * 1024**3,
              'reserve_bytes': 16 * 1024**3, 'max_seconds': 3600, **changes}
    return RuntimeResources.model_validate(values)


def test_a_two_hour_session_is_allowed_and_longer_is_not():
    assert _resources(max_seconds=7200).max_seconds == 7200
    with pytest.raises(ValidationError):
        _resources(max_seconds=7201)


def test_authors_see_the_session_budget_and_the_prebuilt_preference():
    runtime = SimpleNamespace(resources=SimpleNamespace(cpus=8, memory_mib=4096, max_seconds=7200))
    policy = carrier_process_policy(SimpleNamespace(runtime=runtime))
    assert policy['session_budget'] == {'seconds': 7200, 'container_cpus': 8, 'guest_cpus': 4}
    assert 'prebuilt' in policy['installation_guidance']


def test_a_compose_sample_runs_a_pulled_image_rather_than_the_repository_build():
    """Dettmore native-016: proving compose tooling with the service built from the repository's Dockerfile cost an
    hour in the emulated guest; authors and reviewers both learn that a pulled-image service proves it."""
    from coordinare.services.environment_discovery import EXECUTABLE_REVIEW_CRITERIA

    runtime = SimpleNamespace(resources=SimpleNamespace(cpus=8, memory_mib=4096, max_seconds=7200))
    guidance = carrier_process_policy(SimpleNamespace(runtime=runtime))['installation_guidance']
    assert 'start a service that runs a pulled image' in guidance
    assert 'only when a required obligation needs that image itself' in guidance
    assert "never require one built from the repository's own Dockerfile" in EXECUTABLE_REVIEW_CRITERIA


def test_a_repository_image_is_built_only_when_something_runs_it():
    """Dettmore native-017 and native-018 built the application image only for a presence check, an hour each time,
    under guidance that said to build every image the repository defines."""
    from coordinare.services.environment_discovery import EXECUTABLE_REVIEW_CRITERIA

    runtime = SimpleNamespace(resources=SimpleNamespace(cpus=8, memory_mib=4096, max_seconds=7200))
    guidance = carrier_process_policy(SimpleNamespace(runtime=runtime))['installation_guidance']
    assert 'when a service or check runs such an image, build it during install' in guidance
    assert 'build them during install' not in guidance
    assert 'never build one only to check that it exists' in guidance
    assert 'never require one built only to show it exists' in EXECUTABLE_REVIEW_CRITERIA


def test_an_install_may_take_two_hours_but_a_service_command_only_one():
    """Maintainer ruling 2026-12-13: Dettmore's required QA image build ran past an hour under load, so an install may
    take up to the two-hour session budget; services keep the hour and checks their own ceiling."""
    from coordinare_service_inference.environment.models import Command, Service

    assert Command(id='install-app-image', argv=['true'], timeout_seconds=5400).timeout_seconds == 5400
    assert Command(id='install-app-image', argv=['true'], timeout_seconds=7200).timeout_seconds == 7200
    with pytest.raises(ValidationError):
        Command(id='install-app-image', argv=['true'], timeout_seconds=7201)
    quick = Command(id='db-health', argv=['true'], timeout_seconds=3600)
    Service(id='db', start=quick, health=quick, stop=quick)
    with pytest.raises(ValidationError):
        Service(id='db', start=quick, health=Command(id='db-health', argv=['true'], timeout_seconds=3601), stop=quick)


def test_authors_give_the_repository_image_build_its_own_long_install():
    from coordinare.services.environment_discovery_prompts import TIMEOUT_CEILINGS

    runtime = SimpleNamespace(resources=SimpleNamespace(cpus=8, memory_mib=4096, max_seconds=7200))
    guidance = carrier_process_policy(SimpleNamespace(runtime=runtime))['installation_guidance']
    assert 'install step of its own with timeout_seconds 5400' in guidance
    assert '7200 for an install' in TIMEOUT_CEILINGS


def test_reviewers_never_release_a_criterion_that_names_the_repository_image():
    """Dettmore native-020: a reviewer raised deployment_image against the QA image criterion scope review had kept
    (maintainer ruling 2026-12-13: it stays required), and the build phase went to reviewing the scope again."""
    from coordinare.services.environment_discovery import EXECUTABLE_REVIEW_CRITERIA

    assert ('Never raise deployment_image for a criterion whose own description, usability or runtime_needs name the '
            "repository's image") in EXECUTABLE_REVIEW_CRITERIA
