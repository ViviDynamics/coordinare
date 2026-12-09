"""A check that failed on environment state may be repaired, never narrowed or retired around it.

Dettmore resume-012v: c01-rubycritic failed in 9 s with Permission denied on a stale tmp/rubycritic directory. The
repair narrowed its target to one file, then replaced it with a near-copy of a passing check.
"""
from __future__ import annotations

import pytest
from coordinare_service_inference.environment.models import Command
from pydantic_core import PydanticCustomError

from coordinare.services.environment_failure_class import (
    EnvironmentFailure,
    environment_failures,
    refuse_environment_dodges,
)

FAILED = Command(id="c01-rubycritic", argv=["bash", "-c", "set -euo pipefail; bin/rubycritic app/services/estimators "
                 "&& ruby -rjson -e 'JSON.parse(File.read(\"tmp/rubycritic/report.json\")); puts \"report-ok\"'"])
LINE = "Errno::EACCES: Permission denied @ rb_sysopen - tmp/rubycritic/assets/images/logo.png"


class Manifest:
    def __init__(self, *checks: Command) -> None:
        self.checks = list(checks)


def _refuse(*checks: Command) -> None:
    refuse_environment_dodges(Manifest(*checks), Manifest(FAILED), [EnvironmentFailure("c01-rubycritic", LINE)])


def test_the_failure_and_its_line_are_found_in_the_rejected_execution():
    rejected = [{"manifest": {"checks": [FAILED.model_dump(mode="json")]},
                 "report": {"results": [{"id": "c01-rubycritic", "status": "fail", "required": True,
                                         "output": "Running...\n" + LINE + "\n  from bin/rubycritic:4"}]}}]
    assert environment_failures(rejected) == [EnvironmentFailure("c01-rubycritic", LINE)]


@pytest.mark.parametrize("replacement", [
    # the incident's narrowing to one file
    ["bash", "-c", "set -euo pipefail; bin/rubycritic lib/ruby_baseline.rb && test -s tmp/rubycritic/report.json"],
    # the incident's near-copy of another check
    ["bash", "-c", "set -euo pipefail; bundle exec rspec spec/quality/rubycritic_profile_spec.rb --format progress"],
])
def test_retiring_or_narrowing_it_is_refused(replacement):
    retired = FAILED.model_copy(update={"required": False})
    with pytest.raises(PydanticCustomError) as caught:
        _refuse(retired, Command(id="c01-rubycritic-r1", argv=replacement))
    assert caught.value.type == "environment_failure_dodged"
    assert caught.value.context["command_id"] == "c01-rubycritic"


def test_repairing_the_cause_while_keeping_program_and_targets_is_allowed():
    fixed = ["bash", "-c", "set -euo pipefail; bin/rubycritic --path {scratch}/rubycritic app/services/estimators "
             "&& test -s {scratch}/rubycritic/report.json"]
    _refuse(FAILED.model_copy(update={"argv": fixed}))
    _refuse(FAILED.model_copy(update={"required": False}), Command(id="c01-rubycritic-r1", argv=fixed))


def test_an_ordinary_failure_is_not_an_environment_failure():
    rejected = [{"manifest": {"checks": [FAILED.model_dump(mode="json")]},
                 "report": {"results": [{"id": "c01-rubycritic", "status": "fail", "required": True,
                                         "output": "NameError: undefined local variable"}]}}]
    assert environment_failures(rejected) == []
