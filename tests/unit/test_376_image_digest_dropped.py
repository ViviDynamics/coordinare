"""Dettmore resume-012t: a repair replaced an image digest pin with the bare image name, and review accepted it.

Generation 1's install-images pulled axllent/mailpit@sha256:74d6..., as did env-check-images. The generation 2 full
repair rewrote install-images to pull axllent/mailpit, an image whose content can now change between runs, and no rule
or reviewer objected.

Maintainer ruling (2026-12-08): a repair candidate that names, without its digest, an image the base or an executed
manifest pinned by digest gets the correctable image_digest_dropped refusal, naming each dropped pin and its command,
with guidance to keep the pin. Pinning another digest is not refused, a new image need not be pinned, and a command
that already named the image without a digest may keep doing so. A first discovery is not judged.
"""
from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest
from coordinare_service_inference.environment.findings import FindingLedger
from coordinare_service_inference.environment.models import EnvironmentManifest
from pydantic import ValidationError

from coordinare.services import environment_discovery as discovery_module
from coordinare.services.environment_admission import GRAPH_GUIDANCE, _validation_feedback
from coordinare.services.environment_obligations import dropped_digest_pins
from tests.unit.test_353_execution_obligations import contract

DIGEST = '74d609a42ec279aa63c6b4622a6fa9b5408d1ad5b1d76a1c4be40a265ce0863d'
PIN = f'axllent/mailpit@sha256:{DIGEST}'
PULL = 'set -euo pipefail; docker pull pgvector/pgvector:pg17 && docker pull {}'


def _manifest(images: str, *, check: str = PIN, extra: tuple[dict[str, Any], ...] = ()) -> EnvironmentManifest:
    data = contract().model_dump(mode='json')
    data['install'] = [{'id': 'install-images', 'argv': ['bash', '-c', PULL.format(images)], 'timeout_seconds': 900}]
    data['checks'].append({'id': 'env-check-images', 'argv': ['bash', '-c', f'docker image inspect {check}']})
    data['checks'].extend(extra)
    return EnvironmentManifest.model_validate(data)


BASE = _manifest(PIN)


@pytest.mark.parametrize('images', ['axllent/mailpit', 'axllent/mailpit:latest', 'axllent/mailpit:v1.21'])
def test_the_resume_012t_unpinned_pull_is_found(images: str) -> None:
    assert dropped_digest_pins(_manifest(images), [BASE]) == {'install-images': [PIN]}


@pytest.mark.parametrize('images', [
    PIN, f'axllent/mailpit@sha256:{"b" * 64}', f'axllent/mailpit:v1.21@sha256:{DIGEST}',
    'axllent/mailpit-relay', 'docker.io/library/redis:7'])
def test_a_kept_or_changed_pin_and_another_image_are_not_dropped_pins(images: str) -> None:
    assert dropped_digest_pins(_manifest(images), [BASE]) == {}


def test_a_moved_unpinned_reference_is_found_and_an_earlier_unpinned_one_may_stay() -> None:
    moved = _manifest(PIN, extra=({'id': 'env-check-mailpit', 'argv': ['docker', 'run', '--rm', 'axllent/mailpit']},))
    assert dropped_digest_pins(moved, [BASE]) == {'env-check-mailpit': [PIN]}
    assert dropped_digest_pins(moved, [BASE, moved]) == {}


def test_an_image_without_a_namespace_counts_only_with_a_tag() -> None:
    """postgres is an ordinary word (psql -U postgres): only postgres:16 names the image without its digest."""
    base = _manifest(f'postgres@sha256:{DIGEST}')
    assert dropped_digest_pins(_manifest('postgres:16'), [base]) == {'install-images': [f'postgres@sha256:{DIGEST}']}
    candidate = _manifest(f'postgres@sha256:{DIGEST}', extra=({'id': 'c00-db', 'argv': ['psql', '-U', 'postgres']},))
    assert dropped_digest_pins(candidate, [base]) == {}


def _validator(*, executed: list[EnvironmentManifest], candidate: EnvironmentManifest) -> Any:
    validator = discovery_module._CandidateValidator.__new__(discovery_module._CandidateValidator)
    validator.prior_manifests = [BASE]
    validator.budget = SimpleNamespace(  # type: ignore[assignment]
        executed_manifests=executed, retirable_checks=frozenset(), repair_delta=False, repair_triage=None,
        repeated_failures=None, finding_ledger=FindingLedger(source_commit=BASE.source_commit))
    validator.obligation_ledger = discovery_module._ObligationLedger()
    validator.discovery = SimpleNamespace(inputs=dict(BASE.inputs), finding_responses=[],  # type: ignore[assignment]
                                          source_files={})
    validator.construction = SimpleNamespace(admit=lambda data, inputs: candidate,  # type: ignore[assignment]
                                             capabilities=SimpleNamespace(runtime=None, platform='linux/aarch64'))
    return validator


def test_a_repair_candidate_is_corrected_naming_each_dropped_pin() -> None:
    candidate = _manifest('axllent/mailpit')
    with pytest.raises(ValidationError) as caught:
        _validator(executed=[BASE], candidate=candidate)._validated({})
    [feedback] = _validation_feedback(caught.value)
    assert feedback['code'] == 'image_digest_dropped' and feedback['command_id'] == 'install-images'
    assert feedback['dropped_pins'] == [{'command_id': 'install-images', 'pin': PIN}]
    assert feedback['guidance'] == GRAPH_GUIDANCE['image_digest_dropped']
    assert 'Keep the pin' in feedback['guidance']


def test_a_first_discovery_revision_is_not_judged() -> None:
    """Outside a repair the earlier candidates are the author's own revisions, which review may ask to change."""
    assert _validator(executed=[], candidate=_manifest('axllent/mailpit')).pinned_manifests() == []


def test_the_global_author_is_corrected_in_its_own_phase() -> None:
    from tests.unit.test_353_sharded_executable import global_part
    from tests.unit.test_376_runtime_endpoint_kept import merge

    validator = merge()
    validator.prior_manifests = [BASE]
    validator.budget.executed_manifests = [BASE]
    unpinned = {'id': 'install-images', 'argv': ['bash', '-c', PULL.format('axllent/mailpit')]}
    with pytest.raises(ValidationError) as caught:
        discovery_module._global_rules(validator)(global_part(install=[unpinned]))
    assert [item['code'] for item in _validation_feedback(caught.value)] == ['image_digest_dropped']
