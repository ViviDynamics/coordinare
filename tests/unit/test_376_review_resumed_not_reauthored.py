"""Dettmore resume-056i: a review that failed on its provider cost the attempt its finished candidate, twice.

A repair's revised delta was under review when the reviewer's provider refused every request. The first resume took
the full repair in place of the finished revision, the second took that full repair's candidate as the base of
another one, and both resumes were spent on authoring before any review finished.

A candidate is now saved when its review starts. A resume that finds one reviews it without an author call. A verdict
other than an acceptance is settled as usual, and the repair then starts again from the reviewed candidate.
"""
from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace
from typing import Any

import pytest

from coordinare.services.environment_attempt import AttemptBudget, EnvironmentDiscoveryError
from coordinare.services.environment_discovery import DiscoveryLimits, _delta_repair
from coordinare.services.environment_review_resume import (
    KIND,
    NAME,
    Awaiting,
    adopt_awaited,
    authored_facts,
    awaited_review,
    forget_awaited,
    save_awaited,
)
from tests.unit.test_353_delta_repair import delta_run
from tests.unit.test_353_discovery_repair import COMMIT, assessment, candidate, finding_responses

FAIL = "provider fails"


def _chat(reviews: list[str], kinds: list[str], briefs: list[dict[str, Any]] | None = None) -> Any:
    """Reviewers answer the verdicts in order (FAIL is a provider failure); authors are told apart by their brief."""
    async def chat(messages: list[dict[str, str]]) -> str:
        context = json.loads(messages[1]["content"])
        if "manifest" in context:
            kinds.append("review")
            verdict = reviews.pop(0)
            if verdict == FAIL:
                message = "model request failed"
                raise EnvironmentDiscoveryError(message, code="provider_request_failed")
            # A reviewer decides the finding an earlier review opened, and opens one otherwise.
            return json.dumps(assessment(candidate(), verdict, retained=bool(context["finding_ledger"]["records"])))
        last = json.loads(messages[-1]["content"])
        if "repair_delta" in context:
            kinds.append("delta")
            mapping = {criterion["id"]: ["version"] for criterion in context["scope_contract"]["definition"]["criteria"]}
            return json.dumps({"manifest_delta": {"criterion_checks": mapping, "checks": [
                {"id": "version", "argv": ["zog", "--version"], "required": True, "timeout_seconds": 600}]},
                "finding_responses": finding_responses() if "delta_revision" in last else []})
        kinds.append("full")
        if briefs is not None:
            briefs.append(context)
        return json.dumps({"manifest": candidate(), "finding_responses": finding_responses()})
    return chat


async def _held(chat: Any, budget: AttemptBudget) -> None:
    with pytest.raises(EnvironmentDiscoveryError) as held:
        await delta_run(chat, budget=budget)
    assert held.value.code == "provider_request_failed"


def _restart(budget: AttemptBudget) -> None:
    """What a resume keeps: the journal's copy of the parts, and the resumable error cleared as begin_attempt clears
    it. What only the authoring knew is gone."""
    budget.executable_parts = json.loads(json.dumps(budget.executable_parts))
    budget.error_code = None
    budget.restored_commands, budget.retired_in_place, budget.trial_observations = set(), {}, []


@pytest.mark.asyncio
async def test_a_revised_delta_whose_review_failed_is_reviewed_again_and_not_authored_again() -> None:
    kinds: list[str] = []
    reviews = ["revise", FAIL, "accept"]
    budget = AttemptBudget()
    await _held(_chat(reviews, kinds), budget)
    assert kinds == ["delta", "review", "delta", "review"] and budget.delta_revisions == 1
    revised = budget.coverage_manifest
    assert revised is not None and awaited_review(budget)["manifest_digest"] == revised.digest()

    _restart(budget)
    manifest, _assessment = await delta_run(_chat(reviews, kinds), budget=budget)

    assert kinds == ["delta", "review", "delta", "review", "review"]
    assert manifest.digest() == revised.digest()
    assert budget.repair_delta is True and budget.delta_fallback is False
    assert awaited_review(budget) is None


@pytest.mark.asyncio
async def test_a_resumed_delta_review_that_rejects_falls_back_to_the_full_repair() -> None:
    kinds: list[str] = []
    reviews = ["revise", FAIL, "revise", "accept"]
    budget = AttemptBudget()
    await _held(_chat(reviews, kinds), budget)

    _restart(budget)
    await delta_run(_chat(reviews, kinds), budget=budget)

    assert kinds == ["delta", "review", "delta", "review", "review", "full", "review"]
    assert budget.delta_fallback is True and budget.delta_fallback_code == "repair_delta_rejected"
    assert awaited_review(budget) is None


@pytest.mark.asyncio
async def test_a_full_repair_whose_review_failed_is_reviewed_again_and_not_authored_again() -> None:
    kinds: list[str] = []
    reviews = ["revise", "revise", FAIL, "accept"]
    budget = AttemptBudget()
    await _held(_chat(reviews, kinds), budget)
    assert kinds == ["delta", "review", "delta", "review", "full", "review"] and budget.delta_fallback is True
    repaired = budget.coverage_manifest
    saved = awaited_review(budget)
    assert repaired is not None and saved["delta"] is False and saved["manifest_digest"] == repaired.digest()
    # The full repair started from the rejected delta, which is neither the failed manifest nor the candidate.
    assert saved["base"] is not None and saved["base_digest"] != repaired.digest()

    _restart(budget)
    manifest, _assessment = await delta_run(_chat(reviews, kinds), budget=budget)

    assert kinds == ["delta", "review", "delta", "review", "full", "review", "review"]
    assert manifest.digest() == repaired.digest() and awaited_review(budget) is None


@pytest.mark.asyncio
async def test_a_resumed_full_review_that_rejects_starts_the_repair_again_from_the_reviewed_candidate() -> None:
    kinds: list[str] = []
    briefs: list[dict[str, Any]] = []
    reviews = ["revise", "revise", FAIL, "revise", "accept"]
    budget = AttemptBudget()
    await _held(_chat(reviews, kinds, briefs), budget)
    repaired = budget.coverage_manifest
    assert repaired is not None and len(briefs) == 1
    revisions = budget.coverage_revisions

    _restart(budget)
    manifest, _assessment = await delta_run(_chat(reviews, kinds, briefs), budget=budget)

    assert kinds == ["delta", "review", "delta", "review", "full", "review", "review", "full", "review"]
    # The rejected review is settled once (its revision charged), and the next author starts from what it reviewed.
    assert budget.coverage_revisions == revisions + 1
    assert [check["id"] for check in briefs[0]["previous_manifest"]["checks"]] == ["version", "other"]
    assert briefs[1]["previous_manifest"]["checks"] == repaired.model_dump(mode="json")["checks"]
    assert manifest.source_commit == repaired.source_commit and awaited_review(budget) is None


@pytest.mark.asyncio
async def test_a_saved_candidate_that_is_not_the_one_awaiting_review_is_authored_again() -> None:
    kinds: list[str] = []
    reviews = ["revise", "revise", FAIL, "accept"]
    budget = AttemptBudget()
    await _held(_chat(reviews, kinds), budget)

    _restart(budget)
    budget.executable_parts[KIND][NAME]["candidate"]["checks"][0]["timeout_seconds"] = 7
    await delta_run(_chat(reviews, kinds), budget=budget)

    assert kinds == ["delta", "review", "delta", "review", "full", "review", "full", "review"]
    assert awaited_review(budget) is None


@pytest.mark.asyncio
async def test_a_first_delta_is_left_to_its_saved_parts() -> None:
    kinds: list[str] = []
    reviews = [FAIL, "accept"]
    budget = AttemptBudget()
    await _held(_chat(reviews, kinds), budget)
    assert awaited_review(budget) is None

    _restart(budget)
    await delta_run(_chat(reviews, kinds), budget=budget)
    assert kinds == ["delta", "review", "review"]


def _manifest(digest: str) -> Any:
    return SimpleNamespace(digest=lambda: digest, model_dump=lambda **_kw: {"digest": digest}, source_commit=COMMIT)


def _saved(budget: AttemptBudget, failed: Any, established: Any, **fields: Any) -> None:
    budget.coverage_manifest = established
    save_awaited(budget, Awaiting({"checks": []}, established, failed, failed),
                 authored_facts(budget, inputs={}, finding_responses=[], delta_restored=(), reported_urls=()))
    budget.executable_parts[KIND][NAME].update(fields)


def test_a_saved_candidate_is_kept_only_for_the_repair_and_candidate_it_was_saved_for() -> None:
    failed, established = _manifest("f" * 64), _manifest("c" * 64)
    budget = AttemptBudget()
    _saved(budget, failed, established)
    adopt_awaited(budget, COMMIT, failed, delta_allowed=False)
    assert awaited_review(budget) is not None

    adopt_awaited(budget, COMMIT, _manifest("e" * 64), delta_allowed=False)
    assert awaited_review(budget) is None, "another generation's failed manifest"

    _saved(budget, failed, established)
    budget.coverage_manifest = _manifest("d" * 64)
    adopt_awaited(budget, COMMIT, failed, delta_allowed=False)
    assert awaited_review(budget) is None, "the established candidate moved on"

    _saved(budget, failed, established, base_digest="b" * 64)
    adopt_awaited(budget, COMMIT, failed, delta_allowed=False)
    assert awaited_review(budget) is None, "its base is not known"


def test_a_saved_delta_revision_is_reviewed_as_a_delta_only_in_the_repair_that_authored_it() -> None:
    from tests.unit.test_353_delta_repair import load_gen0, triage_failure

    previous, report = load_gen0()
    triage = triage_failure(previous, report)
    options = SimpleNamespace(previous_manifest=previous, execution_feedback={"results": []})

    def saved_revision() -> AttemptBudget:
        budget = AttemptBudget()
        budget.repair_triage, budget.repair_delta, budget.delta_revisions = triage, True, 1
        _saved(budget, previous, _manifest("c" * 64))
        return budget

    budget = saved_revision()
    adopt_awaited(budget, COMMIT, previous, delta_allowed=True)
    assert awaited_review(budget)["delta"] is True and _delta_repair(options, DiscoveryLimits(), budget)

    forget_awaited(budget)
    assert not _delta_repair(options, DiscoveryLimits(), budget), "a revision interrupted while authored"

    for change in ({"delta_revisions": 2}, {"triage": None}):
        budget = saved_revision()
        budget.executable_parts[KIND][NAME].update(change)
        adopt_awaited(budget, COMMIT, previous, delta_allowed=True)
        assert awaited_review(budget) is None

    budget = saved_revision()
    adopt_awaited(budget, COMMIT, previous, delta_allowed=False)
    assert awaited_review(budget) is None, "the generation already fell back"


@pytest.mark.asyncio
async def test_a_divided_native_candidate_whose_review_failed_is_not_authored_again(tmp_path: Any) -> None:
    """The global author and every check author stay out of the resume; the review parts that finished are reused."""
    from nare import Reply, Usage

    from coordinare.services.agent_runtime.checkpoint import CheckpointStore
    from coordinare.services.agent_runtime.nare_runtime import NareRuntime
    from coordinare.services.environment_agent import EnvironmentAgentContext
    from coordinare.services.environment_discovery import discover_and_review
    from tests.unit.scope_chat_fixture import FixtureAssertionError
    from tests.unit.test_351_environment_discovery import CAPABILITIES
    from tests.unit.test_353_shard_scope import COMMIT as SOURCE_COMMIT
    from tests.unit.test_353_shard_scope import ENTRIES, LIMITS, SOURCES, Router, criterion
    from tests.unit.test_353_sharded_executable import global_part
    from tests.unit.test_376_bootstrap_phases import PhaseTransport

    class ManyCriteria(Router):
        def author(self, messages: Any, user: Any) -> dict[str, Any]:
            path = next(s for s in self.plan.shards if user['shard']['id'].startswith(s.id)).paths[0]
            return {'shard_summary': {'criteria': [criterion(path, f'{path} duty {i}') for i in range(10)],
                                      'cross_references': [], 'questions': []}}

    router = ManyCriteria()
    phases: list[str] = []
    failing = {'review': 2}
    budget = AttemptBudget(max_calls=256)

    class Runtime:
        async def run(self, req: Any) -> Any:
            phases.append(req.identity.phase)
            if req.identity.phase == 'review' and failing and phases.count('review') == failing['review']:
                # One reviewer's provider fails once another reviewer's part has finished and been saved.
                async with asyncio.timeout(30):
                    while not (budget.executable_parts or {}).get('reviews'):
                        await asyncio.sleep(0.01)
                message = 'model request failed'
                raise EnvironmentDiscoveryError(message, code='provider_request_failed')

            class Routed(PhaseTransport):
                async def turn(self, messages: Any, tools: Any, *, tool_choice: str | None = None) -> Reply:
                    reply = await super().turn(messages, tools, tool_choice=tool_choice)
                    if reply.stop_reason != 'end_turn':
                        return reply
                    packet = json.loads(''.join(self.packet_pages[k] for k in sorted(self.packet_pages)))
                    content = json.loads(packet['context'][0]['content'])
                    if req.identity.phase.startswith('scope_'):
                        original = [{'role': 'system', 'content': req.instructions}, *packet['context'],
                                    {'role': 'user', 'content': '{}'}]
                        answer = json.loads(await router(original, response_schema=req.answer_schema))
                    elif req.identity.phase == 'discovery':
                        answer = {'manifest': global_part(requirements=[{'id': 'tool', 'description': 'Fixture tool',
                            'source': 'README.md', 'checks': ['toolchain'], 'required': True}]), 'finding_responses': []}
                    elif req.identity.phase == 'executable_checks':
                        check = content['check_id_prefix'] + 'smoke'
                        answer = {'shard_checks': {'checks': [{'id': check, 'argv': ['fixture-smoke']}],
                            'criterion_checks': {c['id']: [check] for c in content['assigned_criteria']}}}
                    else:
                        own = content['own']
                        if not self.read_path:
                            self.read_path = own['mandatory_evidence'][0]['path']
                            return await super().turn(messages, tools, tool_choice=tool_choice)
                        counts = own['approval_requirements']['observation_counts']
                        answer = {'assessment': {'verdict': 'accept', 'rationale': 'Independent fixture review',
                            'sources': [own['mandatory_evidence'][0]['path']], 'findings': [], 'decisions': [],
                            'capability_unavailable': False, 'outcome_evidence': {
                                key: [{'command_id': own['part']['criterion_checks'][key][0], 'excerpt': 'fixture-smoke',
                                       'demonstrates': 'Exercises the fixture workflow.'}] * count
                                for key, count in counts.items()}}}
                    return Reply([{'type': 'text', 'text': json.dumps(answer)}], [], Usage(input=100, output=20), 'end_turn')
            result = await NareRuntime(transport=Routed({})).run(req)
            # A reviewer the pool cancels when its sibling's request fails is the domain's to handle.
            if result.status not in {'accepted', 'cancelled'}:
                raise FixtureAssertionError(f'{req.identity.phase}: {result.hold_code}')
            return result

    budget.agent_context = EnvironmentAgentContext(runtime=Runtime(), attempt_id='divided',
        model_config_digest='a' * 64, checkpoint_store=CheckpointStore(tmp_path))

    async def fetch(path: str) -> str:
        return SOURCES[path]

    async def legacy(*args: Any, **kwargs: Any) -> str:
        raise FixtureAssertionError('Divided pipeline invoked legacy chat')

    async def run() -> Any:
        return await discover_and_review(symphony_name='suite', commit=SOURCE_COMMIT, paths=list(SOURCES),
            entries=ENTRIES, fetch=fetch, chat=legacy, capabilities=CAPABILITIES, budget=budget, limits=LIMITS)

    with pytest.raises(EnvironmentDiscoveryError) as held:
        await run()
    assert held.value.code == 'provider_request_failed'
    authored = [phase for phase in phases if phase in {'discovery', 'executable_checks'}]
    assert authored.count('discovery') == 1 and authored.count('executable_checks') >= 2
    established = budget.coverage_manifest
    saved = awaited_review(budget)
    assert established is not None and saved['delta'] is False and saved['base_digest'] is None
    finished = sorted(budget.executable_parts['reviews'])

    _restart(budget)
    failing.clear()
    before = len(phases)
    manifest, review = await run()

    resumed = phases[before:]
    assert 'discovery' not in resumed and 'executable_checks' not in resumed, resumed
    assert review.verdict == 'accept' and manifest.digest() == established.digest()
    # Every review part that had finished is reused: only the others are asked for.
    reviews = budget.executable_parts['reviews']
    assert set(finished) < set(reviews) and resumed.count('review') == len(reviews) - len(finished)
    assert awaited_review(budget) is None
