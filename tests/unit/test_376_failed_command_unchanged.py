"""A repair that edits a failed command without changing what it runs is refused (failed_command_unchanged).

Dettmore native-007: install-advisory-db failed because bundler-audit ignored XDG_DATA_HOME and cloned its database
under $HOME. The repair moved the export onto its own statement and added mkdir -p of the variable's directory; the
reviewer accepted it, and the next execution failed with the same ls line.
"""
from __future__ import annotations

import pytest
from coordinare_service_inference.environment.models import Command
from pydantic_core import PydanticCustomError

from coordinare.services.environment_failure_class import (
    FailedCommand,
    failed_commands,
    refuse_unchanged_repairs,
    substance_key,
)

BEFORE = ("set -euo pipefail; export PATH={cache}/ruby/bin:$PATH BUNDLE_GEMFILE={cache}/app/Gemfile "
          "BUNDLE_PATH={cache}/bundle XDG_DATA_HOME={cache}/data; cd {repo}; bundle exec bundler-audit update; "
          "ls {cache}/data/bundler-audit/ruby-advisory-db")
# native-007's accepted repair, verbatim in substance
COSMETIC = ("set -euo pipefail; export PATH={cache}/ruby/bin:$PATH BUNDLE_GEMFILE={cache}/app/Gemfile "
            "BUNDLE_PATH={cache}/bundle; mkdir -p {cache}/data; export XDG_DATA_HOME={cache}/data; cd {repo}; "
            "bundle exec bundler-audit update; ls {cache}/data/bundler-audit/ruby-advisory-db")
OUTPUT = ("Cloning into '/tmp/home/.local/share/ruby-advisory-db'...\n"
          "ls: cannot access '/devenv/dettmore-platform-615891/data/bundler-audit/ruby-advisory-db': "
          "No such file or directory\n")


def _install(script: str, **update: object) -> Command:
    return Command(id="install-advisory-db", argv=["bash", "-c", script]).model_copy(update=update)


class Manifest:
    def __init__(self, *install: Command) -> None:
        self.install = list(install)
        self.checks: list[Command] = []


def _refuse(candidate: Command, output: str = OUTPUT) -> None:
    refuse_unchanged_repairs(Manifest(candidate), Manifest(_install(BEFORE)),
                             [FailedCommand("install-advisory-db", output)])


def test_the_incidents_cosmetic_repair_is_refused():
    with pytest.raises(PydanticCustomError) as caught:
        _refuse(_install(COSMETIC))
    assert caught.value.type == "failed_command_unchanged"
    assert caught.value.context["command_id"] == "install-advisory-db"


def test_moving_an_assignment_into_the_commands_env_is_cosmetic_too():
    moved = BEFORE.replace(" XDG_DATA_HOME={cache}/data", "")
    with pytest.raises(PydanticCustomError):
        _refuse(_install(moved, env={"XDG_DATA_HOME": "{cache}/data"}))


@pytest.mark.parametrize("script", [
    # the setting bundler-audit reads
    BEFORE.replace("XDG_DATA_HOME={cache}/data", "BUNDLER_AUDIT_DB={cache}/data/ruby-advisory-db"),
    # a changed command
    BEFORE.replace("bundle exec bundler-audit update", "git clone --depth 1 https://example.invalid/db.git "
                   "{cache}/data/bundler-audit/ruby-advisory-db"),
])
def test_a_real_change_is_allowed(script):
    _refuse(_install(script))


def test_creating_the_directory_the_failure_names_is_a_real_change():
    output = "cp: cannot create regular file '/devenv/x-1/data/db.json': No such file or directory\n"
    before = "set -e; cp db.json {cache}/data/db.json"
    refuse_unchanged_repairs(Manifest(_install("set -e; mkdir -p {cache}/data; cp db.json {cache}/data/db.json")),
                             Manifest(_install(before)), [FailedCommand("install-advisory-db", output)])


def test_a_failed_command_left_unchanged_is_not_judged():
    """The repair may fix an install it depends on instead."""
    _refuse(_install(BEFORE))


def test_a_heredoc_is_never_judged():
    assert substance_key(_install("cat <<EOF > {cache}/x\nhello\nEOF"), "") is None


def test_only_required_commands_that_exited_nonzero_are_failed_commands():
    rejected = [{"manifest": {"install": [_install(BEFORE).model_dump(mode="json")],
                              "checks": [{"id": "slow", "argv": ["true"]}, {"id": "optional", "argv": ["true"]}]},
                 "report": {"results": [
                     {"id": "install-advisory-db", "status": "fail", "required": True, "output": OUTPUT},
                     {"id": "slow", "status": "indeterminate", "required": True, "output": "command timed out"},
                     {"id": "optional", "status": "fail", "required": False, "output": "x"}]}}]
    assert failed_commands(rejected) == [FailedCommand("install-advisory-db", OUTPUT)]
