"""Maintainer ruling 2026-12-04 (dettmore-scope-009): a reviewer finding that quotes a rejected generation's command
the candidate no longer contains goes back to the reviewer, and the review packet shows repaired commands side by side.

The second repair removed --ignore-buildable-images from i_docker_images in every reply; four findings still said it
was resubmitted with that flag, quoting the failed generation, and the attempt held as not converging."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from coordinare.services.environment_discovery import _current_review_part
from coordinare.services.environment_scope import _ResponseReferenceError
from coordinare.services.environment_stale_findings import (
    repaired_commands,
    require_current_quotes,
    stale_finding_errors,
)

OLD = "set -e; docker pull pgvector/pgvector:pg17; docker compose -f compose.qa.yaml pull --ignore-buildable-images; docker compose -f compose.qa.yaml build web"
NEW = "set -e; docker pull pgvector/pgvector:pg17; docker compose -f compose.qa.yaml pull; docker compose -f compose.qa.yaml build web"


def manifest(docker: str) -> dict:
    return {"install": [{"id": "i_docker_images", "argv": ["bash", "-c", docker]},
                        {"id": "i_ruby", "argv": ["bash", "-c", "make install PREFIX={cache}/ruby"]}],
            "checks": [{"id": "c_qa_compose", "argv": ["bash", "-c", "docker compose -f compose.qa.yaml up -d --wait web"]}]}


HISTORY = [{"manifest_digest": "a" * 64, "manifest": manifest(OLD), "results": [], "failure_output": {}}]
CANDIDATE = manifest(NEW)


def proposal(*issues: str, affected: tuple[str, ...] = ("i_docker_images",)) -> SimpleNamespace:
    return SimpleNamespace(findings=[SimpleNamespace(issue=issue, affected_ids=list(affected)) for issue in issues])


def test_a_finding_quoting_the_removed_flag_is_returned_with_the_current_command() -> None:
    finding = ("The candidate's own execution record shows i_docker_images failing: 'docker compose -f compose.qa.yaml "
               "pull --ignore-buildable-images' aborts with 'unknown flag: --ignore-buildable-images'. It was resubmitted "
               "with the same unsupported flag.")
    [error] = stale_finding_errors(proposal(finding), CANDIDATE, HISTORY)
    assert error["code"] == "review_findings_invalid"
    assert error["location"] == ["assessment", "findings", "0", "issue"]
    assert error["stale_quotes"] == ["docker compose -f compose.qa.yaml pull --ignore-buildable-images"]
    assert error["current_commands"] == {"i_docker_images": "bash -c " + NEW}
    # The native runtime shows only the guidance text, so it carries both.
    assert "--ignore-buildable-images" in error["guidance"] and "compose.qa.yaml pull;" in error["guidance"]


def test_quotes_the_candidate_still_contains_are_never_stale() -> None:
    finding = "c_qa_compose runs 'docker compose -f compose.qa.yaml up -d --wait web' before images exist."
    assert stale_finding_errors(proposal(finding, affected=("c_qa_compose",)), CANDIDATE, HISTORY) == []
    # Output text the history holds but no command did is not judged either.
    assert stale_finding_errors(proposal("It failed with 'unknown flag: --ignore-buildable-images' (exit 16)."),
                                CANDIDATE, HISTORY) == []


def test_a_finding_that_compares_both_versions_is_not_refused() -> None:
    finding = ("The repair replaced 'docker compose -f compose.qa.yaml pull --ignore-buildable-images' with "
               "'docker compose -f compose.qa.yaml pull;' which also pulls the buildable services and fails offline.")
    assert stale_finding_errors(proposal(finding), CANDIDATE, HISTORY) == []


def test_an_apostrophe_does_not_open_a_quotation() -> None:
    finding = "The candidate's install step and the reviewer's note agree; nothing is quoted here at all."
    assert stale_finding_errors(proposal(finding), CANDIDATE, HISTORY) == []


def test_a_first_generation_has_no_history_to_be_stale_against() -> None:
    finding = "i_docker_images runs 'docker compose -f compose.qa.yaml pull --ignore-buildable-images'."
    assert stale_finding_errors(proposal(finding), manifest(OLD), []) == []


def test_repaired_commands_shows_each_changed_command_side_by_side() -> None:
    view = repaired_commands(CANDIDATE, HISTORY)
    assert view["repaired_commands"] == [{"id": "i_docker_images", "previous_argv": ["bash", "-c", OLD],
                                          "current_argv": ["bash", "-c", NEW]}]
    assert "current_argv" in view["repaired_commands_note"]
    assert repaired_commands(manifest(OLD), HISTORY) == {}
    assert repaired_commands(CANDIDATE, []) == {}


def test_every_stale_finding_is_named_in_the_one_correction_the_runtime_shows() -> None:
    stale = "i_docker_images runs 'docker compose -f compose.qa.yaml pull --ignore-buildable-images'."
    with pytest.raises(_ResponseReferenceError) as refused:
        require_current_quotes(proposal(stale, "Fine: 'docker pull pgvector/pgvector:pg17' works.", stale), CANDIDATE,
                               HISTORY)
    assert refused.value.code == "review_findings_invalid"
    assert len(refused.value.errors) == 2
    assert "findings[0]" in str(refused.value) and "findings[2]" in str(refused.value)


def test_a_part_review_is_refused_after_its_own_rules_pass() -> None:
    finding = "i_docker_images runs 'docker compose -f compose.qa.yaml pull --ignore-buildable-images'."

    def validate(data: dict) -> tuple[SimpleNamespace, dict[str, str]]:
        return proposal(*data["issues"]), {"compose.qa.yaml": "b" * 64}

    with pytest.raises(_ResponseReferenceError):
        _current_review_part(validate, {"issues": [finding]}, candidate=CANDIDATE, history=HISTORY)
    current = "c_qa_compose runs 'docker compose -f compose.qa.yaml up -d --wait web' first."
    assert _current_review_part(validate, {"issues": [current]}, candidate=CANDIDATE, history=HISTORY)[1] == {
        "compose.qa.yaml": "b" * 64}
