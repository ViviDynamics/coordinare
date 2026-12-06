"""Dettmore resume-012k: a criterion's mapping was refused eleven times without naming the check that was wrong.

The delta author retired c00-bundle-check (kept as it ran, required false) and left criterion S9f138 out of its delta,
so the failed manifest's list, which still named c00-bundle-check, was carried. Each correction read
``scope_required_check_mapping`` with ``invalid_criteria: ["S9f138e018ef62d8a"]`` and the generic rule to map only
existing required checks with no scope. Nothing said which listed id broke it, or that a criterion the delta omits keeps
the failed manifest's list. The author alternated between omitting S9f138 and resending it, for eleven of its sixteen
corrections.

The refusal now names each declared check an invalid criterion lists that is not required or has a scope, with
guidance for a retired one and for an omitted criterion. An id no record declares is still never echoed.
"""
from __future__ import annotations

import copy
import json

import pytest
from coordinare_service_inference.environment.models import EnvironmentManifest
from pydantic import ValidationError

from coordinare.services.environment_admission import (
    INVALID_IDS_GUIDANCE,
    MAPPING_GUIDANCE,
    _validation_feedback,
)
from tests.unit.test_353_scope_mapping import mapped_manifest


def _feedback(data: dict) -> dict:
    with pytest.raises(ValidationError) as refused:
        EnvironmentManifest.model_validate(data)
    [error] = [error for error in _validation_feedback(refused.value) if error["code"] == "scope_required_check_mapping"]
    return error


@pytest.mark.asyncio
async def test_a_retired_check_left_in_a_criterion_is_named() -> None:
    data, criterion = await mapped_manifest()
    bad = copy.deepcopy(data)
    bad["checks"].append({"id": "c00-bundle-check", "argv": ["bash", "-c", "bundle check"], "required": False})
    bad["criterion_checks"][criterion] = ["c00-bundle-check", "operational"]
    error = _feedback(bad)

    assert error["invalid_criteria"] == [criterion]
    assert error["invalid_check_ids"] == ["c00-bundle-check"]
    assert error["guidance"] == MAPPING_GUIDANCE + INVALID_IDS_GUIDANCE
    assert "retired check (required false)" in error["guidance"]
    assert "leaves out keeps the failed manifest's list" in error["guidance"]


@pytest.mark.asyncio
async def test_an_id_no_record_declares_stays_unnamed() -> None:
    data, criterion = await mapped_manifest()
    bad = copy.deepcopy(data)
    bad["criterion_checks"][criterion] = ["absent-check", "operational"]
    error = _feedback(bad)

    assert error["invalid_criteria"] == [criterion]
    assert "invalid_check_ids" not in error and error["guidance"] == MAPPING_GUIDANCE
    assert "absent-check" not in json.dumps(error)
