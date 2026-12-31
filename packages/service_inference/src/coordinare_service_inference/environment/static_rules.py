"""Static admission rules that need no probe evidence: each names records by id and is corrected during discovery.

Kept out of models.py so that load-time validation of persisted manifests is unchanged. Discovery applies these to every
candidate, so the author that owns a record is told about its defect before any execution.
"""

from __future__ import annotations

import json
import re
import shlex
from typing import TYPE_CHECKING

from pydantic_core import PydanticCustomError

from .models import _graph_error
from .system_packages import CARRIER_PYTHON
from .system_packages import COMMAND as SYSTEM_PACKAGES_COMMAND
from .system_packages import ENV_FILE as SYSTEM_PACKAGES_ENV_FILE

if TYPE_CHECKING:
    from collections.abc import Collection, Iterable, Iterator, Sequence

    from .models import Activation, Command

_SHELLS = frozenset({"bash", "sh", "dash", "zsh"})
# Shell words that only shape control flow or print; a reachability test is judged on the other words of its command.
_INERT = frozenset({"set", "echo", "true", "false", ":", "exit", "for", "while", "until", "test", "[", "[[", "if", "then",
                    "else", "elif", "fi", "do", "done", "in"})
_LEADING = frozenset({"do", "then", "else", "if", "while", "until", "!"})
_SEPARATOR = re.compile(r"&&|\|\||[\n;|{}()]")
_HEAD_FLAG = re.compile(r"-[A-Za-z]*I[A-Za-z]*")
_CACHE = "{cache}/"
_CACHE_PATH = re.compile(r"\{cache\}[^\s'\"`;&|()<>]*")


def _script(argv: Sequence[str]) -> str:
    if len(argv) == 3 and argv[0].rsplit("/", 1)[-1] in _SHELLS and argv[1] == "-c":
        return argv[2]
    return shlex.join(argv)


def _reachability(words: list[str]) -> bool:
    """Only the network is touched: a HEAD request, output discarded, or ping, or nc -z."""
    tool = words[0]
    if tool == "ping":
        return True
    if tool == "nc":
        return any(word.startswith("-") and not word.startswith("--") and "z" in word for word in words[1:])
    if tool in {"curl", "wget"}:
        return any("/dev/null" in word or _HEAD_FLAG.fullmatch(word) or word in {"--head", "--spider"} for word in words[1:])
    return False


def connectivity_probe(command: Command) -> bool:
    """True when the command's only effect is a reachability test (v40 get.helm.sh gate); any other command disqualifies it."""
    try:
        segments = [words for words in (_strip(shlex.split(text)) for text in _SEPARATOR.split(_script(command.argv))) if words]
    except ValueError:
        return False
    tools = [words for words in segments if words[0] not in _INERT]
    return bool(tools) and all(_reachability(words) for words in tools)


def _strip(words: list[str]) -> list[str]:
    while words and words[0] in _LEADING:
        words = words[1:]
    return words


def _mentions(commands: Iterable[Command]) -> set[str]:
    """Cache paths an install names in argv, cwd or env; a path an install never names is never created by it."""
    found: set[str] = set()
    for command in commands:
        for text in [*command.argv, command.cwd, *command.env.values()]:
            for match in _CACHE_PATH.findall(text):
                for piece in match.split(":"):
                    piece = piece.rstrip("/")
                    if piece.startswith(_CACHE) and "$" not in piece and "{" not in piece[len(_CACHE):]:
                        found.add(piece)
    return found


def _templated(path: str) -> bool:
    return not path.startswith(_CACHE) or "$" in path or "{" in path[len(_CACHE):]


def _related(path: str, mention: str) -> bool:
    """An install creates or populates a path it names, names something inside it, or extracts into a directory above it."""
    return mention == path or mention.startswith(path + "/") or path.startswith(mention + "/")


def activation_path_sources(path: str, install: Iterable[Command]) -> set[str] | None:
    """Ids of the install commands that create or populate an activation path entry, as activation_path_uncreated
    judges it; None for an entry that rule never judges (outside {cache}, or templated)."""
    if _templated(path):
        return None
    return {command.id for command in install if any(_related(path, mention) for mention in _mentions([command]))}


_ARCHITECTURE = re.compile(r"(?<![a-z0-9])(amd64|x86_64|x64|arm64|aarch64)(?![a-z0-9])")
_CANONICAL = {"amd64": "x86_64", "x86_64": "x86_64", "x64": "x86_64", "arm64": "aarch64", "aarch64": "aarch64"}
_FETCH = frozenset({"curl", "wget", "aria2c"})
# A command that detects the running CPU chooses its artifact at run time; only a fixed download is judged.
_DETECTS = re.compile(r"\bcase\b|\buname\b|--print-architecture")


def _names(words: list[str]) -> set[str]:
    return {_CANONICAL[match.group(1)] for word in words for match in _ARCHITECTURE.finditer(word)}


def foreign_artifact(command: Command, platform: str) -> bool:
    """A fixed download of a release artifact named for another CPU than the install platform.

    A segment that names the install platform's architecture is never judged, and neither is a command that detects
    the running CPU; an image platform flag such as --platform linux/amd64 is not a fetch.
    """
    native = platform.rsplit("/", 1)[-1]
    text = _script(command.argv)
    if _DETECTS.search(text):
        return False
    try:
        segments = [words for words in (shlex.split(part) for part in _SEPARATOR.split(text)) if words]
    except ValueError:
        return False
    return any((words[0] in _FETCH or (words[0] == "gh" and "download" in words))
               and (names := _names(words)) and native not in names for words in segments)


# A package manager installing into the system: refused by a carrier without Linux capabilities (apt cannot drop
# privileges or write its system directories). Downloading or extracting a package into {cache} is not judged.
_PACKAGE_INSTALL = {"apt-get": {"install"}, "apt": {"install"}, "aptitude": {"install"}, "dpkg": {"-i", "--install"},
                    "apk": {"add"}, "yum": {"install"}, "dnf": {"install"}, "microdnf": {"install"},
                    "zypper": {"install", "in"}}
_PREFIXES = frozenset({"sudo", "env", "command", "exec", "nice", "nohup"})
_ASSIGNMENT = re.compile(r"[A-Za-z_][A-Za-z0-9_]*=")


_OPERATORS = ";&|()\n"
# A descriptor redirection (2>&1, >&2, &>file) is not a command separator; folded into one word before lexing.
_FD_REDIRECT = re.compile(r"(\d*[<>])&(\d+|-)|&>")


# Constructs this lexer cannot follow without misreading text as commands: a heredoc body, a quoted argument made
# only of operator characters, or an escaped operator. A script containing any of them is not judged.
# A quoted word made only of separators (';' or " | ") is one the lexer would misread, so the script is unjudged. The
# quote must open a word: between adjacent quoted words ('{cache}/x' '{scratch}') a closing quote, the space and the
# next opening quote only look like one, and nare-native-019 lost every static rule, the URL check among them, to that.
_UNJUDGED = re.compile(r"<<|(?<![^\s;&|()])(['\"])[;&|()\s]+\1(?![^\s;&|()])|\\[;&|()]")


_REDIRECTION = re.compile(r"\d*[<>]+")


def _without_redirections(words: list[str]) -> list[str]:
    """Drops each redirection, whether its target is attached (>/dev/null, 2>fd1) or the next word (> log), so neither
    a file name nor a descriptor is ever read as an argument."""
    kept: list[str] = []
    skip = False
    for word in words:
        if skip:
            skip = False
        elif _REDIRECTION.fullmatch(word):
            skip = True
        elif not _REDIRECTION.match(word):
            kept.append(word)
    return kept


def _simple_commands(script: str, depth: int = 0, *, nested: bool = True) -> list[list[str]]:
    """A script's simple commands as words, split only at unquoted shell operators: a quoted script handed to another
    program (docker run image sh -c '...') stays one word of that program's command. A nested sh -c script runs in
    the same process context, so its commands are judged too.

    The carrier rules built on this are deliberately conservative: they may miss a case (a command substitution, a
    comment, a selector such as -P "$PPID"), which execution then reports, but must never reject a valid command,
    since that would spend an author's corrections on nothing. A script the lexer cannot follow yields nothing.
    """
    if _UNJUDGED.search(script):
        return []
    script = _FD_REDIRECT.sub(lambda match: f"{match[1]}fd{match[2]}" if match[1] else ">both", script)
    lexer = shlex.shlex(script, posix=True, punctuation_chars=_OPERATORS)
    lexer.whitespace = " \t\r"
    # Words break only at whitespace and unquoted operators, as in the shell: never at ':', '{' or '='.
    lexer.whitespace_split = True
    commands: list[list[str]] = [[]]
    try:
        for token in lexer:
            if token and all(character in _OPERATORS for character in token):
                commands.append([])
            elif token not in {"{", "}"}:
                commands[-1].append(token)
    except ValueError:
        return []
    found: list[list[str]] = []
    for words in (_strip(_without_redirections(words)) for words in commands):
        if not words:
            continue
        found.append(words)
        program = _program(words)
        if nested and depth < 2 and len(program) >= 3 and program[0].rsplit("/", 1)[-1] in _SHELLS and program[1] == "-c":
            found.extend(_simple_commands(program[2], depth + 1))
    return found


def _segments(command: Command) -> list[list[str]]:
    return _simple_commands(_script(command.argv))


def _program(words: list[str]) -> list[str]:
    """The words from the program on: leading variable assignments and wrappers such as sudo are dropped."""
    while words and (words[0] in _PREFIXES or _ASSIGNMENT.match(words[0])):
        words = words[1:]
    return words


_COMPOSE_VALUE_OPTIONS = frozenset({'-f', '--file', '-p', '--project-name', '--project-directory', '--profile',
                                    '--env-file', '--ansi', '--progress', '--parallel', '--log-level'})
_COMPOSE_FLAGS = frozenset({'--compatibility', '--dry-run', '--all-resources', '--verbose', '--no-ansi'})


def split_compose_options(words: list[str]) -> tuple[list[tuple[str, str]], list[str]] | None:
    """Separate Compose global options from the action. An unknown option may consume the next word."""
    options = []
    position = 0
    while position < len(words) and words[position].startswith('-'):
        option, _, value = words[position].partition('=')
        if option in _COMPOSE_VALUE_OPTIONS:
            if not value:
                position += 1
                value = words[position] if position < len(words) else ''
        elif option not in _COMPOSE_FLAGS:
            return None
        options.append((option, value))
        position += 1
    return options, words[position:]


def docker_compose_commands(command: Command) -> Iterator[tuple[list[tuple[str, str]], list[str]]]:
    """Direct Docker Compose invocations only, excluding help and dry runs."""
    for segment in _segments(command):
        words = _program(segment)
        if (len(words) < 3 or words[0].rsplit('/', 1)[-1] != 'docker' or words[1] != 'compose'
                or any(word.split('=', 1)[0] in {'--help', '-h', '--dry-run'} for word in words)):
            continue
        if (parsed := split_compose_options(words[2:])) and parsed[1]:
            yield parsed


def compose_down_force(command: Command) -> bool:
    """A file flag with no filename used as a force switch on the down subcommand."""
    return any(action[:2] == ['down', '-f'] and (len(action) == 2 or action[2].startswith('-'))
               for _, action in docker_compose_commands(command))


# Requests that only simulate, download or describe an install, and need no installation capability.
_NO_INSTALL = frozenset({"-s", "--simulate", "--just-print", "--dry-run", "--recon", "--no-act", "--help", "-h",
                         "-d", "--download-only", "--print-uris", "--downloadonly"})
# Options that may precede the subcommand without taking a separate value; any other leaves the command unjudged,
# since its value could be mistaken for the subcommand.
_SELF_CONTAINED = re.compile(r"-[yq]+|--[a-z][a-z-]*=.*|--(yes|assume-yes|quiet|no-cache|no-install-recommends|"
                             r"no-install-suggests|no-progress|force-yes|allow-unauthenticated)")


def _no_install(word: str) -> bool:
    """A simulate, download-only or help request, also as --name=value or inside a short cluster such as -dy."""
    return (word.split("=", 1)[0] in _NO_INSTALL
            or (re.fullmatch(r"-[A-Za-z]{2,}", word) is not None and bool(set(word[1:]) & {"d", "s", "h"})))


# Subcommands that fetch from a package repository. apt's fetch helper drops to the _apt user with setgroups, which a
# carrier without Linux capabilities refuses (Dettmore e2e-18 and e2e-22: "Failed to setgroups"), so these fail there
# even though they install nothing, unless they carry UNPRIVILEGED_APT_OPTIONS.
_PACKAGE_FETCH = {"apt-get": {"update", "download", "source", "build-dep", "changelog"},
                  "apt": {"update", "download", "source", "build-dep", "changelog"},
                  "aptitude": {"update", "download", "changelog"}}
_DOWNLOAD_ONLY = frozenset({"-d", "--download-only", "--downloadonly"})

# apt run without privileges: no drop to the _apt sandbox user (so no setgroups), no system locks, and its lists and
# downloads under {cache}, resolving dependencies against the carrier's installed packages. Verified on the Debian 13
# carrier with --cap-drop ALL and no-new-privileges (Dettmore e2e-56 guessed mirror URLs and fetched another release's
# libssl3, which then shadowed the carrier's own for curl).
UNPRIVILEGED_APT_OPTIONS = ("-o APT::Sandbox::User=root -o Debug::NoLocking=1 -o Dir::State={cache}/apt/state "
                            "-o Dir::State::status=/var/lib/dpkg/status -o Dir::Cache={cache}/apt/cache")
UNPRIVILEGED_APT_RECIPE = (
    "mkdir -p {cache}/apt/state/lists/partial {cache}/apt/cache/archives/partial {cache}/deps; "
    f"apt-get {UNPRIVILEGED_APT_OPTIONS} update; "
    f"apt-get {UNPRIVILEGED_APT_OPTIONS} install --download-only -y --no-install-recommends <packages>; "
    'for deb in {cache}/apt/cache/archives/*.deb; do dpkg-deb -x "$deb" {cache}/deps; done; '
    'find {cache}/deps -xtype l | while read -r l; do t=/usr/lib/<triplet>/$(basename "$(readlink "$l")"); '
    'if [ -e "$t" ]; then ln -sf "$t" "$l"; fi; done')
_APT_SETTING = frozenset({"-o", "--option"})


def _apt_settings(arguments: Sequence[str]) -> tuple[list[str], list[str]]:
    """The -o settings (also -oNAME=VALUE and --option=NAME=VALUE) and the other words, in order."""
    settings: list[str] = []
    rest: list[str] = []
    words = iter(arguments)
    for word in words:
        if word in _APT_SETTING:
            settings.append(next(words, ""))
        elif word.startswith("--option="):
            settings.append(word.split("=", 1)[1])
        elif word.startswith("-o") and len(word) > 2 and not word.startswith("--"):
            settings.append(word[2:])
        else:
            rest.append(word)
    return settings, rest


def _under_cache(path: str) -> bool:
    return path.startswith(_CACHE) and ".." not in path.split("/")


def _unprivileged_apt(settings: Sequence[str]) -> bool:
    """No sandbox user to drop to, and apt's state and downloads under {cache}."""
    values = {name.lower(): value for name, _, value in (setting.partition("=") for setting in settings)}
    return (values.get("apt::sandbox::user") == "root" and _under_cache(values.get("dir::state", ""))
            and _under_cache(values.get("dir::cache", "")))


def package_fetch(command: Command) -> bool:
    """An apt-family subcommand that fetches from a repository, or an install asking only to download (apt-get
    install -d), without the unprivileged settings: judged like system_package_install, by the first non-option word
    after self-contained options."""
    for words in _segments(command):
        words = _program(words)
        tool = words[0].rsplit("/", 1)[-1] if words else ""
        if tool not in _PACKAGE_FETCH:
            continue
        settings, arguments = _apt_settings(words[1:])
        index = next((position for position, word in enumerate(arguments) if not word.startswith("-")), None)
        if index is None or not all(_SELF_CONTAINED.fullmatch(word) for word in arguments[:index]):
            continue
        verb = arguments[index]
        fetches = verb in _PACKAGE_FETCH[tool] or (verb in _PACKAGE_INSTALL[tool] and any(map(_download_only, arguments)))
        # build-dep installs what it fetches, so no setting makes it a fetch.
        if fetches and not (tool == "apt-get" and verb != "build-dep" and _unprivileged_apt(settings)):
            return True
    return False


_LITERAL_URL = re.compile(r"https?://\S+")
# A word built from a variable, a placeholder, a glob or a curl URL range is not the URL the command will request.
_UNRESOLVED_URL = re.compile(r"[$`{}*<>\\\[\]]")


def fetched_urls(command: Command) -> list[str]:
    """The literal http(s) URLs a command downloads: whole arguments of curl, wget or aria2c in simple commands the
    lexer can follow, quotes removed. A URL in a heredoc, a comment, a printf template, or one built from a
    variable is never returned."""
    urls: list[str] = []
    for words in _segments(command):
        words = _program(words)
        if not words or words[0].rsplit("/", 1)[-1] not in _FETCH:
            continue
        urls.extend(word for word in words[1:] if _LITERAL_URL.fullmatch(word) and not _UNRESOLVED_URL.search(word))
    return urls


def _download_only(word: str) -> bool:
    """A download-only request, also as --name=value or inside a short cluster such as -dy."""
    return (word.split("=", 1)[0] in _DOWNLOAD_ONLY
            or (re.fullmatch(r"-[A-Za-z]{2,}", word) is not None and "d" in word[1:]))


SYSTEM_PACKAGES_MODULE = "coordinare_service_inference.environment.system_packages"


def system_packages_interpreter(command: Command) -> bool:
    """A command that runs the daemon's system-package module through another interpreter than the carrier's.

    nare-native-032: the command given was ``/usr/local/bin/python3 -m ...``; an install wrote ``python3 -m ...``, which
    the activation PATH resolved to a virtual environment's python without the module, and every check behind it was
    skipped."""
    for words in _segments(command):
        words = _program(words)
        for index, word in enumerate(words[1:-1], 1):
            if word == "-m" and words[index + 1] == SYSTEM_PACKAGES_MODULE and words[0] != CARRIER_PYTHON:
                return True
    return False


def system_package_install(command: Command) -> bool:
    """A package manager whose subcommand (its first non-option word) installs, or dpkg -i: an option before the
    subcommand that takes a separate value hides it, which is an accepted miss; apt's -o settings are skipped, since
    the unprivileged apt recipe puts them first."""
    for words in _segments(command):
        words = _program(words)
        if not words or (verbs := _PACKAGE_INSTALL.get(tool := words[0].rsplit("/", 1)[-1])) is None:
            continue
        arguments = _apt_settings(words[1:])[1] if tool in _PACKAGE_FETCH else words[1:]
        if any(_no_install(word) for word in arguments):
            continue
        if tool == "dpkg":
            if verbs & set(arguments):
                return True
        else:
            index = next((position for position, word in enumerate(arguments) if not word.startswith("-")), None)
            if (index is not None and arguments[index] in verbs
                    and all(_SELF_CONTAINED.fullmatch(word) for word in arguments[:index])):
                return True
    return False


# A full-command-line match is judged only in its plainest form: exactly -f or --full, otherwise at most a signal,
# on a literal pattern. A literal appears verbatim in the script's own command line, so it certainly matches the
# shell; any other option or any regular-expression syntax is not judged.
_SIGNAL = re.compile(r"-(\d+|[A-Z][A-Z0-9+-]*)")
_LITERAL = re.compile(r"[A-Za-z0-9_./:@%=,~ -]+")


def _certain_self_match(words: list[str], script: str) -> bool:
    if words[0].rsplit("/", 1)[-1] not in {"pkill", "pgrep"}:
        return False
    operands: list[str] = []
    full = False
    rest = iter(words[1:])
    for word in rest:
        if word in {"-f", "--full"}:
            full = True
        elif word == "--signal":
            next(rest, None)
        elif word.startswith("--signal=") or _SIGNAL.fullmatch(word):
            continue
        elif word.startswith("-"):
            return False
        else:
            operands.append(word)
    # The operand must also appear verbatim in the script text: quoting or escaping ('w''x', foo\\ bar) changes what
    # is searched for without changing the shell's own command line.
    return full and len(operands) == 1 and bool(_LITERAL.fullmatch(operands[0])) and operands[0] in script


def self_matching_process_pattern(command: Command) -> bool:
    """A full-command-line pkill or pgrep inside a shell script that does more than that one command: the shell stays
    alive with the pattern in its own command line, so it matches (and pkill kills) itself. A shell running only the
    match replaces itself with it, as exec does, and pkill and pgrep never match themselves."""
    if not (len(command.argv) == 3 and command.argv[0].rsplit("/", 1)[-1] in _SHELLS and command.argv[1] == "-c"):
        return False
    # Only the script's own top-level commands: a nested shell has its own command line.
    script = command.argv[2]
    segments = _simple_commands(script, nested=False)
    # A pipeline can filter the shell's own pid out of pgrep's output (pgrep -f x | grep -vx "$$"); pkill has
    # already killed by then, so only pgrep is left unjudged.
    piped = re.search(r"(?<!\|)\|(?!\|)", script) is not None
    return len(segments) > 1 and any(
        _certain_self_match(program, script) for words in segments
        if (program := _program(words)) and "exec" not in words[:len(words) - len(program)]
        and not (piped and program[0].rsplit("/", 1)[-1] == "pgrep"))


# A fallback that turns a failure into success: true, :, a message, or exit 0.
_FALLBACKS = frozenset({"true", ":", "echo", "printf"})
# Shell constructs this reader does not follow: a script using any of them is not judged.
_CONTROL_WORDS = frozenset({"if", "then", "else", "elif", "fi", "for", "while", "until", "do", "done", "case", "esac",
                            "function", "select"})


_OUTPUT = re.compile(r"\d*>>?(.*)")


def _writes_file(words: list[str]) -> bool:
    """A redirection of output into a file (not /dev/null or a descriptor): echo or printf then does work."""
    for index, word in enumerate(words):
        if match := _OUTPUT.fullmatch(word):
            target = match[1] or (words[index + 1] if index + 1 < len(words) else "")
            if target and target != "/dev/null" and not target.startswith("fd") and target != "both":
                return True
    return False


def _fallback(words: list[str]) -> bool:
    """true, :, exit 0, or a message: e2e-20's grep -q line file || printf line >> file appends, so is no fallback."""
    program = _program(_without_redirections(words))
    if not program or _writes_file(words):
        return False
    return program[0] in _FALLBACKS or program == ["exit", "0"]


def masked_check_status(command: Command) -> bool:
    """Whether a check's script discards the failure of the work it verifies.

    Dettmore e2e-23 reviewed and approved a check whose dependency listing, package test and CSS build ran as one
    chain ending in || true, followed only by a directory test, so it passed whatever the build did. Judged only at
    the top level of a plain script: the script ends with a command masked by a fallback (x || true, || :, || echo,
    || exit 0), or a chain of two or more commands joined by && is masked by one. A single preparatory command
    masked on its own (cp -n a b || true) is allowed. Control structures, subshells and anything the lexer cannot
    follow are not judged, so this may miss a case but never refuses a check that reports its own status.
    """
    if not (len(command.argv) == 3 and command.argv[0].rsplit("/", 1)[-1] in _SHELLS and command.argv[1] == "-c"):
        return False
    script = command.argv[2]
    if _UNJUDGED.search(script):
        return False
    script = _FD_REDIRECT.sub(lambda match: f"{match[1]}fd{match[2]}" if match[1] else ">both", script)
    lexer = shlex.shlex(script, posix=True, punctuation_chars=_OPERATORS)
    lexer.whitespace = " \t\r"
    lexer.whitespace_split = True
    # Lists separated by ; newline or &, each a sequence of commands joined by && or ||.
    lists: list[list[tuple[str | None, list[str]]]] = [[(None, [])]]
    try:
        for token in lexer:
            if token and all(character in _OPERATORS for character in token):
                # Adjacent operator characters arrive as one token (";\n", "&&\n"); newlines only end a list.
                core = token.replace("\n", "")
                if core in {"&&", "||"}:
                    lists[-1].append((core, []))
                elif core in {"", ";", "&"}:
                    lists.append([(None, [])])
                elif core == "|":
                    lists[-1][-1][1].append(core)
                else:
                    return False  # A subshell, group or other operator this reader does not follow.
            elif token in _CONTROL_WORDS or token in {"{", "}"}:
                return False
            else:
                lists[-1][-1][1].append(token)
    except ValueError:
        return False
    lists = [[(operator, words) for operator, words in items if words] for items in lists]
    lists = [items for items in lists if items]
    for position, items in enumerate(lists):
        operator, words = items[-1]
        if operator != "||" or not _fallback(words):
            continue
        masked = items[:-1]
        if position == len(lists) - 1 or (len(masked) >= 2 and all(op in {None, "&&"} for op, _ in masked)):
            return True
    return False


_CONTAINER_CLIENTS = frozenset({"docker", "podman"})
_SECRET_NAME = re.compile(r"token|secret|password|passwd|credential|api.?key", re.IGNORECASE)
_VARIABLE = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")


def forwarded_unset_secrets(command: Command, defined: Collection[str]) -> set[str]:
    """Secret-like names a container run forwards by name alone (-e NAME, --env NAME) that nothing defines.

    Dettmore e2e-81: a repair started postgres with --env POSTGRES_PASSWORD while the command defined only PG_PASSWORD;
    docker forwarded nothing, and the server refused to start. Only names that look like secrets are judged: any
    variable the command may receive must be declared (a secret as NAME: ${NAME} in its env), so a correction is always
    satisfiable, and an ordinary inherited variable (HOME, TERM) is never refused.
    """
    segments = _segments(command)
    known = set(defined) | set(command.env)
    for words in segments:
        for index, word in enumerate(words):
            if _ASSIGNMENT.match(word):
                known.add(word.split("=", 1)[0])
            elif word in {"export", "declare", "readonly", "local"}:
                known.update(name.split("=", 1)[0] for name in words[index + 1:] if _VARIABLE.match(name))
    found: set[str] = set()
    for words in segments:
        program = _program(words)
        if len(program) < 2 or program[0].rsplit("/", 1)[-1] not in _CONTAINER_CLIENTS or program[1] not in {"run", "create"}:
            continue
        for index, word in enumerate(program[2:], 2):
            if word in {"-e", "--env"} and index + 1 < len(program):
                name = program[index + 1]
            elif word.startswith("--env="):
                name = word.removeprefix("--env=")
            else:
                continue
            if _VARIABLE.fullmatch(name) and _SECRET_NAME.search(name) and name not in known:
                found.add(name)
    return found


# A check proves the environment with one small sample; nothing a check needs takes longer. Maintainer ruling
# 2026-11-28 (nare-native-047): a whole-suite check and a 60-minute benchmark tier were accepted on prompt guidance
# alone and spent hours of the installer session. Installs keep the command limit.
CHECK_TIMEOUT_CEILING = 900.0


# A bare Ruby symbol literal with a dash, such as :bundle-ok. Ruby reads it as :bundle minus a local named ok and
# raises NameError. A preceding word character, ':' (Foo::Bar), '@' or '$' is not a symbol's opening colon.
_DASHED_SYMBOL = re.compile(r"(?<![\w:@$]):[A-Za-z_]\w*(?:-\w+)+")


def _without_ruby_strings(code: str) -> str:
    """A Ruby program with the contents of its single- and double-quoted literals removed, so a dash inside a string
    or a quoted symbol (:"a-b") is never read as a bare symbol."""
    kept: list[str] = []
    quote: str | None = None
    index = 0
    while index < len(code):
        character = code[index]
        if quote is not None:
            if character == "\\":
                index += 2
                continue
            if character == quote:
                quote = None
                kept.append(character)
        else:
            if character in "\"'":
                quote = character
            kept.append(character)
        index += 1
    return "".join(kept)


def _ruby_programs(words: list[str]) -> list[str]:
    """The -e programs of a ruby command, run directly or through bundle exec."""
    program = _program(words)
    if len(program) > 2 and program[0].rsplit("/", 1)[-1] == "bundle" and program[1] == "exec":
        program = program[2:]
    if not program or program[0].rsplit("/", 1)[-1] != "ruby":
        return []
    programs: list[str] = []
    arguments = iter(program[1:])
    for word in arguments:
        if word == "-e":
            if (code := next(arguments, None)) is not None:
                programs.append(code)
        elif word.startswith("-e"):
            programs.append(word[2:])
    return programs


_SINGLE_QUOTED_RUBY = re.compile(r"(?<!\S)-e\s*'((?:[^']|'')*)'(?=$|[\s;&|])")
_DOUBLED_SQL_LITERAL = re.compile(
    r"""\.exec\s*\(\s*"\s*SELECT\b[^"\\]*?(?:\bcurrent_setting\s*\(|=)\s*''[a-z_][\w.]*''""", re.IGNORECASE,
)


def ruby_shell_quote(command: Command) -> bool:
    """A shell escape reached Ruby literally, or the shell removed quotes from an inline SQL value."""
    script = _script(command.argv)
    for words in _segments(command):
        for code in _ruby_programs(words):
            if any(marker in code for marker in ('#', '%q', '%Q', '<<')):
                continue
            if r"'\''" in _without_ruby_strings(code):
                return True
            # Inside a single-quoted shell argument two adjacent quotes close and reopen it. Check
            # against the parsed Ruby argument so a string printed by another command cannot match.
            if "''" in script and any(raw.replace("''", "") == code and _DOUBLED_SQL_LITERAL.search(raw)
                                      for raw in _SINGLE_QUOTED_RUBY.findall(script)):
                return True
    return False


# Only match a straight-line script. A conditional, pipeline, status guard or
# change in shell options can make the status read reachable.
_EXIT_BEFORE_STATUS = re.compile(
    r'\s*set\s+-[eux]*e[eux]*(?:o\s+pipefail)?\s*;\s*'
    r'(?:(?:bin/|\./|/)[\w./: -]+;\s*)*'
    r'(?:/usr/bin/)?timeout\s+\d+[smh]?\s+[\w./: -]+;\s*'
    r'([a-zA-Z_]\w*)=\$\?\s*;\s*(?:if\s+)?(?:\[|test)\s+"?\$\1"?\s+-eq\s+124\b',
)


def unreachable_timeout_status(command: Command) -> bool:
    """A timeout would exit the shell before the check could handle status 124."""
    return bool(_EXIT_BEFORE_STATUS.match(_script(command.argv)))


def dashed_ruby_symbols(command: Command) -> list[str]:
    """Bare symbol literals with a dash in the command's ruby -e programs, such as puts :bundle-ok.

    Dettmore resume-012s: env-check-ruby, c00-ci-entrypoint, c01-rubycritic and c01-maxio-mock-rack each ended with
    a success marker like puts :maxio-mock-rack-ok, which Ruby parses as subtraction and fails with NameError after
    the work it verified had passed. Narrow by design: only ruby -e programs, and nothing inside a quoted literal."""
    return [symbol for words in _segments(command) for code in _ruby_programs(words)
            for symbol in _DASHED_SYMBOL.findall(_without_ruby_strings(code))]


# Flags that change only how a run reports, never what it runs or checks. Dettmore resume-012v: the repair author
# replaced a failing rubycritic check with c00-rubycritic-spec's own command under --format progress instead of
# --format documentation, and exact-content duplicate detection let it through.
_PRESENTATION_VALUE = frozenset({"--format", "--formatter", "--reporter", "--color", "--colour"})
_PRESENTATION = re.compile(r"--(format|formatter|reporter|colou?r|no-colou?r|force-colou?r|quiet|verbose|progress|"
                           r"no-progress)(=\S*)?")
_SHELL_OPTION = re.compile(r"-[euxo]+|[+-]o|pipefail|errexit|nounset")


def presentation_key(command: Command) -> str:
    """A command's content with its output presentation removed: what it runs, where, with what and for which scope."""
    script = _script(command.argv)
    if _UNJUDGED.search(script):
        return json.dumps(command.argv)
    lexer = shlex.shlex(script, posix=True, punctuation_chars=_OPERATORS)
    lexer.whitespace, lexer.whitespace_split = " \t\r", True
    try:
        tokens = list(lexer)
    except ValueError:
        return json.dumps(command.argv)
    kept: list[str] = []
    skip_value = in_set = False
    for token in tokens:
        if token in {";", "&&", "\n"}:
            token, in_set = ";", False
        if skip_value:
            skip_value = False
            continue
        if in_set and _SHELL_OPTION.fullmatch(token):
            continue
        if token == "set" and (not kept or kept[-1] == ";"):
            in_set = True
            kept.append(token)
            continue
        if _PRESENTATION.fullmatch(token):
            skip_value = token in _PRESENTATION_VALUE
            continue
        kept.append(token)
    # A `set` left with no options, and empty statements, are nothing.
    statements = [part for part in " ".join(kept).split(";") if part.strip() and part.strip() != "set"]
    return json.dumps([[part.split() for part in statements], command.cwd, sorted(command.env.items()),
                       sorted(command.scope)])


def near_duplicate_pairs(checks: Sequence[Command], new: Collection[str]) -> list[tuple[str, str]]:
    """Each new required check whose presentation-free content matches an existing required check's, as (existing,
    new) pairs.

    Only required checks are standing obligations: a retired check (required false) may be replaced by its own
    corrected command. An exact copy is left to duplicate_command_content, and two checks that both ran already are
    left as they stand. So are two new checks: the rule stops a cosmetic stand-in for a check that ran (resume-012v),
    and in a first build nothing has run. Dettmore native-021: two check groups each mapped their own criterion to the
    same rspec sample, written with different output flags; neither group sees the other's part, so the correction
    could not be answered and the first build held."""
    first: dict[str, Command] = {}
    pairs: list[tuple[str, str]] = []
    for command in (check for check in checks if check.required):
        key = presentation_key(command)
        if (earlier := first.get(key)) is None:
            first[key] = command
        elif (command.id in new) != (earlier.id in new) and json.dumps(earlier.argv) != json.dumps(command.argv):
            pairs.append((earlier.id, command.id) if command.id in new else (command.id, earlier.id))
    return pairs


def validate_static_rules(install: Sequence[Command], activation: Activation, platform: str | None = None, *,
                          others: Sequence[Command] = (), system_packages: bool = True,
                          checks: Sequence[Command] = (), credentials: Collection[str] = (),
                          all_checks: Sequence[Command] = ()) -> None:
    """Raises the first correctable static error; each names its record ids (activation entries by position).

    ``others`` are the check and service lifecycle commands; ``system_packages`` is False for a carrier that cannot
    install system packages. ``checks`` are the required checks judged for a masked status (those not yet executed:
    an executed check is frozen and cannot be corrected).
    """
    if over := [command for command in all_checks if command.timeout_seconds > CHECK_TIMEOUT_CEILING]:
        raise _graph_error("check_timeout_ceiling", f"a check runs one small sample and is given at most "
                           f"{int(CHECK_TIMEOUT_CEILING)} seconds; narrow each named check to a sample through the project's "
                           "own runner. A whole suite, every shard of one, a full build or a benchmark tier is never a check",
                           over[0].id, set(), [command.id for command in over])
    if pairs := near_duplicate_pairs(all_checks, {command.id for command in checks}):
        raise _graph_error("near_duplicate_check", "a new check repeats an existing check except for how its output is "
                           "shown (a --format, --reporter, colour or verbosity flag, shell options such as set -euo "
                           "pipefail, or ; against &&); it verifies the same thing and passes or fails with it. Keep the "
                           "existing check and repair the cause of its failure instead", pairs[0][1], {pairs[0][0]},
                           [pair[1] for pair in pairs])
    for command in checks:
        if masked_check_status(command):
            raise _graph_error("masked_check_status", "a required check discards the failure of the work it verifies",
                               command.id, set())
    # Every such command in one refusal: an admission repair may change only the records a refusal names, and the
    # Dettmore 012 lineage carried four of them.
    if dashed := {command.id: symbols for command in [*install, *checks] if (symbols := dashed_ruby_symbols(command))}:
        raise _graph_error("ruby_dashed_symbol", "a ruby -e program writes a symbol with a dash, which Ruby reads "
                           "as subtraction", next(iter(dashed)), {symbol for symbols in dashed.values()
                                                                   for symbol in symbols}, list(dashed))
    if bad_quotes := [cmd.id for cmd in checks if ruby_shell_quote(cmd)]:
        raise _graph_error("ruby_shell_quote", "shell quoting corrupts the inline Ruby program or its SQL literals",
                           bad_quotes[0], set(), bad_quotes)
    if bad_down := [cmd.id for cmd in checks if compose_down_force(cmd)]:
        raise _graph_error("compose_down_force", "docker compose down has no -f force switch",
                           bad_down[0], set(), bad_down)
    if unreachable := [cmd.id for cmd in checks if unreachable_timeout_status(cmd)]:
        raise _graph_error("unreachable_timeout_status", "errexit exits before the timeout status can be handled",
                           unreachable[0], set(), unreachable)
    if not system_packages:
        for command in install:
            if system_package_install(command) or package_fetch(command):
                raise _graph_error("system_package_install", "this carrier cannot install system packages: it has "
                                   "no Linux capabilities, so apt installs, dpkg -i, apk and dnf are refused, and apt "
                                   "can fetch only without privileges. Fetch native packages with the daemon's command, which fetches "
                                   "this carrier's own release packages, unpacks and relinks them: " + SYSTEM_PACKAGES_COMMAND
                                   + "; then source {cache}/deps/" + SYSTEM_PACKAGES_ENV_FILE + " in each command that "
                                   "builds against them", command.id, set())
    for command in [*install, *others]:
        if system_packages_interpreter(command):
            raise _graph_error("system_packages_interpreter", "the daemon's system-package command runs only through the "
                               "carrier's own interpreter, exactly as given: " + SYSTEM_PACKAGES_COMMAND, command.id, set())
    for command in others:
        if unset := forwarded_unset_secrets(command, {*activation.env, *credentials}):
            raise _graph_error("forwarded_secret_unset", "a container run forwards a secret variable by name that this "
                               "command never defines, so the container receives nothing; pass the value the command "
                               "has (-e NAME=\"$DEFINED\") or declare the variable in the command's env as NAME: "
                               "${NAME}", command.id, unset)
    for command in [*install, *others]:
        if self_matching_process_pattern(command):
            raise _graph_error("self_matching_process_pattern", "a full-command-line pkill or pgrep inside a longer shell "
                               "script matches the script's own shell; stop the process through a pid file written when "
                               "it starts", command.id, set())
    gates = {command.id for command in install if connectivity_probe(command)}
    for command in install:
        if hit := gates & set(command.depends_on):
            raise _graph_error("connectivity_gate", "a reachability test cannot be a prerequisite", command.id, hit)
    for command in install if platform is not None else ():
        if foreign_artifact(command, platform):
            raise _graph_error("foreign_architecture_artifact", "a release artifact is built for another CPU architecture",
                               command.id, set())
    # Activation applies to install, service and check commands alike. PATH set here replaces the guest's own PATH
    # (an idempotent self reference is a no-op), so every command loses its shell and system tools: Dettmore e2e-23
    # declared PATH as cache directories only and every install exited 127 before running.
    if "PATH" in activation.env:
        raise _graph_error("activation_path_replaced", "activation env cannot set PATH: it replaces the guest PATH; "
                           "list tool directories in activation.path, which is prepended to it", "activation", {"PATH"})
    uncreated = {f"activation-path-{index}": path for index, path in enumerate(activation.path)
                 if activation_path_sources(path, install) == set()}
    if uncreated:
        named = _graph_error("activation_path_uncreated", "", "activation", set(uncreated)).context or {}
        # The entries themselves, not only their positions: Dettmore native-010's delta author, told only
        # activation-path-1, guessed which entry that was and spent four corrections creating other directories.
        raise PydanticCustomError("activation_path_uncreated", "an activation path is not created by any install command",
                                  {**named, "activation_path": [uncreated[key] for key in named["unavailable"]]})

