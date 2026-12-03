"""A reviewed in-place correction replaces a required criterion; it is never read as a removal.

dettmore-scope-001 held after 6.4 hours: a scope reviser corrected two required Node.js criteria in place after a
reviewer flagged them, which the scope rules allow, but the manifest-side rule that a required obligation may never
disappear exempted only released criteria. Maintainer ruling 2026-12-02: record the replacement; the corrected
criterion must be covered instead, and an unrecorded disappearance still holds.
"""
from __future__ import annotations

import copy

import pytest
from coordinare_service_inference.environment.models import EnvironmentManifest
from coordinare_service_inference.environment.scope import (
    ScopeCriterionProposal,
    ScopeDefinition,
    criterion_id,
)
from coordinare_service_inference.environment.scope_revision import (
    ScopeRevision,
    apply_scope_revision,
)
from pydantic import ValidationError

from coordinare.services.environment_attempt import EnvironmentDiscoveryError
from coordinare.services.environment_obligations import preserve_obligations
from tests.unit.test_353_scope_mapping import mapped_manifest


def corrected(definition: ScopeDefinition, identifier: str, description: str, *, applicability: str = 'required',
              reassessable: bool = True, releasable: bool = False) -> ScopeDefinition:
    old = next(criterion for criterion in definition.criteria if criterion.id == identifier)
    proposal = ScopeCriterionProposal(**{**old.model_dump(exclude={'id'}), 'description': description,
                                         'applicability': applicability})
    revision = ScopeRevision(base_digest=definition.digest(), add=[],
                             reassess=[{'criterion_id': identifier, 'criterion': proposal.model_dump()}])
    return apply_scope_revision(definition, revision, inspected_inputs=dict(definition.inputs),
                                releasable={identifier} if releasable else (),
                                reassessable={identifier} if reassessable else ())


@pytest.mark.asyncio
async def test_a_reviewed_correction_records_its_replacement_and_follows_later_ones():
    data, identifier = await mapped_manifest()
    definition = EnvironmentManifest.model_validate(data).scope_contract.definition
    once = corrected(definition, identifier, 'Corrected obligation, as the repository declares it')
    first = criterion_id(ScopeCriterionProposal(**next(c for c in once.criteria if c.id != identifier).model_dump(
        exclude={'id'})))
    assert once.replacements == {identifier: first}
    twice = corrected(once, first, 'Corrected again after a second review')
    second = next(c.id for c in twice.criteria if c.id not in {identifier, first})
    # The original criterion maps to its current replacement; the intermediate one is no longer anyone's target.
    assert twice.replacements == {identifier: second, first: second}


@pytest.mark.asyncio
async def test_a_release_records_no_replacement():
    data, identifier = await mapped_manifest()
    definition = EnvironmentManifest.model_validate(data).scope_contract.definition
    released = corrected(definition, identifier, 'Released: needs network every time', applicability='not_applicable',
                         reassessable=False, releasable=True)
    assert released.replacements == {}


@pytest.mark.asyncio
async def test_a_definition_without_replacements_keeps_its_digest_and_a_replacement_must_be_current():
    data, identifier = await mapped_manifest()
    definition = EnvironmentManifest.model_validate(data).scope_contract.definition
    assert 'replacements' not in definition.model_dump(mode='json')
    with pytest.raises(ValidationError):
        # The replaced criterion is still present, so it was not replaced.
        ScopeDefinition.model_validate({**definition.model_dump(mode='json'), 'replacements': {identifier: identifier}})
    with pytest.raises(ValidationError):
        ScopeDefinition.model_validate({**definition.model_dump(mode='json'), 'replacements': {'S' + '0' * 16: identifier}
                                        | {identifier: 'S' + '1' * 16}})


@pytest.mark.asyncio
async def test_a_manifest_on_the_corrected_scope_keeps_the_obligation_through_its_replacement():
    data, identifier = await mapped_manifest()
    previous = EnvironmentManifest.model_validate(data)
    contract = previous.scope_contract
    replaced = corrected(contract.definition, identifier, 'Corrected obligation, as the repository declares it')
    new_identifier = replaced.replacements[identifier]
    current = previous.model_copy(update={
        'scope_contract': contract.model_copy(update={'definition': replaced}),
        'criterion_checks': {new_identifier: ['operational']}})
    preserve_obligations(current, previous)  # The corrected criterion is covered: no hold.

    # The same disappearance without a recorded replacement still holds.
    unrecorded = ScopeDefinition.model_validate({**replaced.model_dump(mode='json'), 'replacements': {}})
    forged = previous.model_copy(update={
        'scope_contract': contract.model_copy(update={'definition': unrecorded}),
        'criterion_checks': {new_identifier: ['operational']}})
    with pytest.raises(EnvironmentDiscoveryError) as failure:
        preserve_obligations(forged, previous)
    assert failure.value.code == 'scope_obligation_removed'


@pytest.mark.asyncio
async def test_an_uncorrected_required_criterion_stays_frozen():
    data, identifier = await mapped_manifest()
    definition = EnvironmentManifest.model_validate(copy.deepcopy(data)).scope_contract.definition
    with pytest.raises(Exception, match=r'scope_revision_target|source scope revision is invalid'):
        corrected(definition, identifier, 'An unreviewed rewrite', reassessable=False)
