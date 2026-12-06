"""Issue 376 (maintainer ruling 2026-12-06): a debug resume's execution repairs adopt the source run's accepted scope
as it stands, with no fresh review. Reviewed resumes, --reuse-scope-from and fresh runs keep reviewing it."""
from __future__ import annotations

import json
from typing import Any

import pytest
from coordinare_service_inference.environment.scope import ScopeContract

from coordinare.services.environment_attempt import AttemptBudget, EnvironmentDiscoveryError
from coordinare.services.environment_scope_reuse import (
    SCOPE_RULES,
    UNREVIEWED_MODE,
    UNREVIEWED_SEED,
    adopt_reused_scope,
    reusable_scope,
    scope_seed,
    unreviewed_scope,
)
from tests.unit.test_353_shard_scope import COMMIT, LIMITS, SOURCES, Router, run
from tests.unit.test_353_validation_harness import Profile

PROVENANCE = {'source_run': 'source-run', 'source_attempt': 0, 'journal_digest': '1' * 64}


def fresh_budget() -> AttemptBudget:
    return AttemptBudget(max_calls=1024, max_reads=8192, max_coverage_revisions=8)


async def accepted_journal() -> dict[str, Any]:
    """A source run's journal with its accepted scope, as the scope phase leaves it."""
    budget = fresh_budget()
    contract = await run(Router(), budget=budget)
    assert budget.scope_phase == 'accepted'
    return {'source_commit': COMMIT, 'scope_author_protocol': 4, 'scope_rules': SCOPE_RULES, 'started_at': 1.0,
            'scope_phase': 'accepted', 'scope_contract': json.loads(contract.model_dump_json()),
            'scope_inputs': dict(budget.scope_inputs), 'scope_shards': json.loads(json.dumps(budget.scope_shards))}


def seed_for(journal: dict[str, Any], *, contract_digest: str | None = None) -> dict[str, Any]:
    return unreviewed_scope(journal, COMMIT, provenance=PROVENANCE, contract_digest=contract_digest)


@pytest.mark.asyncio
async def test_a_debug_resume_repair_adopts_the_accepted_scope_without_any_scope_review():
    journal = await accepted_journal()
    contract_digest = ScopeContract.model_validate(journal['scope_contract']).digest()
    seed = seed_for(journal, contract_digest=contract_digest)
    router, budget = Router(), fresh_budget()
    budget.scope_reuse = seed
    contract = await run(router, budget=budget)
    # No agent conversation at all: no authoring, no shard review and no merge review.
    assert router.conversations == [] and router.reviews == 0
    assert contract.digest() == contract_digest
    assert json.loads(contract.model_dump_json()) == journal['scope_contract']
    assert budget.scope_phase == 'accepted' and budget.scope_reuse is None
    assert budget.scope_findings == contract.finding_ledger and budget.scope_assessment == contract.source_assessment
    adopted = budget.summary()['scope_reused_from']
    assert adopted == seed['from'] and adopted['mode'] == UNREVIEWED_MODE
    assert adopted['scope_adopted_unreviewed'] is True and adopted['source_run'] == 'source-run'
    assert adopted['contract_digest'] == contract_digest


@pytest.mark.asyncio
async def test_the_adopted_scope_is_journaled_and_survives_the_repair_generation(tmp_path):
    """Generation 0 (the adopted manifest) records the offer; the repair generation continues that journal, adopts the
    scope, and its checkpoint passes the journal's scope validation."""
    from coordinare.services.environment_repair import begin_attempt, save_attempt
    from tests.unit.test_353_execution_repair import cache_fixture

    seed = seed_for(await accepted_journal())
    cache = cache_fixture(tmp_path)
    cache.bootstrap_commit_sha = COMMIT
    cache.environment_attempt_archive = [{UNREVIEWED_SEED: seed}]
    first = begin_attempt(cache, LIMITS, outer_seconds=600)
    assert first.scope_reuse == seed
    save_attempt(cache, first)
    repair = begin_attempt(cache, LIMITS, outer_seconds=600)
    assert repair.scope_reuse == seed
    router = Router()
    await run(router, budget=repair)
    assert router.conversations == []
    save_attempt(cache, repair)
    journal = cache.environment_attempt
    assert journal['scope_phase'] == 'accepted' and journal['scope_reuse'] is None
    assert journal['scope_reused_from'] == seed['from'] and journal['scope_reused_from']['scope_adopted_unreviewed']
    assert journal['scope_contract'] == seed['contract']
    assert journal['diagnostics']['scope_reused_from'] == seed['from']
    # A later generation resumes the accepted scope from the journal; nothing is offered or reviewed again.
    resumed = begin_attempt(cache, LIMITS, outer_seconds=600)
    assert resumed.scope_phase == 'accepted' and resumed.scope_reuse is None and resumed.scope_contract is not None


@pytest.mark.asyncio
async def test_an_adoption_whose_identity_does_not_match_is_refused():
    journal = await accepted_journal()
    digest = seed_for(journal)['from']['contract_digest']
    cases = [
        ({**journal, 'source_commit': 'f' * 40}, digest, 'scope_adoption_mismatch'),
        ({**journal, 'scope_author_protocol': 3}, digest, 'scope_adoption_mismatch'),
        ({**journal, 'scope_rules': 1}, digest, 'scope_adoption_mismatch'),
        ({**journal, 'scope_policy_version': '353-scope-v0'}, digest, 'scope_adoption_mismatch'),
        # The resumed manifest was accepted against another scope contract.
        (journal, '0' * 64, 'scope_adoption_mismatch'),
        ({**journal, 'scope_inputs': {**journal['scope_inputs'], 'README.md': '0' * 64}}, digest,
         'scope_adoption_mismatch'),
        ({**journal, 'scope_contract': None}, digest, 'scope_adoption_unavailable'),
        ({**journal, 'scope_phase': 'review'}, digest, 'scope_adoption_unavailable'),
    ]
    for data, contract_digest, code in cases:
        with pytest.raises(EnvironmentDiscoveryError) as raised:
            seed_for(data, contract_digest=contract_digest)
        assert raised.value.code == code and str(raised.value).startswith('scope adoption refused: ')


@pytest.mark.asyncio
async def test_a_source_that_changed_since_acceptance_refuses_rather_than_reviewing():
    seed = seed_for(await accepted_journal())
    # Another inventory: refused at adoption, never quietly authored or reviewed instead.
    budget = fresh_budget()
    budget.scope_reuse = seed
    with pytest.raises(EnvironmentDiscoveryError) as raised:
        adopt_reused_scope(budget, commit=COMMIT, paths=[*SOURCES, 'docs/new.md'])
    assert raised.value.code == 'scope_adoption_mismatch' and budget.scope_contract is None
    # Another commit.
    budget = fresh_budget()
    budget.scope_reuse = seed
    with pytest.raises(EnvironmentDiscoveryError) as raised:
        adopt_reused_scope(budget, commit='f' * 40, paths=list(SOURCES))
    assert raised.value.code == 'scope_adoption_mismatch'
    # A read that differs from the one the scope was accepted on.
    budget = fresh_budget()
    budget.scope_reuse = seed
    budget.scope_inputs = {'README.md': '0' * 64}
    with pytest.raises(EnvironmentDiscoveryError) as raised:
        adopt_reused_scope(budget, commit=COMMIT, paths=list(SOURCES))
    assert raised.value.code == 'scope_adoption_mismatch'
    # A tampered contract no longer matches the digest it was offered under.
    tampered = json.loads(json.dumps(seed))
    tampered['from']['contract_digest'] = '0' * 64
    budget = fresh_budget()
    budget.scope_reuse = tampered
    with pytest.raises(EnvironmentDiscoveryError) as raised:
        adopt_reused_scope(budget, commit=COMMIT, paths=list(SOURCES))
    assert raised.value.code == 'scope_adoption_unavailable'


@pytest.mark.asyncio
async def test_a_source_file_whose_content_changed_is_refused_when_the_adopted_scope_is_verified():
    from coordinare.services.environment_shard_scope import discover_source_scope
    from tests.unit.test_353_shard_scope import ENTRIES

    seed = seed_for(await accepted_journal())
    budget = fresh_budget()
    budget.scope_reuse = seed
    router = Router()

    async def fetch(path):
        return SOURCES[path] + ' changed' if path == 'README.md' else SOURCES.get(path)

    with pytest.raises(EnvironmentDiscoveryError) as raised:
        await discover_source_scope(paths=list(SOURCES), fetch=fetch, chat=router, commit=COMMIT, limits=LIMITS,
                                    budget=budget, entries=ENTRIES)
    assert raised.value.code == 'source_identity' and router.conversations == []


@pytest.mark.asyncio
async def test_reuse_scope_from_and_a_fresh_run_still_review():
    journal = await accepted_journal()
    # --reuse-scope-from archives the journal itself: offered for review, never adopted.
    offered = scope_seed([journal], COMMIT)
    assert offered == reusable_scope([journal], COMMIT) and not offered.get(UNREVIEWED_MODE)
    router, budget = Router(), fresh_budget()
    budget.scope_reuse = offered
    await run(router, budget=budget)
    assert [role for role, _ in router.conversations].count('merge') == 1
    assert not (budget.scope_reused_from or {}).get('scope_adopted_unreviewed')
    # A fresh run authors and reviews.
    router, budget = Router(), fresh_budget()
    await run(router, budget=budget)
    roles = {role for role, _ in router.conversations}
    assert {'author', 'merge'} <= roles and budget.scope_reused_from is None


@pytest.mark.asyncio
async def test_a_reviewed_resume_refuses_an_unreviewed_seed():
    from coordinare.services.environment_resume_review import _require_reused_scope

    budget = fresh_budget()
    budget.scope_reuse = seed_for(await accepted_journal())
    with pytest.raises(EnvironmentDiscoveryError) as raised:
        _require_reused_scope(budget, None, commit=COMMIT, paths=list(SOURCES))  # type: ignore[arg-type]
    assert raised.value.code == 'resume_scope_unavailable' and budget.scope_contract is None


# The validation harness: what each resume mode archives, and what the result records.


async def _harness_resume(tmp_path, monkeypatch, *, mode: str, repairs: int, journal: bool = True,
                          damage=None) -> tuple[dict[str, Any], list[AttemptBudget], dict[str, Any]]:
    """A resume of a finished fixture run whose first execution fails and whose repair generation is the real
    begin_attempt and scope adoption (the repair's authoring and coverage review are the existing path, stubbed)."""
    from scripts import validate_environment_repositories as harness

    from coordinare.services.env_cache import EnvCacheService
    from coordinare.services.environment_discovery import DiscoveryLimits
    from coordinare.services.environment_repair import begin_attempt, save_attempt
    from tests.unit.test_353_bootstrap_pipeline import COMMIT as PIPELINE_COMMIT
    from tests.unit.test_353_bootstrap_pipeline import Repository, probe_transport
    from tests.unit.test_353_validation_harness import _reviewed_source
    from tests.unit.test_376_resume import NEW_IMAGE
    from tests.unit.test_376_resume_review import Chat

    class FixtureSnapshot(Repository):
        name, org, commit = 'suite', 'fixture', PIPELINE_COMMIT

        async def verify(self):
            return None

    async def identity(image):
        return image, 'linux/aarch64'

    repairs_built: list[AttemptBudget] = []

    async def build(self, **kwargs):
        cache = kwargs['cache_state']
        budget = begin_attempt(cache, DiscoveryLimits(), outer_seconds=3600)
        adopt_reused_scope(budget, commit=PIPELINE_COMMIT, paths=['guide'])
        save_attempt(cache, budget)
        repairs_built.append(budget)

    executions = 0

    async def execute(snapshot, service, state, *, result, **kwargs):
        nonlocal executions
        executions += 1
        cache = state['env_cache']['suite']
        if executions == 1:
            cache.environment_attempt['status'] = 'repair_pending'
            result.update(status='held', stage='installer', reason_code='installer_failed')
        else:
            cache.environment_attempt['status'] = 'ready'
            result.update(status='ready', stage='readiness', ready_at_validation=True)

    async def cleaned(*args):
        return True

    monkeypatch.setattr('coordinare.services.environment_capabilities._docker_identity', identity)
    monkeypatch.setattr('coordinare.services.environment_probe_service.execute_environment_probe', probe_transport)
    monkeypatch.setattr(harness, 'execute_accepted', execute)
    monkeypatch.setattr(harness, '_cleanup_roots', cleaned)
    monkeypatch.setattr(harness, '_cleanup_case', cleaned)
    source, saved = await _reviewed_source(tmp_path, journal=journal)
    if damage is not None:
        path = source / 'suite' / 'environment-attempt.json'
        path.write_text(json.dumps(damage(json.loads(path.read_text()))))
    if mode == 'debug':
        monkeypatch.setattr(EnvCacheService, '_build_manifest_artifacts', build)
        monkeypatch.setattr(EnvCacheService, 'prepare_bootstrap_generation', lambda *args: None)
    result = await harness.validate_repository(FixtureSnapshot(), image=NEW_IMAGE, output=tmp_path / 'resumed',
        chat=Chat(), profile=Profile(model='fixture', base_url='http://localhost:1', execute=True, unattended=True,
                                     resume_from=source, resume_mode=mode, max_execution_repairs=repairs))
    return result, repairs_built, saved


@pytest.mark.asyncio
async def test_a_debug_resume_with_repairs_adopts_the_scope_and_the_result_records_it(tmp_path, monkeypatch):
    result, repairs, saved = await _harness_resume(tmp_path, monkeypatch, mode='debug', repairs=1)
    [repair] = repairs
    assert repair.scope_phase == 'accepted' and repair.scope_contract is not None
    assert repair.scope_contract.digest() == saved['manifest'].scope_contract_digest
    adopted = result['scope_adopted_from']
    assert result['scope_adopted_unreviewed'] is True and adopted['scope_adopted_unreviewed'] is True
    assert adopted['source_run'] == 'source-run' and adopted['contract_digest'] == saved['manifest'].scope_contract_digest
    assert repair.scope_reused_from == adopted
    # No scope review anywhere in the run, and it is never gate evidence.
    assert result['independent_source_review_reached'] is False
    assert result['gate_eligible'] is False and result['mode'] == 'resume_debug' and result['status'] == 'resume_ready'
    recorded = json.loads((tmp_path / 'resumed' / 'result.json').read_text())
    assert recorded['scope_adopted_unreviewed'] is True and recorded['scope_adopted_from'] == adopted
    journal = json.loads((tmp_path / 'resumed' / 'environment-attempt.json').read_text())
    assert journal['scope_reused_from'] == adopted


@pytest.mark.asyncio
async def test_a_debug_resume_whose_source_scope_does_not_match_holds_before_executing(tmp_path, monkeypatch):
    def other_rules(journal):
        return {**journal, 'scope_rules': 1}

    result, repairs, _ = await _harness_resume(tmp_path, monkeypatch, mode='debug', repairs=1, damage=other_rules)
    assert not repairs and result['status'] == 'held' and result['reason_code'] == 'scope_adoption_mismatch'
    assert result['reason'].startswith('scope adoption refused: ') and result['gate_eligible'] is False
    assert 'scope_adopted_unreviewed' not in result and not (tmp_path / 'resumed' / 'attempt-000').exists()


@pytest.mark.asyncio
async def test_a_debug_resume_without_repairs_archives_nothing(tmp_path, monkeypatch):
    result, repairs, _ = await _harness_resume(tmp_path, monkeypatch, mode='debug', repairs=0)
    assert not repairs and 'scope_adopted_unreviewed' not in result and 'scope_adopted_from' not in result
    assert result['model_calls'] == 0


@pytest.mark.asyncio
async def test_a_reviewed_resume_still_reviews_the_scope_afresh(tmp_path, monkeypatch):
    result, _, _ = await _harness_resume(tmp_path, monkeypatch, mode='reviewed', repairs=1)
    assert result['independent_source_review_reached'] is True and result['independent_review_reached'] is True
    assert result['gate_eligible'] is True and result['mode'] == 'resume_reviewed'
    assert 'scope_adopted_unreviewed' not in result and 'scope_adopted_from' not in result
    journal = json.loads((tmp_path / 'resumed' / 'environment-attempt.json').read_text())
    assert not (journal['scope_reused_from'] or {}).get('scope_adopted_unreviewed')
