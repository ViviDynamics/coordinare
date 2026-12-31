"""427: a reply that is not one JSON object costs the model a turn, not the run.

Claude Sonnet sometimes closes a correct tool call with a stray code fence. The strict
decoder still rejects that reply, and nothing in it is acted on, but the phase answers it
with a correction instead of ending discovery.

Since 376 the correction is the phase's schema repair: the rejected reply goes back with
its validation error, and the attempt allows ``max_schema_repairs`` of them in total
rather than one in a row. Every reply the decoder rejects is corrected that way, a
duplicate key or an unsupported tool included, because none of it is acted on.
"""
from __future__ import annotations

import copy
import hashlib
import json

import pytest
from coordinare_service_inference.environment.models import ExecutionCapabilities

from coordinare.services.environment_admission import UNREAD_ECHO_CHARS
from coordinare.services.environment_attempt import AttemptBudget
from coordinare.services.environment_discovery import DiscoveryLimits, EnvironmentDiscoveryError
from tests.unit.env_manifest_fixture import manifest_proposal
from tests.unit.scope_chat_fixture import discover_with_fixture_scope

SOURCE = "Use the unfamiliar zog tool: zog --version must report 7."
PATH = "nested/how-to.zog"
COMMIT = "a" * 40
FENCED = json.dumps({"tool": "read_file", "path": PATH}) + "\n```"
SELF_CORRECTED = FENCED + '\n\nCorrection: one JSON object only.\n\n{"tool":"read_file","path":"other/evidence"}'

CAPABILITIES = ExecutionCapabilities(schema_version=1, image_ref="trusted/global@sha256:" + "a" * 64,
    platform="linux/x86_64", cache_mount_path="/devenv/suite", install_network="enabled", verify_network="disabled")
INVENTORY_DIGEST = hashlib.sha256(json.dumps(sorted([PATH, "other/evidence"]), separators=(",", ":")).encode()).hexdigest()


def candidate():
    return {
        "inventory_digest": INVENTORY_DIGEST, "capabilities_digest": CAPABILITIES.digest(),
        "schema_version": 1, "policy_version": "351-v1", "symphony_name": "suite",
        "source_commit": COMMIT, "inputs": {PATH: hashlib.sha256(SOURCE.encode()).hexdigest()},
        "requirements": [{"id": "tool", "description": "zog version 7", "source": PATH, "checks": ["version"], "required": True}],
        "install": [], "checks": [{"id": "version", "argv": ["zog", "--version"], "required": True}],
        "activation": {"path": [], "env": {}}, "services": [], "empty_reason": None,
    }


class Replies:
    """Answers each call with the next scripted reply, recording what it was sent."""

    def __init__(self, *replies: str):
        self.replies = list(replies)
        self.calls: list[list[dict[str, str]]] = []

    async def __call__(self, messages):
        self.calls.append(copy.deepcopy(messages))
        return self.replies.pop(0)


READ = json.dumps({"tool": "read_file", "path": PATH})
MANIFEST = json.dumps({"manifest": manifest_proposal(candidate())})
ASSESSMENT = json.dumps({"assessment": {
    "findings": [], "decisions": [], "capability_unavailable": False,
    "verdict": "accept", "rationale": "Evidence covers documented constraints", "sources": [PATH],
}})


async def discover(chat, **kwargs):
    """Discovery and review over two files. The scope stages are answered by the shared fixture, so ``chat`` gets
    the discovery and review calls only."""
    reads: list[str] = []

    async def fetch(path):
        reads.append(path)
        return SOURCE if path == PATH else "additional evidence"
    result = await discover_with_fixture_scope(symphony_name="suite", commit=COMMIT,
        paths=[PATH, "other/evidence"], fetch=fetch, chat=chat, capabilities=CAPABILITIES, **kwargs)
    return result, reads


def correction(messages: list[dict[str, str]]) -> dict:
    """The correction a rejected reply was answered with: the last user turn of the next call."""
    assert messages[-1]["role"] == "user"
    return json.loads(messages[-1]["content"])


@pytest.mark.asyncio
@pytest.mark.parametrize("bad", [FENCED, SELF_CORRECTED, "Here is the call: " + READ, "not json at all"])
async def test_one_malformed_discovery_reply_is_answered_with_a_correction(bad):
    chat = Replies(bad, READ, MANIFEST, READ, ASSESSMENT)
    (manifest, accepted), reads = await discover(chat)
    assert accepted.verdict == "accept"
    assert manifest.inputs == {PATH: hashlib.sha256(SOURCE.encode()).hexdigest()}
    # Nothing in the rejected reply was acted on: the self-corrected tail named another file.
    assert "other/evidence" not in reads
    assert chat.calls[1][-2] == {"role": "assistant", "content": bad}
    feedback = correction(chat.calls[1])
    [error] = feedback["validation_errors"]
    assert error["code"] == "invalid_json_envelope"
    assert "one JSON object" in error["guidance"]


@pytest.mark.asyncio
async def test_one_malformed_review_reply_is_answered_with_a_correction():
    chat = Replies(READ, MANIFEST, READ, FENCED, ASSESSMENT)
    (_, accepted), _ = await discover(chat)
    assert accepted.verdict == "accept"
    assert chat.calls[4][-2] == {"role": "assistant", "content": FENCED}
    assert correction(chat.calls[4])["validation_errors"][0]["code"] == "invalid_json_envelope"


@pytest.mark.asyncio
async def test_malformed_replies_beyond_the_repair_allowance_end_discovery():
    chat = Replies(FENCED, FENCED, READ, MANIFEST)
    with pytest.raises(EnvironmentDiscoveryError, match="schema repair limit exceeded") as caught:
        await discover(chat, limits=DiscoveryLimits(max_schema_repairs=1))
    assert len(chat.calls) == 2
    # Operators see the public error type, as for every other discovery failure.
    assert type(caught.value) is EnvironmentDiscoveryError
    assert caught.value.code == "attempt_schema_limit"


@pytest.mark.asyncio
async def test_malformed_review_replies_beyond_the_repair_allowance_end_review():
    chat = Replies(READ, MANIFEST, FENCED, FENCED, ASSESSMENT)
    with pytest.raises(EnvironmentDiscoveryError, match="schema repair limit exceeded"):
        await discover(chat, limits=DiscoveryLimits(max_schema_repairs=1))
    assert len(chat.calls) == 4


@pytest.mark.asyncio
async def test_the_repair_allowance_is_counted_across_the_attempt():
    # Two corrections with a good reply between them are both within the default allowance of two.
    budget = AttemptBudget()
    chat = Replies(FENCED, READ, FENCED, MANIFEST, READ, ASSESSMENT)
    (_, accepted), _ = await discover(chat, budget=budget)
    assert accepted.verdict == "accept"
    assert budget.schema_repairs == 2
    # A good reply between them does not earn a third.
    chat = Replies(FENCED, READ, FENCED, READ, FENCED, MANIFEST, READ, ASSESSMENT)
    with pytest.raises(EnvironmentDiscoveryError, match="schema repair limit exceeded"):
        await discover(chat)
    assert len(chat.calls) == 5


@pytest.mark.asyncio
async def test_corrections_count_toward_the_model_call_limit():
    clean = Replies(READ, MANIFEST, READ, ASSESSMENT)
    budget = AttemptBudget()
    await discover(clean, budget=budget)
    needed = budget.calls_completed
    await discover(Replies(READ, MANIFEST, READ, ASSESSMENT), budget=AttemptBudget(max_calls=needed))
    # The same run with one corrected reply needs one call more than the limit allows.
    with pytest.raises(EnvironmentDiscoveryError, match="call limit"):
        await discover(Replies(FENCED, READ, MANIFEST, READ, ASSESSMENT), budget=AttemptBudget(max_calls=needed))


@pytest.mark.asyncio
@pytest.mark.parametrize(("reply", "code"), [
    ('{"tool":"list_files","tool":"list_files"}', "duplicate_json_key"),
    ('["tool"]', "invalid_json_envelope"),
    ('{"tool":"list_files","n":' + "9" * 5000 + "}", "invalid_json_envelope"),
    ('{"tool":"execute","argv":["touch","bad"]}', "unsupported_envelope"),
], ids=["duplicate-key", "not-an-object", "over-long-integer", "unsupported-tool"])
async def test_every_other_rejected_reply_is_corrected_and_never_acted_on(reply, code):
    chat = Replies(reply, READ, MANIFEST, READ, ASSESSMENT)
    (_, accepted), reads = await discover(chat)
    assert accepted.verdict == "accept"
    assert "other/evidence" not in reads
    assert correction(chat.calls[1])["validation_errors"][0]["code"] == code


@pytest.mark.asyncio
async def test_an_oversize_reply_still_ends_discovery_at_once():
    limits = DiscoveryLimits(max_output_bytes=16 * 1024)
    chat = Replies(" " * (limits.max_output_bytes + 1), READ, MANIFEST, READ, ASSESSMENT)
    with pytest.raises(EnvironmentDiscoveryError, match="output limit exceeded"):
        await discover(chat, limits=limits)
    assert len(chat.calls) == 1


@pytest.mark.asyncio
async def test_a_large_rejected_reply_is_echoed_bounded():
    big = MANIFEST + "\n```" + " " * 200_000
    chat = Replies(READ, big, MANIFEST, READ, ASSESSMENT)
    (_, accepted), _ = await discover(chat)
    assert accepted.verdict == "accept"
    echoed = chat.calls[2][-2]
    assert echoed["role"] == "assistant"
    assert big.startswith(echoed["content"])
    assert len(echoed["content"]) <= UNREAD_ECHO_CHARS


@pytest.mark.asyncio
async def test_a_readable_rejected_reply_is_echoed_whole():
    # A reply that parsed and failed a rule is returned in full: its correction may patch it in place.
    unsupported = json.dumps({"tool": "execute", "argv": ["touch", "x" * (2 * UNREAD_ECHO_CHARS)]})
    chat = Replies(unsupported, READ, MANIFEST, READ, ASSESSMENT)
    await discover(chat)
    assert chat.calls[1][-2] == {"role": "assistant", "content": unsupported}
