"""Gating resume: a saved accepted manifest is rebound to this run and accepted only through a fresh independent review.

The source run is a real fixture discovery (scope, probe, construction and review through the fixture chat); the
resumed run reviews its manifest again with new chats. Synthetic fixtures only; saved acceptance runs are never read.
"""
from __future__ import annotations

import json
import platform

import pytest
from coordinare_service_inference.environment.models import (
    CoverageAssessment,
    EnvironmentManifest,
    ExecutionCapabilities,
)

from coordinare.services import environment_resume_review as resume_review
from coordinare.services.env_cache import ContractTarget, ResumeReviewer, SavedContract
from coordinare.services.environment_acceptance import accepted_environment
from coordinare.services.environment_attempt import AttemptBudget, EnvironmentDiscoveryError
from coordinare.services.environment_repair import journal_for
from tests.unit.scope_chat_fixture import ScopeChatFixture
from tests.unit.test_353_bootstrap_pipeline import Proposal, Repository, publish, setup

NEW_IMAGE = 'trusted/resumed@sha256:' + 'b' * 64


def capabilities(image: str) -> ExecutionCapabilities:
    return ExecutionCapabilities(schema_version=1, image_ref=image,
        platform=platform.system().lower() + '/' + platform.machine().lower(), cache_mount_path='/devenv/suite',
        install_network='enabled', verify_network='disabled')


async def source_run(tmp_path, proposal=None):
    """A finished fixture run: its accepted manifest and assessment, execution source and journal."""
    (tmp_path / 'source').mkdir()
    service, cache, state, capability = setup(tmp_path / 'source')
    await publish(service, cache, state, capability, proposal or Proposal())
    manifest = accepted_environment(cache)
    assert manifest is not None
    return {'manifest': manifest, 'assessment': CoverageAssessment.model_validate(cache.environment_assessment),
            'execution_source': dict(cache.environment_execution_source), 'journal': json.loads(json.dumps(cache.environment_attempt))}


class RevisingProposal(Proposal):
    """An executable reviewer that asks for a revision with one finding."""

    async def __call__(self, messages):
        data = json.loads(await super().__call__(messages))
        if 'assessment' in data:
            data['assessment'].update(verdict='revise', findings=[{'category': 'coverage', 'sources': ['guide'],
                'issue': 'The payload check must run in a fresh consumer', 'affected_ids': []}])
        return json.dumps(data)


class Chat:
    """A fresh fixture chat that records every phase it is asked for."""

    def __init__(self, proposal: Proposal | None = None) -> None:
        self.proposal = proposal or Proposal()
        self.fixture = ScopeChatFixture(self.proposal, 'guide')
        self.phases: list[str] = []

    async def __call__(self, messages, *, response_schema, max_context_bytes=None, context_phase='discovery'):
        self.phases.append(context_phase)
        return await self.fixture(messages, response_schema=response_schema, max_context_bytes=max_context_bytes,
                                  context_phase=context_phase)

    @property
    def authored(self) -> bool:
        systems = [messages[0]['content'] for messages in self.fixture.scope_messages]
        return any('Author source-defined obligations' in system for system in systems) or 'discovery' in self.phases


async def resume(tmp_path, source, *, chat=None, manifest=None, review=resume_review.review_rebound_manifest,
                 archive=True, repairs=None):
    (tmp_path / 'resumed').mkdir()
    service, cache, state, _ = setup(tmp_path / 'resumed')
    if repairs is not None:
        from coordinare.config import EnvCacheConfig

        state['config'].env_cache = EnvCacheConfig(manifest_max_execution_repairs=repairs)
    service.bind_kubernetes_state(state)
    if archive:
        cache.environment_attempt_archive = [source['journal']]
    target = ContractTarget(symphony_name='suite', repo='suite', github_org='org', github_service=Repository(),
        cache_state=cache, cache_dir=cache.cache_dir, cache_mount_path='/devenv/suite',
        performer_mounts=(cache.cache_dir.parent,))
    saved = SavedContract(manifest=manifest or source['manifest'], assessment=source['assessment'],
                          source_execution=source['execution_source'])
    await service.review_saved_contract(target, saved, ResumeReviewer(review=review, llm_chat=chat or Chat()),
                                        capabilities=capabilities(NEW_IMAGE))
    return cache


@pytest.mark.asyncio
async def test_an_accepted_fresh_review_publishes_the_rebound_manifest_with_its_new_assessment(tmp_path):
    source = await source_run(tmp_path)
    chat = Chat()
    cache = await resume(tmp_path, source, chat=chat)
    accepted = accepted_environment(cache)
    saved = source['manifest']
    assert accepted is not None and accepted.capabilities_digest == capabilities(NEW_IMAGE).digest()
    assert accepted.capabilities_digest != saved.capabilities_digest
    # The model-owned records and the reviewed scope's definition are the saved ones; only the binding moved.
    kept = set(resume_review.REBOUND_FIELDS)
    assert accepted.model_dump(mode='json', exclude=kept) == saved.model_dump(mode='json', exclude=kept)
    assert accepted.scope_contract.definition == saved.scope_contract.definition
    # A fresh scope review reaching the fixture's identical judgment yields the identical, content-addressed contract.
    assert 'capabilities_digest' in resume_review.rebound_fields(saved, accepted)
    # The published assessment is this run's: a one-review ledger on the rebound manifest, never the saved one.
    review = CoverageAssessment.model_validate(cache.environment_assessment)
    assert review.manifest_digest == accepted.digest() != source['assessment'].manifest_digest
    assert [item.manifest_digest for item in review.finding_ledger.reviews] == [accepted.digest()]
    assert resume_review.assessment_digest(review) != resume_review.assessment_digest(source['assessment'])
    # Reviewed, never authored: one fresh scope review and one executable review.
    assert not chat.authored and chat.proposal.review_starts == 1
    assert any(phase.startswith('scope') for phase in chat.phases)
    journal = journal_for(cache)
    assert journal.status == 'executing' and journal.scope_reused_from is not None
    assert journal.coverage_revisions == 0 and journal.scope_revisions == 0
    # An admitted saved manifest spends no execution repair, though the default configuration allows them.
    assert journal.execution_repairs == 0 and journal.admission_repair is None and journal.max_execution_repairs > 0


@pytest.mark.asyncio
async def test_the_reviewer_starts_fresh_on_the_rebound_manifest_without_the_source_probes(tmp_path, monkeypatch):
    source = await source_run(tmp_path)
    assert source['journal']['probe_reports'], 'the source run observed its carrier'
    seen = []
    original = resume_review._review

    async def observed(attempt, build, manifest):
        budget = attempt.budget
        seen.append({'records': list(budget.finding_ledger.records), 'reviews': list(budget.finding_ledger.reviews),
                     'parts': budget.executable_parts, 'probes': list(budget.probe_reports),
                     'digest': manifest.digest(), 'capabilities': manifest.capabilities_digest,
                     'identity': attempt.identity['capabilities_digest']})
        return await original(attempt, build, manifest)

    monkeypatch.setattr(resume_review, '_review', observed)
    cache = await resume(tmp_path, source)
    assert len(seen) == 1
    fresh = seen[0]
    assert fresh['records'] == [] and fresh['reviews'] == [] and not fresh['parts'] and fresh['probes'] == []
    assert fresh['digest'] == accepted_environment(cache).digest() != source['manifest'].digest()
    assert fresh['capabilities'] == fresh['identity'] == capabilities(NEW_IMAGE).digest()


def over_the_ceiling(source) -> EnvironmentManifest:
    """The source run's manifest with its check over the 900 s ceiling, as nare-native-047 attempt-002 saved two."""
    data = source['manifest'].model_dump(mode='json')
    data['checks'][0]['timeout_seconds'] = 1800
    return EnvironmentManifest.model_validate(data)  # Saved manifests still load; admission refuses them.


@pytest.mark.asyncio
async def test_a_check_over_the_ceiling_holds_before_any_model_call_without_an_execution_repair(tmp_path):
    source = await source_run(tmp_path)
    slow = over_the_ceiling(source)

    async def no_model(*args, **kwargs):
        pytest.fail('admission must refuse before any model call')

    with pytest.raises(EnvironmentDiscoveryError) as held:
        await resume(tmp_path, source, chat=no_model, manifest=slow, repairs=0)
    assert held.value.code == 'resume_admission_refused'
    assert held.value.detail == 'check_timeout_ceiling: ' + slow.checks[0].id


class AuthorRecorder(Proposal):
    """Records what each author is given when it starts."""

    def __init__(self) -> None:
        super().__init__()
        self.author_contexts: list[dict] = []

    async def __call__(self, messages):
        context = json.loads(messages[1]['content'])
        if len(messages) == 2 and 'manifest' not in context:
            self.author_contexts.append(context)
        return await super().__call__(messages)


DOCKERD = {'id': 'docker-daemon', 'required': True, 'start': {'id': 'svc-docker-start', 'argv': ['dockerd']},
           'health': {'id': 'svc-docker-health', 'argv': ['docker', 'info']},
           'stop': {'id': 'svc-docker-stop', 'argv': ['pkill', 'dockerd']}}


class ClosureAuthor(AuthorRecorder):
    """An admission repair's delta author. It narrows each refused check under its own id (timeout 600 s) and, with
    ``overreach``, also does what nare-review-001's low-effort author did: rewrites the saved install into an apt-get
    the carrier cannot run, adds a dockerd service and moves activation. ``verdict`` is every reviewer's."""

    def __init__(self, *, overreach: bool = False, verdict: str = 'accept') -> None:
        super().__init__()
        self.overreach = overreach
        self.verdict = verdict
        self.delta_replies = 0
        self.full_repairs = 0
        self.review_contexts: list[dict] = []

    async def __call__(self, messages):
        context = json.loads(messages[1]['content'])
        if 'manifest' in context:
            if len(messages) == 2:
                self.review_contexts.append(context)
            data = json.loads(await super().__call__(messages))
            if 'assessment' in data and self.verdict == 'revise':
                # The first review opens a finding; each later one keeps it open. It names the check the repair
                # narrowed: a repair's review judges what the repair changed, and an objection naming no record is
                # set aside (maintainer ruling 2027-01-01).
                ledger = context.get('finding_ledger') or {}
                open_ids = [record['id'] for record in ledger.get('records') or []]
                data['assessment'].update(verdict='revise', findings=[] if open_ids else [{
                    'category': 'coverage', 'sources': ['guide'],
                    'issue': 'The narrowed payload check must still read the payload',
                    'affected_ids': context['repair_review']['reviewable_ids'][:1]}],
                    decisions=[{'finding_id': identifier, 'status': 'open', 'rationale': 'Still unproven.',
                                'sources': ['guide'], 'duplicate_of': None} for identifier in open_ids])
            return json.dumps(data)
        if 'previous_manifest' in context:
            self.full_repairs += 1
        probing = context.get('preflight_required') and not any('probe_result' in item['content'] for item in messages)
        if 'repair_delta' not in context or len(messages) == 2 or probing:
            return await super().__call__(messages)
        self.delta_replies += 1
        records = context['repair_delta']['closure_records']
        delta = {'checks': [{**record, 'timeout_seconds': 600} for identifier, record in records.items()
                            if 'argv' in record and identifier in context['repair_delta']['roots']]}
        if self.overreach:
            delta['install'] = [{'id': 'write-payload', 'argv': ['apt-get', 'install', '-y', 'payload']},
                                {'id': 'install-gh', 'argv': ['apt-get', 'install', '-y', 'gh']}]
            delta['services'] = [DOCKERD]
            delta['activation'] = {'path': ['{cache}/bin'], 'env': {'DOCKER_HOST': 'unix:///tmp/docker.sock'}}
        revision = json.loads(messages[-1]['content']).get('delta_revision') if len(messages) > 3 else None
        responses = [{'finding_id': record['id'], 'rationale': 'The narrowed check still reads the payload.',
                      'sources': ['guide'], 'affected_ids': []}
                     for record in (revision or {}).get('finding_ledger', {}).get('records', [])]
        return json.dumps({'manifest_delta': delta, 'finding_responses': responses})


def refusal_history(source, slow):
    """In the source run the refused check ran and failed, so there it was fixed (and retirable). That history is the
    source run's alone: nothing executed in this run, so it never freezes the check here."""
    from coordinare.services.environment_obligations import executed_manifests as executed
    from coordinare.services.environment_obligations import fixed_command_ids, retirable_check_ids

    [offending] = [check.id for check in slow.checks]
    digest = slow.digest()
    source['journal']['rejected'] = [{'manifest': slow.model_dump(mode='json'), 'manifest_digest': digest,
        'report': {'manifest_digest': digest, 'results': [
            {'id': slow.install[0].id, 'status': 'pass', 'required': True, 'exit_code': 0, 'duration_seconds': 1,
             'manifest_digest': digest},
            {'id': offending, 'status': 'fail', 'required': True, 'exit_code': 1, 'duration_seconds': 1700,
             'manifest_digest': digest}]}}]
    history = source['journal']['rejected']
    assert offending in fixed_command_ids(executed(history, source_commit=slow.source_commit))
    assert offending in retirable_check_ids(history, source_commit=slow.source_commit)
    return offending


@pytest.mark.asyncio
async def test_an_admission_refusal_with_a_repair_left_starts_a_closure_limited_repair(tmp_path, monkeypatch):
    """Maintainer ruling 2026-11-29: the refusal reaches a delta author as daemon feedback with the refused records as
    its closure; one execution repair is spent and nothing is recorded as executed."""
    from coordinare.services.environment_discovery import ADMISSION_REPAIR_INSTRUCTION
    from tests.unit.test_353_bootstrap_pipeline import probe_transport

    monkeypatch.setattr('coordinare.services.environment_probe_service.execute_environment_probe', probe_transport)
    source = await source_run(tmp_path)
    slow = over_the_ceiling(source)
    offending = refusal_history(source, slow)
    proposal = ClosureAuthor()
    chat = Chat(proposal)
    cache = await resume(tmp_path, source, chat=chat, manifest=slow, repairs=1)

    accepted = accepted_environment(cache)
    assert accepted is not None and accepted.digest() != slow.digest()
    # The refused check was narrowed under its id, within the ceiling: it was never frozen as executed.
    [check] = [item for item in accepted.checks if item.id == offending]
    assert check.required and check.timeout_seconds == 600 < slow.checks[0].timeout_seconds
    assert check.argv == slow.checks[0].argv
    # Every other record is the saved manifest's.
    for name in ('install', 'services', 'activation', 'requirements'):
        assert getattr(accepted, name) == getattr(slow, name), name
    assert accepted.criterion_checks == slow.criterion_checks
    assert accepted.scope_contract.definition == slow.scope_contract.definition
    review = CoverageAssessment.model_validate(cache.environment_assessment)
    assert review.verdict == 'accept' and review.manifest_digest == accepted.digest()
    assert [item.manifest_digest for item in review.finding_ledger.reviews] == [accepted.digest()]
    # Authored as one delta, never a full repair, after a fresh scope review, then reviewed freshly.
    assert proposal.delta_replies == 1 and proposal.full_repairs == 0 and proposal.review_starts == 1
    assert any(phase.startswith('scope') for phase in chat.phases)
    [context] = [item for item in proposal.author_contexts if 'repair_delta' in item]
    assert 'previous_manifest' not in context and context['repair_instruction'] == ADMISSION_REPAIR_INSTRUCTION
    brief = context['repair_delta']
    assert brief['roots'] == {offending: 'admission'} and brief['consequences'] == []
    assert sorted(brief['closure_records']) == sorted([offending, *(item.id for item in slow.requirements)])
    assert brief['closure_records'][offending]['timeout_seconds'] == 1800
    assert offending in brief['editable_ids'] and slow.install[0].id not in brief['editable_ids']
    refusal = context['admission_refusal']
    assert refusal['refused_manifest_digest'] == slow.digest() and refusal['stage'] == 'current_admission'
    [error] = refusal['errors']
    assert error['code'] == 'check_timeout_ceiling' and error['command_id'] == offending and error['guidance']
    # No execution evidence: nothing executed in this run, so nothing is fixed, retirable or failed.
    for key in ('untrusted_execution_feedback', 'untrusted_attempt_history', 'fixed_ids', 'retirable_check_ids',
                'install_failures_only'):
        assert key not in context
    assert 'fixed_ids' not in brief
    journal = journal_for(cache)
    assert journal.rejected == [] and journal.generation == 0 and journal.status == 'executing'
    assert journal.execution_repairs == 1 == journal.max_execution_repairs
    assert journal.admission_repair['codes'] == ['check_timeout_ceiling']
    assert journal.admission_repair['check_ids'] == [offending]
    assert journal.admission_repair['refused_manifest_digest'] == slow.digest()
    assert journal.scope_reused_from is not None and journal.scope_revisions == 0
    # The admission closure is never persisted as an execution triage, and nothing fell back.
    assert journal.repair_triage is None and not journal.delta_fallback


@pytest.mark.asyncio
async def test_replay_nare_review_001_an_overreaching_author_changes_only_the_refused_check(tmp_path, monkeypatch):
    """nare-review-001's author rewrote the saved installs into apt-get, added a dockerd service and moved activation
    while answering the refusal. The daemon puts each back or drops it, review is told which, and only the refused
    check changes."""
    from tests.unit.test_353_bootstrap_pipeline import probe_transport

    monkeypatch.setattr('coordinare.services.environment_probe_service.execute_environment_probe', probe_transport)
    source = await source_run(tmp_path)
    slow = over_the_ceiling(source)
    [offending] = [check.id for check in slow.checks]
    proposal = ClosureAuthor(overreach=True)
    cache = await resume(tmp_path, source, chat=Chat(proposal), manifest=slow, repairs=1)

    accepted = accepted_environment(cache)
    assert accepted is not None
    before = {item.id: item for item in slow.checks}
    assert [item.id for item in accepted.checks if item != before[item.id]] == [offending]
    assert accepted.install == slow.install and accepted.services == slow.services == []
    assert accepted.activation == slow.activation and accepted.requirements == slow.requirements
    [review] = proposal.review_contexts
    assert review['daemon_restored_records'] == sorted({'write-payload', 'install-gh', 'docker-daemon', 'activation'})
    assert proposal.delta_replies == 1 and proposal.full_repairs == 0


@pytest.mark.asyncio
async def test_a_rejected_closure_limited_repair_holds_without_the_full_repair(tmp_path, monkeypatch):
    """A reviewed resume never falls back to the full repair: once its delta revision rounds are spent a rejected
    closure-limited repair holds. The open finding names a closure record, so the delta is revised while a coverage
    revision is left (Dettmore resume-056j), here the attempt's two."""
    from tests.unit.test_353_bootstrap_pipeline import probe_transport

    monkeypatch.setattr('coordinare.services.environment_probe_service.execute_environment_probe', probe_transport)
    source = await source_run(tmp_path)
    slow = over_the_ceiling(source)
    proposal = ClosureAuthor(verdict='revise')
    with pytest.raises(EnvironmentDiscoveryError) as held:
        await resume(tmp_path, source, chat=Chat(proposal), manifest=slow, repairs=1)
    assert held.value.code == 'resume_review_held'
    assert held.value.detail.startswith(
        'admission repair: repair_delta_rejected; coverage revisions exhausted; delta revisions 2/3; coverage revisions 2/2')
    # The delta and its two revisions, each reviewed; never a full repair.
    assert proposal.delta_replies == 3 and proposal.review_starts == 3 and proposal.full_repairs == 0


@pytest.mark.asyncio
async def test_a_refusal_naming_no_record_holds_without_spending_a_repair(tmp_path, monkeypatch):
    """With nothing a closure-limited repair could change, the refusal holds as before and no repair is spent."""
    source = await source_run(tmp_path)
    slow = over_the_ceiling(source)
    original = resume_review.admission_repair_record

    def unnamed(saved, refusal):
        return {**original(saved, refusal), 'record_ids': [], 'check_ids': []}

    monkeypatch.setattr(resume_review, 'admission_repair_record', unnamed)
    budget = AttemptBudget(max_execution_repairs=1)
    with pytest.raises(EnvironmentDiscoveryError) as held:
        await resume_review._admit_or_begin_repair(slow, capabilities=capabilities(NEW_IMAGE), budget=budget)
    assert held.value.code == 'resume_admission_refused'
    assert budget.execution_repairs == 0 and budget.admission_repair is None


@pytest.mark.asyncio
async def test_an_admission_repair_is_charged_once_and_restored_from_the_journal(tmp_path, monkeypatch):
    """A provider resume re-enters the reviewed resume with the journal's budget: it neither admits nor charges again."""
    import time

    from coordinare.services.environment_repair import _budget
    from tests.unit.test_353_bootstrap_pipeline import probe_transport

    monkeypatch.setattr('coordinare.services.environment_probe_service.execute_environment_probe', probe_transport)
    source = await source_run(tmp_path)
    slow = over_the_ceiling(source)
    budget = AttemptBudget(max_execution_repairs=1)
    flushed = []

    async def checkpoint():
        flushed.append(budget.execution_repairs)

    budget.checkpoint = checkpoint
    capability = capabilities(NEW_IMAGE)
    await resume_review._admit_or_begin_repair(slow, capabilities=capability, budget=budget)
    record = budget.admission_repair
    assert budget.execution_repairs == 1 and flushed == [1]
    assert record['codes'] == ['check_timeout_ceiling'] and record['check_ids'] == [slow.checks[0].id]
    await resume_review._admit_or_begin_repair(slow, capabilities=capability, budget=budget)
    assert budget.execution_repairs == 1 and flushed == [1] and budget.admission_repair is record
    with pytest.raises(EnvironmentDiscoveryError) as other:
        await resume_review._admit_or_begin_repair(source['manifest'], capabilities=capability, budget=budget)
    assert other.value.code == 'resume_source_mismatch'
    # Spent: with no repair left the next refusal holds as before.
    spent = AttemptBudget(max_execution_repairs=1)
    spent.execution_repairs = 1
    with pytest.raises(EnvironmentDiscoveryError) as held:
        await resume_review._admit_or_begin_repair(slow, capabilities=capability, budget=spent)
    assert held.value.code == 'resume_admission_refused' and spent.admission_repair is None
    # The record survives the journal, as a provider resume reads it back.
    cache = await resume(tmp_path, source, manifest=slow, repairs=1, chat=Chat(ClosureAuthor()))
    journal = journal_for(cache)
    assert _budget(journal, time.time()).admission_repair == journal.admission_repair is not None


def test_an_admission_refusal_reaches_only_the_check_groups_owning_its_ids():
    from types import SimpleNamespace

    from coordinare.services.environment_shard_construction import (
        EXECUTION_FEEDBACK_KEYS,
        admission_feedback_by_group,
    )

    feedback = {'refused_manifest_digest': 'd' * 64, 'stage': 'current_admission',
                'errors': [{'code': 'check_timeout_ceiling', 'location': [], 'command_id': 'c00-bench',
                            'command_ids': ['c00-bench', 'c01-build', 'check-global'], 'guidance': 'narrow'}]}
    groups = [SimpleNamespace(prefix=prefix) for prefix in ('c00-', 'c01-', 'c02-')]
    routed = admission_feedback_by_group(feedback, groups)
    assert set(routed) == {'c00-', 'c01-'}
    assert routed['c01-']['admission_refusal']['errors'][0]['command_ids'] == ['c01-build']
    assert routed['c01-']['admission_refusal']['errors'][0]['command_id'] == 'c01-build'
    assert routed['c00-']['admission_refusal']['refused_manifest_digest'] == 'd' * 64
    # Kept for every review round of the repair, as an execution's failures are.
    assert 'admission_refusal' in EXECUTION_FEEDBACK_KEYS


@pytest.mark.asyncio
async def test_a_non_accepting_fresh_review_holds_without_a_revision(tmp_path):
    source = await source_run(tmp_path)
    chat = Chat(RevisingProposal())
    with pytest.raises(EnvironmentDiscoveryError) as held:
        await resume(tmp_path, source, chat=chat)
    assert held.value.code == 'resume_review_held'
    assert held.value.detail == 'executable review: revise; open F0001'
    assert not chat.authored and chat.proposal.review_starts == 1


@pytest.mark.asyncio
async def test_without_the_source_scope_the_resume_holds_before_any_model_call(tmp_path):
    source = await source_run(tmp_path)

    async def no_model(*args, **kwargs):
        pytest.fail('no scope may be authored for a gating resume')

    with pytest.raises(EnvironmentDiscoveryError) as held:
        await resume(tmp_path, source, chat=no_model, archive=False)
    assert held.value.code == 'resume_scope_unavailable'


@pytest.mark.asyncio
async def test_a_target_of_another_kind_is_refused(tmp_path):
    from tests.unit.test_376_resume import runtime_capabilities

    source = await source_run(tmp_path)
    budget = AttemptBudget()
    with pytest.raises(EnvironmentDiscoveryError) as refused:
        resume_review.admit_rebound(source['manifest'], scope=source['manifest'].scope_contract,
                                    capabilities=runtime_capabilities(NEW_IMAGE), budget=budget)
    assert refused.value.code == 'resume_rebind_refused'


def test_a_review_asking_for_a_revision_holds_and_the_limits_are_restored():
    budget = AttemptBudget(max_scope_revisions=8, max_coverage_revisions=8)
    with pytest.raises(EnvironmentDiscoveryError) as held, resume_review._no_revisions(budget):
        budget.reserve_repair('scope')
    assert held.value.code == 'resume_review_held' and held.value.detail == 'scope review: revise'
    with pytest.raises(EnvironmentDiscoveryError) as limited, resume_review._no_revisions(budget):
        budget.reserve_repair('coverage')
    assert limited.value.code == 'attempt_coverage_limit'
    assert (budget.max_scope_revisions, budget.max_coverage_revisions) == (8, 8)
    assert (budget.scope_revisions, budget.coverage_revisions) == (0, 0)


@pytest.mark.asyncio
async def test_a_reviewed_resume_reviews_every_scope_part_afresh_while_scope_reuse_carries_them():
    """Maintainer ruling 2026-11-28: all of a reviewed resume's scope gate evidence comes from the resumed run."""
    from types import SimpleNamespace

    from coordinare_service_inference.environment.scope import ScopeDefinition

    from coordinare.services.environment_scope_reuse import REUSED_REVIEWER_INPUTS, reusable_scope
    from tests.unit.test_353_scope_reuse import accepted_journal, fresh_budget
    from tests.unit.test_353_shard_scope import COMMIT, SOURCES, Router, run

    fresh = Router()
    await run(fresh, budget=fresh_budget())
    fresh_reviews = [role for role, _messages in fresh.conversations].count('review')
    assert fresh_reviews >= 2, 'the fixture scope is sharded'
    seed = reusable_scope([await accepted_journal()], COMMIT)
    assert seed['shards'][REUSED_REVIEWER_INPUTS] and seed['shards']['reviewed_criteria']

    # --reuse-scope-from (and an operator restart): unchanged parts keep their earlier review; only the merge runs.
    reused, budget = Router(), fresh_budget()
    budget.scope_reuse = seed
    await run(reused, budget=budget)
    roles = [role for role, _messages in reused.conversations]
    assert roles.count('review') == 0 and roles.count('merge') == 1

    # A reviewed resume: the same seed, adopted by the gating path, reviews every part and the merge afresh.
    resumed, budget = Router(), fresh_budget()
    budget.scope_reuse = seed
    definition = ScopeDefinition.model_validate(seed['definition'])
    saved = SimpleNamespace(scope_contract=SimpleNamespace(definition=definition))
    assert resume_review._require_reused_scope(budget, saved, commit=COMMIT, paths=list(SOURCES)) == definition.digest()
    assert not set(budget.scope_shards or {}) & {REUSED_REVIEWER_INPUTS, 'reviewed_criteria'}
    contract = await run(resumed, budget=budget)
    roles = [role for role, _messages in resumed.conversations]
    assert 'author' not in roles and 'triage' not in roles
    assert roles.count('review') == fresh_reviews and roles.count('merge') == 1
    assert contract.definition == definition and budget.scope_reused_from == seed['from']
    assert seed['shards'][REUSED_REVIEWER_INPUTS], 'the source seed itself is left as it was'
