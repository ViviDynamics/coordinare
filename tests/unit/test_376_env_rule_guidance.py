"""Dettmore resume-012j: an activation env refusal named no rule.

The delta revision's third reply set some sixty activation env keys, BASH_ENV among them. Shell startup hooks are
reserved for trusted orchestration, so the value was refused, but the correction read only
``activation.env: {"code":"invalid_contract_value","location":["activation","env"]}``: no rule, no key. An env
refusal of this kind now carries guidance naming the env rules. The rules themselves are unchanged.
"""
from __future__ import annotations

from typing import Any

import pytest
from pydantic import ValidationError

from coordinare.services.environment_admission import ENV_GUIDANCE, _validation_feedback
from coordinare.services.environment_delta_schema import ManifestDelta


def _feedback(delta: dict[str, Any]) -> list[dict[str, Any]]:
    with pytest.raises(ValidationError) as refused:
        ManifestDelta.model_validate(delta)
    return _validation_feedback(refused.value)


@pytest.mark.parametrize("env", [
    {"BUNDLE_PATH": "{cache}/opt/bundle", "BASH_ENV": "{scratch}/.bash_env"},
    {"ENV": "{scratch}/.env"},
    {"FIRST": "${SECOND}", "SECOND": "${FIRST}"},
], ids=["bash-env", "env", "cycle"])
def test_an_activation_env_refusal_names_the_env_rules(env: dict[str, str]) -> None:
    [error] = _feedback({"activation": {"env": env}})
    assert error["location"] == ["activation", "env"] and error["code"] == "invalid_contract_value"
    assert error["guidance"] == ENV_GUIDANCE and "BASH_ENV, ENV" in ENV_GUIDANCE


def test_a_command_env_refusal_names_them_too() -> None:
    [error] = _feedback({"checks": [{"id": "c00-sample", "argv": ["true"], "env": {"BASH_ENV": "{scratch}/x"}}]})
    assert error["location"] == ["checks", 0, "env"] and error["guidance"] == ENV_GUIDANCE

