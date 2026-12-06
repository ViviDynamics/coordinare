"""Narrow execution repair (issue 376, maintainer ruling 2026-12-06).

A small execution repair re-authors only the parts that hold failed checks, or the global part when a failed record or
its root cause is global (repair_parts). Every other part stays pinned exactly as reviewed: no author is offered it,
and the merge uses it as it was. Independent review still judges the whole merged candidate.

A pinned part joins the re-authored set only by an explicit expansion, recorded with its reason:

- ``stale``: the new global part no longer admits the carried part (DividedConstruction.admits), for example because
  it maps or depends on a global check the global author retired or renamed;
- ``merge_error``: a merge error names records of the part and of no re-authored part, so no re-authored author can
  correct it; for the global part, a merge error that names no check group at all;
- ``review_finding``: an open review finding names the part, which must then answer it (the global author answers
  every open finding).

Each round's re-authored and pinned parts are kept on the attempt budget (``repair_rounds``), persisted in the repair
journal and shown in the attempt summary. Parts are named by check group prefix or ``global``: daemon values only.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Literal

from coordinare.services.environment_repair_triage import part_of

if TYPE_CHECKING:
    from collections.abc import Collection, Iterable, Mapping

    from coordinare.services.environment_attempt import AttemptBudget

# The latest rounds kept in the journal; a long attempt keeps its most recent repairs.
MAX_REPAIR_ROUNDS = 64
Expansion = Literal['stale', 'merge_error', 'review_finding']


def part_name(prefix: str) -> str:
    """The part a prefix belongs to: a split remainder (c00a-) is its group's (c00-), anything unprefixed is global."""
    return part_of(prefix)


def part_names(prefixes: Iterable[str]) -> set[str]:
    return {part_name(prefix) for prefix in prefixes}


@dataclass(frozen=True)
class RepairRound:
    """One repair round: the delta or the full repair, its stage (``construction`` for the round that authors the
    repair, ``merge-N`` for a merge correction round), the parts it re-authored and the expansions it made."""

    path: Literal['delta', 'full']
    stage: str
    reauthored: Collection[str]
    expanded: Mapping[str, Expansion] = field(default_factory=dict)


def note_round(budget: AttemptBudget, parts: Collection[str], repair_round: RepairRound) -> None:
    """Record one repair round: which of ``parts`` were re-authored, which stayed pinned, and why each expansion was made."""
    universe = part_names(parts)
    authored = part_names(repair_round.reauthored) & universe
    entry = {'execution_repair': budget.execution_repairs, 'path': repair_round.path, 'stage': repair_round.stage,
             'reauthored': sorted(authored), 'pinned': sorted(universe - authored),
             **({'expanded': dict(sorted(repair_round.expanded.items()))} if repair_round.expanded else {})}
    budget.repair_rounds = [*budget.repair_rounds, entry][-MAX_REPAIR_ROUNDS:]
