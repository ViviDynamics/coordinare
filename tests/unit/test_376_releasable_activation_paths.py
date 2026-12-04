"""Dettmore scope-007: the repair moved install-ruby's prefix from {cache}/ruby-3.4.2 to {cache}/ruby. Activation was
outside the failure closure, so the merge put the old PATH entry back on every reply; activation_path_uncreated told
the author to remove it, sixteen corrections ran out and the attempt held. A PATH entry only closure installs create
belongs to them: the repair may drop it. Entries any other install creates stay frozen."""

from __future__ import annotations

import pytest
from coordinare_service_inference.environment.models import Command
from coordinare_service_inference.environment.static_rules import validate_static_rules

from coordinare.services.environment_attempt import EnvironmentDiscoveryError
from coordinare.services.environment_delta import DeltaPlan
from coordinare.services.environment_obligations import (
    guard_repair_diff,
    manifest_records,
    releasable_paths,
)
from coordinare.services.environment_repair_triage import ACTIVATION, triage_failure
from tests.unit.test_353_repair_freeze import build, cmd, failed

OLD_RUBY = "{cache}/ruby-3.4.2/bin"
NEW_RUBY = "{cache}/ruby/bin"


def _manifest():
    return build(
        install=[cmd("install-ruby", ["bash", "-c", "ruby-build 3.4.2 {cache}/ruby-3.4.2; mkdir -p {cache}/bin; "
                                                    "ln -s {cache}/ruby-3.4.2/bin/ruby {cache}/bin/ruby"]),
                 cmd("install-node", ["bash", "-c", "mkdir -p {cache}/node {cache}/bin; tar -xJf node.tar.xz -C {cache}/node; "
                                                    "ln -s {cache}/node/bin/node {cache}/bin/node"])],
        checks=[cmd("check-ruby", ["ruby", "-v"])],
        activation={"path": ["{cache}/bin", OLD_RUBY, "{cache}/node/bin"], "env": {"GEM_HOME": "{cache}/gems"}})


def _triage(manifest):
    triage = triage_failure(manifest, failed(manifest, "install-ruby", not_run=["install-node", "check-ruby"]))
    assert "install-ruby" in triage.closure_ids and "install-node" not in triage.closure_ids
    assert ACTIVATION not in triage.closure_ids
    return triage


def _moved_ruby(manifest, path):
    install = [item.model_copy(update={"argv": ["bash", "-c", "./configure --prefix={cache}/ruby && make install"]})
               if item.id == "install-ruby" else item for item in manifest.install]
    return manifest.model_copy(update={"install": install,
                                       "activation": manifest.activation.model_copy(update={"path": path})})


def test_only_entries_closure_installs_alone_create_are_releasable() -> None:
    manifest = _manifest()
    # {cache}/bin is also created by install-node, outside the closure; node's entry belongs to install-node alone.
    assert releasable_paths(manifest_records(manifest), _triage(manifest).closure_ids) == {OLD_RUBY}


def test_a_repair_may_drop_the_entry_its_moved_install_no_longer_creates() -> None:
    manifest = _manifest()
    repaired = _moved_ruby(manifest, ["{cache}/bin", "{cache}/node/bin", NEW_RUBY])
    guard_repair_diff(repaired, manifest, _triage(manifest))
    validate_static_rules(repaired.install, repaired.activation)


@pytest.mark.parametrize("dropped", ["{cache}/bin", "{cache}/node/bin"])
def test_an_entry_another_install_creates_stays_frozen(dropped: str) -> None:
    manifest = _manifest()
    path = [entry for entry in ["{cache}/bin", "{cache}/node/bin", NEW_RUBY] if entry != dropped]
    with pytest.raises(EnvironmentDiscoveryError) as refused:
        guard_repair_diff(_moved_ruby(manifest, path), manifest, _triage(manifest))
    assert refused.value.code == "repair_outside_closure" and ACTIVATION in str(refused.value)


def test_the_merge_no_longer_puts_back_a_released_entry() -> None:
    manifest = _manifest()
    plan = DeltaPlan(base=manifest, triage=_triage(manifest))
    base = plan.base_proposal()
    moved = _moved_ruby(manifest, [])
    install = [item.model_dump(mode="json", exclude_defaults=True) for item in moved.install]
    # The scope-007 reply: the new prefix first and the shared {cache}/bin after it, a reorder the guard refuses.
    candidate = {**base, "install": install, "activation": {"path": [NEW_RUBY, "{cache}/bin"], "env": {}}}

    restored = plan.restore_frozen(base, candidate)

    assert restored["activation"]["path"] == ["{cache}/bin", "{cache}/node/bin", NEW_RUBY]
    assert restored["activation"]["env"] == {"GEM_HOME": "{cache}/gems"}
    validate_static_rules([Command.model_validate(item) for item in restored["install"]],
                          moved.activation.model_validate(restored["activation"]))


def test_an_author_that_submits_no_path_keeps_every_entry() -> None:
    manifest = _manifest()
    plan = DeltaPlan(base=manifest, triage=_triage(manifest))
    base = plan.base_proposal()
    candidate = {**base, "activation": {"env": {}}}
    assert plan.restore_frozen(base, candidate)["activation"]["path"] == ["{cache}/bin", OLD_RUBY, "{cache}/node/bin"]
