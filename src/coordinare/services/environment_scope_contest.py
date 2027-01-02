"""What a reviewed scope left out, as the executable review sees it, and the one way that review may contest it.

Dettmore native-055 (maintainer ruling 2027-01-01): executable reviewers were never shown what the reviewed scope had
excluded. A reviewer that found an excluded workflow uncovered raised a coverage finding that no manifest author could
resolve, and the attempt spent its revisions on it. The reviewer is now shown the exclusions and the manifest owes them
nothing. An exclusion it judges wrong is contested by identifier only, never by a finding: the scope is reopened for
its own independent reviewer to rule, once in an attempt.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from coordinare_service_inference.environment.models import MAX_SCOPE_CONTESTS

if TYPE_CHECKING:
    from collections.abc import Collection, Iterable, Sequence

    from coordinare_service_inference.environment.scope import ScopeDefinition

    from coordinare.services.environment_attempt import AttemptBudget

# Entries shown to one reviewer. An entry past the bound is not shown and so cannot be contested.
EXCLUSIONS_SHOWN = 200

EXCLUSIONS_NOTE = (
    ' scope_exclusions lists what the independently reviewed scope left out: operations its entry points declare that '
    'were excluded with a reason, and areas judged unrelated and left unread. The manifest owes these nothing. A '
    'missing requirement, install or check for one is not a finding, and neither is a command of an excluded '
    'operation that would fail: never raise a finding about one. If a source you read shows an exclusion is itself '
    'wrong and scope_exclusions.contest is open, add its id to scope_contests in your assessment. Your verdict, '
    'findings and decisions still judge the manifest as it is, against the criteria it has; the daemon reopens '
    'independent scope review to rule on the contested ids, once in an attempt. When contest is closed the '
    'exclusions are final and scope_contests stays empty. ')
CONTEST_REVIEW_NOTE = (
    ' exclusion_contests lists excluded operations and unread areas that an executable review contests. Judge each by '
    'the rules above: raise a coverage finding that cites the operation\'s entry-point file, or a file you read '
    'inside the area, only when its exclusion does not hold. Such a finding needs no other new ground. Otherwise raise '
    'nothing for it, and it stays excluded. ')


@dataclass(frozen=True)
class ContestRules:
    """What one review part may name in scope_contests: the shown exclusions, and only while the contest is open."""

    ids: frozenset[str]
    open: bool


def _shown(definition: ScopeDefinition) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    operations = [{'id': operation.id, 'source': operation.source, 'name': operation.name, 'reason': operation.reason}
                  for operation in getattr(definition, 'operations', ()) if operation.decision == 'excluded']
    areas = [{'id': item.path, 'files': item.files} for item in getattr(definition, 'exclusions', ())]
    return operations[:EXCLUSIONS_SHOWN], areas[:EXCLUSIONS_SHOWN]


def contest_open(budget: AttemptBudget) -> bool:
    """One contest in an attempt, while a scope review is left to rule on it and no execution repair is under way."""
    return (not budget.exclusion_rulings and not budget.exclusion_contests and not budget.repair_delta
            and budget.repair_triage is None and budget.scope_revisions < budget.max_scope_revisions)


def contest_rules(definition: ScopeDefinition, budget: AttemptBudget, *, allowed: bool = True) -> ContestRules:
    operations, areas = _shown(definition)
    return ContestRules(frozenset(item['id'] for item in [*operations, *areas]), allowed and contest_open(budget))


def exclusions_packet(definition: ScopeDefinition, budget: AttemptBudget, *, allowed: bool = True) -> dict[str, Any]:
    """The reviewed scope's exclusions for an executable review part; nothing when the scope excluded nothing."""
    operations, areas = _shown(definition)
    if not operations and not areas:
        return {}
    ruled = set(budget.exclusion_rulings)
    return {'scope_exclusions': {
        'contest': 'open' if allowed and contest_open(budget) else 'closed',
        'operations': [{**item, 'ruled': True} if item['id'] in ruled else item for item in operations],
        'areas': [{**item, 'ruled': True} if item['id'] in ruled else item for item in areas]}}


def contest_errors(contests: Sequence[str], rules: ContestRules | None) -> list[dict[str, Any]]:
    """Feedback a reviewer can correct. Its own text is never echoed: the valid identifiers are listed instead."""
    if not contests:
        return []
    location = ['assessment', 'scope_contests']
    if rules is None or not rules.open:
        return [{'code': 'review_contest_closed', 'location': location,
                 'guidance': 'The scope\'s exclusions are final in this review. Leave scope_contests empty and judge '
                             'the manifest against the criteria it has.'}]
    if len(set(contests)) != len(contests) or len(contests) > MAX_SCOPE_CONTESTS or not set(contests) <= rules.ids:
        return [{'code': 'review_contest_invalid', 'location': location, 'contestable_ids': sorted(rules.ids),
                 'guidance': f'scope_contests names at most {MAX_SCOPE_CONTESTS} ids, each once, copied from '
                             'scope_exclusions.operations or scope_exclusions.areas.'}]
    return []


def pending_contests(contests: Collection[str], definition: ScopeDefinition, budget: AttemptBudget) -> list[str]:
    """The contested ids a scope review has still to rule on: shown exclusions of this scope, not ruled before."""
    rules = contest_rules(definition, budget)
    return sorted(identifier for identifier in set(contests)
                  if identifier in rules.ids and identifier not in budget.exclusion_rulings)


def contested(definition: ScopeDefinition, budget: AttemptBudget | None) -> list[dict[str, Any]]:
    """The contested exclusions as the scope's reviewer is shown them: daemon-held identifiers and records only."""
    if budget is None or not budget.exclusion_contests:
        return []
    named = set(budget.exclusion_contests)
    operations = [{'id': operation.id, 'source': operation.source, 'name': operation.name, 'reason': operation.reason}
                  for operation in definition.operations if operation.id in named and operation.decision == 'excluded']
    areas = [{'id': item.path, 'files': item.files} for item in definition.exclusions if item.path in named]
    return [*operations, *areas]


def contest_grounds(sources: Collection[str], definition: ScopeDefinition, budget: AttemptBudget | None) -> bool:
    """Whether a scope finding citing these sources answers a contest: the entry-point file of a contested operation,
    or a file inside a contested area. Such a finding needs no other new ground after an acceptance."""
    entries = contested(definition, budget)
    files = {item['source'] for item in entries if 'source' in item}
    areas = [item['id'].rstrip('/') for item in entries if 'source' not in item]
    return any(path in files or any(path == area or path.startswith(area + '/') for area in areas) for path in sources)


def settle_contests(budget: AttemptBudget) -> None:
    """An accepting scope review has ruled on every contested exclusion: none can be contested again."""
    if budget.exclusion_contests:
        budget.exclusion_rulings = sorted({*budget.exclusion_rulings, *budget.exclusion_contests})
        budget.exclusion_contests = []


@dataclass(frozen=True)
class ExclusionOffer:
    """What one executable review round shows its parts of the scope's exclusions, and what they may contest."""

    definition: ScopeDefinition
    budget: AttemptBudget
    packet: dict[str, Any]
    rules: ContestRules | None

    @property
    def note(self) -> str:
        return EXCLUSIONS_NOTE if self.packet else ''

    @property
    def ids(self) -> list[str] | None:
        return sorted(self.rules.ids) if self.rules is not None and self.rules.open else None

    def pending(self, contests: Iterable[Sequence[str]]) -> list[str]:
        """The contests this round's parts raised that a scope review has still to rule on."""
        if self.ids is None:
            return []
        return pending_contests({identifier for part in contests for identifier in part}, self.definition, self.budget)


def exclusion_offer(definition: ScopeDefinition, budget: AttemptBudget, *, shown: bool) -> ExclusionOffer:
    """A repair's review is shown none: it judges what the repair changed, and the reviewed scope stands."""
    packet = exclusions_packet(definition, budget) if shown else {}
    return ExclusionOffer(definition, budget, packet, contest_rules(definition, budget) if packet else None)
