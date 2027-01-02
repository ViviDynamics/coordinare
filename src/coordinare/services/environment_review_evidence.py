"""Ground native executable approvals in the candidate, including indirect repairs."""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from functools import cached_property
from itertools import pairwise
from typing import TYPE_CHECKING, Any, TypedDict

from coordinare_service_inference.environment.models import environment_order
from coordinare_service_inference.environment.static_rules import (
    _INERT,
    _SHELLS,
    _program,
    _reachability,
    _ruby_programs,
    _script,
    _segments,
    _simple_commands,
    docker_compose_commands,
)

from coordinare.services.environment_check_order import check_order, loopback_calls
from coordinare.services.environment_findings import manifest_obligation_ids, refuse_finding
from coordinare.services.environment_image_builds import invokes_image_build, requires_image_build
from coordinare.services.environment_obligations import manifest_records, service_repairs
from coordinare.services.environment_repair_triage import ACTIVATION, depends_on_closure
from coordinare.services.environment_response_diagnostics import (
    exact_command_excerpt,
    root_fix_guidance,
)

if TYPE_CHECKING:
    from collections.abc import Collection, Iterator, Mapping

    from coordinare_service_inference.environment.models import (
        Command,
        CoverageAssessmentProposal,
        EnvironmentManifest,
    )
    from coordinare_service_inference.environment.runtime import RuntimeEndpoint
    from coordinare_service_inference.environment.scope import ScopeCriterion


RULE = (
    'To accept, give outcome_evidence keyed only by the criterion IDs in observation_counts. For each ID, '
    'return an array with exactly the stated number of entries. For each one-based position, select a command_id '
    'from the matching positions in eligible_commands for that criterion. Eligibility alone proves nothing. '
    'Repeat its command_id and excerpt with a separate explanation for each outcome it proves. First '
    'show how a required unscoped mapped check observes usability. Then account for each runtime_need in order '
    'with a mapped check, a required check mapped to no criterion, a required install, or service init/start/health. '
    'Give command_id, a short exact excerpt '
    'of its argv joined by spaces or one of its own env entries as NAME=value, and what it demonstrates. Quote only '
    'the command itself, never a file or script it runs. Verify the actual workflow, artifacts, and success '
    'conditions. A version, syntax check or open port alone cannot establish an end-to-end outcome. '
    'For each position in image_build_positions (one-based), cite the command building that image. '
    'For each position in compose_positions, cite a command that runs Docker Compose itself, not only its version '
    'or config. A position whose command_ids list is empty has no acceptable evidence in the candidate: revise '
    'with a finding that names the criterion. '
    'Only give criterion_rulings when required_criterion_ids is '
    'supplied. Each ruling has just criterion_id, verdict and rationale. If evidence is insufficient, revise with findings.'
)


def quotable_command(command: Command) -> str:
    """What an observation may quote from a command: its own env assignments in runner order, then its argv.

    Effort test 051: reviewers quoted RAILS_ENV=test from a check that sets it in env, and the argv-only comparison
    refused the quotation as absent from the command."""
    return ' '.join([*(f'{name}={command.env[name]}' for name in environment_order(command.env)), *command.argv])


_COMPOSE_NEED = re.compile(r'\bdocker[ -]compose\b', re.IGNORECASE)
# Subcommands that only report. None of them shows that Compose can run what the criterion needs it for.
_COMPOSE_REPORTS = frozenset({'version', 'config', 'ls', 'ps', 'images', 'logs', 'top', 'port', 'events'})


def requires_compose(need: str) -> bool:
    """A runtime need that names Docker Compose outright. Alternatives and negations stay with the reviewer.

    Effort test 051: run 047's manifest was accepted with a 'Docker Compose v2' need and a need for suites run through
    docker compose exec, while its only Compose command was a version report. Six of eight reviews caught it and two
    accepted, so the candidate, not the reviewer, now has to show a command that runs Compose."""
    return bool(_COMPOSE_NEED.search(need)
                and not re.search(r'\b(?:no|not|without|optional|or|instead|equivalent)\b', need, re.IGNORECASE))


def runs_compose(command: Command) -> bool:
    """A direct Compose invocation that does more than report, such as up, run, exec or build."""
    return any(action[0] not in _COMPOSE_REPORTS for _, action in docker_compose_commands(command))


def observation_count(criterion: ScopeCriterion) -> int:
    """One usability observation followed by one per runtime need, in contract order."""
    return 1 + len(criterion.runtime_needs)


class CommandChoices(TypedDict):
    positions: list[int]
    command_ids: list[str]


_HOST = re.compile(r'\b(?i:configured)\s+[`"\']?([A-Z][A-Z0-9_]*_HOST)\b')
_NON_CLIENTS = _INERT | _SHELLS | {'cd', 'docker', 'podman', 'nerdctl'}


def client_settings(criterion: ScopeCriterion) -> dict[int, list[str]]:
    """Only explicit client reachability obligations. Never infer names from a service or image."""
    settings = {}
    for position, need in enumerate(criterion.runtime_needs, start=2):
        hosts = _HOST.findall(need)
        if (len(hosts) != 1 or not re.search(r'\b(?:reachability|reachable|connectivity)\b', need, re.IGNORECASE)
                or re.search(r'\b(?:optional|not|no|without|or|instead)\b', need, re.IGNORECASE)):
            continue
        host = hosts[0]
        # Keep companion names only when the criterion explicitly groups them with that host.
        prefix = host.removesuffix('_HOST')
        group = re.search(rf'\b{host}(?:/{prefix}_(?:PORT|USER(?:NAME)?)\b)+', criterion.description)
        settings[position] = group[0].split('/') if group else [host]
    return settings


def _declared_env(activation: dict[str, str], command: Command) -> dict[str, str]:
    """Resolve whole-value references in runner order, without consulting the review process environment."""
    env: dict[str, str] = {}
    for layer in (activation, command.env):
        for name in environment_order(layer):
            value = layer[name]
            alias = re.fullmatch(r'\$\{([A-Za-z_][A-Za-z0-9_]*)\}', value)
            env[name] = env.get(alias[1], '') if alias else value
    return env


_RUBY_STDIN = re.compile(
    r"""[ \t]*((?:bundle[ \t]+exec[ \t]+)?ruby(?:[ \t]+-r[\w./-]+)*)[ \t]*<<[ \t]*(['"])([A-Za-z_]\w*)\2[ \t]*""",
)
# A shell given one script: the shell, its -c flag and the script.
_SHELL_SCRIPT_WORDS = 3
# A here-document has an opening line, at least one body line and its closing word.
_MIN_HEREDOC_LINES = 3


def _client_segments(command: Command) -> Iterator[list[str]]:
    """A single Ruby here-document can name a client. Never parse its body as shell commands."""
    argv = command.argv
    if (len(argv) != _SHELL_SCRIPT_WORDS or argv[0].rsplit('/', 1)[-1] not in _SHELLS or argv[1] not in {'-c', '-lc'}
            or '<<' not in argv[2]):
        yield from _segments(command)
        return
    lines = argv[2].rstrip('\n').split('\n')
    if re.fullmatch(r'[ \t]*set[ \t]+-(?:[eux]+|[eux]*o[ \t]+pipefail)[ \t]*', lines[0]):
        lines = lines[1:]
    if len(lines) < _MIN_HEREDOC_LINES or not (match := _RUBY_STDIN.fullmatch(lines[0])):
        return
    body = lines[1:-1]
    if lines[-1] == match[3] and match[3] not in body and any(line.strip() for line in body):
        yield match[1].split()


def _assignments(words: list[str]) -> Iterator[tuple[str, str]]:
    for word in words:
        name, separator, value = word.partition('=')
        if separator:
            yield name, value


def _client_check(command: Command, activation: dict[str, str], names: list[str],
                  endpoints: list[RuntimeEndpoint]) -> bool:
    """A possible carrier client, not proof that the program actually uses the settings."""
    inherited = _declared_env(activation, command)
    for words in _client_segments(command):
        program = _program(words)
        if words[0] == 'export':
            inherited.update(_assignments(words[1:]))
            continue
        if not program or program[0].rsplit('/', 1)[-1] in _NON_CLIENTS:
            continue
        if _reachability(program):
            continue
        env = inherited.copy()
        env.update(_assignments(words[:-len(program)]))
        if not all(env.get(name) for name in names):
            continue
        host = env[names[0]]
        port = next((env[name] for name in names if name.endswith('_PORT')), None)
        if any(host in {endpoint.bind_address, 'localhost'} and (port is None or port == str(endpoint.outer_port))
               for endpoint in endpoints):
            return True
    return False


class ApprovalRequirements(TypedDict):
    observation_counts: dict[str, int]
    eligible_commands: dict[str, list[CommandChoices]]
    root_changes: dict[str, list[str]]
    image_build_positions: dict[str, list[int]]
    image_build_commands: list[str]
    compose_positions: dict[str, list[int]]
    compose_commands: list[str]
    client_settings: dict[str, dict[int, list[str]]]
    instruction: str


def _removes_without_volumes(words: list[str]) -> bool:
    if words[:2] not in (['docker', 'rm'], ['podman', 'rm']):
        return False
    return not any(arg == '--volumes' or re.fullmatch('-[fv]*v[fv]*', arg) for arg in words[2:])


# A container start names at least the runtime, run and an image.
_MIN_RUN_WORDS = 3


def _service_defaults(manifest: EnvironmentManifest) -> list[str]:
    """An activated login reaches a bare container. Its image may or may not initialize that account."""
    if not manifest.runtime:
        return []
    env = manifest.activation.env
    accounts = {key.rsplit('_', 1)[0] for key, value in env.items() if value and key.endswith(('_USERNAME', '_USER'))}
    ports = {str(endpoint.guest_port) for endpoint in manifest.runtime.endpoints for name in accounts
             if env.get(name + '_HOST') in {endpoint.bind_address, 'localhost'}
             and env.get(name + '_PORT') == str(endpoint.outer_port)}
    result = []
    for service in manifest.services:
        argv = service.start.argv
        if (not service.required or service.init or len(argv) < _MIN_RUN_WORDS
                or argv[0].rsplit('/', 1)[-1] not in {'docker', 'podman'} or argv[1] != 'run'
                or any(arg.startswith(('-e', '-v', '--env', '--volume', '--mount', '--secret', '--entrypoint'))
                       for arg in argv[2:])):
            continue
        for option, value in pairwise(argv[2:]):
            if option in {'-p', '--publish'} and ':' in value and value.partition(':')[0] in ports:
                result.append(service.start.id)
                break
    return result


def _relative_input_copy(command: Command, inputs: Collection[str]) -> bool:
    """Flag literal copies worth reviewing. The build may have created its own copy of the input."""
    directory = command.cwd
    for segment in _simple_commands(_script(command.argv), nested=False):
        words = _program(segment)
        if not words:
            continue
        if words[0] == 'cd':
            directory = words[-1]
        elif (words[0].rsplit('/', 1)[-1] == 'cp' and directory.split('/', 1)[0] in {'{cache}', '{scratch}'}
              and any(word.removeprefix('./') in inputs for word in words[1:-1] if not word.startswith('-'))):
            return True
    return False


def _compose_projects(command: Command, actions: Collection[str]) -> Iterator[tuple[tuple[str, ...], str]]:
    """Match only literal projects with the same working directory and ordered set of Compose files."""
    for options, action in docker_compose_commands(command):
        if action[0] not in actions or any(key == '--project-directory' for key, _ in options):
            continue
        names = [value for key, value in options if key in {'-p', '--project-name'}]
        files = [value for key, value in options if key in {'-f', '--file'}]
        if len(names) == 1 and re.fullmatch(r'[a-z0-9][a-z0-9_-]*', names[0]) and files and all(
                re.fullmatch(r'[\w./-]+', path) and path != '-' for path in files):
            yield (command.cwd, *files), names[0]


def _review_hints(check: Command, programs: list[list[str]], builds: Mapping[tuple[str, ...], set[str]],
                  provided: Collection[str]) -> list[str]:
    """What a reviewer is asked to verify about one visible required check."""
    hints = []
    if builds and any(files in builds and project not in builds[files]
                      for files, project in _compose_projects(check, {'up', 'run'})):
        hints.append('verify_compose_project')
    # An operator may supply these at execution. The reviewer's own environment is irrelevant.
    if any(key not in provided and value == '${' + key + '}' for key, value in check.env.items()):
        hints.append('verify_runtime_provider')
    if any(re.search(r"""\brequire[\s(]+['"]""", code) for words in programs for code in _ruby_programs(words)):
        hints.append('verify_ruby_load_paths')
    if any(words[:2] in (['docker', 'run'], ['podman', 'run']) and '--rm' not in words for words in programs):
        traps = [step for words in programs if len(words) > 1 and words[0] == 'trap'
                 for step in _simple_commands(words[1])]
        if any(_removes_without_volumes(words) for words in [*programs, *traps]):
            hints.append('verify_anonymous_volumes')
    return hints


def _check_context(manifest: EnvironmentManifest, visible: Collection[str] | None) -> dict[str, Any]:
    """Review hints only. Include other authors' shared state effects without forwarding URLs, headers or scripts."""
    hints: dict[str, list[str]] = {}
    users: dict[int, list[str]] = {}
    resets: dict[int, list[str]] = {}
    builds: dict[tuple[str, ...], set[str]] = {}
    for install in manifest.install:
        if install.required:
            for files, project in _compose_projects(install, {'build'}):
                builds.setdefault(files, set()).add(project)
    provided = {credential.name for credential in manifest.local_credentials}
    provided.update(key for key, value in manifest.activation.env.items() if value != '${' + key + '}')
    for check in check_order(manifest.checks):
        programs = [_program(words) for words in _segments(check)]
        for words in programs:
            for _, port, path in loopback_calls(words):
                users.setdefault(port, []).append(check.id)
                if path.rsplit('/', 1)[-1].strip('_').lower() == 'reset':
                    resets.setdefault(port, []).append(check.id)
        if not check.required or (visible is not None and check.id not in visible):
            continue
        if found := _review_hints(check, programs, builds, provided):
            hints.setdefault(check.id, []).extend(found)
    shared = [{'port': port, 'commands': list(dict.fromkeys(users[port])), 'resets': list(dict.fromkeys(ids))}
              for port, ids in resets.items() if len(set(users[port])) > 1
              and (visible is None or set(users[port]).intersection(visible))]
    return {**({'check_review': hints} if hints else {}), **({'shared_service_order': shared} if shared else {})}


def _repairs(previous: EnvironmentManifest, current: EnvironmentManifest,
             roots: Mapping[str, str]) -> dict[str, list[str]]:
    before, after = manifest_records(previous), manifest_records(current)
    changed = {key for key, value in after.commands.items() if before.commands.get(key) != value}
    services = service_repairs(before, after)
    environment = set(after.install_ids) & changed
    if before.activation != after.activation:
        environment.add(ACTIVATION)
    if previous.local_credentials != current.local_credentials:
        environment.add('local_credentials')
    if previous.runtime != current.runtime:
        environment.add('runtime')
    answers = {}
    for key, kind in roots.items():
        if key in before.commands and not before.commands[key].required:
            continue  # An already retired check cannot be rewritten.
        if kind == 'service':
            choices = services.get(key, set()) | (environment & {'runtime', 'local_credentials'})
        else:
            choices = environment | (set(depends_on_closure(current, [key])) & changed)
            if key not in before.install_ids and key != ACTIVATION:
                choices.update(changed & set(services))
        answers[key] = sorted(choices)
    return answers


@dataclass(frozen=True)
class ReviewRequirements:
    """One reviewer's obligations. Only the daemon decides which commands are eligible."""

    counts: dict[str, int]
    mapped: dict[str, set[str]]
    setup: set[str]
    commands: dict[str, str]
    repairs: dict[str, list[str]]
    image_build_positions: dict[str, list[int]]
    builders: set[str]
    connections: dict[str, dict[int, list[str]]]
    clients: dict[tuple[str, int], set[str]]
    permitted_manifest_ids: list[str]
    check_context: dict[str, Any] = field(default_factory=dict)
    # Required checks mapped to no criterion (the global part's own checks). Any criterion may cite one for a runtime
    # need, never for usability: it is the command that verifies the need, where an install only makes it possible.
    # Effort test 051: 10 of 11 ineligible citations named such a check at a runtime-need position.
    unmapped: set[str] = field(default_factory=set)
    compose_positions: dict[str, list[int]] = field(default_factory=dict)
    composers: set[str] = field(default_factory=set)

    @classmethod
    def for_manifest(cls, manifest: EnvironmentManifest, *, criteria: Collection[str] | None = None,
                     visible_checks: Collection[str] | None = None,
                     previous: EnvironmentManifest | None = None,
                     roots: Mapping[str, str] | None = None) -> ReviewRequirements:
        scope = manifest.scope_contract
        counts = {item.id: observation_count(item) for item in (scope.definition.criteria if scope else [])
                  if item.applicability == 'required' and (criteria is None or item.id in criteria)}
        checks = {item.id for item in manifest.checks if item.required and not item.scope}
        mapped = {key: checks.intersection(manifest.criterion_checks.get(key, [])) for key in counts}
        unmapped = checks.difference(*manifest.criterion_checks.values())
        setup = {item.id for item in manifest.install if item.required}
        setup.update(item.id for service in manifest.services if service.required for item in (service.init, service.start, service.health)
                     if item and item.required)
        records = manifest_records(manifest)
        commands = {key: quotable_command(cmd) for key, cmd in records.commands.items()}
        positions = {}
        compose = {}
        connections = {}
        clients = {}
        endpoints = manifest.runtime.endpoints if manifest.runtime else []
        for item in (scope.definition.criteria if scope else []):
            if item.id in counts:
                targets = [index for index, need in enumerate(item.runtime_needs, start=2) if requires_image_build(need)]
                if targets:
                    positions[item.id] = targets
                if targets := [index for index, need in enumerate(item.runtime_needs, start=2) if requires_compose(need)]:
                    compose[item.id] = targets
                if endpoints and (settings := client_settings(item)):
                    connections[item.id] = settings
                    for position, names in settings.items():
                        clients[item.id, position] = {
                            check.id for check in manifest.checks if check.id in mapped[item.id]
                            and _client_check(check, manifest.activation.env, names, endpoints)}
        builders = {key for key, cmd in records.commands.items() if positions and invokes_image_build(cmd)}
        composers = {key for key, cmd in records.commands.items() if compose and runs_compose(cmd)}
        if roots and previous is None:
            refuse_finding('Repair review needs the failed manifest.', code='repair_triage_stale')
        repairs = _repairs(previous, manifest, roots) if previous and roots else {}
        context = _check_context(manifest, visible_checks)
        # Only the undivided or global reviewer owns the installation commands.
        if not criteria:
            copies = [cmd.id for cmd in manifest.install if cmd.required and _relative_input_copy(cmd, manifest.inputs)]
            if copies:
                context['relative_input_copies'] = copies
            if defaults := _service_defaults(manifest):
                context['verify_service_defaults'] = defaults
        return cls(counts, mapped, setup, commands, repairs, positions, builders, connections, clients,
                   sorted(manifest_obligation_ids(manifest)), context, unmapped, compose, composers)

    def _eligible(self, key: str, position: int) -> set[str]:
        allowed = self.mapped[key] if position == 1 else self.mapped[key] | self.setup | self.unmapped
        if (key, position) in self.clients:
            allowed = allowed & self.clients[key, position]
        if position in self.image_build_positions.get(key, ()):
            allowed = allowed & self.builders
        return allowed & self.composers if position in self.compose_positions.get(key, ()) else allowed

    def _choices(self, key: str) -> list[CommandChoices]:
        # Reuse one list for equivalent positions. Repeating every install for every runtime need
        # can crowd the source evidence out of a divided review.
        groups: dict[frozenset[str], list[int]] = {}
        for position in range(1, self.counts[key] + 1):
            groups.setdefault(frozenset(self._eligible(key, position)), []).append(position)
        return [{'positions': positions, 'command_ids': sorted(ids)} for ids, positions in groups.items()]

    @cached_property
    def approval(self) -> ApprovalRequirements:
        """Share the same eligible IDs between the reviewer packet and local diagnostics."""
        return {
            'observation_counts': self.counts, 'root_changes': self.repairs,
            'eligible_commands': {key: self._choices(key) for key in self.counts},
            'image_build_positions': self.image_build_positions, 'image_build_commands': sorted(self.builders),
            'compose_positions': self.compose_positions, 'compose_commands': sorted(self.composers),
            'client_settings': self.connections,
            'instruction': RULE + ' ' + root_fix_guidance(has_roots=bool(self.repairs)),
        }

    def packet(self) -> dict[str, Any]:
        return {'permitted_manifest_ids': self.permitted_manifest_ids, 'approval_requirements': self.approval,
                **self.check_context}

    def _evidence_faults(self, proposal: CoverageAssessmentProposal) -> dict[str, tuple[tuple[str, ...], str]]:
        """Keep the full list for correction, plus a precise field and rule for the first failure."""
        bad: dict[str, tuple[tuple[str, ...], str]] = {}
        for key, count in self.counts.items():
            observations = proposal.outcome_evidence.get(key, [])
            if len(observations) != count:
                bad[key] = ((), 'wrong_observation_count')
                continue
            for index, observation in enumerate(observations):
                if observation.command_id not in self._eligible(key, index + 1):
                    bad[key] = ((str(index), 'command_id'), 'ineligible_command')
                elif not exact_command_excerpt(observation.excerpt, self.commands[observation.command_id]):
                    bad[key] = ((str(index), 'excerpt'), 'excerpt_not_in_command')
                elif not observation.demonstrates.strip():
                    bad[key] = ((str(index), 'demonstrates'), 'empty_explanation')
                else:
                    continue
                break
        return bad

    def _root_fix_faults(self, proposal: CoverageAssessmentProposal) -> dict[str, tuple[tuple[str, ...], str]]:
        unresolved: dict[str, tuple[tuple[str, ...], str]] = {}
        for key, choices in self.repairs.items():
            fix = proposal.root_fixes.get(key)
            if fix is None:
                unresolved[key] = ((), 'missing_root_fix')
            elif fix.changed_id not in choices:
                unresolved[key] = (('changed_id',), 'ineligible_root_change')
            elif not fix.reason.strip():
                unresolved[key] = (('reason',), 'empty_root_reason')
        return unresolved

    def validate(self, proposal: CoverageAssessmentProposal) -> None:
        if proposal.verdict != 'accept':
            return
        for index, ruling in enumerate(proposal.criterion_rulings):
            if ruling.verdict != 'accept':
                refuse_finding('Resolve every revise ruling before accepting.',
                               location=('assessment', 'criterion_rulings', str(index), 'verdict'),
                               rule='unresolved_criterion')
        bad = self._evidence_faults(proposal)
        if bad or proposal.outcome_evidence.keys() - self.counts.keys():
            key = next(iter(bad), '*')
            field, rule = bad.get(key, ((), 'unassigned_criterion'))
            refuse_finding(f'Invalid outcome_evidence for {list(bad)[:32]}. Follow observation_counts and quote eligible '
                           'candidate commands in order. Omit unassigned criteria or revise with findings.',
                           location=('assessment', 'outcome_evidence', key, *field), rule=rule)
        unresolved = self._root_fix_faults(proposal)
        if unresolved or proposal.root_fixes.keys() - self.repairs.keys():
            key = next(iter(unresolved), '*')
            field, rule = unresolved.get(key, ((), 'unassigned_root'))
            refuse_finding(f'Invalid root_fixes for {list(unresolved)[:32]}. Use exactly the roots in root_changes '
                           'and explain a listed correction for each. Revise if no correction addresses the failure.',
                           location=('assessment', 'root_fixes', key, *field), rule=rule)
