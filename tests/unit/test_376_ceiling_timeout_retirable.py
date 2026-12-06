"""Dettmore resume-012j: a check stopped at the 900 s check ceiling could be neither changed nor retired.

c00-rspec-sample ran ``bundle exec rails db:prepare && bundle exec rspec spec/seeds/database_seeds_spec.rb`` with
timeout_seconds 900, the check ceiling, and the runner stopped it there: indeterminate, its output ending in the
runner's "command timed out" line. Review raised F0018 (define a smaller sample). Executed, the check was fixed; its
timeout could not pass the ceiling; and never having failed, it was not retirable. The delta revision rewrote it
(execution_command_changed), then retired it (obligation_removed), and the full repair did the same. The next
execution would only have timed out again.

Maintainer ruling (2026-12-06): a required check the runner stopped at its own timeout when that timeout is the
ceiling is retirable exactly like a failed check, under the same rules: the same repair adds a required replacement
that takes over its mappings and dependents, and review judges it. A shorter timeout the author can lengthen, a check
cut short by the session deadline, any other indeterminate result and a passing check are unchanged.
"""
from __future__ import annotations

import json
from typing import Any

import pytest
from coordinare_service_inference.environment.models import EnvironmentManifest
from coordinare_service_inference.environment.runner import COMMAND_CUT_SHORT, COMMAND_TIMED_OUT

from coordinare.services.environment_admission import retirement_guidance
from coordinare.services.environment_attempt import EnvironmentDiscoveryError
from coordinare.services.environment_obligations import (
    RETIRE_FAILED_CHECK,
    RETIREMENT_REVIEW,
    preserve_execution_obligations,
    retirable_check_ids,
)
from tests.unit.env_manifest_fixture import reviewed_metadata, verification_output

CRITERION = 'S1df4fa8e81d22a18'
RSPEC = ['bash', '-c', 'bundle exec rails db:prepare && bundle exec rspec spec/seeds/database_seeds_spec.rb '
                       '--format documentation']
# The tail of the executed output: the spec's own lines, then the runner's stop line last.
STOPPED = ('\ndatabase seeds\nSeeded reference templates: Plumbing Service, Bathroom Remodel, and Electrical Service\n'
           'Seeded demo accounts: Dettmore Home Improvements (owner/admin/sales)\n' + COMMAND_TIMED_OUT + '\n')


def _executed(timeout: float) -> EnvironmentManifest:
    return EnvironmentManifest.model_validate(reviewed_metadata(checks=[
        {'id': 'c00-rspec-sample', 'argv': RSPEC, 'timeout_seconds': timeout},
        {'id': 'c00-qa-seed', 'argv': ['bash', '-c', 'bundle exec rails db:seed:qa && echo qa-seed-ok']},
    ])['environment_manifest'])


def _history(manifest: EnvironmentManifest, **sample: Any) -> list[dict[str, Any]]:
    """c00-qa-seed passed; c00-rspec-sample ended as ``sample`` says (by default, stopped at its timeout)."""
    report = json.loads(verification_output(manifest.model_dump()))
    timeout = manifest.checks[0].timeout_seconds
    for result in report['results']:
        if result['id'] == 'c00-rspec-sample':
            result.update({'status': 'indeterminate', 'exit_code': None, 'duration_seconds': timeout + 0.0557,
                           'output': STOPPED, **sample})
        else:
            result.update(status='pass', exit_code=0, duration_seconds=12.4, output='qa-seed-ok\n')
    return [{'manifest_digest': manifest.digest(), 'manifest': manifest.model_dump(mode='json'), 'report': report}]


def _retired(manifest: EnvironmentManifest, *, replacement: bool) -> EnvironmentManifest:
    """c00-rspec-sample kept as it ran but no longer required, beside a smaller sample under a new id or none."""
    data = manifest.model_dump(mode='json')
    data['checks'][0] = {**data['checks'][0], 'required': False}
    mapped = ['c00-qa-seed']
    if replacement:
        data['checks'].append({**data['checks'][0], 'id': 'c00-rspec-sample-r1', 'required': True,
                               'timeout_seconds': 600, 'argv': ['bash', '-c', (
                                   'bundle exec rails db:prepare && bundle exec rspec '
                                   'spec/seeds/database_seeds_spec.rb:12 --format documentation')]})
        mapped.append('c00-rspec-sample-r1')
    data['criterion_checks'] = {CRITERION: mapped}
    return EnvironmentManifest.model_validate(data)


def test_a_check_stopped_at_the_ceiling_is_retirable_and_retired_with_a_replacement() -> None:
    executed = _executed(900)
    history = _history(executed)
    assert retirable_check_ids(history, source_commit=executed.source_commit) == {'c00-rspec-sample'}
    preserve_execution_obligations(_retired(executed, replacement=True), history)


def test_a_check_stopped_at_the_ceiling_is_refused_retirement_without_a_replacement() -> None:
    executed = _executed(900)
    with pytest.raises(EnvironmentDiscoveryError, match='needs a new required check in place of c00-rspec-sample') as refused:
        preserve_execution_obligations(_retired(executed, replacement=False), _history(executed))
    assert refused.value.code == 'obligation_removed'


def test_a_shorter_timeout_stays_fixed_since_the_author_can_lengthen_it() -> None:
    executed = _executed(300)
    history = _history(executed)
    assert retirable_check_ids(history, source_commit=executed.source_commit) == frozenset()
    with pytest.raises(EnvironmentDiscoveryError) as refused:
        preserve_execution_obligations(_retired(executed, replacement=True), history)
    assert refused.value.code == 'execution_command_changed'


@pytest.mark.parametrize('sample', [
    {'output': STOPPED.replace(COMMAND_TIMED_OUT, COMMAND_CUT_SHORT)},
    {'output': 'database seeds\ncleanup unconfirmed\n'},
], ids=['session-deadline', 'other-indeterminate'])
def test_no_other_indeterminate_result_at_the_ceiling_is_retirable(sample: dict[str, Any]) -> None:
    """c00-qa-seed fails beside it, so the execution is a failed one whatever the sample's result."""
    executed = _executed(900)
    history = _history(executed, **sample)
    history[0]['report']['results'][1].update(status='fail', exit_code=1)
    assert retirable_check_ids(history, source_commit=executed.source_commit) == {'c00-qa-seed'}


def test_a_check_that_passed_once_stays_fixed_after_a_ceiling_timeout() -> None:
    executed = _executed(900)
    passed = _history(executed)
    for result in passed[0]['report']['results']:
        result.update(status='pass', exit_code=0, duration_seconds=640.0, output='ok\n')
    stopped = _history(executed)
    passed[0]['report']['results'][1].update(status='fail', exit_code=1)
    assert retirable_check_ids([*passed, *stopped], source_commit=executed.source_commit) == frozenset()


def test_the_author_is_told_a_ceiling_stopped_check_may_be_retired_for_a_smaller_sample() -> None:
    assert 'stopped it at the 900 second check ceiling' in RETIRE_FAILED_CHECK
    assert 'a smaller sample through the same runner with timeout_seconds at most 900' in RETIRE_FAILED_CHECK
    assert 'stopped at the 900 second check ceiling counts as failed' in retirement_guidance(
        ['c00-rspec-sample'], 'retire each instead of removing it')
    assert 'smaller sample of the same obligation' in RETIREMENT_REVIEW
