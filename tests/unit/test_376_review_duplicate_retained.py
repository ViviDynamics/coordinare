"""Dettmore resume-012n: each review re-filed the open issues under new ids, and the review loop held on the count.

Reviews 10 to 13 each added about six findings for the same six issues (bundle's read-only Gemfile.lock, gh, the
env-check-ruby NameError, tailwind, cucumber and the demo database), each with the category and affected_ids of a
finding the ledger already held: gh was F0014, then F0021, F0026 and F0031, all activation on [c00-skills-wiring].
merge_duplicate_findings merges findings within one review only, so open findings per round went 9, 15, 10, 21 and
the loop held as attempt_review_not_converging.

A new finding with the category and the non-empty affected_ids of a retained finding is now returned for correction,
naming the retained id to decide instead, in the single review and in each divided review part. Reopening a
resolved finding that way is judged as any reopen is, so sticky review still applies; a finding naming no id, or a
different category, is filed as before.
"""
from __future__ import annotations

import hashlib
from types import SimpleNamespace
from typing import Any

import pytest
from coordinare_service_inference.environment.findings import FindingLedger
from coordinare_service_inference.environment.models import CoverageAssessmentProposal

from coordinare.services.environment_findings import (
    DUPLICATE_RETAINED_GUIDANCE,
    FindingValidationError,
    apply_finding_review,
    duplicate_finding_errors,
)

COMMIT = 'a' * 40
DIGEST = 'b' * 64
INPUTS = {'repo.env.example': hashlib.sha256(b'GH_TOKEN=').hexdigest()}
GH = {'category': 'activation', 'affected_ids': ['c00-skills-wiring'], 'sources': ['repo.env.example'],
      'issue': 'c00-skills-wiring failed (exit 2) with {"ok":false,"problems":["gh not on PATH"]}.'}


def _ledger() -> FindingLedger:
    """The retained gh finding (F0021 in the run) as the ledger's first record."""
    record = {'id': 'F0001', 'proposal': GH, 'manifest_digest': DIGEST, 'source_commit': COMMIT, 'inputs': INPUTS}
    return FindingLedger.model_validate({'source_commit': COMMIT, 'records': [record], 'reviews': [
        {'sequence': 1, 'manifest_digest': DIGEST, 'inputs': INPUTS, 'decisions': [], 'added_ids': ['F0001']}]})


def _proposal(*findings: dict[str, Any]) -> CoverageAssessmentProposal:
    return CoverageAssessmentProposal.model_validate({
        'verdict': 'revise', 'rationale': 'gh is still missing', 'sources': ['repo.env.example'],
        'capability_unavailable': False, 'findings': list(findings),
        'decisions': [{'finding_id': 'F0001', 'status': 'open', 'rationale': 'gh is not on PATH',
                       'sources': ['repo.env.example'], 'duplicate_of': None}]})


def _manifest() -> Any:
    from coordinare_service_inference.environment.models import EnvironmentManifest

    from tests.unit.env_manifest_fixture import reviewed_metadata

    return EnvironmentManifest.model_validate(reviewed_metadata(checks=[
        {'id': 'c00-skills-wiring', 'argv': ['bash', '-c', 'check-wiring']},
        {'id': 'c00-build-css', 'argv': ['bash', '-c', 'npm run build:css']}], source_commit=COMMIT)['environment_manifest'])


def test_a_new_finding_repeating_a_retained_one_is_returned_naming_it() -> None:
    with pytest.raises(FindingValidationError) as refused:
        apply_finding_review(_ledger(), manifest=_manifest(), reviewer_inputs=INPUTS,
                             proposal=_proposal({**GH, 'issue': 'no install step provides gh on the activation PATH'}))
    assert refused.value.code == 'review_findings_invalid'
    assert refused.value.location == ('assessment', 'findings', '0')
    assert 'finding 0 repeats F0001' in str(refused.value) and str(refused.value).endswith(DUPLICATE_RETAINED_GUIDANCE)


def test_other_findings_are_filed_as_before() -> None:
    different = {**GH, 'category': 'capability'}
    unnamed = {**GH, 'affected_ids': []}
    css = {**GH, 'affected_ids': ['c00-build-css']}
    result = apply_finding_review(_ledger(), manifest=_manifest(), reviewer_inputs=INPUTS,
                                  proposal=_proposal(different, unnamed, css))
    assert [record.id for record in result.records] == ['F0001', 'F0002', 'F0003', 'F0004']


def test_a_divided_review_part_is_told_too() -> None:
    from coordinare.services.environment_shard_construction import ReviewIds, validate_review_part

    errors = duplicate_finding_errors(_proposal(GH), _ledger().records)
    assert errors and errors[0]['retained_ids'] == ['F0001']
    data = {'assessment': _proposal(GH).model_dump(mode='json')}
    inspection = SimpleNamespace(inputs=INPUTS)
    with pytest.raises(Exception) as refused:
        validate_review_part(data, inspection=inspection, owned=['F0001'], capacity=8,  # type: ignore[arg-type]
                             known=ReviewIds(['c00-skills-wiring'], ['F0001'], records=_ledger().records))
    assert 'repeats F0001' in str(getattr(refused.value, 'errors', refused.value))
