"""A check that replaces a retired check keeps the environment that check set.

Dettmore resume-012y: a timed-out seeds check was narrowed to one example under a new id without DATABASE_HOST and
DATABASE_PORT; Rails fell back to a local socket and the new check failed in 17 s.
"""
from __future__ import annotations

from types import SimpleNamespace

import pytest
from coordinare_service_inference.environment.models import Command
from pydantic_core import PydanticCustomError

from coordinare.services.environment_failure_class import refuse_dropped_replacement_env

ENV = {"DATABASE_HOST": "127.0.0.1", "DATABASE_PORT": "5439", "RAILS_ENV": "test"}
SEEDS = Command(id="c01-rspec-seeds-r1", env=ENV, argv=["bash", "-c", "set -euo pipefail; bundle exec rails db:prepare; "
                "bundle exec rspec spec/seeds/database_seeds_spec.rb --format documentation"])
SMOKE = ["bash", "-c", "set -euo pipefail; bundle exec rails db:prepare; bundle exec rspec "
         "spec/seeds/database_seeds_spec.rb:334 --format documentation"]


def manifest(*checks: Command, activation_env: dict | None = None):
    return SimpleNamespace(checks=list(checks), activation=SimpleNamespace(env=activation_env or {}))


def test_the_incident_replacement_without_the_database_settings_is_refused():
    with pytest.raises(PydanticCustomError) as caught:
        refuse_dropped_replacement_env(manifest(SEEDS.model_copy(update={"required": False}),
                                                Command(id="c02-rspec-seeds-smoke", argv=SMOKE)), manifest(SEEDS), {SEEDS.id})
    assert caught.value.type == "replacement_env_dropped"
    assert caught.value.context["command_id"] == "c02-rspec-seeds-smoke"
    assert caught.value.context["unavailable"] == ["DATABASE_HOST", "DATABASE_PORT", "RAILS_ENV"]


def test_a_replacement_that_carries_the_settings_or_gets_them_from_activation_is_allowed():
    retired = SEEDS.model_copy(update={"required": False})
    refuse_dropped_replacement_env(manifest(retired, Command(id="smoke", argv=SMOKE, env=ENV)), manifest(SEEDS), {SEEDS.id})
    refuse_dropped_replacement_env(manifest(retired, Command(id="smoke", argv=SMOKE), activation_env=ENV),
                                   manifest(SEEDS), {SEEDS.id})


def test_an_unrelated_new_check_is_not_a_replacement():
    other = Command(id="c02-lint", argv=["bash", "-c", "bundle exec rubocop app/models"])
    refuse_dropped_replacement_env(manifest(SEEDS.model_copy(update={"required": False}), other), manifest(SEEDS), {SEEDS.id})


def test_settings_assigned_in_the_replacements_own_script_count_as_set():
    script = ("export DATABASE_HOST=127.0.0.1 DATABASE_PORT=5439; RAILS_ENV=test bundle exec rspec "
              "spec/seeds/database_seeds_spec.rb:334")
    refuse_dropped_replacement_env(manifest(SEEDS.model_copy(update={"required": False}),
                                            Command(id="smoke", argv=["bash", "-c", script])), manifest(SEEDS), {SEEDS.id})


def test_a_check_that_failed_on_its_settings_may_have_them_changed():
    # nare-review-002: dropping a wrong UV_PROJECT_ENVIRONMENT was the repair; the check had not timed out.
    refuse_dropped_replacement_env(manifest(SEEDS.model_copy(update={"required": False}),
                                            Command(id="c02-rspec-seeds-smoke", argv=SMOKE)), manifest(SEEDS), set())


def test_timed_out_checks_are_read_from_the_last_execution():
    from coordinare.services.environment_failure_class import timed_out_checks

    rejected = [{"report": {"results": [
        {"id": "seeds", "required": True, "status": "indeterminate", "output": "...\ncommand timed out"},
        {"id": "crash", "required": True, "status": "fail", "output": "boom"}]}}]
    assert timed_out_checks(rejected) == {"seeds"}
