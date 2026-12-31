"""Ordering of independent check authors that share a live service."""
from __future__ import annotations

import re
from typing import TYPE_CHECKING

from coordinare_service_inference.environment.static_rules import _program, _segments

if TYPE_CHECKING:
    from collections.abc import Iterator, Sequence

    from coordinare_service_inference.environment.models import Command, ShardChecks


_LOOPBACK = re.compile(r'(https?://(?:localhost|127\.0\.0\.1|\[::1\]):(\d{1,5}))(/[^?#]*)?(?:[?#].*)?')
# One author's checks are already in its own order. Only two or more parts can be scheduled around each other.
_MIN_INTERLEAVED_PARTS = 2


def loopback_calls(words: list[str]) -> Iterator[tuple[str, int, str]]:
    """Literal curl destinations only. Keep addresses and paths local to the analysis."""
    if words and words[0].rsplit('/', 1)[-1] == 'curl':
        for word in words[1:]:
            if match := _LOOPBACK.fullmatch(word):
                yield match[1], int(match[2]), (match[3] or '').rstrip('/')


def check_order(checks: Sequence[Command], *, after: dict[str, set[str]] | None = None) -> list[Command]:
    """Follow runner._commands, taking the first ready check each time, including optional checks."""
    pending = {check.id: check for check in checks}
    if len(pending) != len(checks):
        return list(checks)  # Leave collisions for admission.
    ordered = []
    while pending:
        ready = next((c for c in pending.values() if not any(dep in pending for dep in c.depends_on)
                      and (after is None or after[c.id].isdisjoint(pending))), None)
        if ready is None:
            return list(checks)  # Never break a dependency to honour a scheduling preference.
        ordered.append(pending.pop(ready.id))
    return ordered


def _access(check: Command, health: set[str], siblings: set[str]) -> tuple[str, str, bool] | None:
    """Recognise a first read or a control script ending in an explicit reset on one service."""
    external = set(check.depends_on) - siblings
    if not check.required or check.scope or len(external) != 1 or not external <= health:
        return None
    service, = external
    origin = ''
    control_only = True
    reset = False
    for segment in _segments(check):
        words = _program(segment)
        if not words or words[0] == 'set':
            continue
        calls = list(loopback_calls(words))
        if len(calls) != 1:
            control_only = False
            continue
        address, _, path = calls[0]
        if origin and origin != address:
            return None
        if path in {'/health', '/healthz'}:
            continue
        post = '-XPOST' in words or any(words[i] in {'-X', '--request'} and words[i + 1] == 'POST'
                                        for i in range(1, len(words) - 1))
        if not post:
            # Only ordinary GETs. Data, uploads, configuration and unknown options are ambiguous.
            if not origin and path and all(re.fullmatch(r'-[fsSLu]+', w) for w in words[1:] if w.startswith('-')):
                return service, address, False
            return None
        origin = address
        reset = path in {'/__reset__', '/reset'}
        if not reset and not re.fullmatch(r'/__\w+__', path):
            return None
    return (service, origin, True) if control_only and reset else None


def interleave_checks(parts: Sequence[ShardChecks], health: set[str]) -> list[Command]:
    """Let a peer inspect startup data before an independent reset, preserving each author's order.

    Check authors cannot name one another's IDs. Only the merge can schedule them together. These edges
    are local to assembling a candidate. Its actual commands and prerequisites still undergo full review.
    """
    checks = [c for part in parts for c in part.checks]
    if len(parts) < _MIN_INTERLEAVED_PARTS or not health:
        return checks
    reads: dict[tuple[str, str], list[tuple[int, str]]] = {}
    resets: dict[str, tuple[int, tuple[str, str]]] = {}
    after: dict[str, set[str]] = {}
    for index, part in enumerate(parts):
        siblings = {c.id for c in part.checks}
        previous: set[str] = set()
        for check in part.checks:
            after[check.id] = previous
            previous = {check.id}
            if access := _access(check, health, siblings):
                service, origin, reset = access
                if reset:
                    resets[check.id] = index, (service, origin)
                else:
                    reads.setdefault((service, origin), []).append((index, check.id))
    for identifier, (owner, endpoint) in resets.items():
        after[identifier].update(key for author, key in reads.get(endpoint, []) if author != owner)
    return check_order(checks, after=after) if resets else checks
