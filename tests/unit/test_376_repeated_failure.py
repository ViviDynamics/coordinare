"""A record that failed the same way in two executions in a row must have its failing statement changed or removed
(issue 376, maintainer ruling 2026-12-05).

Dettmore scope-012: install-bundle's trailing ``bundle exec ruby -e 'require ...'`` line raised the same NameError in
generations 2 and 3, byte for byte except the generation's cache path. Each repair rebuilt Ruby, the install's
prerequisite, which the unrepaired-root guard accepted as a change it relies on. Now the next repair is told which
record failed twice, with its error line and failing statement, and the delta guard refuses a part that leaves the
record as it ran or still runs that statement, whatever else changed.
"""
from __future__ import annotations

import copy
from types import SimpleNamespace
from typing import Any

import pytest

from coordinare.services.environment_attempt import EnvironmentDiscoveryError
from coordinare.services.environment_delta import DeltaPlan
from coordinare.services.environment_obligations import REPAIR_CORRECTABLE, REPAIR_ROOT_UNCHANGED
from coordinare.services.environment_repair import FEEDBACK_MAX_BYTES, repair_feedback
from coordinare.services.environment_repeated_failure import (
    REPEATED_FAILURE_RULE,
    RepeatedFailure,
    failing_statement,
    failure_digest,
    repeated_failures,
    shell_statements,
)
from coordinare.services.environment_shard_construction import (
    CheckGroup,
    execution_feedback_by_group,
    repeat_pointer,
)

SANITY = ("BUNDLE_GEMFILE={cache}/Gemfile BUNDLE_PATH={cache}/opt/bundle {cache}/ruby/bin/ruby -S bundle exec ruby -e "
          "'require \"rails\"; require \"rspec/core\"; require \"rspec/rails\"; puts :ok'")
INSTALL = "BUNDLE_GEMFILE={cache}/Gemfile BUNDLE_PATH={cache}/opt/bundle {cache}/ruby/bin/ruby -S bundle install"
SCRIPT = f'set -euo pipefail; cd {{repo}}; {INSTALL}; {SANITY}'
REWRITTEN = SANITY.replace('require "rspec/rails"; ', '')


def bundle(script: str = SCRIPT, **extra: Any) -> dict[str, Any]:
    return {'id': 'install-bundle', 'argv': ['bash', '-c', script], 'depends_on': ['install-ruby'], **extra}


def ruby(version: str = '3.4.2') -> dict[str, Any]:
    return {'id': 'install-ruby', 'argv': ['build-ruby', version]}


def scope_012_output(generation: int, nonce: str, *, stamp: str = '2026-12-05T10:00:00Z') -> str:
    """The stored excerpt of a run that failed: only the traceback's frames, under the generation's own cache path."""
    cache = f'/devenv/acme-ledger-482910-0f1e2d3c4b5a-r{generation}-{nonce}'
    frames = [f"\tfrom {cache}/opt/bundle/ruby/3.4.0/gems/actionview-8.1.3.1/lib/action_view/template.rb:{line}:in "
              "'Kernel#extend'" for line in range(170, 190)]
    return '\n'.join([f'{"DING_TAG = Regexp.new"[generation % 3:]} (started {stamp})', *frames,
                      "\tfrom -e:1:in '<main>'"]) + '\n'


def entry(output: str, *, digest: str, script: str = SCRIPT, status: str = 'fail',
          criterion_checks: dict[str, list[str]] | None = None) -> dict[str, Any]:
    return {'manifest_digest': digest,
            'manifest': {'install': [ruby(), bundle(script)], 'checks': [{'id': 'c00-rspec', 'argv': ['rspec']}],
                         'services': [], 'criterion_checks': criterion_checks or {'c00-crit': ['c00-rspec']},
                         'requirements': []},
            'report': {'results': [{'id': 'install-ruby', 'status': 'pass', 'required': True, 'output': ''},
                                   {'id': 'install-bundle', 'status': status, 'required': True, 'exit_code': 1,
                                    'output': output, 'output_truncated': True},
                                   {'id': 'c00-rspec', 'status': 'not_run', 'required': True,
                                    'output': 'prerequisite did not pass'}]}}


def test_identical_failures_in_consecutive_generations_match_despite_their_cache_paths_and_times():
    first = scope_012_output(2, 'f6fab4532cf8')
    second = scope_012_output(3, 'd451d6a57cbd', stamp='2026-12-05T11:42:07Z')
    assert first != second
    assert (failure_digest({'output': first, 'output_truncated': True})
            == failure_digest({'output': second, 'output_truncated': True}))
    # The base cache (generation 0) has no suffix at all, and still reads alike.
    base = first.replace('-0f1e2d3c4b5a-r2-f6fab4532cf8', '')
    assert failure_digest({'output': base, 'output_truncated': True}) == failure_digest({'output': first, 'output_truncated': True})
    different = first.replace("'Kernel#extend'", "'Kernel#include'")
    assert failure_digest({'output': different, 'output_truncated': True}) != failure_digest({'output': first, 'output_truncated': True})


def test_a_record_failing_the_same_way_twice_is_named_with_its_error_line_and_failing_statement():
    rejected = [entry('BUILD FAILED\n', digest='a' * 64),
                entry(scope_012_output(2, 'f6fab4532cf8'), digest='b' * 64),
                entry(scope_012_output(3, 'd451d6a57cbd'), digest='c' * 64)]
    [failure] = repeated_failures(rejected)
    assert failure.id == 'install-bundle' and failure.attempts == (2, 3)
    assert failure.statement == ' '.join(SANITY.split())
    assert failure.criterion_ids == ()
    # Generation 1 failed differently from generation 2, so only the last two count.
    assert repeated_failures(rejected[:2]) == []


def test_a_pass_between_two_identical_failures_or_a_different_failure_is_no_repeat():
    output = scope_012_output(2, 'f6fab4532cf8')
    assert repeated_failures([entry(output, digest='a' * 64), entry('', digest='b' * 64, status='pass'),
                              entry(output, digest='c' * 64)]) == []
    assert repeated_failures([entry(output, digest='a' * 64), entry('other\n', digest='b' * 64)]) == []


def test_a_record_a_criterion_lists_may_not_drop_its_statement():
    output = scope_012_output(2, 'f6fab4532cf8')
    mapped = {'c00-crit': ['c00-rspec', 'install-bundle']}
    [failure] = repeated_failures([entry(output, digest='a' * 64, criterion_checks=mapped),
                                   entry(output, digest='b' * 64, criterion_checks=mapped)])
    assert failure.criterion_ids == ('c00-crit',)
    record = repair_feedback('b' * 64, entry(output, digest='b' * 64)['report']['results'],
                             repeated=[failure])['repeated_failures']['records'][0]
    assert record['statement_removable'] is False and record['listed_by'] == ['c00-crit']


def test_the_next_repair_is_told_which_record_failed_twice_and_how_to_repair_it():
    rejected = [entry(scope_012_output(2, 'f6fab4532cf8'), digest='b' * 64),
                entry(scope_012_output(3, 'd451d6a57cbd'), digest='c' * 64)]
    feedback = repair_feedback('c' * 64, rejected[-1]['report']['results'], install_ids={'install-ruby', 'install-bundle'},
                               repeated=repeated_failures(rejected))
    block = feedback['repeated_failures']
    assert block['rule'] == REPEATED_FAILURE_RULE
    assert 'must itself be changed or removed' in block['rule'] and 'does not repair it' in block['rule']
    [record] = block['records']
    assert record['id'] == 'install-bundle' and record['attempts'] == [1, 2]
    assert record['notice'].startswith('install-bundle failed the same way in attempts 1 and 2')
    assert record['error_line'] and record['failing_statement'].startswith('BUNDLE_GEMFILE=')
    assert record['statement_removable'] is True
    assert len(str(feedback).encode()) <= FEEDBACK_MAX_BYTES


def test_a_repeated_check_reaches_the_group_that_owns_it_with_the_trusted_pointer():
    failure = RepeatedFailure('c00-rspec', (1, 2), 'boom (RuntimeError)')
    results = [{'id': 'c00-rspec', 'status': 'fail', 'required': True, 'output': 'boom (RuntimeError)'},
               {'id': 'install-bundle', 'status': 'fail', 'required': True, 'output': 'x'}]
    feedback = repair_feedback('d' * 64, results, repeated=[failure, RepeatedFailure('install-bundle', (1, 2), 'x')])
    routed = execution_feedback_by_group(feedback, [CheckGroup('c00-', ())])
    assert [record['id'] for record in routed['c00-']['repeated_failures']['records']] == ['c00-rspec']
    assert 'repeated_failure_instruction' in repeat_pointer(routed['c00-'])
    assert repeat_pointer({'untrusted_execution_failures': []}) == {}


def test_shell_statements_respect_quotes_and_continuations():
    assert shell_statements("a; b 'x; y' && c || d\n# note\ne \\\n  f") == ['a', "b 'x; y'", 'c', 'd', 'e f']
    assert failing_statement(bundle(), "\tfrom -e:1:in '<main>'") == ' '.join(SANITY.split())
    # Two inline programs and no way to tell which failed: no statement is named.
    two = bundle(f'{SANITY}; ruby -e "puts 1"')
    assert failing_statement(two, "\tfrom -e:1:in '<main>'") == ''
    assert failing_statement(bundle(), 'plain failure') == ''


BASE = {'requirements': [], 'services': [], 'checks': [], 'activation': {'path': [], 'env': {}},
        'install': [ruby(), bundle()]}
REPEATED = RepeatedFailure('install-bundle', (2, 3), 'NameError', ' '.join(SANITY.split()))


def plan(*repeated: RepeatedFailure, fixed: frozenset[str] = frozenset(), retirable: frozenset[str] = frozenset(),
         roots: dict[str, str] | None = None) -> DeltaPlan:
    return DeltaPlan(base=None,  # type: ignore[arg-type]  # guard_part reads only the triage.
                     triage=SimpleNamespace(roots=roots or {'install-bundle': 'command'},  # type: ignore[arg-type]
                                            closure_ids=['install-ruby', 'install-bundle', 'c00-x'],
                                            touched_parts=['global', 'c00-']),
                     fixed=fixed, retirable=retirable, repeated=repeated)


def with_install(*records: dict[str, Any]) -> dict[str, Any]:
    changed = {item['id']: item for item in records}
    install = [changed.pop(item['id'], item) for item in BASE['install']]
    return {**BASE, 'install': [*install, *changed.values()]}


def test_rebuilding_the_prerequisite_no_longer_excuses_a_repeated_failure():
    """scope-012's repairs: install-ruby rebuilt, install-bundle left exactly as it ran."""
    rebuilt = with_install(ruby('3.4.7'))
    plan().guard_part(BASE, rebuilt)  # without the rule, the changed prerequisite excuses it, as before
    with pytest.raises(EnvironmentDiscoveryError) as raised:
        plan(REPEATED).guard_part(BASE, rebuilt)
    assert raised.value.code == REPAIR_ROOT_UNCHANGED in REPAIR_CORRECTABLE
    message = str(raised.value)
    assert 'install-bundle' in message and 'failed the same way in the last two executions' in message
    assert 'require' not in message  # ids only: never output or command text


def test_a_changed_record_that_still_runs_the_failing_statement_is_refused():
    more_requires = bundle(f'set -euo pipefail; cd {{repo}}; {INSTALL} --jobs 4; {SANITY}')
    with pytest.raises(EnvironmentDiscoveryError, match='install-bundle'):
        plan(REPEATED).guard_part(BASE, with_install(more_requires))
    # Moving the statement into an added record is no repair either.
    moved = {'id': 'install-sanity', 'argv': ['bash', '-c', SANITY], 'depends_on': ['install-bundle']}
    with pytest.raises(EnvironmentDiscoveryError, match='install-bundle'):
        plan(REPEATED).guard_part(BASE, with_install(bundle(f'cd {{repo}}; {INSTALL}'), moved))


@pytest.mark.parametrize('script', [
    f'set -euo pipefail; cd {{repo}}; {INSTALL}',  # the author's sanity line removed
    f'set -euo pipefail; cd {{repo}}; {INSTALL}; {REWRITTEN}',  # the failing require dropped from the line
])
def test_removing_or_changing_the_failing_statement_passes(script: str):
    plan(REPEATED).guard_part(BASE, with_install(bundle(script)))


def test_a_repeat_with_no_identified_statement_is_refused_only_while_left_exactly_as_it_ran():
    unknown = RepeatedFailure('install-bundle', (2, 3), 'BUILD FAILED')
    with pytest.raises(EnvironmentDiscoveryError, match='install-bundle'):
        plan(unknown).guard_part(BASE, with_install(ruby('3.4.7')))
    plan(unknown).guard_part(BASE, with_install(bundle(f'{SCRIPT}; bundle check')))


def test_a_repeated_check_retired_in_place_is_judged_by_its_replacement():
    statement = 'python -c "import acme_ledger"'
    whole = {**BASE, 'checks': [{'id': 'c00-x', 'argv': ['bash', '-c', f'uv sync; {statement}']}], 'criterion_checks': {}}
    repeated = RepeatedFailure('c00-x', (2, 3), "ModuleNotFoundError: No module named 'acme_ledger'", statement)
    guard = plan(repeated, roots={'c00-x': 'command'}, fixed=frozenset({'c00-x'}), retirable=frozenset({'c00-x'}))
    retired = copy.deepcopy(whole)
    retired['checks'] = [{**whole['checks'][0], 'required': False},
                         {'id': 'c00-x-r1', 'argv': ['bash', '-c', f'uv sync --frozen; {statement}']}]
    with pytest.raises(EnvironmentDiscoveryError, match='c00-x'):
        guard.guard_part(whole, retired)
    retired['checks'][1] = {'id': 'c00-x-r1', 'argv': ['bash', '-c', 'uv sync; python -c "import acme_ledger.app"']}
    guard.guard_part(whole, retired)


def test_a_fixed_command_that_cannot_be_retired_is_never_demanded():
    """A command an execution fixed may change only its timeout: demanding a change would refuse every reply."""
    whole = {**BASE, 'checks': [{'id': 'c00-x', 'argv': ['run-x']}], 'criterion_checks': {}}
    rebuilt = {**whole, 'install': [ruby('3.4.7'), bundle()]}
    repeated = RepeatedFailure('c00-x', (2, 3), 'boom')
    plan(repeated, roots={'c00-x': 'command'}, fixed=frozenset({'c00-x'})).guard_part(whole, rebuilt)
    with pytest.raises(EnvironmentDiscoveryError, match='c00-x'):
        plan(repeated, roots={'c00-x': 'command'}).guard_part(whole, rebuilt)


def test_a_full_repair_is_held_to_the_repeat_rule_as_a_delta_part_is():
    """Maintainer ruling 2026-12-05: a delta that falls back to a full repair was told about the repeat but nothing
    refused it; the whole repaired manifest is now judged the same way."""
    from coordinare.services.environment_obligations import refuse_repeated_roots
    from tests.unit.test_353_repair_freeze import build

    triage = SimpleNamespace(roots={'install-bundle': 'command'}, closure_ids=['install-ruby', 'install-bundle'])
    previous = build(install=[ruby(), bundle()])
    rebuilt = build(install=[ruby('3.4.7'), bundle()])
    with pytest.raises(EnvironmentDiscoveryError) as raised:
        refuse_repeated_roots(rebuilt, previous, triage, [REPEATED])  # type: ignore[arg-type]
    assert raised.value.code == REPAIR_ROOT_UNCHANGED and 'install-bundle' in str(raised.value)
    assert 'require' not in str(raised.value)
    fixed = build(install=[ruby(), bundle(f'set -euo pipefail; cd {{repo}}; {INSTALL}')])
    refuse_repeated_roots(fixed, previous, triage, [REPEATED])  # type: ignore[arg-type]
    # A command an execution fixed and the repair may not change is never demanded.
    refuse_repeated_roots(rebuilt, previous, triage, [REPEATED], locked={'install-bundle'})  # type: ignore[arg-type]
