"""A ruby -e success marker written as a dashed symbol is corrected before it runs.

Dettmore resume-012s: env-check-ruby, c00-ci-entrypoint, c01-rubycritic and c01-maxio-mock-rack each ended with a
marker like `puts :maxio-mock-rack-ok`. Ruby reads that as `:maxio - mock - rack - ok` and fails with NameError
after the work the check verified had passed, so each spent an execution and a repair round on its own marker.
"""
from __future__ import annotations

import shutil
import subprocess

import pytest
from coordinare_service_inference.environment.models import Activation, Command
from coordinare_service_inference.environment.static_rules import (
    dashed_ruby_symbols,
    validate_static_rules,
)
from pydantic_core import PydanticCustomError

NO_ACTIVATION = Activation(path=[], env={})

# The c01-maxio-mock-rack argv from resume-012s.
MAXIO_RACK = ('set -euo pipefail; bundle exec ruby -e \'ENV["RAILS"]=""; ENV["RAILS_ENV"]="test"; '
              'require "./config/environment"; require "webmock/rspec"; require "./lib/maxio_mock/server"; '
              "MaxioMock::Server.new; puts :maxio-mock-rack-ok'")


def _cmd(identifier, script):
    return Command(id=identifier, argv=['bash', '-c', script])


def test_the_resume_012s_check_is_refused_with_its_symbol():
    with pytest.raises(PydanticCustomError) as caught:
        validate_static_rules([], NO_ACTIVATION, 'linux/aarch64', checks=[_cmd('c01-maxio-mock-rack', MAXIO_RACK)])
    assert caught.value.type == 'ruby_dashed_symbol'
    assert caught.value.context == {'command_id': 'c01-maxio-mock-rack', 'unavailable': [':maxio-mock-rack-ok']}


@pytest.mark.parametrize(('script', 'symbol'), [
    ("ruby -e 'require \"bundler/setup\"; puts :bundle-ok'", ':bundle-ok'),
    ("bundle exec ruby -rjson -e 'JSON.parse(File.read(\"report.json\")); puts :report-ok'", ':report-ok'),
    ("ruby -e'puts :native-modules-ok'", ':native-modules-ok'),
    ("cd {repo} && bin/ci-entrypoint --dry-run && ruby -e 'puts :ci-entrypoint-ok'", ':ci-entrypoint-ok'),
])
def test_a_dashed_symbol_in_a_ruby_program_is_found(script, symbol):
    assert dashed_ruby_symbols(_cmd('env-check-ruby', script)) == [symbol]


@pytest.mark.parametrize('script', [
    "ruby -e 'puts \"bundle-ok\"'",          # the guidance's own correction
    "ruby -e 'puts :bundle_ok'",
    "ruby -e 'p :\"a-b\"'",                  # a quoted symbol is one symbol
    "ruby -e 'puts \"marker :x-y\"'",        # a dash inside a string
    "echo ':x-y'",                           # not a ruby program
    "ruby -e 'puts(ok ? :c : d)'",           # a ternary, not a symbol
    "ruby -e 'puts Foo::Bar-1'",             # a constant path minus a number
    "ruby script/check-ok.rb --mode=a-b",    # no -e program
])
def test_a_ruby_program_without_a_dashed_symbol_is_admitted(script):
    command = _cmd('env-check-ruby', script)
    assert dashed_ruby_symbols(command) == []
    validate_static_rules([command], NO_ACTIVATION, 'linux/aarch64')


def test_one_refusal_names_every_command_with_a_dashed_symbol():
    """An admission repair of the saved 012s manifest may change only the records its refusal names."""
    checks = [_cmd('c00-ci-entrypoint', "bin/ci-entrypoint --dry-run && ruby -e 'puts :ci-entrypoint-ok'"),
              _cmd('c00-plain', 'bundle exec rspec'),
              _cmd('c01-rubycritic', "bundle exec ruby -rjson -e 'puts :report-ok'"),
              _cmd('c01-maxio-mock-rack', MAXIO_RACK)]
    with pytest.raises(PydanticCustomError) as caught:
        validate_static_rules([], NO_ACTIVATION, 'linux/aarch64', checks=checks)
    assert caught.value.context == {
        'command_id': 'c00-ci-entrypoint', 'command_ids': ['c00-ci-entrypoint', 'c01-rubycritic', 'c01-maxio-mock-rack'],
        'unavailable': [':ci-entrypoint-ok', ':maxio-mock-rack-ok', ':report-ok']}


def test_an_install_command_is_judged_too():
    with pytest.raises(PydanticCustomError) as caught:
        validate_static_rules([_cmd('env-check-bundle', "bundle exec ruby -e 'puts :bundle-ok'")], NO_ACTIVATION,
                              'linux/aarch64')
    assert caught.value.type == 'ruby_dashed_symbol'


def test_the_guidance_names_the_correction():
    from coordinare.services.environment_admission import GRAPH_GUIDANCE

    guidance = GRAPH_GUIDANCE['ruby_dashed_symbol']
    assert 'NameError' in guidance and 'puts "bundle-ok"' in guidance and ':bundle_ok' in guidance


def test_a_check_author_is_corrected_while_authoring_and_a_fixed_check_is_not():
    from coordinare.services.environment_scope import _ResponseReferenceError
    from coordinare.services.environment_shard_construction import CheckGroup, validate_group

    group = CheckGroup('c01-', ())
    data = {'shard_checks': {'checks': [{'id': 'c01-maxio-mock-rack', 'argv': ['bash', '-c', MAXIO_RACK]}],
                             'criterion_checks': {}}}
    with pytest.raises(_ResponseReferenceError) as caught:
        validate_group(data, group=group, summary={'checks': [], 'readiness_ids': []})
    errors = [error for error in caught.value.errors if error['code'] == 'ruby_dashed_symbol']
    assert errors and errors[0]['command_id'] == 'c01-maxio-mock-rack'
    assert errors[0]['unavailable'] == [':maxio-mock-rack-ok']
    part = validate_group(data, group=group, summary={'checks': [], 'readiness_ids': []},
                          frozen={'c01-maxio-mock-rack'})
    assert [check.id for check in part.checks] == ['c01-maxio-mock-rack']


@pytest.mark.skipif(shutil.which('ruby') is None, reason='needs ruby')
def test_ruby_reads_the_marker_as_subtraction_and_the_correction_runs():
    refused = subprocess.run(['ruby', '-e', 'puts :bundle-ok'], capture_output=True, text=True, check=False)
    assert refused.returncode != 0 and 'NameError' in refused.stderr
    corrected = subprocess.run(['ruby', '-e', 'puts "bundle-ok"'], capture_output=True, text=True, check=False)
    assert corrected.returncode == 0 and corrected.stdout == 'bundle-ok\n'
