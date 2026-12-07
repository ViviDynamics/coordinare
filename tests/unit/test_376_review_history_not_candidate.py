"""Dettmore resume-012n: four reviews in a row judged the failed generation as if it were the candidate.

The native review packet is paged in key order, so the candidate (manifest) came early and untrusted_execution_history
(the failed manifest, its results and failure_output) came last. By the time each reviewer judged, compaction had
elided the early pages; its reasoning opened "Failing required checks in the current candidate's execution:" over the
history page. On candidate 8a3159, which adds install-gh (gh 2.63.0 under {cache}/opt/gh/bin), puts that directory on
the activation PATH and replaces all seven failed checks with -r1 checks, F0031 said "no install step provides gh
under {cache} or on the activation PATH", and every new finding named a retired check's old failure.

The last history entry now says it is not the candidate and carries candidate_changes against it: the commands the
candidate adds (with their argv), the checks it retires, the commands whose argv it changed and the activation before
and after. The reviewer is shown the right candidate where it reads last; what it may conclude is unchanged.
"""
from __future__ import annotations

import json
from typing import Any

import pytest

from coordinare.services.environment_attempt import AttemptBudget
from coordinare.services.environment_stale_findings import (
    NOT_THE_CANDIDATE,
    candidate_changes,
    history_for_review,
)
from tests.unit.test_353_delta_repair import delta_run

WIRING = {'id': 'c00-skills-wiring', 'argv': ['bash', '-c', 'cp repo.env.example repo.env && CI=1 '
                                                         '.agents/skills/ci-safety/scripts/check-wiring']}
FAILED = {'install': [{'id': 'install-npm', 'argv': ['bash', '-c', 'npm ci']}], 'checks': [WIRING],
          'activation': {'path': ['{cache}/ruby/bin'], 'env': {'BUNDLE_PATH': '{cache}/opt/bundle'}}}
CANDIDATE = {
    'install': [{'id': 'install-npm', 'argv': ['bash', '-c', 'npm ci']},
                {'id': 'install-gh', 'argv': ['bash', '-c', 'curl -sSfL -o {scratch}/gh.tgz '
                                              'https://github.com/cli/cli/releases/download/v2.63.0/'
                                              'gh_2.63.0_linux_arm64.tar.gz']}],
    'checks': [{**WIRING, 'required': False},
               {'id': 'c00-skills-wiring-r1', 'argv': ['bash', '-c', 'test -x {cache}/opt/gh/bin/gh; '
                                                       './.agents/skills/ci-safety/scripts/check-wiring']}],
    'activation': {'path': ['{cache}/ruby/bin', '{cache}/opt/gh/bin'],
                   'env': {'BUNDLE_PATH': '{cache}/opt/bundle', 'NODE_PATH': '{cache}/opt/npm/node_modules'}}}


def test_the_candidates_changes_are_named_against_the_failed_manifest() -> None:
    changes = candidate_changes(CANDIDATE, FAILED)
    assert [entry['id'] for entry in changes['added']] == ['c00-skills-wiring-r1', 'install-gh']
    assert 'gh_2.63.0_linux_arm64' in json.dumps(changes['added'])
    assert changes['retired'] == ['c00-skills-wiring']
    assert changes['activation']['current']['path'][-1] == '{cache}/opt/gh/bin'
    assert 'changed' not in changes  # the retired check runs what it ran


def test_only_the_last_entry_is_annotated_and_nothing_else_changes() -> None:
    history = [{'manifest_digest': 'a' * 64, 'manifest': FAILED, 'results': [], 'failure_output': {}},
               {'manifest_digest': 'b' * 64, 'manifest': FAILED, 'results': [{'id': 'c00-skills-wiring',
                                                                          'status': 'fail'}],
                'failure_output': {'c00-skills-wiring': '{"ok":false,"problems":["gh not on PATH"]}'}}]
    shown = history_for_review(CANDIDATE, history)
    assert 'not_the_candidate' not in shown[0] and shown[0] == history[0]
    assert shown[1]['not_the_candidate'] == NOT_THE_CANDIDATE
    assert {key: value for key, value in shown[1].items() if key not in {'not_the_candidate', 'candidate_changes'}} \
        == history[1]
    assert history_for_review(CANDIDATE, []) == []


@pytest.mark.asyncio
async def test_the_review_packet_carries_it() -> None:
    from tests.unit.test_353_discovery_repair import assessment, candidate

    histories: list[Any] = []

    async def chat(messages: Any) -> str:
        context = json.loads(messages[1]['content'])
        if 'manifest' in context:
            histories.append(context['untrusted_execution_history'])
            return json.dumps(assessment(candidate()))
        mapping = {criterion['id']: ['version'] for criterion in context['scope_contract']['definition']['criteria']}
        return json.dumps({'manifest_delta': {'criterion_checks': mapping, 'checks': [
            {'id': 'version', 'argv': ['zog', '--version', '--offline'], 'required': True, 'timeout_seconds': 600}]},
            'finding_responses': []})

    budget = AttemptBudget()
    # The failed manifest as execution_review_evidence holds it (the check that failed, as it ran).
    budget.execution_review_evidence = [{'manifest_digest': 'c' * 64, 'results': [], 'failure_output': {},
                                         'manifest': {'checks': [{'id': 'version', 'argv': ['zog', '--version']}]}}]
    await delta_run(chat, budget=budget)
    [history] = histories
    assert history and history[-1]['not_the_candidate'] == NOT_THE_CANDIDATE
    assert history[-1]['candidate_changes']['changed'] == [{'id': 'version',
                                                            'current_argv': ['zog', '--version', '--offline']}]
