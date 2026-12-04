"""A revision that answers a release finding must release the named criterion in place (dettmore-scope-003).

Asked eight times to release a required criterion that needs network on every run, the scope reviser added seven
not_applicable copies of it and left the required one in place; every review raised it again until the limit.
"""
from __future__ import annotations

from types import SimpleNamespace

from coordinare_service_inference.environment.scope import (
    ScopeCriterionProposal,
    ScopeDefinition,
    criterion_id,
)
from coordinare_service_inference.environment.scope_revision import (
    ScopeRevision,
    apply_scope_revision,
)

from coordinare.services.environment_shard_scope import _release_not_applied

COMMIT = 'a' * 40


def proposal(description: str, applicability: str = 'required', sources: tuple[str, ...] = ('ci.yml',)) -> ScopeCriterionProposal:
    return ScopeCriterionProposal(description=description, sources=list(sources), applicability=applicability,
                                  rationale='Cited in ci.yml', usability='The scan runs', runtime_needs=[])


def definition() -> ScopeDefinition:
    scan, other = proposal('Virus scan runs'), proposal('Tests run')
    return ScopeDefinition(source_commit=COMMIT, inventory_digest='b' * 64, inputs={'ci.yml': 'c' * 64, 'pr.yml': 'd' * 64},
                           criteria=[{**item.model_dump(), 'id': criterion_id(item)} for item in (scan, other)])


def ledger(category: str, target: str) -> SimpleNamespace:
    record = SimpleNamespace(id='F0001', proposal=SimpleNamespace(category=category, affected_ids=[target]))
    return SimpleNamespace(records=[record])


def test_adding_a_not_applicable_copy_beside_a_release_target_is_corrected():
    base = definition()
    scan = base.criteria[0].id
    revision = ScopeRevision(base_digest=base.digest(), add=[proposal('Virus scan needs network', 'not_applicable')],
                             reassess=[])
    after = apply_scope_revision(base, revision, inspected_inputs=dict(base.inputs))
    [error] = _release_not_applied(revision, base=base, definition=after, ledger=ledger('runtime_network', scan),
                                   finding_ids=['F0001'])
    assert error['code'] == 'scope_release_not_applied' and error['criterion_ids'] == [scan]
    assert 'reassess' in error['guidance']


def test_an_in_place_release_or_an_unrelated_finding_is_not_corrected():
    base = definition()
    scan = base.criteria[0].id
    released = proposal('Virus scan needs network every run', 'not_applicable')
    revision = ScopeRevision(base_digest=base.digest(), add=[],
                             reassess=[{'criterion_id': scan, 'criterion': released.model_dump()}])
    after = apply_scope_revision(base, revision, inspected_inputs=dict(base.inputs), releasable={scan})
    assert _release_not_applied(revision, base=base, definition=after, ledger=ledger('runtime_network', scan),
                                finding_ids=['F0001']) == []
    # A coverage finding is not a release request, and a finding another group answers is not this group's.
    added = ScopeRevision(base_digest=base.digest(), add=[proposal('Virus scan needs network', 'not_applicable')],
                          reassess=[])
    after = apply_scope_revision(base, added, inspected_inputs=dict(base.inputs))
    assert _release_not_applied(added, base=base, definition=after, ledger=ledger('coverage', scan),
                                finding_ids=['F0001']) == []
    assert _release_not_applied(added, base=base, definition=after, ledger=ledger('runtime_network', scan),
                                finding_ids=['F0002']) == []


def test_a_not_applicable_criterion_for_another_obligation_is_not_beside_the_target():
    # dettmore-scope-008: the target stayed required, as the guidance allows, and the only additions answered a
    # coverage finding about unrelated CI jobs; they cite none of the target's sources.
    base = definition()
    scan = base.criteria[0].id
    revision = ScopeRevision(base_digest=base.digest(), reassess=[],
                             add=[proposal('External release action runs on the code host', 'not_applicable', ('pr.yml',))])
    after = apply_scope_revision(base, revision, inspected_inputs=dict(base.inputs))
    assert _release_not_applied(revision, base=base, definition=after, ledger=ledger('runtime_network', scan),
                                finding_ids=['F0001']) == []


def test_releasing_in_place_and_keeping_the_offline_part_required_is_not_corrected():
    base = definition()
    scan = base.criteria[0].id
    released = proposal('Virus scan needs network every run', 'not_applicable')
    revision = ScopeRevision(base_digest=base.digest(), add=[proposal('Virus scan of a local fixture runs offline')],
                             reassess=[{'criterion_id': scan, 'criterion': released.model_dump()}])
    after = apply_scope_revision(base, revision, inspected_inputs=dict(base.inputs), releasable={scan})
    assert _release_not_applied(revision, base=base, definition=after, ledger=ledger('runtime_network', scan),
                                finding_ids=['F0001']) == []
