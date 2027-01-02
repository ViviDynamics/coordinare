"""Per-call output bounds, set by the caller that knows the phase and read by the transport.

Context variables keep each bound scoped to one awaited call without threading a parameter through every
transport signature. Transports apply the lower of their configured maximum and the cap, and a transport that
can stream stops a reply whose tail has degenerated into an exact repetition when the guard is on.
"""
from __future__ import annotations

import re
from contextvars import ContextVar

output_token_cap: ContextVar[int | None] = ContextVar('output_token_cap', default=None)
repetition_guard: ContextVar[bool] = ContextVar('repetition_guard', default=False)
# How long a call keeps retrying a provider outage (5xx, 429, dropped connection) after its first failure, beyond the
# transport's own few quick retries; 0 keeps only those.
provider_outage_seconds: ContextVar[float] = ContextVar('provider_outage_seconds', default=0.0)

# A reply whose last REPEAT_SPAN characters repeat with a period of at most MAX_PERIOD characters is degenerate:
# at least eight exact copies of the longest period, far beyond anything a JSON envelope repeats verbatim. A loop
# that only counts upward ("end-2538", "end-2539") repeats once digit runs are treated as equal, over twice the span.
REPEAT_SPAN = 2048
COUNTING_SPAN = 2 * REPEAT_SPAN
MAX_PERIOD = 256
DIGITS = re.compile(r'[0-9]+')
REPETITION_FINISH = 'repetition'


# Output caps (including hidden reasoning) where valid replies are far below the global maximum: a backstop for
# repetition the stream guard cannot see. Keyed by phase name, which both bootstrap routes share: the chat route sets
# the cap for each call (environment_response_schema.invoke_recorded) and the native route lowers each request's
# max_tokens to it (AgentModelConfig.for_phase). Largest valid replies in the low-effort regression captures: triage
# 4,875; scope authoring, review and revision 4,147; executable review 11,494; check authors 14,969. The
# executable author ('discovery') writes whole manifests of about 17 K and keeps the configured maximum: its largest
# native reply below the limit was 15,370 (nare-native-047), and it grows with the repository. The operation inventory
# reads one entry point per call; its largest native reply was 4,149 over 518 calls in three runs on two repositories.
OUTPUT_CAPS: dict[str, int] = {'scope_triage': 16384, 'scope_shard_author': 12288, 'scope_shard_review': 12288,
    'scope_merge_review': 12288, 'scope_revision': 12288, 'review': 24576, 'executable_checks': 24576,
    'scope_operation_inventory': 8192}

# The reasoning efforts the caps were measured at; None is a model without an effort setting. Hidden reasoning counts
# against the cap, and at medium effort valid native replies exceed it (nare-native-049: scope shard review 25,929,
# shard author 24,326, triage 16,421, revision 15,640, merge review 13,136), so the native route caps only these.
CAPPED_EFFORTS: frozenset[str | None] = frozenset({None, 'low'})


def phase_output_cap(phase: str) -> int | None:
    """The output cap for a phase, or None when the phase keeps the configured maximum."""
    return OUTPUT_CAPS.get(phase)


def capped(configured: int) -> int:
    cap = output_token_cap.get()
    return min(configured, cap) if cap is not None and cap > 0 else configured


def degenerate(text: str) -> bool:
    """True when the tail of ``text`` is one short span repeated, exactly or with only its numbers changing."""
    counting = DIGITS.sub('0', text[-(2 * COUNTING_SPAN):])
    return _periodic(text, REPEAT_SPAN) or _periodic(counting, COUNTING_SPAN)


def _periodic(text: str, span: int) -> bool:
    if len(text) < span + 1:
        return False
    tail = text[-span:]
    return any(tail == text[-span - period:-period] for period in range(1, min(MAX_PERIOD, len(text) - span) + 1))


# 416: 64000 output tokens is the cap the widest range of current models accepts (a larger max_tokens is refused
# outright by some). Environment discovery's output budget never exceeds it, on the chat route or the native one.
DISCOVERY_OUTPUT_TOKEN_CAP = 64_000
