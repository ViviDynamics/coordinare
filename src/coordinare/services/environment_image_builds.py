"""An install that builds a container image no required check and no service starts.

Maintainer ruling 2026-12-06 (issue 376): such an install is refused back to its author as a correctable error. A check
that only confirms the image exists (docker image inspect, docker images, docker image ls, docker inspect) is not a use
of it. dettmore-scope-012 and resume-012f: the author built the application image in install-build-app-image
(``docker build -t dettmore-platform:local {repo}``), and the only thing that touched it was a required check running
``docker image inspect`` on it. The compose check started only the database service, whose compose definition is the
pgvector image with no build, and the database service ran pgvector directly. The build took 31 minutes in one run and
hit the 60 minute install limit in the other; a passing manifest for the same scope never built it.

The rule is deliberately narrow and leans towards keeping a build. Refusing a build the environment needs costs far
more than missing an unused one, so a build is refused only when every way the candidate could start its image is ruled
out. A build is kept whenever:

- any install, required check or service command runs or creates a container from one of its tags, or names a tag in
  any other way than building it or confirming it exists (``docker tag``, ``kind load``, ``IMAGE=...``);
- a compose ``up``, ``run``, ``create``, ``start`` or ``restart`` names no services, or names one that could be the
  image (below);
- any of those commands cannot be read (an unjudged shell construct, a variable that may hold the image, a cd into an
  unknown directory, an option this module does not know);
- another build in the candidate is kept, since that build may start from this one's image;
- a source file the authors read names one of its tags, or its Dockerfile in a subdirectory by path
  (_named_by_sources): the project may run or build that image itself through a script no command shows.

A project command a check runs (bundle exec rspec, bin/bench) is otherwise opaque: what it starts is known only through
the sources the authors read. Checking every such command as a possible use would disable the rule everywhere.

Compose services: compose files are read from the sources the authors already read, never fetched. A compose command
that names services is a use unless the compose files it loads are all known and read and, following depends_on, no
service it starts has a ``build`` key, an ``image`` equal to the built tag, an interpolated ``image`` or an
``extends``. The files a command loads are its ``-f`` files, or else every default compose and override file in its
directory (a superset of what compose loads, which can only add uses), and a ``.env`` there must be read too, since it
may set COMPOSE_FILE. Without the files the command counts as a use. resume-012f is refused only because its authors
read docker-compose.yml, whose db service is ``image: pgvector/pgvector:pg17`` with no build.

Only non-required checks are ignored as uses: a check that may fail without consequence proves nothing the scope needs.

Repairs: an install or required check an earlier generation declared may not be removed (the obligation ledger and the
check groups' inherited checks), so a build that is one, or whose presence-only checks are, is not refused there. The
rule corrects a build when it is first authored.
"""

from __future__ import annotations

import posixpath
import re
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

import yaml
from coordinare_service_inference.environment.static_rules import (
    _SHELLS,
    _program,
    _script,
    _simple_commands,
    split_compose_options,
)
from pydantic import ValidationError
from pydantic_core import InitErrorDetails, PydanticCustomError

if TYPE_CHECKING:
    from collections.abc import Callable, Collection, Iterable, Mapping, Sequence

    from coordinare_service_inference.environment.models import Command, EnvironmentManifest

_CLIENTS = frozenset({'docker', 'podman', 'nerdctl'})
_COMPOSE_BINARIES = frozenset({'docker-compose', 'podman-compose'})
_CLIENT_VALUE_OPTIONS = frozenset({'-H', '--host', '-c', '--context', '--config', '-l', '--log-level', '--tlscacert',
                                   '--tlscert', '--tlskey', '--url', '--connection', '--root', '--runroot', '-n',
                                   '--namespace', '-a', '--address'})
_CLIENT_FLAGS = frozenset({'-D', '--debug', '--tls', '--tlsverify', '--remote'})
_TWO_WORD = frozenset({'image', 'container', 'buildx', 'builder'})
_BUILD = frozenset({('build',), ('image', 'build'), ('buildx', 'build'), ('builder', 'build')})
_RUN = frozenset({('run',), ('create',), ('container', 'run'), ('container', 'create')})
_PRESENCE = frozenset({('inspect',), ('images',), ('image', 'inspect'), ('image', 'ls'), ('image', 'list')})
# A build whose result leaves the image store, or whose id is captured, is used in a way this rule does not follow.
_BUILD_ELSEWHERE = frozenset({'-o', '--output', '--push', '--iidfile', '--metadata-file', '-q', '--quiet'})
# Each starting subcommand's options that take a separate value; any other word after it names a service. Treating an
# unknown option's value as a service name can only add a use.
_START_VALUES = {'up': frozenset({'-t', '--timeout', '--scale', '--exit-code-from', '--pull', '--wait-timeout',
                                  '--attach', '--no-attach'}),
                 'create': frozenset({'--pull', '--scale'}), 'start': frozenset(),
                 'restart': frozenset({'-t', '--timeout'})}
_RUN_VALUES = frozenset({'-e', '--env', '--env-from-file', '--name', '-w', '--workdir', '-u', '--user', '-v', '--volume',
                         '-p', '--publish', '--entrypoint', '-l', '--label', '--pull', '--cap-add', '--cap-drop'})
_RUN_FLAGS = frozenset({'-d', '--detach', '--rm', '-T', '--no-TTY', '--no-deps', '-i', '--interactive', '--tty',
                        '--service-ports', '--use-aliases', '--build', '--quiet-pull', '--remove-orphans', '-P'})
_COMPOSE_BUILD_VALUES = frozenset({'--build-arg', '--ssh', '--progress', '-m', '--memory', '--builder'})
_COMPOSE_BUILD_FLAGS = frozenset({'--pull', '--no-cache', '-q', '--quiet', '--parallel', '--with-dependencies',
                                  '--compress', '--force-rm', '--no-rm'})
_DEFAULT_COMPOSE = ('compose.yaml', 'compose.yml', 'docker-compose.yaml', 'docker-compose.yml')
_OVERRIDE_COMPOSE = ('compose.override.yaml', 'compose.override.yml', 'docker-compose.override.yaml',
                     'docker-compose.override.yml')
# Programs that only read or print text: a tag they name is not a use (docker images | grep -q TAG is presence only).
_TEXT_TOOLS = frozenset({'grep', 'egrep', 'fgrep', 'rg', 'awk', 'sed', 'echo', 'printf', 'test', '[', '[[', 'wc',
                         'head', 'tail', 'cut', 'sort', 'uniq', 'jq', 'true', ':'})
# Programs that run another command given as text: one naming a container client is not followed.
_INDIRECT = frozenset({*_SHELLS, 'eval', 'xargs', 'watch', 'parallel', 'su', 'ssh', 'script'})
_CONTAINER_TEXT = re.compile(r'\b(?:docker|podman|nerdctl)\b|compose')
_UNKNOWN_VALUE = re.compile(r'^[^=]*[$`]')
_UNRESOLVED = re.compile(r'[$`{}]')
IMAGE_REF = re.compile(r'[A-Za-z0-9][A-Za-z0-9._/:@+-]{0,199}')
_REPO = '{repo}'
# Follow nested shell scripts this many levels. cd takes one argument and -tTAG attaches.
_NESTING = 2
_CD_WORDS = 2
_SHORT_OPTION = 2


class _UnreadableError(Exception):
    """A command, or a compose file set, this rule cannot read: every build it could touch is kept."""


def _base(word: str) -> str:
    return word.rsplit('/', 1)[-1]


def _normal(reference: str) -> str:
    """One spelling per image reference: no default registry prefix, and an untagged name means its latest tag."""
    for prefix in ('docker.io/library/', 'docker.io/', 'localhost/'):
        reference = reference.removeprefix(prefix)
    return reference if '@' in reference or ':' in reference.rsplit('/', 1)[-1] else f'{reference}:latest'


def _shell_script(program: list[str]) -> str | None:
    """Read only the shell's command string. Login flags can accompany -c, while -n would disable execution."""
    if not program or _base(program[0]) not in _SHELLS:
        return None
    match program[1:]:
        case ['-c' | '-lc' | '-cl', script, *_] | ['-l' | '--login', '-c', script, *_]:
            return script
    return None


def _segments(script: str, depth: int = 0) -> list[list[str]]:
    """Follow shell commands two levels deep and raise _UnreadableError for an unreadable script."""
    if not script.strip():
        return []
    found = _simple_commands(script, nested=False)
    if not found:
        raise _UnreadableError
    segments: list[list[str]] = []
    for words in found:
        if (nested := _shell_script(_program(words))) is not None:
            if depth >= _NESTING:
                raise _UnreadableError
            segments.extend(_segments(nested, depth + 1))
        else:
            segments.append(words)
    return segments


def requires_image_build(need: str) -> bool:
    """Recognize explicit image builds in a runtime need, leaving ambiguous wording to review."""
    return bool(re.search(r"\b(?:Dockerfile|Containerfile)\b", need, re.IGNORECASE)
                and re.search(r"\bimages?\b", need, re.IGNORECASE)
                and re.search(r"\b(?:pre[- ]?)?buil(?:d|ds|t|ding)\b", need, re.IGNORECASE)
                and not re.search(r"\b(?:no|not|without|optional|instead)\b", need, re.IGNORECASE))


def _preview_option(word: str) -> bool:
    """Compose accepts both --dry-run and --dry-run=true, and can explicitly disable the flag."""
    flag, _, value = word.partition('=')
    return flag in {'--help', '--dry-run', '-h'} and value.lower() not in {'false', 'f', '0'}


def invokes_image_build(command: Command) -> bool:
    """Recognize a direct build, including one requested through compose."""
    try:
        for words in _segments(_script(command.argv)):
            program = _program(words)
            if not program or _base(program[0]) not in _CLIENTS | _COMPOSE_BINARIES:
                continue
            invocation = _invocation(program)
            if not invocation or any(_preview_option(word) for word in program):
                continue
            path, arguments = invocation
            if path in _BUILD and arguments:
                return True
            if path == ('compose',):
                compose = _compose(arguments, None, False)
                if compose.subcommand == 'build' or (compose.subcommand == 'up' and '--build' in compose.words):
                    return True
    except _UnreadableError:
        return False
    return False


def _directory(path: str) -> str:
    """The repository-relative directory a {repo} path names; _UnreadableError for anything else."""
    if path == _REPO:
        return ''
    if path.startswith(_REPO + '/') and not _UNRESOLVED.search(path[len(_REPO) + 1:]):
        resolved = posixpath.normpath(path[len(_REPO) + 1:])
        if resolved != '..' and not resolved.startswith('../'):
            return '' if resolved == '.' else resolved
    raise _UnreadableError


def _directories(command: Command, segments: Iterable[list[str]]) -> frozenset[str]:
    """Every directory a compose command in ``command`` may run in: its cwd and every cd target, all of them, since
    control flow is not followed. A relative or unresolved cd, or pushd, makes them unknown."""
    found = {_directory(command.cwd)}
    for words in segments:
        program = _program(words)
        if program and program[0] in {'pushd', 'popd'}:
            raise _UnreadableError
        if program and program[0] == 'cd':
            if len(program) != _CD_WORDS:
                raise _UnreadableError
            found.add(_directory(program[1]))
    return frozenset(found)


def _invocation(words: list[str]) -> tuple[tuple[str, ...], list[str]] | None:
    """A container client's subcommand path and its remaining words; None when the segment runs no client. Words
    before the client (timeout 60, sudo) are not judged. ('compose',) covers docker compose and docker-compose."""
    index = next((position for position, word in enumerate(words) if _base(word) in _CLIENTS | _COMPOSE_BINARIES), None)
    if index is None:
        return None
    if _base(words[index]) in _COMPOSE_BINARIES:
        return ('compose',), words[index + 1:]
    rest, position = words[index + 1:], 0
    while position < len(rest) and rest[position].startswith('-'):
        option = rest[position].split('=', 1)[0]
        if option in _CLIENT_VALUE_OPTIONS:
            position += 1 if '=' in rest[position] else 2
        elif option in _CLIENT_FLAGS:
            position += 1
        else:
            raise _UnreadableError
    rest = rest[position:]
    if not rest:
        return (), []
    if rest[0] in _TWO_WORD and len(rest) > 1:
        return (rest[0], rest[1]), rest[2:]
    return (rest[0],), rest[1:]


def _dockerfile(value: str) -> str:
    """A build's -f path, repository-relative; _UnreadableError for one this rule cannot resolve."""
    path = value.removeprefix(_REPO + '/').removeprefix('./')
    if not path or path == '-' or path.startswith('/') or _UNRESOLVED.search(path):
        raise _UnreadableError
    return path


def _named_by_sources(build: _Build, files: Mapping[str, str]) -> bool:
    """A source the authors read names the build's explicit tag, or its subdirectory Dockerfile by path.

    The project may run that image itself through a script no command shows (nare's benchmark runner runs
    nare-bench:local, named in its README and sandbox module), or build that Dockerfile itself, so that an install
    building it under another tag warms the layer cache a check's own build reuses (nare-review-004). A compose build's
    image is named by its own compose file, so this applies to docker builds only."""
    if build.compose is not None:
        return False
    tags = [tag for tag in build.written if ':' in tag.rsplit('/', 1)[-1]]
    return any(tag in text for text in files.values() for tag in tags) or any(
        dockerfile in text for path, text in files.items() for dockerfile in build.dockerfiles if path != dockerfile)


def _option_values(words: Sequence[str], names: Collection[str]) -> list[str]:
    values: list[str] = []
    for position, word in enumerate(words):
        if word in names and position + 1 < len(words):
            values.append(words[position + 1])
        values.extend(word.split('=', 1)[1] for name in names if word.startswith(name + '=') and name.startswith('--'))
        values.extend(word[_SHORT_OPTION:] for name in names if len(name) == _SHORT_OPTION and word.startswith(name)
                      and len(word) > _SHORT_OPTION and not word.startswith('--'))
    return values


@dataclass(frozen=True)
class _Compose:
    """One compose invocation: where it runs, the files it names, and its subcommand's words."""

    directories: frozenset[str] | None
    files: tuple[str, ...]
    elsewhere: bool
    subcommand: str
    words: tuple[str, ...]


def _compose(words: list[str], directories: frozenset[str] | None, settings: bool) -> _Compose:
    parsed = split_compose_options(words)
    if parsed is None:
        raise _UnreadableError
    options, action = parsed
    files = tuple(value for key, value in options if key in {'-f', '--file'})
    elsewhere = settings or any(key in {'--project-directory', '--env-file'} for key, _ in options)
    return _Compose(directories, files, elsewhere, action[0] if action else '', tuple(action[1:]))


def _started_services(compose: _Compose) -> tuple[str, ...]:
    """The services a starting subcommand names; empty means all of them. _UnreadableError when its service is unclear."""
    if compose.subcommand in _START_VALUES:
        values, names, skip = _START_VALUES[compose.subcommand], [], False
        for word in compose.words:
            if skip:
                skip = False
            elif word.startswith('-'):
                skip = word in values
            else:
                names.append(word)
        return tuple(names)
    position = 0
    while position < len(compose.words) and compose.words[position].startswith('-'):
        option = compose.words[position]
        if option in _RUN_VALUES:
            position += 2
        elif option in _RUN_FLAGS or ('=' in option and option.startswith('--')):
            position += 1
        else:
            raise _UnreadableError
    if position >= len(compose.words):
        raise _UnreadableError
    return (compose.words[position],)


@dataclass
class _Build:
    install_id: str
    # The image references the build produces, normalized; None when they cannot be known (a compose build whose
    # services have no literal image), so that any container run may use it.
    references: set[str] | None
    # The tags as the author wrote them, for the guidance and for spotting a tag named in other text.
    written: list[str]
    compose: _Compose | None = None
    services: frozenset[str] = frozenset()
    # A docker build's -f Dockerfiles in a subdirectory, repository-relative.
    dockerfiles: tuple[str, ...] = ()
    used: bool = False
    checks: set[str] = field(default_factory=set)
    required_checks: set[str] = field(default_factory=set)

    def names(self, word: str) -> bool:
        return self.references is not None and _normal(word) in self.references

    def mentioned(self, text: str) -> bool:
        return any(tag in text for tag in self.written)


@dataclass(frozen=True)
class UnusedBuild:
    """One refused build: its install, its image names, and the checks that name the image without using it."""

    install_id: str
    images: tuple[str, ...]
    checks: tuple[str, ...]


@dataclass(frozen=True)
class ComposeSources:
    """What the authors read, by repository path; the source inventory; and the activation env names (COMPOSE_FILE
    set there may make compose load files a command does not name)."""

    files: Mapping[str, str]
    inventory: Collection[str]
    settings: Collection[str] = ()


@dataclass(frozen=True)
class _Seen:
    """One command being judged: a check or not, whether it counts as a use, and where its compose commands run."""

    command: Command
    check: bool
    user: bool
    directories: frozenset[str] | None


class _Judge:
    def __init__(self, sources: ComposeSources) -> None:
        self.files = sources.files
        self.inventory = sources.inventory
        self.settings = 'COMPOSE_FILE' in sources.settings

    def _elsewhere(self, command: Command) -> bool:
        """COMPOSE_FILE may be set for this command, so its compose commands may load files it does not name."""
        return self.settings or 'COMPOSE_FILE' in command.env or 'COMPOSE_FILE' in _script(command.argv)

    def builds(self, command: Command) -> list[_Build]:
        """The image builds an install runs; a build this rule cannot read in full is not judged."""
        try:
            segments = _segments(_script(command.argv))
            directories = self._directories(command, segments)
            found: list[_Build] = []
            for words in segments:
                invocation = _invocation(words)
                if invocation is not None:
                    found.extend(self._build(command, directories, *invocation))
        except _UnreadableError:
            return []
        return found

    def _directories(self, command: Command, segments: list[list[str]]) -> frozenset[str] | None:
        try:
            return _directories(command, segments)
        except _UnreadableError:
            return None

    def _build(self, command: Command, directories: frozenset[str] | None, path: tuple[str, ...],
               words: list[str]) -> list[_Build]:
        if path in _BUILD:
            tags = _option_values(words, ('-t', '--tag'))
            if not tags or any(_UNRESOLVED.search(tag) or not IMAGE_REF.fullmatch(tag) for tag in tags) or any(
                    word.split('=', 1)[0] in _BUILD_ELSEWHERE for word in words):
                return []
            dockerfiles = tuple(path for path in map(_dockerfile, _option_values(words, ('-f', '--file'))) if '/' in path)
            return [_Build(command.id, {_normal(tag) for tag in tags}, tags, dockerfiles=dockerfiles)]
        if path != ('compose',):
            return []
        compose = _compose(words, directories, self._elsewhere(command))
        if compose.subcommand != 'build':
            return []
        services: list[str] = []
        skip = False
        for word in compose.words:
            if skip:
                skip = False
            elif word in _COMPOSE_BUILD_VALUES:
                skip = True
            elif word.startswith('-') and word.split('=', 1)[0] not in _COMPOSE_BUILD_VALUES | _COMPOSE_BUILD_FLAGS:
                return []
            elif not word.startswith('-'):
                services.append(word)
        references = self._compose_images(compose, frozenset(services))
        written = sorted(references) if references is not None else sorted(services)
        return [_Build(command.id, references, written, compose, frozenset(services))]

    def _compose_images(self, compose: _Compose, services: frozenset[str]) -> set[str] | None:
        """The literal images a compose build tags; None when any built service's image is not a known literal."""
        try:
            definitions = self.definitions(compose)
        except _UnreadableError:
            return None
        if services - definitions.keys():
            return None
        built = [name for name, entries in definitions.items() if (not services or name in services)
                 and any('build' in entry for entry in entries)]
        images: set[str] = set()
        for name in built:
            declared = [entry.get('image') for entry in definitions[name] if 'image' in entry]
            literal = [image for image in declared if isinstance(image, str) and not _UNRESOLVED.search(image)]
            if not literal or len(literal) != len(declared):
                return None
            images.update(_normal(image) for image in literal)
        return images

    def definitions(self, compose: _Compose) -> dict[str, list[dict[str, Any]]]:
        """Every service definition in every file the compose command may load, by service name."""
        if compose.directories is None or compose.elsewhere:
            raise _UnreadableError
        definitions: dict[str, list[dict[str, Any]]] = {}
        for path in sorted({path for directory in compose.directories for path in self._files(compose, directory)}):
            try:
                document = yaml.safe_load(self.files[path])
            except yaml.YAMLError as exc:
                raise _UnreadableError from exc
            services = document.get('services') if isinstance(document, dict) else None
            if not isinstance(services, dict) or 'include' in document:
                raise _UnreadableError
            for name, entry in services.items():
                if not isinstance(name, str) or not isinstance(entry, dict) or 'extends' in entry:
                    raise _UnreadableError
                definitions.setdefault(name, []).append(entry)
        return definitions

    def _files(self, compose: _Compose, directory: str) -> list[str]:
        if compose.files:
            paths = [self._named_file(name, directory) for name in compose.files]
        else:
            paths = [posixpath.join(directory, name) for name in (*_DEFAULT_COMPOSE, *_OVERRIDE_COMPOSE)
                     if posixpath.join(directory, name) in self.inventory]
            if not any(posixpath.basename(path) in _DEFAULT_COMPOSE for path in paths):
                raise _UnreadableError
            environment = posixpath.join(directory, '.env')
            if environment in self.inventory and 'COMPOSE_FILE' in self.files.get(environment, 'COMPOSE_FILE'):
                raise _UnreadableError
        if any(path not in self.files for path in paths):
            raise _UnreadableError
        return paths

    def _named_file(self, name: str, directory: str) -> str:
        if name.startswith(_REPO):
            return _directory(name)
        if not name or name == '-' or name.startswith('/') or _UNRESOLVED.search(name):
            raise _UnreadableError
        resolved = posixpath.normpath(posixpath.join(directory, name))
        if resolved == '..' or resolved.startswith('../'):
            raise _UnreadableError
        return resolved

    def judge(self, command: Command, builds: Sequence[_Build], *, check: bool, required: bool) -> None:
        """Marks each build the command may start as used, and records a check that names one without using it."""
        script = _script(command.argv)
        try:
            segments = _segments(script)
            seen = _Seen(command, check, not check or required, self._directories(command, segments))
            for words in segments:
                self._segment(seen, words, builds)
        except _UnreadableError:
            if not check or required:
                for build in builds:
                    build.used = build.used or bool(_CONTAINER_TEXT.search(script)) or build.mentioned(script)
            if check:
                for build in builds:
                    if build.mentioned(script):
                        build.checks.add(command.id)

    def _segment(self, seen: _Seen, words: list[str], builds: Sequence[_Build]) -> None:
        if any(('$(' in word or '`' in word) and _CONTAINER_TEXT.search(word) for word in words):
            # A client run inside a quoted command substitution ([ -n "$(docker run ...)" ]) is not followed.
            raise _UnreadableError
        invocation = _invocation(words)
        if invocation is None:
            program = _program(words)
            if program and _base(program[0]) in _INDIRECT and any(_CONTAINER_TEXT.search(word) for word in program[1:]):
                raise _UnreadableError
            if program and _base(program[0]) not in _TEXT_TOOLS:
                for build in builds:
                    if any(build.mentioned(word) for word in words):
                        build.used = build.used or seen.user
                        build.checks.update([seen.command.id] if seen.check else [])
            return
        path, rest = invocation
        if path == ('compose',):
            compose = _compose(rest, seen.directories, self._elsewhere(seen.command))
            if compose.subcommand in {*_START_VALUES, 'run'} and seen.user:
                self._compose_use(compose, builds)
            return
        self._client(seen, path, rest, builds)

    def _client(self, seen: _Seen, path: tuple[str, ...], rest: list[str], builds: Sequence[_Build]) -> None:
        if path in _RUN and any(_UNKNOWN_VALUE.match(word) for word in rest):
            raise _UnreadableError
        built = set(_option_values(rest, ('-t', '--tag'))) if path in _BUILD else set()
        for build in builds:
            named = any(build.names(word) for word in rest if word not in built)
            # A run of an unknown image may start a compose build's image; naming a tag is a use unless only presence.
            if (path in _RUN and (named or build.references is None)) or (named and path not in _PRESENCE):
                build.used = build.used or seen.user
            if named and seen.check:
                build.checks.add(seen.command.id)
                if path in _PRESENCE and seen.user:
                    build.required_checks.add(seen.command.id)

    def _compose_use(self, compose: _Compose, builds: Sequence[_Build]) -> None:
        names = _started_services(compose)
        if not names:
            raise _UnreadableError
        for build in builds:
            build.used = build.used or bool(build.services & set(names))
        pending = [build for build in builds if not build.used]
        if not pending:
            return
        definitions = self.definitions(compose)
        started: set[str] = set()
        images: set[str] = set()
        queue = list(names)
        while queue:
            name = queue.pop()
            if name in started:
                continue
            if name not in definitions:
                raise _UnreadableError
            started.add(name)
            images |= _service_images(definitions[name])
            for entry in definitions[name]:
                depends = entry.get('depends_on', [])
                if not isinstance(depends, list | dict):
                    raise _UnreadableError
                queue.extend(str(item) for item in depends)
        for build in pending:
            build.used = build.references is None or bool(images & build.references)


def _service_images(entries: Sequence[dict[str, Any]]) -> set[str]:
    """The literal images a started compose service runs, across every file that defines it; _UnreadableError when
    it builds one or its image is not a literal."""
    declared = [entry['image'] for entry in entries if 'image' in entry]
    if any('build' in entry for entry in entries) or not declared or any(
            not isinstance(image, str) or _UNRESOLVED.search(image) for image in declared):
        raise _UnreadableError
    return {_normal(image) for image in declared}


def unused_image_builds(install: Sequence[Command], checks: Sequence[Command], lifecycle: Sequence[Command],
                        sources: ComposeSources, inherited: Callable[[], Collection[str]] = frozenset) -> list[UnusedBuild]:
    """The builds no install, required check or service command may start (module docstring).

    ``inherited`` returns the install ids and required check ids an earlier generation already holds, which the
    obligation rules forbid removing: a build that is one of them, or whose presence-only checks are, is not refused,
    since its author could not remove it."""
    judge = _Judge(sources)
    builds = [build for command in install for build in judge.builds(command)]
    if not builds:
        return []
    for build in builds:
        build.used = _named_by_sources(build, sources.files)
    for command in [*install, *lifecycle]:
        judge.judge(command, builds, check=False, required=True)
    for check in checks:
        judge.judge(check, builds, check=True, required=check.required)
    if any(build.used for build in builds):
        return []
    held = set(inherited())
    return [UnusedBuild(build.install_id, tuple(build.written), tuple(sorted(build.checks))) for build in builds
            if build.install_id not in held and not (build.required_checks & held)]


def refuse_unused_image_builds(manifest: EnvironmentManifest, *, files: Mapping[str, str], inventory: Collection[str],
                               inherited: Callable[[], Collection[str]] = frozenset) -> None:
    """Raises one unused_image_build correction per refused build, each naming its install, images and checks.

    ``inherited`` is called only when a build is found (unused_image_builds says what it returns)."""
    if not manifest.install:
        return
    lifecycle = [command for service in manifest.services
                 for command in (service.init, service.start, service.health, service.stop) if command is not None]
    unused = unused_image_builds(manifest.install, manifest.checks, lifecycle,
                                 ComposeSources(files, inventory, tuple(manifest.activation.env)), inherited)
    if not unused:
        return
    errors: list[InitErrorDetails] = [
        {'type': PydanticCustomError('unused_image_build', 'an install builds an image nothing starts',
                                     {'command_id': build.install_id, 'unavailable': list(build.checks[:16]),
                                      'images': list(build.images[:8])}), 'loc': (), 'input': None}
        for build in unused]
    raise ValidationError.from_exception_data('EnvironmentManifestProposal', errors)
