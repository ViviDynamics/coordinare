"""Pure review diagnostics share native corrections and never establish admission."""
from __future__ import annotations

import asyncio
import json
from copy import deepcopy
from dataclasses import replace
from typing import Any

import pytest
from nare import Reply, Usage

from coordinare.services.agent_runtime.checkpoint import CheckpointStore
from coordinare.services.agent_runtime.nare_runtime import NareRuntime
from coordinare.services.environment_attempt import AttemptBudget
from coordinare.services.environment_response_diagnostics import diagnostic_details
from tests.unit.test_376_agent_runtime import ScriptedTransport, request


def diagnose_candidate(candidate: object, envelope: str = 'scope_assessment') -> list[Any]:
    from coordinare.services.environment_response_diagnostics import review_response_diagnostics

    return review_response_diagnostics(candidate, envelope=envelope, inspected={'README.md': 'a' * 64})


@pytest.mark.parametrize(('envelope', 'blocker'), [
    ('scope_assessment', {'findings': [{'issue': 'private concern'}]}),
    ('scope_assessment', {'decisions': [{'disposition': 'source_gap'}]}),
    ('assessment', {'findings': [{'issue': 'private concern'}]}),
    ('assessment', {'decisions': [{'status': 'open'}]}),
])
def test_review_verdict_conflicts_are_correctable_without_erasing_objections(envelope, blocker):
    review = {'findings': [], 'decisions': [], **blocker}
    candidate = {envelope: dict(review, verdict='accept')}
    before = deepcopy(candidate)
    issue, = diagnose_candidate(candidate, envelope)
    assert candidate == before
    assert issue.code == 'review_verdict_conflict'
    assert issue.location == (envelope, 'verdict')
    assert 'revise' in issue.message and 'private concern' not in issue.message
    # A real objection is a judgment, never grounds to request another answer.
    assert diagnose_candidate({envelope: dict(review, verdict='revise')}, envelope) == []
    assert diagnose_candidate({envelope: dict(review, verdict='indeterminate')}, envelope) == []


def test_outcome_feedback_uses_only_assigned_ids_and_preserves_revision():
    from coordinare.services.environment_response_diagnostics import review_response_diagnostics
    from coordinare.services.environment_review_evidence import ApprovalRequirements

    requirements: ApprovalRequirements = {
        'observation_counts': {'stack': 3}, 'root_changes': {}, 'instruction': '',
        'image_build_positions': {'stack': [3]}, 'image_build_commands': [], 'compose_positions': {}, 'compose_commands': [],
        'eligible_commands': {'stack': [
            {'positions': [1], 'command_ids': ['submit']},
            {'positions': [2], 'command_ids': ['health', 'submit']},
            {'positions': [3], 'command_ids': []},
        ]},
    }
    evidence = {'stack': [{'command_id': 'health'}, {'command_id': 'health'}, {'command_id': 'untrusted-id'}]}
    def issues(verdict):
        return review_response_diagnostics({'assessment': {'verdict': verdict, 'outcome_evidence': evidence}},
                                           envelope='assessment', inspected={}, approval_requirements=requirements)
    first, third = issues('accept')
    assert first.location == ('assessment', 'outcome_evidence', 'stack', 0, 'command_id')
    assert diagnostic_details(first.message)['eligible_command_ids'] == ['submit']
    assert 'command_id, excerpt and demonstrates' in first.message
    assert 'root_fixes' in first.message and 'complete assessment' in first.message
    assert third.location == ('assessment', 'outcome_evidence', 'stack', 2, 'command_id')
    assert diagnostic_details(third.message)['eligible_command_ids'] == []
    assert 'untrusted-id' not in third.message
    assert issues('revise') == []
    evidence['stack'] = [None, {'command_id': []}, {}]
    assert issues('accept') == []  # The schema handles wrongly shaped observations.
    evidence.update(root_fixes={}, rationale='private-value')
    misplaced, = issues('accept')
    assert misplaced.code == 'review_unassigned_criterion'
    assert 'root_fixes' in misplaced.message and 'rationale' in misplaced.message
    assert 'Omit root_fixes' in misplaced.message
    assert 'private-value' not in misplaced.message
    requirements['root_changes'] = {'setup': ['prepare']}
    misplaced, *_ = issues('accept')
    assert 'assessment.root_fixes' in misplaced.message and 'Omit root_fixes' not in misplaced.message
    assert issues('revise') == []


def test_shortened_criterion_id_points_to_the_omitted_repeat_without_assigning_evidence():
    from coordinare.services.environment_response_diagnostics import review_response_diagnostics

    assigned = 'S123abcabc4567890'
    shortened = 'S123abc4567890'
    counts = {'other': 1, assigned: 1}
    requirements = {'observation_counts': counts, 'eligible_commands': {}, 'root_changes': {},
                    'image_build_positions': {}, 'image_build_commands': [], 'compose_positions': {}, 'compose_commands': [], 'instruction': ''}
    evidence = {'other': [{}], shortened: [{'excerpt': 'private-value'}]}
    answer = {'assessment': {'verdict': 'accept', 'outcome_evidence': evidence}}

    def diagnose():
        return review_response_diagnostics(answer, envelope='assessment', inspected={}, approval_requirements=requirements)

    before = deepcopy(answer)
    missing, wrong = diagnose()
    assert answer == before and missing.code == 'review_outcome_count'
    assert wrong.code == 'review_unassigned_criterion' and wrong.location == ('assessment', 'outcome_evidence')
    details = diagnostic_details(wrong.message)
    assert details['criterion_id'] == assigned and details['key_position'] == 2
    assert 'Insert "abc" after the first 7 characters' in details['guidance']
    assert 'revise' in details['guidance'] and shortened not in repr(wrong) and 'private-value' not in repr(wrong)

    # Never suggest rekeying when more than one assignment could be missing or another key is misplaced.
    counts['S0000000000000000'] = 1
    assert 'Insert' not in repr(diagnose())
    del counts['S0000000000000000']
    evidence['Saaaaaaaaaaaaaaaa'] = []
    assert 'Insert' not in repr(diagnose())
    del evidence['Saaaaaaaaaaaaaaaa']
    evidence['Sfffffffffffff'] = evidence.pop(shortened)
    assert 'Insert' not in repr(diagnose()) and 'Sfffffffffffff' not in repr(diagnose())
    answer['assessment']['verdict'] = 'revise'
    assert diagnose() == []


def test_excerpt_checks_are_exact_private_and_independent_of_other_review_faults():
    from coordinare.services.environment_response_diagnostics import review_response_diagnostics

    requirements = {
        'observation_counts': {'search': 5}, 'root_changes': {'setup': ['prepare']}, 'instruction': '',
        'image_build_positions': {}, 'image_build_commands': [], 'compose_positions': {}, 'compose_commands': [],
        'eligible_commands': {'search': [{'positions': [1, 2, 3, 4, 5], 'command_ids': ['lookup']}]},
    }
    answer = {'assessment': {
        'verdict': 'accept', 'criterion_rulings': [{'sources': ['private-guide']}],
        'outcome_evidence': {'search': [
            {'command_id': 'lookup', 'excerpt': 'red fox', 'demonstrates': 'Checks the match.'},
            {'command_id': 'lookup', 'excerpt': "query 'red fox'", 'demonstrates': ' '},
            {'command_id': 'lookup', 'excerpt': '  '},
            {'command_id': 'invented-command', 'excerpt': 'private-draft'},
        ]},
        'root_fixes': {'setup': {'changed_id': 'invented-change', 'reason': ' '}},
    }}
    before = deepcopy(answer)
    def diagnose():
        return review_response_diagnostics(answer, envelope='assessment', inspected={},
            approval_requirements=requirements, command_text={'lookup': 'private-program query red fox'})

    issues = diagnose()
    assert answer == before
    assert {issue.code for issue in issues} >= {
        'review_outcome_count', 'review_ineligible_command', 'review_excerpt_mismatch',
        'review_empty_explanation', 'review_root_change', 'review_root_reason',
    }
    assert [item.location[-2] for item in issues if item.code == 'review_excerpt_mismatch'] == [1, 2]
    for issue in issues:
        if issue.code == 'review_excerpt_mismatch':
            guidance = diagnostic_details(issue.message)['guidance']
            assert 'reconsider the verdict' in guidance and 'revise' in guidance
            assert 'permitted_manifest_ids' in guidance and 'shell quotes' in guidance
    rendered = repr(issues)
    assert all(token not in rendered for token in ['private-', 'invented-', 'red fox'])
    answer['assessment']['verdict'] = 'revise'
    assert not diagnose()


def test_an_observation_may_quote_a_commands_own_env_entry_but_nothing_the_command_lacks():
    from coordinare_service_inference.environment.models import Command

    from coordinare.services.environment_response_diagnostics import exact_command_excerpt
    from coordinare.services.environment_review_evidence import quotable_command

    command = Command(id='suite', argv=['bash', '-c', 'bin/rails db:prepare && bundle exec rspec'], cwd='{repo}',
                      env={'RAILS_ENV': 'test', 'APP_HOST': '${RAILS_ENV}.local'})
    text = quotable_command(command)
    assert text == 'RAILS_ENV=test APP_HOST=${RAILS_ENV}.local bash -c bin/rails db:prepare && bundle exec rspec'
    assert exact_command_excerpt('RAILS_ENV=test', text)
    assert exact_command_excerpt('bundle exec rspec', text)
    # Still exact: a setting the command does not carry, or a script it only runs, is not a quotation of it.
    assert not exact_command_excerpt('RAILS_ENV=production', text)
    assert not exact_command_excerpt('git rev-parse --show-toplevel', text)
    assert quotable_command(Command(id='plain', argv=['true'], cwd='{repo}')) == 'true'


def test_review_never_requests_a_change_from_an_empty_list():
    from coordinare.services.environment_response_diagnostics import review_response_diagnostics

    requirements = {'observation_counts': {}, 'eligible_commands': {}, 'root_changes': {'check': []},
                    'image_build_positions': {}, 'image_build_commands': [], 'compose_positions': {}, 'compose_commands': [], 'instruction': ''}
    assessment = {'verdict': 'accept', 'root_fixes': {}}

    def diagnose():
        return review_response_diagnostics({'assessment': assessment}, envelope='assessment', inspected={},
                                           approval_requirements=requirements)

    for fixes in ({}, {'check': {'changed_id': 'invented-change', 'reason': 'private-text'}}):
        assessment['root_fixes'] = fixes
        issue, = diagnose()
        assert issue.code == 'review_root_unchanged'
        assert issue.location == ('assessment', 'root_fixes', 'check')
        assert 'revise' in issue.message and 'finding' in issue.message
        assert 'invented' not in repr(issue) and 'private-text' not in repr(issue)
    requirements['root_changes']['check'] = ['start']
    issue, = diagnose()
    assert issue.code == 'review_root_change'
    assert diagnostic_details(issue.message)['eligible_changed_ids'] == ['start']
    assert 'invented' not in repr(issue)
    assessment['verdict'] = 'revise'
    assert not diagnose()


def test_review_diagnostics_do_not_echo_unknown_ids_or_arbitrary_shapes():
    from coordinare.services.environment_response_diagnostics import review_response_diagnostics

    candidate = {'assessment': {'verdict': 'revise', 'root_fixes': [], 'findings': [
        {'affected_ids': ['read', 'private-id']}, {'affected_ids': [None, {}]}, {'affected_ids': None},
    ]}}
    issue, = review_response_diagnostics(candidate, envelope='assessment', inspected={},
                                         permitted_manifest_ids=['read'])
    assert issue.location == ('assessment', 'findings', 0, 'affected_ids')
    assert 'permitted_manifest_ids' in issue.message
    assert 'private-id' not in repr(issue)
    assert diagnostic_details(issue.message)['invalid_indices'] == [1]


def test_review_reference_feedback_bounds_indices_and_respects_the_exact_permitted_set():
    from coordinare.services.environment_response_diagnostics import review_response_diagnostics

    # Membership in the permitted set determines whether a reference is valid.
    candidate = {'assessment': {'verdict': 'revise', 'findings': [
        {'affected_ids': ['S1234', *[f'untrusted-{i}' for i in range(23)]]}, {'affected_ids': []},
    ]}}
    before = deepcopy(candidate)
    issue, = review_response_diagnostics(candidate, envelope='assessment', inspected={},
                                         permitted_manifest_ids=['S1234'])
    details = diagnostic_details(issue.message)
    assert details['invalid_indices'] == list(range(1, 17))
    assert details['remaining_invalid'] == 7
    assert 'criterion IDs' in details['guidance'] and 'untrusted-' not in issue.message
    assert candidate == before
    scope = {'scope_assessment': candidate['assessment']}
    assert not review_response_diagnostics(scope, envelope='scope_assessment', inspected={}, permitted_manifest_ids=[])


@pytest.mark.parametrize('envelope', ['scope_assessment', 'assessment'])
def test_unicode_bounds_and_nested_citations_are_reported_without_mutation(envelope: str) -> None:
    candidate = {envelope: {'rationale': 'é' * 2049, 'sources': ['README.md'],
        'findings': [{'issue': 'é' * 1025, 'sources': ['private-draft-value']}],
        'decisions': [{'rationale': 'é' * 2049, 'sources': ['README.md', 'unread.md']}]}}
    before = deepcopy(candidate)
    issues = diagnose_candidate(candidate, envelope)
    assert candidate == before
    assert {item.code for item in issues} == {'response_utf8_limit',
        'scope_citations_invalid' if envelope == 'scope_assessment' else 'review_citations_invalid'}
    rendered = json.dumps([item.message for item in issues])
    # A reviewer's rationale is bounded at 4096 bytes and a finding's issue at 2048.
    assert '4098' in rendered and '4096' in rendered and '2050' in rendered and '2048' in rendered
    assert 'read_source' in rendered
    assert 'private-draft-value' not in rendered and 'unread.md' not in rendered


@pytest.mark.parametrize('candidate', [None, [], 3, {}, {'scope_assessment': None},
    {'scope_assessment': {'sources': [None, {}], 'findings': [None, 3], 'decisions': 'bad'}}])
def test_unexpected_shapes_are_left_to_strict_schema(candidate: object) -> None:
    assert diagnose_candidate(candidate) == []


class SequenceTransport(ScriptedTransport):
    def __init__(self, replies: list[dict[str, Any] | BaseException]) -> None:
        super().__init__('')
        self.replies = replies

    async def turn(self, messages: Any, tools: Any) -> Reply:
        self.requests.append({'messages': deepcopy(messages), 'tools': tools})
        candidate = self.replies.pop(0)
        if isinstance(candidate, BaseException):
            raise candidate
        return Reply([{'type': 'text', 'text': json.dumps(candidate)}], [], Usage(input=1, output=1), 'end_turn')


def review_request(check: Any, *, repairs: int = 1) -> Any:
    async def diagnose(candidate: Any) -> list[Any]:
        return diagnose_candidate(candidate)
    return replace(request(check), diagnose=diagnose, budget=AttemptBudget(max_calls=8, max_schema_repairs=repairs),
        answer_schema={'type': 'object', 'properties': {'scope_assessment': {'type': 'object',
            'properties': {'rationale': {'type': 'string', 'maxLength': 2048},
                'sources': {'type': 'array', 'items': {'type': 'string'}}},
            'required': ['rationale', 'sources']}}, 'required': ['scope_assessment']})


def candidate(rationale: str = 'Verified source', source: str = 'README.md') -> dict[str, Any]:
    return {'scope_assessment': {'rationale': rationale, 'sources': [source]}}


@pytest.mark.asyncio
async def test_hidden_schema_and_citation_errors_share_one_native_correction() -> None:
    admitted = []
    async def check(answer: Any) -> list[Any]:
        admitted.append(deepcopy(answer))
        return []
    good = candidate()
    transport = SequenceTransport([candidate('x' * 2266, 'unread.md'), good])
    req = review_request(check)
    result = await NareRuntime(transport=transport).run(req)
    assert result.status == 'accepted' and result.answer == good
    assert admitted == [good]
    feedback = str(transport.requests[1]['messages'])
    assert '2266' in feedback and 'scope_citations_invalid' in feedback
    assert req.budget.reviewer_schema_repairs == 1 and req.budget.calls == 2


@pytest.mark.asyncio
async def test_diagnostic_cancellation_does_not_admit_or_spend_correction() -> None:
    async def check(answer: Any) -> list[Any]:
        pytest.fail('Admission must not run after cancelled diagnostics')
    async def cancel(answer: Any) -> list[Any]:
        raise asyncio.CancelledError
    req = replace(review_request(check), diagnose=cancel)
    result = await NareRuntime(transport=SequenceTransport([candidate()])).run(req)
    assert result.status == 'cancelled' and result.answer is None
    assert req.budget.schema_repairs == 0


@pytest.mark.asyncio
@pytest.mark.parametrize('shard_corrections', [None, 1])
async def test_diagnostic_correction_survives_cancellation_and_resume(tmp_path: Any, shard_corrections: int | None) -> None:
    async def check(answer: Any) -> list[Any]:
        return []
    req = replace(review_request(check), checkpoint_store=CheckpointStore(tmp_path), shard_corrections=shard_corrections)
    runtime = NareRuntime(transport=SequenceTransport([candidate(source='unread.md'), asyncio.CancelledError()]))
    first = await runtime.run(req)
    counter = 'shard_schema_repairs' if shard_corrections is not None else 'reviewer_schema_repairs'
    assert first.status == 'cancelled' and getattr(req.budget, counter) == 1
    resumed = await NareRuntime(transport=SequenceTransport([candidate(source='unread.md')])).run(
        replace(req, checkpoint_key=first.checkpoint_key))
    assert resumed.status == 'held' and resumed.hold_code == 'attempt_schema_limit'
    assert getattr(req.budget, counter) == 1 and resumed.answer is None


def test_executable_assessment_does_not_invent_a_top_level_summary_bound() -> None:
    assert diagnose_candidate({'assessment': {'rationale': 'é' * 3000, 'sources': ['README.md']}}, 'assessment') == []


def test_mixed_shape_sources_still_report_independent_unread_citations() -> None:
    issues = diagnose_candidate({'scope_assessment': {'sources': [None, 'unread.md']}})
    assert len(issues) == 1 and issues[0].code == 'scope_citations_invalid'
    assert diagnostic_details(issues[0].message)['invalid_source_indices'] == [1]


@pytest.mark.asyncio
async def test_phase_diagnostics_are_pure_and_policy_is_checkpoint_bound(monkeypatch: Any) -> None:
    import coordinare.services.environment_agent as adapter
    from coordinare.services.agent_runtime.evidence import EvidenceRead
    from coordinare.services.agent_runtime.models import AgentResult
    from coordinare.services.environment_discovery import DiscoveryLimits
    from coordinare.services.environment_inspection import SourceInspection

    validations = []
    identities = []
    async def fetch(path: str) -> str:
        return 'Fictional project setup'
    sources = adapter.PinnedSourceTools(SourceInspection(['README.md'], fetch, DiscoveryLimits()))
    await sources.read({'path': 'README.md'})

    def validate(answer: Any) -> Any:
        validations.append(deepcopy(answer))
        return answer

    class Runtime:
        async def run(self, req: Any) -> AgentResult:
            identities.append(req.identity)
            assert req.diagnose is not None
            before = len(validations)
            assert await req.diagnose(candidate('x' * 2266, 'unread.md'))
            assert len(validations) == before
            while req.evidence_catalog.remaining_required:
                await req.evidence_catalog.read(EvidenceRead())
            assert await req.check(candidate()) == []
            return AgentResult(status='accepted', answer=candidate())

    phase = adapter.EnvironmentPhaseRequest(attempt_id='review-fixture', phase='scope_review', role='reviewer',
        source_commit='a' * 40, domain_digests=(), model_config_digest='b' * 64, instructions='Review the source.',
        packet={}, sources=(), required=frozenset(), envelope='scope_assessment', schema={'type': 'object'},
        validate=validate, runtime=Runtime(), budget=AttemptBudget(), phase_timeout_seconds=10, source_tools=sources)
    first = await adapter.run_environment_phase(phase)
    monkeypatch.setattr(adapter, 'REVIEW_DIAGNOSTICS_POLICY', 'review_sources_and_utf8_v2')
    second = await adapter.run_environment_phase(phase)
    assert first.data == second.data == candidate()['scope_assessment']
    assert len(validations) == 2
    assert identities[0].policy_digest != identities[1].policy_digest
    assert identities[0].schema_digest == identities[1].schema_digest
    for policy in ('first', 'second'):
        extra = adapter.ResponseDiagnostics(policy, lambda _answer: [])
        await adapter.run_environment_phase(replace(phase, additional_diagnostics=extra))
    assert len({identity.policy_digest for identity in identities}) == 4
    assert len({identity.schema_digest for identity in identities}) == 1


def test_invalid_unicode_is_diagnostic_without_rewriting_candidate() -> None:
    value = candidate('\ud800')
    before = deepcopy(value)
    issues = diagnose_candidate(value)
    assert [issue.code for issue in issues] == ['response_utf8_invalid']
    assert value == before


@pytest.mark.asyncio
async def test_required_reads_finish_before_the_first_answer_so_its_correction_names_no_unread_evidence() -> None:
    """The unread packet, requested source and observation used to reach the first correction when a provider
    answered past a forced read. The runtime now delivers all three before the model's first request, so the first
    correction carries only the answer's own diagnostic."""
    from coordinare.services.environment_agent import (
        EnvironmentPhaseRequest,
        ObservationTools,
        PinnedSourceTools,
        run_environment_phase,
    )
    from coordinare.services.environment_discovery import DiscoveryLimits
    from coordinare.services.environment_inspection import SourceInspection

    async def fetch(path: str) -> str:
        return 'Pinned fictional setup evidence. ' * 3000
    sources = PinnedSourceTools(SourceInspection(['README.md'], fetch, DiscoveryLimits()))
    await sources.read({'path': 'README.md'})
    observations = ObservationTools()
    observation = json.loads(await observations.add({'result': 'Fictional runtime observation. ' * 3000}))
    assert observation['observation_id'] in observations.catalogs
    assert sources.issues() and observations.issues()
    admitted = []
    first_feedback = []

    class CompletingTransport(ScriptedTransport):
        required_tool_choice = 'required'
        evidence: Any

        async def turn(self, messages: Any, tools: Any, *, tool_choice: str | None = None) -> Reply:
            assert tool_choice is None
            # Every required read is in the conversation before the model is asked anything.
            assert not sources.issues() and not observations.issues() and not self.evidence.remaining_required
            self.requests.append({'messages': deepcopy(messages), 'tools': tools})
            if len(self.requests) == 1:
                return Reply([{'type': 'text', 'text': json.dumps(candidate('x' * 2266))}],
                    [], Usage(input=1, output=1), 'end_turn')
            first_feedback.append(str(messages[-1].content))
            return Reply([{'type': 'text', 'text': json.dumps(candidate())}], [], Usage(input=1, output=1), 'end_turn')

    transport = CompletingTransport('')

    class Runtime:
        async def run(self, req: Any) -> Any:
            transport.evidence = req.evidence_catalog
            return await NareRuntime(transport=transport).run(req)

    def validate(answer: Any) -> Any:
        admitted.append(deepcopy(answer))
        return answer

    budget = AttemptBudget(max_calls=16, max_schema_repairs=1)
    phase = EnvironmentPhaseRequest(attempt_id='read-completion', phase='scope_review', role='reviewer',
        source_commit='a' * 40, domain_digests=(), model_config_digest='b' * 64, instructions='Review the source.',
        packet={'context': 'Immutable fictional phase context. ' * 3000}, sources=(), required=frozenset(),
        envelope='scope_assessment', schema=review_request(None).answer_schema,
        validate=validate, runtime=Runtime(), budget=budget, phase_timeout_seconds=10,
        source_tools=sources, observations=observations)
    result = await run_environment_phase(phase)
    assert result.agent.status == 'accepted' and result.data == candidate()['scope_assessment']
    assert not result.evidence.remaining_required
    assert len(first_feedback) == 1 and '2266' in first_feedback[0]
    assert not any(name in first_feedback[0] for name in ('read_source', 'read_observation', 'review_evidence'))
    assert admitted == [candidate()['scope_assessment']]
    assert budget.reviewer_schema_repairs == budget.max_schema_repairs == 1
    assert budget.calls == budget.calls_completed == len(transport.requests) == 2
    assert budget.agent_runtime_reads >= 3  # The packet, the rest of the source and the observation.


def test_a_text_bound_correction_names_how_much_to_cut_and_a_target_with_margin() -> None:
    """nare-native-004: a shard reviewer trimmed 22-84 bytes per correction (2252..2052) until its allowance ran out."""
    from coordinare.services.environment_response_diagnostics import (
        REVIEW_TEXT_MAX_UTF8_BYTES,
        REVIEW_TEXT_TARGET_UTF8_BYTES,
    )

    issues = diagnose_candidate({'scope_assessment': {'rationale': 'ok', 'sources': ['README.md'],
                                                      'findings': [{'issue': 'a' * 2252, 'sources': ['README.md']}],
                                                      'decisions': []}})
    [issue] = [item for item in issues if item.code == 'response_utf8_limit']
    details = diagnostic_details(issue.message)
    assert details['remove_at_least_utf8_bytes'] == 2252 - REVIEW_TEXT_MAX_UTF8_BYTES
    assert details['target_utf8_bytes'] == REVIEW_TEXT_TARGET_UTF8_BYTES < REVIEW_TEXT_MAX_UTF8_BYTES
    assert 'at least 204 UTF-8 bytes' in details['guidance'] and str(REVIEW_TEXT_TARGET_UTF8_BYTES) in details['guidance']
    assert details['max_utf8_bytes'] == 2048


def test_a_bound_still_broken_keeps_one_identity_and_names_where_to_cut() -> None:
    """nare-native-009: 2161, 2089, 2083 and 2070 bytes read to nare as four different checks, and each correction
    told the reviewer three of them were fixed. The rule now precedes nare's ", got " separator."""
    from nare.corrections import code_of

    from coordinare.services.environment_response_diagnostics import text_bound

    _, target = text_bound('rationale')
    def issue(text: str) -> Any:
        found = diagnose_candidate({'scope_assessment': {'rationale': text, 'sources': ['README.md'],
                                                         'findings': [], 'decisions': []}})
        [only] = [item for item in found if item.code == 'response_utf8_limit']
        return only

    head = 'k' * target
    first, second = issue(head + ' Marker passage starts here. ' + 'z' * 900), issue(head + ' Marker passage ' + 'y' * 850)
    rendered = [f"scope_assessment.rationale: {item.message}" for item in (first, second)]
    assert code_of(rendered[0]) == code_of(rendered[1]) == 'scope_assessment.rationale: exceeds 4096 UTF-8 bytes'
    details = diagnostic_details(first.message)
    assert details['passage_past_target'].startswith('Marker passage starts here.')
    assert 'end the summary before it' in details['guidance']
    # A multi-byte character straddling the target is never split.
    assert diagnostic_details(issue('é' * 2100).message)['passage_past_target'].startswith('é')


def test_reviewer_rationales_take_4096_bytes_while_issues_and_authored_text_keep_2048() -> None:
    """User ruling after nare-native-010: review summaries were lost at 2048 bytes three times."""
    from coordinare_service_inference.environment.findings import (
        FindingDecisionProposal,
        FindingResponse,
    )
    from coordinare_service_inference.environment.models import CriterionRulingProposal
    from coordinare_service_inference.environment.scope import (
        CoveredDecision,
        ScopeAssessmentProposal,
        ScopeCriterionProposal,
        bounded_rationale,
    )
    from pydantic import ValidationError

    long, too_long = 'r' * 4096, 'r' * 4097
    ScopeAssessmentProposal(verdict='accept', rationale=long, sources=['a'], findings=[], decisions=[])
    FindingDecisionProposal(finding_id='F0001', status='resolved', rationale=long, sources=['a'])
    CoveredDecision(finding_id='F0001', rationale=long, sources=['a'], disposition='covered', criterion_ids=['S1'])
    CriterionRulingProposal(criterion_id='S1', verdict='accept', rationale=long)
    for build in (lambda: ScopeAssessmentProposal(verdict='accept', rationale=too_long, sources=['a'], findings=[],
                                                  decisions=[]),
                  lambda: FindingDecisionProposal(finding_id='F0001', status='resolved', rationale=too_long,
                                                  sources=['a'])):
        with pytest.raises(ValidationError):
            build()
    with pytest.raises(ValidationError):
        FindingResponse(finding_id='F0001', rationale='r' * 2049, sources=['a'], affected_ids=[])
    with pytest.raises(ValidationError):
        ScopeCriterionProposal(description='d', sources=['a'], applicability='required', rationale='r' * 2049,
                               usability='u', runtime_needs=[])
    assert bounded_rationale(long) == long and len(bounded_rationale(too_long).encode()) == 4096
