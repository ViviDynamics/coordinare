"""Dettmore resume-012s: a full repair held as source_identity because one requirement cited an unread file.

The third generation's review was converging (open per round 0, 3, 2) when the full repair's revision added
req-estimator-design citing docs/design/estimator-editor/app.mjs. The path appears in a scope criterion's description
(the workflow's `node --check docs/design/estimator-editor/app.mjs`), but the file is outside the reviewed scope's
inputs and the author never read it. Admission raised "discovery requirement cites unread source" as source_identity,
a code no correction answers, and the attempt held after 54 calls with time and repairs left.

The rule is unchanged: a requirement's source must be a file read in the attempt. The refusal is now
requirement_source_unread, a correctable error naming each requirement and the source it cites, with the files the
author has read; it may re-read, and reading a file outside the reviewed scope reopens the scope as before. A
discovery with no read input at all still holds as source_identity.
"""
from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest

from coordinare.services.environment_attempt import AttemptBudget, EnvironmentDiscoveryError
from coordinare.services.environment_construction import REQUIREMENT_SOURCE_UNREAD
from coordinare.services.environment_discovery import (
    REQUIREMENT_SOURCE_GUIDANCE,
    _declaration_feedback,
)
from tests.unit.test_353_discovery_repair import PATH
from tests.unit.test_376_full_repair_retire_in_place import Author, _check, full_run

UNREAD = 'docs/design/estimator-editor/app.mjs'


def test_the_refusal_names_the_requirement_its_source_and_the_files_read() -> None:
    error = EnvironmentDiscoveryError(f'requirements cite sources not read in this attempt: req-estimator-design '
                                      f'cites {UNREAD}', code=REQUIREMENT_SOURCE_UNREAD, ids=['req-estimator-design'])
    inspection = SimpleNamespace(inputs={'README.md': 'a' * 64, '.github/workflows/pull-request-build.yml': 'b' * 64})
    [feedback] = _declaration_feedback(error, inspection, AttemptBudget())  # type: ignore[arg-type]
    assert feedback['code'] == REQUIREMENT_SOURCE_UNREAD and feedback['location'] == ['requirements']
    assert f'req-estimator-design cites {UNREAD}' in feedback['guidance']
    assert feedback['guidance'].endswith(REQUIREMENT_SOURCE_GUIDANCE)
    assert feedback['inspected_files'] == ['.github/workflows/pull-request-build.yml', 'README.md']


@pytest.mark.asyncio
async def test_a_full_repair_citing_an_unread_file_is_corrected_not_held() -> None:
    def cites(source: str) -> Any:
        def reply(proposal: dict[str, Any], criteria: list[str]) -> dict[str, Any]:
            proposal['checks'] = [{**check, 'argv': ['bash', '-c', 'zog --version --offline']}
                                  for check in proposal['checks']]
            proposal['criterion_checks'] = {criterion: ['version'] for criterion in criteria}
            proposal['requirements'] = [*proposal['requirements'], {
                'id': 'req-estimator-design', 'description': 'estimator design checks', 'source': source,
                'checks': ['version-r1'], 'required': True}]
            return proposal
        return reply

    author = Author(cites(UNREAD), cites(PATH))
    budget = AttemptBudget()
    budget.retirable_checks = frozenset({'version'})
    manifest, _review = await full_run(author, budget=budget, checks=[_check('version', 'zog --version')],
                                       failed=['version'])

    assert len(author.contexts) == 2 and budget.schema_repairs == 1
    assert REQUIREMENT_SOURCE_UNREAD in budget.validation_codes
    [correction] = author.corrections
    assert f'req-estimator-design cites {UNREAD}' in correction and 'inspected_files' in correction
    assert {requirement.id: requirement.source for requirement in manifest.requirements}['req-estimator-design'] == PATH
