"""Maintainer ruling 2027-01-01 (issue 376): in an execution repair, an acceptance stands for unchanged records.

Dettmore resume-056e: the review of a repair that changed two install records reopened four findings it had resolved
when it accepted the manifest, on checks the repair had not touched, and raised three more on other unchanged checks.
The repair's author may not change a record that never ran, so the repair was rejected and the attempt ran out of time.
"""
from __future__ import annotations

import copy
from types import SimpleNamespace
from typing import Any

from coordinare_service_inference.environment import models as env
from coordinare_service_inference.environment.findings import FindingLedger
from coordinare_service_inference.environment.models import CoverageAssessmentProposal

from coordinare.services import environment_discovery as discovery_module
from coordinare.services.environment_attempt import AttemptBudget
from coordinare.services.environment_findings import ReviewSubject, apply_evidence_review
from coordinare.services.environment_repair_standing import RepairStanding, repair_standing
from coordinare.services.environment_repair_triage import triage_failure
from tests.unit.test_353_delta_repair import COMMIT, as_manifest, load_gen0

SOURCE = 'a.md'
DIGEST = 'a' * 64
ROOT = 'install-helm-gh'  # the fixture's install that ran and failed
UNCHANGED = 'check-helm'  # a check behind it that never ran
PARTS = ('checks', 'install', 'services', 'activation', 'requirements', 'criterion_checks')


def proposal_of(manifest: env.EnvironmentManifest) -> dict[str, Any]:
    data = manifest.model_dump(mode='json')
    return copy.deepcopy({key: data[key] for key in PARTS})


def repaired(base: env.EnvironmentManifest, **changes: Any) -> env.EnvironmentManifest:
    """The accepted manifest with only its failed install changed, as a delta repair leaves it."""
    proposal = proposal_of(base)
    record = next(item for item in proposal['install'] if item['id'] == ROOT)
    record['argv'] = ['bash', '-c', 'repaired']
    proposal.update(changes)
    return as_manifest(proposal, base)


def assessment(verdict: str, findings: list[dict[str, Any]] = (), decisions: list[dict[str, Any]] = ()) -> dict[str, Any]:
    return {'verdict': verdict, 'rationale': 'judged', 'sources': [SOURCE], 'capability_unavailable': False,
            'findings': list(findings), 'decisions': list(decisions)}


def finding(*affected: str, issue: str = 'the check accepts a failed run') -> dict[str, Any]:
    return {'category': 'execution_definition', 'issue': issue, 'sources': [SOURCE], 'affected_ids': list(affected)}


def decision(status: str, finding_id: str = 'F0001') -> dict[str, Any]:
    return {'finding_id': finding_id, 'status': status, 'rationale': 'judged again', 'sources': [SOURCE],
            'duplicate_of': None}


def accepted_ledger(base: env.EnvironmentManifest) -> FindingLedger:
    """F0001 was raised on the unchanged check and resolved by the review that accepted the manifest."""
    subject = ReviewSubject(COMMIT, base.digest(), {item.id for item in (*base.install, *base.checks)})
    ledger = FindingLedger(source_commit=COMMIT)
    for data in (assessment('revise', [finding(UNCHANGED)]), assessment('accept', decisions=[decision('resolved')])):
        ledger = apply_evidence_review(ledger, subject=subject, proposal=CoverageAssessmentProposal.model_validate(data),
                                       reviewer_inputs={SOURCE: DIGEST})
    return ledger


def repair_attempt(base: env.EnvironmentManifest, *, executed: bool = True) -> SimpleNamespace:
    manifest, report = load_gen0()
    budget = AttemptBudget(max_coverage_revisions=8)
    budget.finding_ledger = accepted_ledger(base)
    budget.repair_triage = triage_failure(manifest, report)
    options = SimpleNamespace(previous_manifest=base if executed else None,
                              execution_feedback={'failed': [ROOT]} if executed else None)
    return SimpleNamespace(budget=budget, options=options, discovery=SimpleNamespace(finding_responses=[]),
                           identity={'source_commit': COMMIT, 'execution_capabilities': {'image_ref': 'one'}})


def settle(attempt: SimpleNamespace, candidate: env.EnvironmentManifest, data: dict[str, Any]) -> dict[str, Any]:
    return discovery_module._refuse_unchanged_reopens(attempt, candidate, data, {SOURCE: DIGEST})[0]


def test_a_repair_review_that_only_disputes_unchanged_records_is_an_acceptance() -> None:
    base, _ = load_gen0()
    attempt = repair_attempt(base)
    # The check depends on the repaired install, so the sticky review alone would let F0001 reopen; and this attempt
    # holds no resolution digests at all, as after a resume.
    data = assessment('revise', [finding(UNCHANGED, issue='another objection to the same check')], [decision('open')])
    settled = settle(attempt, repaired(base), data)
    assert settled['verdict'] == 'accept' and settled['findings'] == []
    assert [(item['finding_id'], item['status']) for item in settled['decisions']] == [('F0001', 'resolved')]
    assert attempt.budget.review_memory['coverage']['pending']['refused'] == ['F0001']


def test_a_finding_on_a_record_the_repair_changed_is_kept_and_the_review_still_revises() -> None:
    base, _ = load_gen0()
    on_repair = finding(ROOT, issue='the repaired install downloads for the wrong platform')
    both = finding(ROOT, UNCHANGED, issue='the repaired install no longer provides what the check calls')
    data = assessment('revise', [on_repair, finding(UNCHANGED), both], [decision('open')])
    settled = settle(repair_attempt(base), repaired(base), data)
    assert settled['verdict'] == 'revise' and settled['findings'] == [on_repair, both]
    assert settled['decisions'][0]['status'] == 'resolved'


def test_a_resolved_finding_reopens_when_the_repair_changed_a_record_it_names() -> None:
    base, _ = load_gen0()
    proposal = proposal_of(base)
    next(item for item in proposal['checks'] if item['id'] == UNCHANGED)['argv'] = ['helm', 'version', '--short']
    data = assessment('revise', decisions=[decision('open')])
    settled = settle(repair_attempt(base), repaired(base, checks=proposal['checks']), data)
    assert settled == data


def test_outside_an_execution_repair_nothing_is_set_aside() -> None:
    base, _ = load_gen0()
    data = assessment('revise', [finding(UNCHANGED)], [decision('open')])
    assert settle(repair_attempt(base, executed=False), repaired(base), data) == data


def test_nothing_stands_once_the_reviewed_scope_changed() -> None:
    base, _ = load_gen0()
    candidate = repaired(base).model_copy(update={'scope_contract_digest': 'b' * 64})
    assert repair_standing(base, candidate, [ROOT]) is None
    assert repair_standing(None, candidate, [ROOT]) is None


def test_a_record_that_ran_and_failed_is_judged_even_when_the_repair_left_it_alone() -> None:
    base, _ = load_gen0()
    standing = repair_standing(base, repaired(base), ['check-node22'])
    assert standing is not None and standing.reviewable == {ROOT, 'check-node22'}
    assert not standing.stands(['check-node22']) and standing.stands([UNCHANGED])


def test_a_finding_that_names_no_record_stands_unless_the_repair_changed_the_coverage() -> None:
    base, _ = load_gen0()
    same = repair_standing(base, repaired(base), [ROOT])
    assert same is not None and same.stands([])
    criterion = sorted(base.criterion_checks)[0]
    remapped = {**base.criterion_checks, criterion: base.criterion_checks[criterion][:-1]}
    changed = repair_standing(base, repaired(base, criterion_checks=remapped), [ROOT])
    assert changed is not None and not changed.stands([])


def test_the_reviewer_is_told_which_records_the_repair_put_before_it() -> None:
    packet = RepairStanding(frozenset({'install-b', 'install-a'}), coverage_changed=False).packet()
    assert packet['repair_review']['reviewable_ids'] == ['install-a', 'install-b']
    assert 'acceptance stands' in packet['repair_review']['rule']
