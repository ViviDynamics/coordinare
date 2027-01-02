"""Shared bounded declaration admission; no execution or source selection policy."""
from __future__ import annotations

import json
import re
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, get_args

from coordinare_service_inference.environment.models import (
    EXECUTION_PATH_PATTERN,
    MAX_DUPLICATE_PAIRS,
)
from coordinare_service_inference.environment.scope_revision import MAX_SCOPE_REVISION_CHANGES
from coordinare_service_inference.environment.static_rules import CHECK_TIMEOUT_CEILING
from coordinare_service_inference.environment.system_packages import (
    COMMAND as SYSTEM_PACKAGES_COMMAND,
)
from pydantic import BaseModel

from coordinare.services.conductor_calls import TRUNCATED_FINISH_REASONS
from coordinare.services.environment_attempt import (
    HOLD_CODES,
    AttemptBudget,
    EnvironmentDiscoveryError,
)
from coordinare.services.environment_discovery_prompts import correction_instruction
from coordinare.services.environment_image_builds import IMAGE_REF
from coordinare.services.environment_proposal_patch import MAX_PATH_DEPTH, PATCH_INSTRUCTION
from coordinare.services.model_output_cap import REPETITION_FINISH

if TYPE_CHECKING:
    from collections.abc import Collection, Mapping, Sequence

    from pydantic import ValidationError

    from coordinare.services.environment_discovery import DiscoveryLimits

_ASCII_CONTROL_BOUND = 32


def _json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), sort_keys=True)


def _valid_path(path: Any) -> bool:
    return (
        isinstance(path, str) and bool(path) and not path.startswith("/")
        and "\\" not in path and all(part not in {"", ".", ".."} for part in path.split("/"))
        and not any(ord(char) < _ASCII_CONTROL_BOUND for char in path)
    )


class _DuplicateJsonKeyError(ValueError):
    """Ambiguous model output must never select either duplicate value."""


def _object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            message = "duplicate JSON key"
            raise _DuplicateJsonKeyError(message)
        result[key] = value
    return result


def _decode_reply(raw: str, name: str, limits: DiscoveryLimits) -> dict[str, Any]:
    if not isinstance(raw, str) or len(raw.encode("utf-8")) > limits.max_output_bytes:
        message = f"{name} output limit exceeded"
        raise EnvironmentDiscoveryError(message)
    try:
        reply = json.loads(raw, object_pairs_hook=_object)
    except _DuplicateJsonKeyError:
        message = f"{name} returned duplicate JSON keys"
        raise EnvironmentDiscoveryError(message, code="duplicate_json_key") from None
    except (ValueError, RecursionError):
        message = f"{name} returned malformed JSON"
        raise EnvironmentDiscoveryError(message, code="invalid_json_envelope") from None
    if not isinstance(reply, dict):
        message = f"{name} returned an invalid envelope"
        raise EnvironmentDiscoveryError(message, code="invalid_json_envelope")
    return reply


# The unknown key itself is never echoed (see _validation_feedback); the guidance says what to do with it.
EARLIER_CORRECTIONS_LIMIT = 16
UNKNOWN_KEY_GUIDANCE = (
    'The key shown as * at this location is not defined by the response schema. Remove it rather than renaming it: '
    'send only the keys the schema defines, with no notes, counts, placeholders or extra copies of a section beside '
    'them. Put any explanation in the rationale field, and send each section once under its schema key.')
# Dettmore e2e-71: told only "*", the author guessed services_note, set it to null with a correction record (a null
# value is still the key), then rewrote the whole envelope and lost it. The schema's own keys at that location are
# daemon text, so they are listed; a correction record replaces values and cannot delete a key.
ALLOWED_KEYS_GUIDANCE = (
    ' allowed_keys lists every key the schema defines at this location; any other key there is the one to remove. '
    'A correction record cannot delete a key (a null value still sends it): return the complete declaration in the '
    'expected envelope without the extra key.')
SOURCE_DISPOSITION_GUIDANCE = (
    'Each source review decision needs exactly one disposition: covered, source_correction, source_gap or duplicate, '
    'with that disposition\'s required fields. Do not supply a status field; the daemon derives it. '
    'Use criterion_ids only for covered; affected_ids, gap_kind and inspection_requests only for source_gap; '
    'duplicate_of only for duplicate. Every other decision field must be null or []. '
    'Preserve every other decision while correcting this one.')


REVISION_LIMIT_GUIDANCE = (
    f'A scope revision may contain at most {MAX_SCOPE_REVISION_CHANGES} combined add and reassess operations. Established criteria are retained '
    'without resubmission: add only genuinely new obligations and reassess only retained unknown or not_applicable '
    'criteria. Submit the most important changes now; further obligations can follow in a later revision.')
LENGTH_GUIDANCE = ("Shorten this field to at most max_length (characters, or list items for a list): keep it a "
    "summary and leave the rest of the reply unchanged.")
REPLY_LENGTH_GUIDANCE = ("Your reply was cut off at the output limit before the envelope was complete. Reason briefly, "
    "keep rationales short, and return the complete envelope.")
REPETITION_GUIDANCE = ("Your reply was stopped because it began repeating the same text. Reason briefly, write each "
    "record once, and return the complete envelope.")
MAPPING_GUIDANCE = ("criterion_checks must map exactly every required scope criterion id: add each in missing_criteria; "
    "for each in invalid_criteria, map only existing required checks with no scope; drop keys that are not required "
    "criteria (unexpected_keys counts them).")
# Dettmore resume-012k: the delta's S9f138 kept listing a retired check, from the failed manifest's mapping the delta
# left unchanged; corrections named only the criterion, and the author dropped and restored its own edit eleven times.
INVALID_IDS_GUIDANCE = (" invalid_check_ids are declared checks those criteria list that are not required or have a "
    "scope: a retired check (required false) is not one to list, so list the check that replaces it instead. A criterion a "
    "manifest_delta leaves out keeps the failed manifest's list, so write the corrected list for each in "
    "invalid_criteria.")
SCOPE_ID_COLLISION_GUIDANCE = ("A requirement, install, check or service id reuses a scope criterion id (S followed by 16 hex "
    "characters). Give each its own descriptive id, such as req-runtime or check-deps; scope criterion ids appear only "
    "as criterion_checks keys. When unavailable lists them, rename exactly those records and leave every other record "
    "and id unchanged.")
GLOBAL_PART_GUIDANCE = ("This is the global part of a divided manifest. Leave criterion_checks empty: check authors map "
    "criteria. Checks with ids of c, two or three digits, optional letters and a hyphen (c00-, c00a-) belong to check "
    "authors, who write them in their own parts: leave every one of them out of the global part, and never keep a copy "
    "under another id. Rename only a global check of your own whose id happens to take that form.")
CREDENTIAL_GUIDANCE = (
    'Use ${NAME} for every operator credential and local credential. For a credential environment variable named K, '
    'its value must be exactly ${K}. '
    'A credential for a service this manifest starts, such as a local test database password, belongs in '
    'local_credentials as {name, service, purpose} and is referenced as ${NAME}; the trusted runner generates a fresh '
    'value every run, so data that stores it must live under {scratch}, and neither install commands nor activation can use it. '
    'An operator credential (an external service token or key) comes from the trusted runtime; do not invent one, and '
    'unavailable required values hold readiness. A secret no started service owns and no operator supplies, such as a '
    'framework secret key a test run needs, is generated inside the shell command that needs it and referred to there '
    'as $NAME, never ${NAME}, for example '
    'NAME=$(openssl rand -hex 64); export NAME; bin/test, never in a command env field. '
    'Never move a literal credential into argv, activation, scope text or another field; describe a credential-bearing '
    'URL from source without its password.')
LOCAL_CREDENTIAL_GUIDANCE = {
    'local_credential_invalid': ('Each local credential needs a unique name and the id of a service declared in this manifest. '
                                 'A secret no started service owns (for example a framework secret key) is not a local '
                                 'credential: generate it inside the command that needs it, for example '
                                 'NAME=$(openssl rand -hex 64) before the test command.'),
    'local_credential_unused': 'Reference every declared local credential as ${NAME}, or remove the declaration.',
    'local_credential_cache_data': ('A command that uses a generated credential must keep its data under {scratch} '
                                    'and must not reference {cache} in argv, cwd or env other than PATH; reach cached '
                                    'tools through activation path entries.'),
    'local_credential_in_install': ('Install commands and activation cannot use generated credentials; reference the '
                                    'credential only in the service and check commands that need it, or generate a '
                                    'secret no started service owns inside the command, for example '
                                    'NAME=$(openssl rand -hex 64).'),
}
# Phase rules a dependency edge broke; each names the command and the ids it may not depend on.
GRAPH_GUIDANCE = {
    'ruby_shell_quote': ('Shell quoting changed the Ruby program. In a single-quoted shell argument doubled '
                         'apostrophes disappear. Pass ruby -e and the program as separate argv elements and bind '
                         'SQL values with exec_params.'),
    'compose_down_force': ('Docker Compose down has no -f force switch. Put -f FILE before down. Use down -v '
                           '--remove-orphans for the same project and check the cleanup status on every exit.'),
    'unreachable_timeout_status': ('Under set -e a timed-out process exits the script before rc=$?. Run timeout '
                                   'in an if condition and capture its status in else. Verify readiness first and '
                                   'propagate unexpected exits.'),
    'clean_dependency_install_only': ('Checks and service commands run in a clean consumer without install steps; remove '
                                      'the install ids from depends_on and rely on activation instead. When command_ids '
                                      'lists several commands, correct every one of them in this reply.'),
    'missing_prerequisite': 'Every depends_on id must be the id of a command declared in this manifest.',
    'cyclic_prerequisites': 'depends_on edges must not form a cycle; remove one edge between the named commands.',
    'install_dependency_phase': 'Install commands may depend only on other install commands.',
    'check_dependency_phase': ('Checks may depend only on other checks or on service init, start and health commands; '
                               'never on install commands or service stop.'),
    'service_dependency_phase': ('Service init, start and health may depend only on init, start or health commands of '
                                 'other services; never on checks or install commands. Their own order is implied. '
                                 'Remove the named ids from depends_on; if a precondition must be verified, do it '
                                 'inside the service command or in a check that depends on the service.'),
    'duplicate_service_ids': 'Each service needs a unique id.',
    'runtime_env_reserved': ('The private service runtime owns the listed environment variables; remove them from the '
                             'named command or activation env. Reach Docker through the runtime it provides.'),
    'duplicate_command_ids': 'Every install, check and service command needs its own id; rename the listed duplicates.',
    'duplicate_command_content': ('Each listed pair runs the same argv, cwd, env and scope under two ids. Keep one of the '
                                  'two (keep the required one if only one is required) and give it the union of both '
                                  'depends_on lists, the larger timeout_seconds, and required if either was required. Remap '
                                  "the dropped id's criteria to the kept id and rewrite depends_on entries that named the "
                                  'dropped id. A command that needs different behaviour must differ in argv, cwd, env or scope.'),
    'duplicate_requirement_ids': 'Every requirement needs its own id; rename the listed duplicates.',
    'service_scope_mismatch': ("All of a service's init, start, health and stop commands share the start command's "
                               'scope; set the listed commands to it.'),
    'scope_required_service': ('A required service keeps every lifecycle command required; mark the listed commands '
                               'required, or make the whole service optional if the scope allows.'),
    'required_check_missing': 'At least one check must be required.',
    'requirement_source_uninspected': ("A requirement's source must be a file you inspected; read it, or cite one you "
                                       'read.'),
    'empty_reason_missing': 'With no requirements, explain in empty_reason why the environment needs none.',
    'shell_local_template_reference': ('The named command assigns the listed variables itself, so reference them as $NAME '
                                       '(no braces): ${NAME} is a template the runner fills from its environment '
                                       'before the command runs, and it refuses names it does not have.'),
    'record_id_collision': ('Each listed id is used by more than one record. Rename the requirement that shares it '
                            '(for example req-<id>) and keep the check, install and service command ids unchanged.'),
    'global_obligation_removed': ('Your earlier proposals declared the listed required records; keep each id and revise '
                                  'the record in place. Only an id that reuses a scope criterion id may be renamed.'),
    # Maintainer ruling 2026-12-08 (Dettmore resume-012t: axllent/mailpit@sha256:74d6... became axllent/mailpit).
    'image_digest_dropped': ('The named commands name an image without the digest an earlier manifest pinned it by '
                             '(dropped_pins lists each command and the pin it dropped). Keep the pin: write the image '
                             'exactly as dropped_pins shows it, or pin it to another sha256 digest. Never replace a digest '
                             'pin with a bare image name or a tag.'),
    # Dettmore resume-012u: a resent manifest left activation.path out, and the schema default emptied it.
    'activation_path_omitted': ('Your answer left activation.path out, which means no PATH entries, while the earlier '
                                'candidate had the entries activation_path lists. Write activation.path explicitly in '
                                'every answer: keep the listed entries that your installs still create, or write [] '
                                'only when no command needs any of them.'),
    'runtime_endpoint_removed': ('Your earlier answer declared the listed runtime_endpoints, and a service still '
                                 'publishes their guest ports. Put each back in runtime_endpoints exactly as shown, as '
                                 'a JSON array of objects. Remove one only together with the service port it forwards.'),
    'connectivity_gate': ('The named command depends on an install that only tests reachability. Remove the listed ids '
                          'from its depends_on: a command that needs the network fails on its own, and a gate only '
                          'stops every install that depends on it.'),
    'foreign_architecture_artifact': ('The named command downloads a release artifact built for another CPU architecture '
                                      'than the install platform in execution_capabilities.platform. Download the artifact '
                                      'for that platform instead; request a foreign platform only when the repository '
                                      'explicitly requires one.'),
    'system_package_install': ('The named install runs a system package manager install (apt-get or apt install, '
                               'dpkg -i, apk add, dnf or yum install), or an apt fetch (update, download, install -d) '
                               'without the unprivileged options, which this carrier refuses: it has no Linux '
                               'capabilities. Fetch native packages with the daemon command the installation guidance '
                               'gives (' + SYSTEM_PACKAGES_COMMAND + ') and source {cache}/deps/system-packages.env in '
                               'each command that builds against them; or download a prebuilt release archive for '
                               'execution_capabilities.platform.'),
    'system_packages_interpreter': ('The named command runs the daemon\'s system-package module through another '
                                    'interpreter. Only the carrier\'s own interpreter has it: an activated environment\'s '
                                    'python (first on PATH) does not. Run it exactly as given: ' + SYSTEM_PACKAGES_COMMAND
                                    + '.'),
    'forwarded_secret_unset': ('The named command forwards the listed variables to a container by name alone (-e NAME), but '
                               'this command never defines them, so the container receives nothing. Pass the value the '
                               'command does have (-e NAME="$OTHER") or declare NAME in the command env as NAME: ${NAME}.'),
    'self_matching_process_pattern': ('The named command runs pkill -f or pgrep -f inside a shell script that does more than '
                                      'that, so the pattern matches the script\'s own shell and kills or finds it. Write the '
                                      'process id to a file under {scratch} when it starts, and stop it by killing that '
                                      'pid.'),
    # Dettmore resume-012y: a narrowed seeds check dropped DATABASE_HOST and DATABASE_PORT and could not reach Postgres.
    'replacement_env_dropped': ('The named new check replaces a check this repair retires (it acts on one of the same '
                                'paths) but leaves out environment variables the retired check set (unavailable lists '
                                'them), so it runs against different settings, such as a database it cannot reach. Copy '
                                'each listed variable, with the retired check\'s value, into the new check\'s env.'),
    # Dettmore native-007: a repair moved an export onto its own statement and added mkdir -p, and the install failed
    # again with the same line. command_ids lists every such command.
    'failed_command_unchanged': ('Each named install or check failed in the last execution, and this repair edits it '
                                 'without changing what it runs: only shell options, how its variable assignments are '
                                 'split or exported, or mkdir of a directory its failure output does not name changed. '
                                 'It would fail the same way. Change what its failure line names (for a tool that '
                                 'ignored a setting, the setting that tool actually reads), or leave the command as it '
                                 'was and repair the install, service or activation it depends on.'),
    # Dettmore resume-012v: a check failed on Permission denied for a stale output directory, and the repair narrowed
    # its target twice and then replaced it. command_ids lists every such check.
    'environment_failure_dodged': ('Each named check failed on environment state (a permission, read-only file system or '
                                   'full disk error in its failure output), and this repair retires it or drops its '
                                   'program or one of the paths it acts on. That makes the check easier to pass without '
                                   'touching the cause. Keep the check with its program and every path it names, and '
                                   'repair the cause instead: for example write its output under {scratch}, remove or '
                                   'recreate the stale path, or fix the install that created it read-only.'),
    # Dettmore resume-012v: a failing rubycritic check was replaced by c00-rubycritic-spec's own command with
    # --format progress for --format documentation, and the real failure (Permission denied) was never repaired.
    'near_duplicate_check': ('The named new check repeats the existing check in unavailable except for how its output '
                             'is shown: a --format, --reporter, colour or verbosity flag, shell options such as set -euo '
                             'pipefail, or ; against &&. It verifies the same thing and passes or fails with it, so it '
                             'adds nothing and cannot stand in for a failing check. Remove the new check, keep the '
                             'existing one, and repair the cause the failure output names.'),
    # Dettmore resume-012s: four checks failed with NameError on their own success marker (puts :bundle-ok).
    'ruby_dashed_symbol': ('The named command\'s ruby -e program writes a symbol with a dash (unavailable lists it), '
                           'such as puts :bundle-ok, which Ruby reads as :bundle minus a name ok and fails with '
                           'NameError after the work it verified. Write the marker as a quoted string, puts "bundle-ok", '
                           'or as a symbol without dashes, puts :bundle_ok.'),
    'masked_check_status': ('The named required check discards the failure of the work it verifies: it ends with a '
                            'command masked by || true, || :, || echo or || exit 0, or masks a chain of commands '
                            'joined by && that way, so it passes whatever that work does. Let the verified command\'s '
                            'own exit status be the check\'s: drop the fallback, or move preparation that may fail '
                            'harmlessly into its own step and keep the verified commands unmasked.'),
    'activation_path_replaced': ('activation.env sets PATH, which replaces the guest\'s own PATH for every install, service '
                                 'and check command, so even the shell and system tools are not found. Remove PATH from '
                                 'activation.env and list each tool directory in activation.path instead: those entries '
                                 'are prepended to the guest PATH.'),
    'activation_path_uncreated': ('Each listed activation path entry (its 0-based position in activation.path, and in '
                                  'activation_path the entry itself) is not created or populated by any install '
                                  'command. Have an install command create that path or a directory it lives in, or '
                                  'remove the entry.'),
    # Maintainer ruling 2026-11-28 (nare-native-047). Without an entry here the refusal reached authors as a bare
    # invalid_contract_value that named neither the rule nor the checks.
    'check_timeout_ceiling': (f'Each named check is given more than {int(CHECK_TIMEOUT_CEILING)} seconds, the most a '
                              'check may have. A check runs one small sample through the project\'s own runner: narrow '
                              'each named check to such a sample (one test file, one benchmark case, one build target) '
                              f'and set its timeout_seconds to at most {int(CHECK_TIMEOUT_CEILING)}. A whole suite, every '
                              'shard of one, a full build or a benchmark tier is never a check. Keep each check\'s id, '
                              'required status, scope and every criterion and requirement that lists it.'),
    # Maintainer ruling 2026-12-06 (issue 376, dettmore-scope-012): an image build nothing starts is refused.
    # _name_choices adds the install, the images and the checks by name, since the native runtime shows only this text.
    'unused_image_build': ('The named install builds a container image that no required check and no service starts, '
                           'so the build spends install time, often most of the install limit, on nothing. A check that '
                           'only confirms the image exists (docker image inspect, docker images, docker image ls, '
                           'docker inspect) does not use it. Remove the image build from the named install (the whole '
                           'install if it does nothing else) and remove each check listed in unavailable; where your '
                           'part must keep a listed check\'s id, rewrite that check in place so it no longer needs the '
                           'image. Only if a scope criterion really needs this image to run, keep the build and add a '
                           'required check that starts it, for example docker run --rm <image> <one short command>.'),
}
GLOBAL_PART_GUIDANCE_DETAIL = {'guidance': GLOBAL_PART_GUIDANCE}


def nested_responses_guidance(key: str | None) -> str:
    """Names the envelope's own main key, which the misplaced finding_responses was nested under."""
    if key is None:
        return ('finding_responses belongs at the top level of the envelope, beside its main key, never nested inside '
                'it: return {"<main key>": {...}, "finding_responses": [...]}.')
    return (f'finding_responses belongs beside {key} at the top level of the envelope, never inside {key}: '
            f'return {{"{key}": {{...}}, "finding_responses": [...]}}.')


NESTED_RESPONSES_GUIDANCE = nested_responses_guidance('scope')
SOURCE_PATH_GUIDANCE = (
    'Each source must be one exact repository-relative file path that you inspected: no directories, ./ prefixes, '
    'trailing slashes, URLs or annotations.')
def _value_guidance(location: Sequence[object]) -> str | None:
    """The rule an otherwise unexplained invalid_contract_value at ``location`` broke, where one field has a known set."""
    if "sources" in location:
        return SOURCE_PATH_GUIDANCE
    return ENV_GUIDANCE if list(location[-1:]) == ["env"] else None


# Dettmore resume-012j: an activation env setting BASH_ENV was refused as activation.env invalid_contract_value,
# naming no rule; the author had to guess which of some sixty keys it had broken.
ENV_GUIDANCE = (
    'Every env key must be a shell variable name. BASH_ENV, ENV and COORDINARE_ENV_* are reserved for trusted '
    'orchestration: never set them. References between keys must not form a cycle, and an activation key may '
    'reference itself only as exactly ${NAME}. Remove the offending key or value rather than renaming it.')


def _revision_limit(error: Mapping[str, Any], location: list[Any]) -> dict[str, Any] | None:
    """Only daemon-owned counts escape; the oversized proposal content is never echoed."""
    context = error.get('ctx') or {}
    if error['type'] == 'too_long' and 'scope_revision' in location and location[-1:] in (['add'], ['reassess']):
        return {'limit': context.get('max_length'), 'submitted': context.get('actual_length'), 'guidance': REVISION_LIMIT_GUIDANCE}
    if error['type'] == 'scope_revision_limit':
        return {'limit': context.get('limit'), 'submitted': context.get('submitted'), 'guidance': REVISION_LIMIT_GUIDANCE}
    return None


NUMERIC_BOUND_CODES = frozenset({"greater_than", "greater_than_equal", "less_than", "less_than_equal"})
# The schema-owned value a choice or pattern error names: (context key, reported name).
CHOICE_CONTEXT = {"literal_error": ("expected", "allowed"), "union_tag_not_found": ("expected_tags", "allowed"),
                  "union_tag_invalid": ("expected_tags", "allowed"), "string_pattern_mismatch": ("pattern", "pattern")}


def _schema_bounds(code: str, error: Mapping[str, Any], *, guided: bool) -> dict[str, Any]:
    """The schema's own bound for a size, range, choice or missing-field error; submitted values are never echoed."""
    context = error.get("ctx") or {}
    location = error.get("loc") or ()
    found: dict[str, Any] = {}
    if code == "missing" and location and isinstance(location[-1], str):
        # A missing field is always a declared schema field, so naming it echoes nothing the model wrote.
        found["missing_field"] = location[-1][:64]
    if code in {"string_too_long", "too_long"} and isinstance(context.get("max_length"), int):
        found.update({"max_length": context["max_length"], **({} if guided else {"guidance": LENGTH_GUIDANCE})})
    if code in {"string_too_short", "too_short"} and isinstance(context.get("min_length"), int):
        found["min_length"] = context["min_length"]
    if code in NUMERIC_BOUND_CODES:
        found.update({name: context[key] for key, name in (("gt", "greater_than"), ("ge", "at_least"),
                                                           ("lt", "less_than"), ("le", "at_most"))
                      if isinstance(context.get(key), int | float)})
    if code == "scope_required_check_mapping":
        found.update({key: context[key] for key in ("missing_criteria", "invalid_criteria", "unexpected_keys") if key in context})
        unusable = [_graph_id(identifier) for identifier in context.get("invalid_check_ids") or []
                    if isinstance(identifier, str)]
        found.update({"invalid_check_ids": unusable[:64]} if unusable else {})
        found["guidance"] = MAPPING_GUIDANCE + (INVALID_IDS_GUIDANCE if unusable else "")
    if code in CHOICE_CONTEXT and isinstance(context.get(CHOICE_CONTEXT[code][0]), str):
        found[CHOICE_CONTEXT[code][1]] = context[CHOICE_CONTEXT[code][0]][:512]
    return found


GRAPH_ID = re.compile(r"[A-Za-z0-9_.:-]{1,128}")


ENV_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]{0,63}")


def _credential_detail(error: Mapping[str, Any], location: Sequence[Any]) -> dict[str, Any]:
    """Name the credential variable and the one value it accepts, before the general rule.

    Dettmore e2e-91: told only the general rule, the author wrote DATABASE_PASSWORD: ${PG_PASSWORD} in activation and
    then in four checks, 13 times, until the schema budget held the attempt. The variable name is schema-checked.
    """
    variable = (error.get("ctx") or {}).get("variable")
    if not isinstance(variable, str) or not ENV_NAME.fullmatch(variable):
        return {"guidance": CREDENTIAL_GUIDANCE}
    named = (f"{variable} must be exactly ${{{variable}}}, never another variable's reference: name the credential "
             f"itself {variable} (in local_credentials for a service this manifest starts). "
             f"This env entry only looks up {variable}. For a disposable test value needed only inside the "
             "command, omit the entry and generate the value in that shell. ")
    if "activation" in location:
        named += (f"Activation cannot carry a credential: remove {variable} from activation.env and set "
                  f"{variable}: ${{{variable}}} in the env of each command that needs it. ")
    return {"variable": variable, "guidance": named + CREDENTIAL_GUIDANCE}


def _graph_ids(error: Mapping[str, Any]) -> dict[str, Any]:
    """Command ids already passed the schema's id pattern; anything else is dropped, never echoed."""
    context = error.get("ctx") or {}
    found: dict[str, Any] = {}
    if isinstance(context.get("command_id"), str) and GRAPH_ID.fullmatch(context["command_id"]):
        found["command_id"] = context["command_id"]
    unavailable = [value for value in context.get("unavailable") or [] if isinstance(value, str) and GRAPH_ID.fullmatch(value)]
    if unavailable:
        found["unavailable"] = unavailable[:8]
    if command_ids := [value for value in context.get("command_ids") or [] if isinstance(value, str) and GRAPH_ID.fullmatch(value)]:
        found["command_ids"] = command_ids[:32]
    return found


ENV_NAME = re.compile(r'[A-Za-z_][A-Za-z0-9_]{0,63}')


def _cache_variables(error: Mapping[str, Any]) -> dict[str, Any]:
    """The variables a credential-using command assigns into {cache}, and which of them activation already sets for
    every command; names only, each matched against the variable-name pattern, never the command's text."""
    context = error.get("ctx") or {}
    names = [value for value in context.get("cache_variables") or [] if isinstance(value, str) and ENV_NAME.fullmatch(value)]
    if not names:
        return {}
    preset = [value for value in context.get("activation_sets") or [] if value in names]
    detail: dict[str, Any] = {'cache_variables': names[:8]}
    if preset:
        detail['activation_sets'] = preset[:8]
        detail['guidance'] = (f"{LOCAL_CREDENTIAL_GUIDANCE['local_credential_cache_data']} activation.env already sets "
                              f"{', '.join(preset[:8])} for every command: delete those assignments from this command "
                              "(export lines and env entries alike) and rely on activation. Assign no other "
                              "variable a {cache} path here.")
    return detail


PAIR_SIZE = len(('first', 'second'))


def _graph_id(identifier: str) -> str:
    return identifier if GRAPH_ID.fullmatch(identifier) else '(unnamed)'


def retirement_guidance(retire: Sequence[str], instead: str) -> str:
    """How to retire checks that failed in an execution and never passed, naming only their ids (maintainer ruling
    2026-11-29: such a check may be retired and replaced; ruling 2026-12-06: so may one the runner stopped at the check
    ceiling). ``instead`` says what the retirement replaces, such as
    removing the check. One wording for every correction that offers a retirement: the candidate's lock, the global
    author's own phase and the criterion coverage rule."""
    names = ', '.join(_graph_id(identifier) for identifier in retire)
    return (f"{names} failed in an execution and never passed, so {instead}: keep it in checks exactly as it ran with "
            f"required false, and add a new required check under a new id (such as {_graph_id(retire[0] + '-r1')}) that "
            "takes its place in criterion_checks, in every requirement and in every depends_on (a check the runner "
            f"stopped at the {int(CHECK_TIMEOUT_CEILING)} second check ceiling counts as failed: its replacement runs a "
            "smaller sample that finishes within it)")


DUPLICATE_KEEP_GUIDANCE = ("An execution fixed each id in keep: of a pair that names one, keep that id exactly as "
                           "fixed_checks gives it and drop the other, remapping its criteria and depends_on to the kept "
                           "id. A replacement for a retired check must differ from it in argv, cwd, env or scope.")


def kept_of_pairs(pairs: Sequence[Sequence[str]], fixed: Collection[str]) -> list[str]:
    """The fixed (executed) check of each duplicate pair that has exactly one, which the correction names as the one
    to keep. Dettmore resume-012c: told to keep one of a duplicate pair, a check author dropped the executed one."""
    return sorted({identifier for pair in pairs for identifier in pair
                   if identifier in fixed and sum(other in fixed for other in pair) == 1})


def _context_ids(error: Mapping[str, Any], key: str) -> list[str]:
    """A daemon-composed id list from the error's context; anything not id-shaped is dropped, never echoed."""
    values = (error.get('ctx') or {}).get(key) or []
    return [value for value in values if isinstance(value, str) and GRAPH_ID.fullmatch(value)][:16]


def _name_choices(code: str, error: Mapping[str, Any], detail: dict[str, Any]) -> None:
    """The choice a correction may name from the daemon's own context: a removed global check that may be retired
    instead, and the fixed check of a duplicate pair to keep."""
    if code == 'global_obligation_removed' and (retire := [identifier for identifier in _context_ids(error, 'retirable')
                                                           if identifier in detail.get('unavailable', [])]):
        detail['guidance'] = f"{detail['guidance']} {retirement_guidance(retire, 'retire each instead of removing it')}."
    if code == 'duplicate_command_content' and (keep := kept_of_pairs(detail['pairs'], _context_ids(error, 'keep'))):
        detail.update(keep=keep, guidance=f"{detail['guidance']} {DUPLICATE_KEEP_GUIDANCE}")
    if code == 'unused_image_build':
        detail.update(_unused_image_detail(error, detail))


def _unused_image_detail(error: Mapping[str, Any], detail: Mapping[str, Any]) -> dict[str, Any]:
    """The refused install, its image names and its checks in the guidance itself: the native runtime shows the
    author only the guidance text. Every value passed the command id or image reference pattern."""
    images = [image for image in (error.get('ctx') or {}).get('images') or []
              if isinstance(image, str) and IMAGE_REF.fullmatch(image)][:8]
    checks = detail.get('unavailable') or []
    named = (f" Install: {detail.get('command_id', '(unnamed)')}. Images it builds: {', '.join(images) or '(unnamed)'}. "
             + (f"Checks that only confirm the image exists or are not required: {', '.join(checks)}."
                if checks else 'No check names the image.'))
    return {'images': images, 'guidance': f"{detail['guidance']}{named}"}


def _id_pairs(error: Mapping[str, Any]) -> list[list[str]]:
    """Each pair names two schema-validated command ids; a malformed pair is dropped, never echoed."""
    pairs = (error.get('ctx') or {}).get('pairs') or []
    return [pair for pair in pairs if isinstance(pair, list) and len(pair) == PAIR_SIZE
            and all(isinstance(value, str) and GRAPH_ID.fullmatch(value) for value in pair)][:MAX_DUPLICATE_PAIRS]


def _model_named(title: str) -> type[BaseModel] | None:
    """The one loaded model class with this name; an ambiguous or unknown name resolves to none."""
    found: list[type[BaseModel]] = []
    pending: list[type[BaseModel]] = [BaseModel]
    seen: set[type[BaseModel]] = set()
    while pending:
        for child in pending.pop().__subclasses__():
            if child not in seen:
                seen.add(child)
                pending.append(child)
                if child.__name__ == title:
                    found.append(child)
    return found[0] if len(found) == 1 else None


def _single_model(annotation: Any) -> type[BaseModel] | None:
    """The one model class an annotation holds through Optional, list, dict or Annotated; unions of models give none."""
    if isinstance(annotation, type) and issubclass(annotation, BaseModel):
        return annotation
    models = {model for argument in get_args(annotation) if (model := _single_model(argument)) is not None}
    return models.pop() if len(models) == 1 else None


def _allowed_keys(title: str, loc: tuple[Any, ...]) -> list[str]:
    """The schema's keys at the object an extra key was found in, read from the daemon's own models, never the reply."""
    model = _model_named(title)
    for part in loc:
        if model is None:
            return []
        if type(part) is int:
            continue
        field = next((info for name, info in model.model_fields.items() if part in {name, info.alias}), None)
        if field is None:
            return []
        model = _single_model(field.annotation)
    if model is None:
        return []
    return sorted(info.alias or name for name, info in model.model_fields.items())


def _unknown_key_detail(title: str, parent: tuple[Any, ...]) -> dict[str, Any]:
    """Removal guidance for an unknown key, with the schema's own keys at its location when they are known."""
    if allowed := _allowed_keys(title, parent):
        return {'allowed_keys': allowed, 'guidance': UNKNOWN_KEY_GUIDANCE + ALLOWED_KEYS_GUIDANCE}
    return {'guidance': UNKNOWN_KEY_GUIDANCE}


ENDPOINT_ID = re.compile(r'^[A-Za-z0-9_.:-]{1,128}$')
MAX_PORT = 65535


def _endpoint_values(error: Mapping[str, Any]) -> list[dict[str, Any]]:
    """The forwards a runtime_endpoint_removed error names, rebuilt from their typed fields only."""
    endpoints = (error.get('ctx') or {}).get('runtime_endpoints') or []
    return [{'id': item['id'], 'bind_address': '127.0.0.1', 'guest_port': item['guest_port'], 'outer_port': item['outer_port']}
            for item in endpoints[:16] if isinstance(item, dict) and isinstance(item.get('id'), str) and ENDPOINT_ID.match(item['id'])
            and item.get('bind_address') == '127.0.0.1'
            and all(type(item.get(key)) is int and 0 < item[key] <= MAX_PORT for key in ('guest_port', 'outer_port'))]


DIGEST_PIN = re.compile(r"[a-z0-9][a-z0-9._/:-]{0,255}@sha256:[0-9a-f]{64}")


def _pin_values(error: Mapping[str, Any]) -> list[dict[str, str]]:
    """The pins an image_digest_dropped error names, each matched against the id and pin patterns, never echoed."""
    pins = (error.get('ctx') or {}).get('dropped_pins') or []
    return [{'command_id': item['command_id'], 'pin': item['pin']} for item in pins[:16]
            if isinstance(item, dict) and isinstance(item.get('command_id'), str) and GRAPH_ID.fullmatch(item['command_id'])
            and isinstance(item.get('pin'), str) and DIGEST_PIN.fullmatch(item['pin'])]


ACTIVATION_PATH = re.compile(EXECUTION_PATH_PATTERN)
ACTIVATION_PATH_CHARS = 512


def _path_values(error: Mapping[str, Any]) -> list[str]:
    """The activation path entries an activation_path_omitted or activation_path_uncreated error names, each matched
    against the schema pattern."""
    paths = (error.get('ctx') or {}).get('activation_path') or []
    return [path for path in paths[:32] if isinstance(path, str) and len(path) <= ACTIVATION_PATH_CHARS and ACTIVATION_PATH.fullmatch(path)]


def _validation_feedback(exc: ValidationError) -> list[dict[str, Any]]:
    """Do not expose arbitrary keys, candidate values, validator context or prose."""
    allowed_fields = {"requirements", "checks", "install", "services", "activation", "id", "source", "description",
                      "depends_on", "required", "scope", "argv", "cwd", "env", "path", "timeout_seconds",
                      "schema_version", "policy_version", "empty_reason", "inputs", "manifest_digest",
                      "source_commit", "symphony_name", "sources", "verdict", "rationale", "capabilities_digest", "inventory_digest",
                      "commands", "citations", "questions", "probe", "manifest", "assessment", "findings", "decisions",
                      "finding_responses", "finding_id", "issue", "category", "affected_ids", "duplicate_of", "status",
                      "capability_unavailable", "criteria", "applicability", "usability", "runtime_needs", "scope_assessment", "criterion_checks", "runtime_endpoints", "scope_revision", "base_digest", "add", "reassess", "criterion_id", "criterion",
                      "disposition", "criterion_ids", "gap_kind", "inspection_requests", "covered", "source_correction",
                      "source_gap", "duplicate", "local_credentials", "name", "purpose", "service",
                      # Envelope keys, so misplaced finding_responses guidance can name the real one.
                      "shard_summary", "listing_triage", "scope_consolidation", "shard_checks", "verdicts", "groups"}
    result = []
    # The key a misplaced finding_responses was nested under is the envelope's main key, named in the guidance.
    nested_key = next((str(error["loc"][0]) for error in exc.errors(include_url=False, include_input=False)
                       if error["type"] == "extra_forbidden" and tuple(error["loc"][1:2]) == ("finding_responses",)
                       and error["loc"][0] in allowed_fields), None)
    for error in exc.errors(include_url=False, include_input=False)[:16]:
        location = [part if (isinstance(part, str) and part in allowed_fields) or type(part) is int else "*"
                    for part in error["loc"][:8]]
        kind = error["type"]
        code = kind if kind in {
            "missing", "extra_forbidden", "string_type", "list_type", "dict_type", "bool_type",
            "literal_error", "int_type", "string_pattern_mismatch", "string_too_short", "string_too_long", "too_short", "too_long",
            "requirement_check_reference", "runtime_credential_reference",
            "probe_id_maps", "probe_cited_question", "probe_required_true", "probe_citations_uninspected",
            "scope_identity_mismatch", "scope_required_check_mapping", "scope_required_service", "scope_id_collision",
            "finding_citations_invalid", "union_tag_not_found", "union_tag_invalid", "global_part_invalid",
            "greater_than", "greater_than_equal", "less_than", "less_than_equal", "int_parsing", "float_parsing",
            "bool_parsing", "int_from_float", *LOCAL_CREDENTIAL_GUIDANCE, *GRAPH_GUIDANCE,
        } else "invalid_contract_value"
        scope_locations = {'scope_required_check_mapping': 'criterion_checks', 'scope_identity_mismatch': 'scope_contract_digest',
                           'scope_required_service': 'services', 'scope_id_collision': 'id'}
        if code in scope_locations:
            location = [scope_locations[code]]
        detail: dict[str, Any] = {"location": location, "code": code, **(_revision_limit(error, location) or {})}
        if code == "invalid_contract_value" and "guidance" not in detail and (guidance := _value_guidance(location)):
            detail["guidance"] = guidance
        if code == "finding_citations_invalid" or (code == "too_short" and location[-1:] == ["sources"]):
            detail["guidance"] = ("Supply a nonempty list of unique exact inspected file paths as source citations. "
                "Even an open finding response needs supporting source evidence. "
                "Do not use directory paths, duplicate citations or uninspected files; inspect relevant source first.")
        if code in {"union_tag_not_found", "union_tag_invalid"} or (
                code == "extra_forbidden" and "scope_assessment" in location and "decisions" in location):
            detail["guidance"] = SOURCE_DISPOSITION_GUIDANCE
        unknown_key = code == "extra_forbidden" and location[-1:] == ["*"] and "guidance" not in detail
        if code == "global_part_invalid" or unknown_key:
            detail.update(GLOBAL_PART_GUIDANCE_DETAIL if code == "global_part_invalid"
                          else _unknown_key_detail(exc.title, error["loc"][:-1]))
        if code == "scope_id_collision":
            detail.update(_graph_ids(error), guidance=SCOPE_ID_COLLISION_GUIDANCE)
        detail.update(_schema_bounds(code, error, guided="guidance" in detail))
        if code == "runtime_credential_reference":
            detail.update(_credential_detail(error, location))
        if code in LOCAL_CREDENTIAL_GUIDANCE:
            detail.update(_graph_ids(error), guidance=LOCAL_CREDENTIAL_GUIDANCE[code])
            # Only local_credential_cache_data carries cache variable names; for the rest this adds nothing.
            detail.update(_cache_variables(error))
        if code in GRAPH_GUIDANCE:
            detail.update(_graph_ids(error), guidance=GRAPH_GUIDANCE[code])
        if code == 'duplicate_command_content':
            detail['pairs'] = _id_pairs(error)
        _name_choices(code, error, detail)
        detail.update({'runtime_endpoints': _endpoint_values(error)} if code == 'runtime_endpoint_removed' else {})
        detail.update({'dropped_pins': _pin_values(error)} if code == 'image_digest_dropped' else {})
        detail.update({'activation_path': _path_values(error)}
                      if code in {'activation_path_omitted', 'activation_path_uncreated'} else {})
        if (code == "extra_forbidden" and location[1:2] == ["finding_responses"] and location[0] != "*") or (
                code == "missing" and location == ["finding_responses"]):
            detail["guidance"] = nested_responses_guidance(nested_key)
        result.append(detail)
    return result


# 427: how much of a reply that could not be read as one JSON object goes back to the model with its correction. The
# whole of a near-limit reply, resent on every later call, could overflow the context window.
UNREAD_CODES = frozenset({'invalid_json_envelope', 'duplicate_json_key'})
UNREAD_ECHO_CHARS = 2048


@dataclass(frozen=True)
class CorrectionContext:
    """The requesting conversation owns its reply format and patch permission."""

    envelope: str
    can_patch: bool = False
    finish_reason: str | None = None
    # Errors this conversation was corrected for before and no longer makes, so a fix does not undo an earlier one.
    earlier_errors: tuple[dict[str, Any], ...] = ()


def _repair(messages: list[dict[str, str]], raw: str, errors: list[dict[str, Any]], budget: AttemptBudget, *,
            context: CorrectionContext | None = None) -> None:
    explain_rejection(messages, raw, errors, budget, context=context)
    cut_off = (context.finish_reason if context is not None else budget.last_finish_reason) in TRUNCATED_FINISH_REASONS
    # In a native attempt each agent session has its own allowance within the generation backstop; the daemon's own
    # corrections (merge rounds and the like) get one per envelope. The JSON transport keeps the generation total.
    envelope = (context or CorrectionContext(budget.expected_envelope)).envelope
    try:
        budget.reserve_repair("schema", session=f"daemon:{envelope}" if budget.agent_context is not None else None)
    except EnvironmentDiscoveryError as exc:
        if not cut_off or exc.code != HOLD_CODES["schema"]:
            raise
        # 416: corrections that ran out on a cut-off reply say so, and never read as a malformed contract alone.
        message = f"{exc}; the last reply was cut off at its output limit"
        raise EnvironmentDiscoveryError(message, code=exc.code) from exc


def explain_rejection(messages: list[dict[str, str]], raw: str, errors: list[dict[str, Any]], budget: AttemptBudget, *,
                      context: CorrectionContext | None = None) -> None:
    """Return a rejected reply with its errors; callers own how the correction is counted."""
    # Parallel conversations share counters, but each owns the format requested for its reply.
    context = context or CorrectionContext(budget.expected_envelope, finish_reason=budget.last_finish_reason)
    envelope, can_patch = context.envelope, context.can_patch
    if context.finish_reason == 'length':
        # The reply was cut off at the output limit, usually by long hidden reasoning, not by the envelope itself.
        errors = [*errors, {'code': 'reply_length_limit', 'location': [],
                            'guidance': REPLY_LENGTH_GUIDANCE}]
    if context.finish_reason == REPETITION_FINISH:
        errors = [*errors, {'code': 'reply_repetition', 'location': [], 'guidance': REPETITION_GUIDANCE}]
    if budget.scope_contract is not None:
        required_ids = [c.id for c in budget.scope_contract.definition.criteria if c.applicability == 'required']
        for error in errors:
            if error['code'] == 'scope_required_check_mapping':
                error['required_criterion_ids'] = required_ids
    if envelope == 'scope_assessment' and budget.scope_findings is not None:
        for error in errors:
            if error['code'] == 'review_findings_invalid' and error['location'] == ['scope_assessment', 'decisions']:
                error.setdefault('required_decision_ids', [record.id for record in budget.scope_findings.records])
    if can_patch and envelope in {'manifest', 'assessment'}:
        for error in errors:
            location = error['location']
            if location and '*' not in location:
                root = envelope
                path = location if location[0] in {'manifest', 'finding_responses', 'assessment'} else [root, *location]
                if len(path) <= MAX_PATH_DEPTH:
                    error['correction_path'] = path
    budget.validation_codes.extend(error["code"] for error in errors)
    earlier = [{"location": error["location"], "code": error["code"]}
               for error in context.earlier_errors[:EARLIER_CORRECTIONS_LIMIT]]
    unread = any(error["code"] in UNREAD_CODES for error in errors)
    messages.extend([{"role": "assistant", "content": raw[:UNREAD_ECHO_CHARS] if unread else raw},
                     {"role": "user", "content": _json({"validation_errors": errors,
                        **({"earlier_corrections": earlier} if earlier else {}),
                        "expected_envelope": envelope,
                        "instruction": (PATCH_INSTRUCTION if can_patch else correction_instruction(envelope)) +
                        "When supplied, copy correction_path exactly into the patch path; location is a diagnostic field path. "
                        "Preserve every required obligation and inspected input. "
                        "Never rename or remove existing required requirement/check/service IDs; revise their definitions in place. "
                        "Use list_files for directories and read_files only for exact file paths from listings. " +
                        ("Use required executable check IDs, not commands or install-only prerequisites. "
                         if envelope in {"manifest", "manifest_delta", "assessment", "shard_checks"} else
                         "Preserve source-defined scope; do not generate commands during source review. "
                         if envelope in {"scope", "scope_revision", "scope_assessment", "shard_summary",
                                                         "listing_triage", "scope_consolidation"} else "") +
                        ("Keep every fix listed in earlier_corrections: those errors were corrected before, and a reply "
                         "that makes one again is rejected again. Change only what validation_errors names. "
                         if earlier else "") +
                        "Independent review and successful clean execution remain mandatory."})}])


def _checked_inventory(paths: Sequence[str], bounds: DiscoveryLimits) -> list[str]:
    if isinstance(paths, str) or len(paths) > bounds.max_inventory_entries:
        message = "source inventory limit exceeded or invalid inventory"
        raise EnvironmentDiscoveryError(message)
    if any(not _valid_path(path) for path in paths) or len(set(paths)) != len(paths):
        message = "source inventory contains invalid or duplicate paths"
        raise EnvironmentDiscoveryError(message)
    inventory = sorted(paths)
    if len(_json(inventory).encode()) > bounds.max_source_bytes:
        message = "source inventory byte limit exceeded"
        raise EnvironmentDiscoveryError(message)
    return inventory
