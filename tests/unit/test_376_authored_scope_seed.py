"""A relaunch may seed from a crashed run's authored, unreviewed scope, then review it in full (issue 376 ruling).

The crashed run's authoring (triage, operation inventory, shard authoring, consolidation) is reused; nothing after
it is: no review verdict, reviewer reads, reviewed-criteria record, finding ledger or saved agent session.
"""
from __future__ import annotations

import hashlib
import json
from collections import Counter
from types import SimpleNamespace

import pytest
from coordinare_service_inference.environment.scope import ScopeDefinition

from coordinare.models.env_cache import EnvCacheState
from coordinare.services.environment_attempt import AttemptBudget, EnvironmentDiscoveryError
from coordinare.services.environment_repair import begin_attempt, save_attempt
from coordinare.services.environment_scope_reuse import (
    AUTHORED_SEED,
    adopt_reused_scope,
    authored_scope,
    load_authored_scope,
    reusable_scope,
    scope_seed,
)
from tests.unit.test_353_shard_scope import COMMIT, LIMITS, SOURCES, Router, run

AUTHORING_ROLES = {'triage', 'author', 'spine', 'consolidation'}
PROVENANCE = {'source_run': 'crashed-run', 'journal_digest': 'f' * 64}


class CrashedReview(Router):
    """The run dies during shard review, after authoring finished."""

    def review(self, messages, user):
        raise RuntimeError('the process died during shard review')


class CrashedAuthoring(Router):
    """The run dies while shards are still being authored."""

    def author(self, messages, user):
        raise RuntimeError('the process died during shard authoring')


def fresh_budget() -> AttemptBudget:
    return AttemptBudget(max_calls=1024, max_reads=8192, max_coverage_revisions=8)


async def crashed_journal(tmp_path, router=None) -> dict:
    """The environment-attempt.json a crashed run leaves, written by the real attempt journal."""
    cache = EnvCacheState(symphony_name='suite', sanitised_name='suite-abc', cache_dir=tmp_path / 'crashed',
                          bootstrap_commit_sha=COMMIT)
    budget = begin_attempt(cache, LIMITS, outer_seconds=600)
    with pytest.raises(EnvironmentDiscoveryError):
        await run(router or CrashedReview(), budget=budget)
    save_attempt(cache, budget)
    return json.loads(json.dumps(cache.environment_attempt))


def refusal(journal, commit=COMMIT) -> str:
    with pytest.raises(EnvironmentDiscoveryError) as caught:
        authored_scope(journal, commit, provenance=PROVENANCE)
    return caught.value.code


def roles_of(router) -> list[str]:
    return [role for role, _messages in router.conversations]


@pytest.mark.asyncio
async def test_a_complete_authored_scope_is_reviewed_in_full_with_no_authoring_call(tmp_path):
    journal = await crashed_journal(tmp_path)
    assert journal['scope_phase'] == 'review' and journal['scope_definition'] is not None
    seed = authored_scope(journal, COMMIT, provenance=PROVENANCE)
    fresh = Router()
    await run(fresh, budget=fresh_budget())
    router, budget = Router(), fresh_budget()
    budget.scope_reuse = seed
    contract = await run(router, budget=budget)
    roles = roles_of(router)
    assert not AUTHORING_ROLES & set(roles)
    # Every review step the normal pipeline runs after authoring: each shard review and the merge review.
    assert Counter(roles) == Counter(role for role in roles_of(fresh) if role not in AUTHORING_ROLES)
    assert roles.count('review') >= 2 and roles.count('merge') == 1
    assert contract.definition.model_dump(mode='json') == journal['scope_definition']
    assert budget.scope_phase == 'accepted' and len(contract.finding_ledger.reviews) == 1


@pytest.mark.asyncio
async def test_revisions_and_budgets_behave_as_for_a_freshly_authored_scope(tmp_path):
    seed = authored_scope(await crashed_journal(tmp_path), COMMIT, provenance=PROVENANCE)
    fresh, fresh_spent = Router(revise_shard='svc1'), AttemptBudget(max_calls=1024, max_reads=8192, max_scope_revisions=8)
    expected = await run(fresh, budget=fresh_spent)
    router = Router(revise_shard='svc1')
    budget = AttemptBudget(max_calls=1024, max_reads=8192, max_scope_revisions=8)
    budget.scope_reuse = seed
    contract = await run(router, budget=budget)
    assert not AUTHORING_ROLES & set(roles_of(router))
    assert Counter(roles_of(router)) == Counter(role for role in roles_of(fresh) if role not in AUTHORING_ROLES)
    assert budget.scope_revisions == fresh_spent.scope_revisions == 1
    assert len(contract.finding_ledger.reviews) == len(expected.finding_ledger.reviews) == 2


@pytest.mark.asyncio
async def test_a_new_attempt_is_offered_the_authored_seed_and_saved_agent_sessions_are_not(tmp_path):
    journal = await crashed_journal(tmp_path)
    session = 'saved-shard-review-session'
    journal['agent_checkpoints'] = {session: {'identity': {'phase': 'scope_shard_review', 'role': 'reviewer'}}}
    seed = authored_scope(journal, COMMIT, provenance=PROVENANCE)
    cache = EnvCacheState(symphony_name='suite', sanitised_name='suite-abc', cache_dir=tmp_path / 'seeded',
                          bootstrap_commit_sha=COMMIT)
    cache.environment_attempt_archive = [{AUTHORED_SEED: seed}]
    budget = begin_attempt(cache, LIMITS, outer_seconds=600)
    assert budget.scope_reuse == seed
    assert budget.scope_definition is None and budget.scope_phase == 'initial'
    assert session not in json.dumps(seed) and not budget.agent_checkpoints
    assert cache.environment_attempt['started_at'] != journal['started_at']
    # Nothing after authoring travels: no review progress, reviewer reads or finding ledger.
    assert set(seed['shards']) <= {'plan_digest', 'triage', 'operations', 'authored'}
    assert seed['inputs'] == journal['scope_definition']['inputs']
    assert 'scope_findings' not in seed and 'assessment' not in seed


@pytest.mark.asyncio
async def test_an_incomplete_authored_scope_is_refused(tmp_path):
    authoring = await crashed_journal(tmp_path / 'authoring', CrashedAuthoring())
    assert authoring['scope_phase'] == 'initial' and authoring['scope_definition'] is None
    assert refusal(authoring) == 'authored_scope_incomplete'
    journal = await crashed_journal(tmp_path / 'review')
    assert refusal({**journal, 'scope_definition': None}) == 'authored_scope_incomplete'
    unfinished = json.loads(json.dumps(journal))
    del unfinished['scope_shards']['authored']
    assert refusal(unfinished) == 'authored_scope_incomplete'
    assert refusal({**journal, 'scope_definition': {'criteria': 'not a definition'}}) == 'authored_scope_incomplete'
    assert refusal('not a journal') == 'authored_scope_incomplete'


@pytest.mark.asyncio
async def test_mismatched_identity_or_inputs_are_refused(tmp_path):
    journal = await crashed_journal(tmp_path)
    assert refusal(journal, commit='f' * 40) == 'authored_scope_mismatch'
    assert refusal({**journal, 'scope_author_protocol': 3}) == 'authored_scope_mismatch'
    assert refusal({**journal, 'scope_policy_version': '353-scope-v0'}) == 'authored_scope_mismatch'
    assert refusal({**journal, 'scope_rules': 2}) == 'authored_scope_mismatch'
    tampered = json.loads(json.dumps(journal))
    path = next(iter(tampered['scope_definition']['inputs']))
    tampered['scope_inputs'][path] = '0' * 64
    assert refusal(tampered) == 'authored_scope_mismatch'
    # A revised scope carries review feedback: it is no longer the authored one.
    assert refusal({**journal, 'scope_revisions': 1}) == 'authored_scope_revised'


@pytest.mark.asyncio
async def test_a_changed_inventory_or_shard_plan_refuses_at_adoption(tmp_path):
    seed = authored_scope(await crashed_journal(tmp_path), COMMIT, provenance=PROVENANCE)
    changed = fresh_budget()
    changed.scope_reuse = json.loads(json.dumps(seed))
    with pytest.raises(EnvironmentDiscoveryError) as caught:
        adopt_reused_scope(changed, commit=COMMIT, paths=[*SOURCES, 'docs/new.md'])
    assert caught.value.code == 'authored_scope_mismatch' and changed.scope_definition is None
    replanned = json.loads(json.dumps(seed))
    replanned['shards']['plan_digest'] = '0' * 64
    router, budget = Router(), fresh_budget()
    budget.scope_reuse = replanned
    with pytest.raises(EnvironmentDiscoveryError) as caught:
        await run(router, budget=budget)
    assert caught.value.code == 'authored_scope_mismatch' and not router.conversations


@pytest.mark.asyncio
async def test_accepted_scope_reuse_is_unchanged(tmp_path):
    from tests.unit.test_353_scope_reuse import accepted_journal

    journal = await accepted_journal()
    archive = [{'source_commit': COMMIT, 'scope_author_protocol': 4}, journal]
    assert scope_seed(archive, COMMIT) == reusable_scope(archive, COMMIT) is not None
    assert 'mode' not in reusable_scope(archive, COMMIT)['from']
    # An accepted seed whose inventory changed is still silently not adopted (authoring runs instead).
    changed = fresh_budget()
    changed.scope_reuse = reusable_scope(archive, COMMIT)
    adopt_reused_scope(changed, commit=COMMIT, paths=[*SOURCES, 'docs/new.md'])
    assert changed.scope_definition is None and changed.scope_phase == 'initial'
    # Seeded as authored, the same accepted scope keeps no earlier review: every shard is reviewed again.
    seed = authored_scope(journal | {'scope_revisions': 0, 'scope_phase': 'accepted',
                                     'scope_definition': journal['scope_contract']['definition']},
                          COMMIT, provenance=PROVENANCE)
    router, budget = Router(), fresh_budget()
    budget.scope_reuse = seed
    await run(router, budget=budget)
    assert roles_of(router).count('review') >= 2 and roles_of(router).count('merge') == 1


@pytest.mark.asyncio
async def test_provenance_is_recorded_in_the_seed_the_journal_and_the_summary(tmp_path):
    journal = await crashed_journal(tmp_path)
    run_dir = tmp_path / 'crashed-run-007'
    (run_dir / 'suite').mkdir(parents=True)
    raw = json.dumps(journal).encode()
    (run_dir / 'suite' / 'environment-attempt.json').write_bytes(raw)
    seed = load_authored_scope(run_dir, 'suite', COMMIT)
    provenance = seed['from']
    assert provenance['mode'] == 'authored' and provenance['review_reused'] is False
    assert provenance['source_run'] == 'crashed-run-007' and provenance['source_dir'] == str(run_dir)
    assert provenance['journal_digest'] == hashlib.sha256(raw).hexdigest()
    assert provenance['started_at'] == journal['started_at'] and provenance['source_scope_phase'] == 'review'
    assert provenance['authoring_stages'] == ['triage', 'shard_authoring', 'consolidation']
    assert provenance['definition_digest'] == ScopeDefinition.model_validate(journal['scope_definition']).digest()
    cache = EnvCacheState(symphony_name='suite', sanitised_name='suite-abc', cache_dir=tmp_path / 'seeded',
                          bootstrap_commit_sha=COMMIT)
    cache.environment_attempt_archive = [{AUTHORED_SEED: seed}]
    budget = begin_attempt(cache, LIMITS, outer_seconds=600)
    await run(Router(), budget=budget)
    assert budget.scope_reused_from == provenance and budget.summary()['scope_reused_from'] == provenance
    save_attempt(cache, budget)
    assert cache.environment_attempt['scope_reused_from'] == provenance
    with pytest.raises(EnvironmentDiscoveryError) as caught:
        load_authored_scope(tmp_path / 'absent', 'suite', COMMIT)
    assert caught.value.code == 'authored_scope_unavailable'


async def _harness_run(tmp_path, monkeypatch, **profile):
    from scripts import validate_environment_repositories as harness

    from coordinare.services.env_cache import EnvCacheService

    offered = []

    async def verify():
        return None

    async def build(self, **kwargs):
        offered.append(begin_attempt(kwargs['cache_state'], LIMITS, outer_seconds=600).scope_reuse)
        raise EnvironmentDiscoveryError('stopped after the seed was offered', code='fixture_stop')

    monkeypatch.setattr(EnvCacheService, '_build_manifest_artifacts', build)
    monkeypatch.setattr(EnvCacheService, 'prepare_bootstrap_generation', lambda *args: None)
    snapshot = SimpleNamespace(name='suite', org='fixture', commit=COMMIT, verify=verify)
    result = await harness.validate_repository(snapshot, image='trusted@sha256:' + 'a' * 64,
        output=tmp_path / 'profile', chat=lambda messages: None,
        profile=harness.Profile(model='fixture', base_url='http://localhost:1', **profile))
    return result, offered


@pytest.mark.asyncio
async def test_the_harness_seeds_records_provenance_and_keeps_gate_eligibility(tmp_path, monkeypatch):
    journal = await crashed_journal(tmp_path)
    run_dir = tmp_path / 'crashed-run'
    (run_dir / 'suite').mkdir(parents=True)
    (run_dir / 'suite' / 'environment-attempt.json').write_text(json.dumps(journal))
    result, offered = await _harness_run(tmp_path, monkeypatch, reuse_authored_scope_from=run_dir)
    expected = load_authored_scope(run_dir, 'suite', COMMIT)
    assert offered == [expected]
    assert result['scope_authoring_reused'] is True and result['seeded_from'] == expected['from']
    assert 'gate_eligible' not in result and result['reason_code'] == 'fixture_stop'


@pytest.mark.asyncio
async def test_the_harness_refuses_an_incomplete_seed_before_any_model_call(tmp_path, monkeypatch):
    journal = await crashed_journal(tmp_path, CrashedAuthoring())
    run_dir = tmp_path / 'crashed-run'
    (run_dir / 'suite').mkdir(parents=True)
    (run_dir / 'suite' / 'environment-attempt.json').write_text(json.dumps(journal))
    result, offered = await _harness_run(tmp_path, monkeypatch, reuse_authored_scope_from=run_dir)
    assert not offered and result['status'] == 'held' and result['reason_code'] == 'authored_scope_incomplete'
    both, offered = await _harness_run(tmp_path / 'both', monkeypatch, reuse_authored_scope_from=run_dir,
                                       reuse_scope_from=run_dir)
    assert not offered and both['reason_code'] == 'authored_scope_refused'


def test_the_cli_refuses_combining_scope_seeds(tmp_path, capsys):
    from scripts.validate_environment_repositories import main

    base = ['suite', '--snapshots', str(tmp_path), '--output', str(tmp_path / 'out'), '--image', 'x',
            '--model', 'm', '--base-url', 'http://localhost:1', '--reuse-authored-scope-from', str(tmp_path)]
    for extra in (['--reuse-scope-from', str(tmp_path)], ['--resume-from', str(tmp_path), '--execute']):
        with pytest.raises(SystemExit):
            main([*base, *extra])
        assert '--reuse-authored-scope-from cannot be combined' in capsys.readouterr().err
