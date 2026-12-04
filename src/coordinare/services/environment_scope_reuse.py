"""Reuse of an independently accepted source scope by a later attempt on the same commit.

A new attempt (after an operator restart) may start from the scope contract an earlier attempt had accepted,
instead of authoring it again. The reused definition is never accepted as it stands: the new attempt begins
at a fresh independent review of it (throughput amendment, section 5).

That review re-reads only what changed. Dettmore e2e-71 reused e2e-39's contract on the same commit, inventory and
shard plan, with all 594 reviewer input digests identical, and still ran 41 shard reviews and 25 merge reviews
(3 h 17 min) because reuse dropped the earlier reviewer's reads. The earlier reads now travel with the seed, so a
shard is reviewed again only when its criteria or one of its inputs changed, exactly as within one attempt. The
merge review still runs on every reuse, so each attempt keeps one fresh independent acceptance.

A relaunch may also seed from a crashed run's authored, unreviewed scope (maintainer ruling, issue 376): one run died
during shard review after 1.84 h of authoring and had to author again. The seed keeps only what authoring produced:
the definition, the reads it rests on, the shard plan, both listing triages, the declared-operation inventory and the
authored shard ids. Nothing after authoring travels (no verdict, reviewer reads, reviewed-criteria record, finding
ledger or saved agent session), so the new attempt reviews it from round 1 exactly as a freshly authored scope, and
an authored seed that no longer matches its source refuses instead of quietly authoring again.
"""
from __future__ import annotations

import hashlib
import json
from typing import TYPE_CHECKING, Any, NoReturn

from coordinare_service_inference.environment.scope import ScopeContract, ScopeDefinition
from pydantic import ValidationError

from coordinare.services.environment_attempt import EnvironmentDiscoveryError

if TYPE_CHECKING:
    from collections.abc import Mapping, Sequence
    from pathlib import Path

    from coordinare.services.environment_attempt import AttemptBudget

SCOPE_AUTHOR_PROTOCOL = 4
SCOPE_POLICY_VERSION = '353-scope-v1'
# The scope rules a journal's scope was authored and accepted under. Rules 2 (2026-11-09) limit test and build
# operations to sampled configuration proof, so a scope accepted under rules 1 is not offered for reuse. Rules 3
# (2026-12-02, issue 376 entry-point scope) scope a repository with entry points to its declared operations.
SCOPE_RULES = 3
# The earlier acceptance's reader digests, kept with the shard progress; each stands only for the digest it read.
REUSED_REVIEWER_INPUTS = 'reused_reviewer_inputs'

# An archived entry an operator prepared from a crashed run's authored scope (--reuse-authored-scope-from).
AUTHORED_SEED = 'authored_scope_seed'
AUTHORED_MODE = 'authored'
# What an authored seed keeps of the shard progress: authoring's own records, never review progress.
AUTHORING_STATE = ('plan_digest', 'triage', 'operations', 'authored')
# A definition exists only once authoring finished: the sharded path sets it after consolidation.
AUTHORED_PHASES = frozenset({'review', 'investigation', 'revision', 'accepted'})


def _refuse_seed(message: str, code: str) -> NoReturn:
    raise EnvironmentDiscoveryError('authored scope refused: ' + message, code=code, detail=message)


def inventory_digest(paths: Sequence[str]) -> str:
    """The digest a source inspection computes for its inventory."""
    return hashlib.sha256(json.dumps(sorted(paths), ensure_ascii=False, separators=(',', ':')).encode()).hexdigest()


def reusable_scope(archive: Sequence[Any], commit: str) -> dict[str, Any] | None:
    """The newest archived attempt's accepted scope for this commit, as a seed for a fresh review."""
    for data in reversed(archive):
        # Protocol 4 journals that predate the recorded policy version were all written under 353-scope-v1.
        if (not isinstance(data, dict) or data.get('source_commit') != commit
                or data.get('scope_author_protocol') != SCOPE_AUTHOR_PROTOCOL
                or data.get('scope_policy_version', SCOPE_POLICY_VERSION) != SCOPE_POLICY_VERSION
                or data.get('scope_rules', 1) != SCOPE_RULES):
            continue
        try:
            contract = ScopeContract.model_validate(data.get('scope_contract'))
        except ValidationError:
            continue
        record = contract.source_assessment
        if (record is None or record.assessment.verdict != 'accept' or record.scope_digest != contract.definition.digest()
                or contract.definition.source_commit != commit):
            continue
        shards = {**(data.get('scope_shards') or {}), REUSED_REVIEWER_INPUTS: dict(record.reviewer_inputs)}
        inputs = data.get('scope_inputs')
        return {'definition': contract.definition.model_dump(mode='json'),
                'inputs': dict(inputs) if isinstance(inputs, dict) else {},
                'shards': shards or None,
                'from': {'contract_digest': contract.digest(), 'started_at': data.get('started_at')}}
    return None


# What a seed carries of an earlier acceptance's review: its readers' digests and the criteria each shard reviewed.
EARLIER_REVIEW_STATE = frozenset({REUSED_REVIEWER_INPUTS, 'reviewed_criteria'})


def without_reused_reviews(seed: dict[str, Any]) -> dict[str, Any]:
    """A seed whose review must stand on the new attempt alone (a gating resume, issue 376): its definition, inputs
    and authoring progress, with no earlier review state, so every shard and the merge review are reviewed afresh."""
    shards = {key: value for key, value in (seed.get('shards') or {}).items() if key not in EARLIER_REVIEW_STATE}
    return {**seed, 'shards': shards or None}


def adopt_reused_scope(budget: AttemptBudget, *, commit: str, paths: Sequence[str]) -> bool:
    """Start a fresh attempt at independent review of a reused definition when its source is unchanged.

    An accepted seed that no longer matches is dropped and the scope is authored; an authored seed refuses instead.
    """
    seed, budget.scope_reuse = budget.scope_reuse, None
    if seed is None or budget.scope_definition is not None or budget.scope_phase != 'initial':
        return False
    try:
        definition = ScopeDefinition.model_validate(seed['definition'])
    except (KeyError, TypeError, ValidationError):
        if isinstance(seed, dict) and seed.get(AUTHORED_MODE):
            _refuse_seed('the authored definition is invalid', 'authored_scope_incomplete')
        return False
    if definition.source_commit != commit or definition.inventory_digest != inventory_digest(paths):
        if seed.get(AUTHORED_MODE):
            _refuse_seed('the source inventory differs from the one the scope was authored on', 'authored_scope_mismatch')
        return False
    budget.scope_definition = definition
    budget.scope_inputs = {**dict(seed.get('inputs') or {}), **budget.scope_inputs}
    budget.scope_shards = seed.get('shards')
    budget.scope_phase = 'review'
    budget.scope_reused_from = dict(seed.get('from') or {})
    return True



def authored_scope(journal: Any, commit: str, *, provenance: Mapping[str, Any]) -> dict[str, Any]:
    """A crashed run's authored scope as a seed for a full fresh review; refuses one that is unfinished or stale."""
    if not isinstance(journal, dict):
        _refuse_seed('the journal is not an attempt record', 'authored_scope_incomplete')
    if journal.get('source_commit') != commit:
        _refuse_seed('the source commit differs', 'authored_scope_mismatch')
    if (journal.get('scope_author_protocol') != SCOPE_AUTHOR_PROTOCOL
            or journal.get('scope_policy_version', SCOPE_POLICY_VERSION) != SCOPE_POLICY_VERSION
            or journal.get('scope_rules', 1) != SCOPE_RULES):
        _refuse_seed('the scope was authored under another protocol, policy or rules', 'authored_scope_mismatch')
    phase = journal.get('scope_phase')
    if phase not in AUTHORED_PHASES or journal.get('scope_definition') is None:
        _refuse_seed(f'authoring did not finish (scope phase {phase})', 'authored_scope_incomplete')
    try:
        definition = ScopeDefinition.model_validate(journal['scope_definition'])
    except ValidationError:
        _refuse_seed('the authored definition is invalid', 'authored_scope_incomplete')
    saved = journal.get('scope_shards') or {}
    if not isinstance(saved, dict) or (saved.get('plan_digest') is not None and not saved.get('authored')):
        _refuse_seed('shard authoring did not finish', 'authored_scope_incomplete')
    inputs = journal.get('scope_inputs')
    if (definition.source_commit != commit or not isinstance(inputs, dict)
            or any(inputs.get(path) != digest for path, digest in definition.inputs.items())):
        _refuse_seed('the authored definition differs from its source or reads', 'authored_scope_mismatch')
    reviews = (journal.get('scope_findings') or {}).get('reviews') or []
    if journal.get('scope_revisions', 0) or any(not isinstance(review, dict)
                                               or review.get('manifest_digest') != definition.digest() for review in reviews):
        _refuse_seed('the definition was revised after review; it is no longer the authored one', 'authored_scope_revised')
    shards = {key: saved[key] for key in AUTHORING_STATE if key in saved}
    if saved.get('plan_digest') is None:
        stages = ['authoring']
    else:
        stages = [*(['triage'] if saved.get('triage') else []),
                  *(['operation_inventory'] if saved.get('operations') or definition.operations else []),
                  'shard_authoring', 'consolidation']
    source = {'mode': AUTHORED_MODE, **provenance, 'started_at': journal.get('started_at'),
              'generation': journal.get('generation'), 'source_scope_phase': phase,
              'definition_digest': definition.digest(), 'inventory_digest': definition.inventory_digest,
              'authoring_stages': stages, 'review_reused': False,
              'source_seeded_from': journal.get('scope_reused_from')}
    return {'definition': definition.model_dump(mode='json'), 'inputs': dict(definition.inputs),
            'shards': json.loads(json.dumps(shards)) or None, AUTHORED_MODE: True, 'from': source}


def load_authored_scope(run_dir: Path, repository: str, commit: str) -> dict[str, Any]:
    """The authored seed from an earlier run directory's journal, with the journal's file digest as provenance."""
    path = run_dir / repository / 'environment-attempt.json'
    try:
        raw = path.read_bytes()
        journal = json.loads(raw)
    except (OSError, ValueError):
        _refuse_seed('the earlier run has no readable environment-attempt.json', 'authored_scope_unavailable')
    return authored_scope(journal, commit, provenance={
        'source_run': run_dir.name, 'source_dir': str(run_dir), 'journal_digest': hashlib.sha256(raw).hexdigest()})


def scope_seed(archive: Sequence[Any], commit: str) -> dict[str, Any] | None:
    """An operator's authored seed for this commit when one was archived; otherwise the newest accepted scope."""
    for data in reversed(archive):
        seed = data.get(AUTHORED_SEED) if isinstance(data, dict) else None
        if isinstance(seed, dict) and (seed.get('definition') or {}).get('source_commit') == commit:
            return dict(json.loads(json.dumps(seed)))
    return reusable_scope(archive, commit)


def require_authored_plan(budget: AttemptBudget, plan_digest: str | None) -> None:
    """An authored seed is reviewed only on the shard plan it was authored under, so its review targets are the ones
    a fresh authoring would have produced; an accepted seed keeps its own rule (shard progress dropped)."""
    if (budget.scope_reused_from or {}).get('mode') != AUTHORED_MODE:
        return
    if (budget.scope_shards or {}).get('plan_digest') != plan_digest:
        _refuse_seed('the shard plan differs from the one the scope was authored under', 'authored_scope_mismatch')
