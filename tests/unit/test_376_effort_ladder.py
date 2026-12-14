"""Low effort for first drafts and reviewers; medium for a repair author after a failed execution.

Issue 376, research item 5 (ruling 2026-12-09): verification actions rose with effort in the one study that measured
it, and laddering beat a uniform effort. Scope phases keep the configured effort: they run dozens of calls per attempt.
Medium, not high (ruling 2026-12-14): Dettmore native-023's high-effort repair ran out its three-hour phase.
"""
from __future__ import annotations

from dataclasses import replace

import pytest

from coordinare.config import ConductingConfig
from coordinare.services.agent_runtime.configuration import AgentModelConfig, resolve_conducting

LOW = AgentModelConfig(provider='openai', model='m', max_tokens=32768, temperature=None, effort='low',
                       effort_ladder=True)


@pytest.mark.parametrize(('phase', 'role', 'repair', 'effort'), [
    ('discovery', 'author', False, 'low'),  # a first draft
    ('discovery', 'author', True, 'medium'),  # a repair after an execution failed
    ('review', 'reviewer', False, 'low'),  # reviewers: more invalid reviews at high effort (bake-off, 2026-12-09)
    ('scope_shard_review', 'reviewer', False, 'low'),  # scope reviews keep the configured effort
    ('scope_shard_author', 'author', False, 'low'),
])
def test_the_ladder_raises_only_repair_authors(phase, role, repair, effort):
    assert LOW.for_phase(phase, role=role, repair=repair).effort == effort


def test_a_raised_phase_is_not_held_to_a_cap_measured_at_low_effort():
    assert LOW.for_phase('scope_triage', role='author', repair=True).max_tokens == 32768
    assert LOW.for_phase('scope_triage').max_tokens == 16384  # unraised, the low-effort cap applies as before


def test_the_ladder_is_off_when_disabled_or_already_at_medium_or_above():
    assert replace(LOW, effort_ladder=False).for_phase('discovery', role='author', repair=True).effort == 'low'
    for configured in ('medium', 'high'):
        assert replace(LOW, effort=configured).for_phase('discovery', role='author', repair=True).effort == configured


def test_the_conducting_switch_reaches_the_model_config():
    config = ConductingConfig(backend='openai_api', model='m', api_key_env='KEY')
    assert resolve_conducting(config, environ={'KEY': 'k'}).effort_ladder is True
    off = ConductingConfig(backend='openai_api', model='m', api_key_env='KEY', effort_ladder=False)
    assert resolve_conducting(off, environ={'KEY': 'k'}).effort_ladder is False
