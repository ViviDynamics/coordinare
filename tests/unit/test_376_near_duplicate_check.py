"""A new check that differs from an existing one only in output presentation is the same check.

Dettmore resume-012v: a rubycritic check failed on Permission denied, and the repair replaced it with
c00-rubycritic-spec's own command run with --format progress instead of --format documentation. Exact-content
duplicate detection let it through, and the run held with the real failure unrepaired.
"""
from __future__ import annotations

import pytest
from coordinare_service_inference.environment.models import Command
from coordinare_service_inference.environment.static_rules import (
    near_duplicate_pairs,
    presentation_key,
)

EXISTING = Command(id="c00-rubycritic-spec", argv=["bash", "-c", "set -euo pipefail; bundle exec rspec "
                   "spec/quality/rubycritic_profile_spec.rb --format documentation"])
REPLACEMENT = Command(id="c01-rubycritic-r2", argv=["bash", "-c", "set -euo pipefail; bundle exec rspec "
                      "spec/quality/rubycritic_profile_spec.rb --format progress"])


def test_the_incident_replacement_is_refused_as_a_near_duplicate():
    assert near_duplicate_pairs([EXISTING, REPLACEMENT], {"c01-rubycritic-r2"}) == [
        ("c00-rubycritic-spec", "c01-rubycritic-r2")]


@pytest.mark.parametrize("script", [
    "bundle exec rspec spec/a_spec.rb --format=progress",
    "set -e && bundle exec rspec spec/a_spec.rb --color",
    "bundle exec rspec spec/a_spec.rb --verbose; ",
])
def test_presentation_flags_shell_options_and_separators_do_not_matter(script):
    base = Command(id="a", argv=["bash", "-c", "set -euo pipefail; bundle exec rspec spec/a_spec.rb"])
    assert presentation_key(Command(id="b", argv=["bash", "-c", script])) == presentation_key(base)


@pytest.mark.parametrize("script", [
    "bundle exec rspec spec/b_spec.rb",  # another target
    "bundle exec rspec spec/a_spec.rb --tag slow",  # another selection
    "bundle exec rspec spec/a_spec.rb || true",  # another exit meaning
])
def test_a_different_target_or_meaning_is_not_a_near_duplicate(script):
    base = Command(id="a", argv=["bash", "-c", "set -euo pipefail; bundle exec rspec spec/a_spec.rb"])
    assert near_duplicate_pairs([base, Command(id="b", argv=["bash", "-c", script])], {"b"}) == []


def test_two_checks_that_both_already_ran_are_left_as_they_stand():
    assert near_duplicate_pairs([EXISTING, REPLACEMENT], set()) == []


def test_a_retired_check_may_be_replaced_by_its_own_corrected_command():
    retired = Command(id="version", argv=["zog", "--version"], required=False)
    assert near_duplicate_pairs([retired, Command(id="version-r1", argv=["zog", "--version", "--quiet"])],
                                {"version-r1"}) == []


def test_two_new_checks_are_left_as_they_stand():
    """Dettmore native-021: in a first build two check groups each wrote this sample for their own criterion; neither
    could see or answer the other's, and the build held. Nothing ran, so neither is a stand-in."""
    assert near_duplicate_pairs([EXISTING, REPLACEMENT], {"c00-rubycritic-spec", "c01-rubycritic-r2"}) == []


def test_a_new_check_listed_first_is_still_named_as_the_new_one():
    assert near_duplicate_pairs([REPLACEMENT, EXISTING], {"c01-rubycritic-r2"}) == [
        ("c00-rubycritic-spec", "c01-rubycritic-r2")]
