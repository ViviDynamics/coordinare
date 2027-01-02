"""148: the chained command redactor stays linear on adversarial input."""
from __future__ import annotations

import pytest

from coordinare.lib.redaction import redact_command_text
from tests.unit.redaction_timing import (
    LARGE_CHARS,
    assert_redaction_scales_linearly,
    best_redaction_cpu_seconds,
)

# (repeated unit, a secret that must not survive in the output)
ADVERSARIAL = [
    ("curl -u a:b ", "a:b"),
    ("://a:b@", ":b@"),
    ("--password x ", "--password x"),
]


@pytest.mark.parametrize(("unit", "secret"), ADVERSARIAL)
def test_a_megabyte_of_adversarial_input_scales_linearly(unit: str, secret: str) -> None:
    assert_redaction_scales_linearly(unit)


@pytest.mark.parametrize(("unit", "secret"), ADVERSARIAL)
def test_every_repeat_is_redacted_at_a_megabyte(unit: str, secret: str) -> None:
    out = redact_command_text(unit * (LARGE_CHARS // len(unit)))
    assert secret not in out


def test_the_flood_record_costs_little_per_character() -> None:
    """A 4000 character record, the shape the activity flood test writes."""
    record = "1474 " + "z" * 4000
    per_char = best_redaction_cpu_seconds(record) / len(record)
    # Generous: a real regression (quadratic, or a new unbounded pass) shows up as orders of magnitude.
    assert per_char < 1e-4
