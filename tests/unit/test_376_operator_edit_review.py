"""Dettmore resume-012m: findings that could only ask to undo the debug resume's operator edit stayed open.

The debug resume replaced install-build-app-image and env-check-app-image with echo stand-ins
('app-image-build-skipped-by-operator', 'app-image-check-skipped-by-operator'), as its operator edit's reason states,
because a docker build of the root Dockerfile that nothing starts had used the whole install cap. The reviewer was
never told. It raised F0016 (coverage) and F0020 (execution_definition), each naming only those two records and asking
that the image be built and inspected again. No repair may undo an operator edit, so both stayed open to the end.

Maintainer ruling (2026-12-07): in a debug resume only, the reviewer is shown each operator-edited record id and the
edit's reason, and a finding that only asks to undo or restore an operator-edited record is returned as a correctable
review error naming the edit. A finding whose affected_ids also name another record (F0010 named the compose checks
too), or that concerns an edited record a repair has since changed, is judged normally. Fresh and reviewed runs carry
no operator edit and are unchanged.
"""
from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
from coordinare_service_inference.environment.models import (
    CoverageAssessmentProposal,
    EnvironmentManifest,
)

from coordinare.services.environment_discovery import _url_checked_assessment
from coordinare.services.environment_operator_edit import (
    OUT_OF_SCOPE_GUIDANCE,
    operator_edit_packet,
    operator_edit_record,
    operator_scope_errors,
)
from coordinare.services.environment_scope import _ResponseReferenceError
from tests.unit.env_manifest_fixture import reviewed_metadata

REASON = ('The debug resume replaces both with no-ops, standing in for dropping them, so the services and checks '
          'behind installs can run. Debug evidence only.')
BUILD = {'id': 'install-build-app-image', 'argv': ['bash', '-c', 'echo app-image-build-skipped-by-operator'],
         'timeout_seconds': 60}
CHECK = {'id': 'env-check-app-image', 'argv': ['bash', '-c', 'echo app-image-check-skipped-by-operator'],
         'timeout_seconds': 60}
EDIT = {'reason': REASON, 'edited_ids': ['env-check-app-image', 'install-build-app-image'],
        'original_manifest_digest': 'a' * 64, 'edited_manifest_digest': 'b' * 64}


def _manifest(build: dict[str, Any] = BUILD) -> EnvironmentManifest:
    return EnvironmentManifest.model_validate(reviewed_metadata(install=[build], checks=[
        CHECK, {'id': 'env-check-compose', 'argv': ['bash', '-c', 'docker compose version']},
        {'id': 'env-check-images', 'argv': ['bash', '-c', 'docker image inspect pgvector/pgvector:pg17']}])[
        'environment_manifest'])


def _proposal(*affected: list[str]) -> CoverageAssessmentProposal:
    return CoverageAssessmentProposal.model_validate({
        'verdict': 'revise', 'rationale': 'The application image is never built', 'sources': ['tools.plan'],
        'capability_unavailable': False, 'decisions': [],
        'findings': [{'category': 'execution_definition', 'sources': ['tools.plan'], 'affected_ids': ids,
                      'issue': "The required application-image install and check are echo stubs "
                               "('app-image-build-skipped-by-operator' / 'app-image-check-skipped-by-operator')."}
                     for ids in affected]})


def test_the_reviewer_is_shown_the_edited_ids_and_the_reason() -> None:
    edit = operator_edit_record(EDIT, _manifest())
    assert edit is not None and edit['edited_ids'] == ['env-check-app-image', 'install-build-app-image']
    packet = operator_edit_packet(edit)
    assert packet['operator_edits'] == {'edited_ids': ['env-check-app-image', 'install-build-app-image'],
                                        'reason': REASON}
    assert 'out of scope' in packet['operator_edits_note']
    assert operator_edit_packet(operator_edit_record(None, _manifest())) == {}


def test_findings_naming_only_the_edited_records_are_out_of_scope() -> None:
    """F0016 and F0020 named exactly the two edited records, both still as the operator edited them."""
    manifest = _manifest()
    edit = operator_edit_record(EDIT, manifest)
    errors = operator_scope_errors(_proposal(['install-build-app-image', 'env-check-app-image'],
                                             ['env-check-app-image']), manifest.model_dump(mode='json'), edit)

    assert [error['location'] for error in errors] == [['assessment', 'findings', '0', 'affected_ids'],
                                                       ['assessment', 'findings', '1', 'affected_ids']]
    assert errors[0]['operator_edited_ids'] == ['env-check-app-image', 'install-build-app-image']
    assert errors[0]['guidance'].startswith(OUT_OF_SCOPE_GUIDANCE)
    assert all(error['code'] == 'review_findings_invalid' for error in errors)


def test_other_findings_are_judged_normally() -> None:
    manifest = _manifest()
    edit = operator_edit_record(EDIT, manifest)
    candidate = manifest.model_dump(mode='json')
    # F0010: the compose checks too. A finding naming no id. A finding about an unedited record.
    assert operator_scope_errors(_proposal(['install-build-app-image', 'env-check-app-image', 'env-check-compose'],
                                           [], ['env-check-images']), candidate, edit) == []
    # A repair that has since changed an edited record: a finding about it concerns the repair, not the edit.
    rebuilt = _manifest({**BUILD, 'argv': ['bash', '-c', 'docker build -t dettmore-platform:local .']})
    assert operator_scope_errors(_proposal(['install-build-app-image']), rebuilt.model_dump(mode='json'), edit) == []


def test_without_an_operator_edit_nothing_changes() -> None:
    manifest = _manifest()
    assert operator_scope_errors(_proposal(['install-build-app-image', 'env-check-app-image']),
                                 manifest.model_dump(mode='json'), None) == []


def test_the_single_reviewers_validation_returns_it_for_correction() -> None:
    manifest = _manifest()
    data = _proposal(['install-build-app-image', 'env-check-app-image']).model_dump(mode='json')
    with pytest.raises(_ResponseReferenceError) as refused:
        _url_checked_assessment([], data, manifest=manifest, reviewer_reads={}, ledger=None,
                                operator_edit=operator_edit_record(EDIT, manifest))
    [error] = refused.value.errors
    assert error['operator_edited_ids'] == ['env-check-app-image', 'install-build-app-image']


@pytest.mark.asyncio
async def test_the_edit_survives_a_restart_of_the_repair(tmp_path: Path) -> None:
    from coordinare.services.environment_discovery import DiscoveryLimits
    from coordinare.services.environment_repair import begin_attempt, save_attempt
    from tests.unit.test_353_execution_repair import cache_fixture

    cache = cache_fixture(tmp_path)
    budget = begin_attempt(cache, DiscoveryLimits(), outer_seconds=600, now=100)
    budget.operator_edit = operator_edit_record(EDIT, _manifest())
    save_attempt(cache, budget)
    restored = begin_attempt(cache, DiscoveryLimits(), outer_seconds=600, now=200)
    assert restored.operator_edit == budget.operator_edit


@pytest.mark.asyncio
async def test_a_debug_resume_adopts_its_operator_edit_into_the_attempt(tmp_path: Path) -> None:
    """The harness hands the edit record to adopt_accepted_artifacts, which keeps it on the attempt's journal."""
    from coordinare.services.env_cache import SavedContract
    from coordinare.services.environment_repair import journal_for
    from tests.unit.test_376_resume import (
        NEW_IMAGE,
        Repository,
        bundle_identity,
        contract_target,
        rebind,
        runtime_capabilities,
        saved_contract,
        setup,
    )

    manifest, assessment = saved_contract(runtime_capabilities())
    service, cache, state, _ = setup(tmp_path)
    target = runtime_capabilities(NEW_IMAGE, mount='/devenv/suite')
    service.bind_kubernetes_state(state)
    saved = SavedContract(manifest=manifest, assessment=assessment,
                          source_execution=await bundle_identity(tmp_path, Repository()),
                          operator_edit={'reason': REASON, 'edited_ids': ['baseline']})
    await service.adopt_accepted_artifacts(contract_target(cache, Repository(), target), saved, rebind,
                                           capabilities=target)

    edit = journal_for(cache).operator_edit
    assert edit is not None and edit['edited_ids'] == ['baseline'] and edit['reason'] == REASON
    assert edit['records']['baseline']['id'] == 'baseline'
