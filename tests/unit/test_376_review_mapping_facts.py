"""Review parts see every criterion's mapping as daemon-computed facts (Jason, 2026-12-11).

Dettmore native-011: F0001 named six criteria owned by check group c01 but was routed, by its affected ids, to the c00
review part, which is shown only c00's mappings. Round 5's reviewer reported the six absent from criterion_checks,
reopened the finding rounds 2 to 4 had resolved, and a coverage revision went to a part that already mapped them.
"""
from __future__ import annotations

from types import SimpleNamespace

from coordinare.services.environment_delta import standing_view
from coordinare.services.environment_shard_construction import criterion_mapping_facts


def _manifest(checks: list[dict], mapping: dict[str, list[str]]) -> SimpleNamespace:
    return SimpleNamespace(criterion_checks=mapping, model_dump=lambda **_kwargs: {'checks': checks})


def test_the_facts_hold_every_parts_mapping_and_only_truly_unmapped_required_criteria() -> None:
    manifest = _manifest([{'id': 'c00-rubocop'}, {'id': 'c01-rspec-sample'}, {'id': 'c01-old', 'required': False},
                          {'id': 'c01-scoped', 'scope': ['ci']}],
                         {'S1': ['c00-rubocop'], 'S2': ['c01-rspec-sample'], 'S3': ['c01-old', 'c01-scoped']})
    facts = criterion_mapping_facts(manifest, ['S1', 'S2', 'S3', 'S4'])
    assert facts['criterion_mapping_facts']['criterion_checks'] == {
        'S1': ['c00-rubocop'], 'S2': ['c01-rspec-sample'], 'S3': ['c01-old', 'c01-scoped']}
    # S3 maps only an unrequired and a scoped check; S4 is not mapped at all.
    assert facts['criterion_mapping_facts']['unmapped_required_criteria'] == ['S3', 'S4']
    assert 'another part owns is mapped there' in facts['criterion_mapping_facts_note']


def test_another_parts_mapping_change_leaves_a_parts_standing_alone() -> None:
    one = criterion_mapping_facts(_manifest([{'id': 'c01-a'}], {'S2': ['c01-a']}), ['S2'])
    two = criterion_mapping_facts(_manifest([{'id': 'c01-b'}], {'S2': ['c01-b']}), ['S2'])
    shared = {'global_part': {'checks': 1}}
    assert standing_view({**shared, **one}) == standing_view({**shared, **two}) == shared
