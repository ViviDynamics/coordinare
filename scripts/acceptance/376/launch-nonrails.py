"""Native Task 8 adaptation of the reviewed 353 bootstrap launcher.

Only checkout/artifact locations and obsolete legacy backend patch differ; execution gates and budgets are retained.

Fresh logical attempt per run (standing authority), production pipeline only: discovery, independent source and
executable review, probes, approvals, installation, offline clean consumer and cleanup, through
scripts/validate_environment_repositories.main with unchanged gates. Budgets: 8 scope, 8 executable, 8 schema,
4 execution repairs (raised from 2 by Jason's ruling, 2026-10-31). Runtime: 8 CPUs (the guest gets half), 4096 MiB, 7200 s sessions, native guest plus the other
CPU's guest as alternate.

usage: 353-launch.py REPO LABEL --base sha256:IMAGE --head SHA [--reuse-scope-from DIR | --reuse-authored-scope-from DIR] [--no-execute] [--unattended]
       [--resume-from DIR [--resume-mode debug|reviewed] [--resume-attempt N] [--resume-max-repairs N]
        [--resume-seconds S]] [--native-provider openai|anthropic --model MODEL]

--unattended (Jason, 2026-11-01): probes and execution run without operator approval, as in the daemon.

--resume-from (maintainer ruling 2026-11-27) starts from a finished run's accepted contract, rebound to this run's image,
with no discovery. --resume-mode picks how it is accepted:

- debug (the default) never counts toward the ship gate: no review or model call. Its result.json says gate_eligible
  false, a pass is status "resume_ready" (never "ready") and the launcher exits non-zero. One-hour attempt.
- reviewed (maintainer ruling 2026-11-28) may count: the rebound manifest must pass current admission, then a fresh
  independent review of it and of the source run's reused scope in this run, before any execution; no revision is
  authored, so a non-accepting review holds. result.json says mode resume_reviewed and gate_eligible true only after
  that review accepted; a pass is status "ready". Three-hour attempt.
  A saved manifest current admission refuses (maintainer ruling 2026-11-29: nare-native-047 attempt-002's checks over
  the 900 s ceiling) holds as resume_admission_refused with --resume-max-repairs 0. With 1 or more, the resume spends
  one on an admission repair instead. It is closure-limited (ruling 2026-11-29, after nare-review-001): only the
  refused checks and the mappings that list them may change, every other record stays exactly as saved, and the
  result meets the same admission, fresh review and execution gates. A rejected admission repair holds; it never
  falls back to a full repair. result.json's resumed_from.admission_repair records the refused codes and check ids.

--native-provider anthropic (maintainer approval 2026-12-06) runs the native agent runtime on nare's Anthropic transport
through the gateway's Anthropic Messages endpoint, instead of the OpenAI-compatible translation, for a Claude --model.
Thinking blocks, tool_use and stop reasons then arrive as Anthropic sends them. Answers are encoded as a tool call
(--structured-transport tool_call), max_tokens is the transport's non-streaming ceiling, and no --effort is sent, so
the model's own default effort applies. The default, openai, launches exactly as before.

Either mode adds one hour per raised repair (--resume-max-repairs, default 0) and takes --resume-seconds instead. A
resume's model call allowance is 512, plus 256 per raised repair (an execution repair authors again).
"""
from __future__ import annotations

import argparse
import json
import os
import signal
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
os.chdir(ROOT)
sys.path.insert(0, str(ROOT))

parser = argparse.ArgumentParser()
parser.add_argument('repo')
parser.add_argument('label', help='fresh profile label, e.g. dettmore-e2e-01')
parser.add_argument('--base', required=True, help='local immutable carrier image id')
parser.add_argument('--head', required=True, help='commit whose full local suite and preflight passed')
parser.add_argument('--reuse-scope-from', type=Path, default=None)
# Jason ruling 2026-12-04: a relaunch may seed from a crashed run's authored, unreviewed scope; the scope is then
# reviewed afresh from round 1. DIR is the crashed run's output directory (holding REPO/environment-attempt.json).
parser.add_argument('--reuse-authored-scope-from', type=Path, default=None)
parser.add_argument('--no-execute', action='store_true', help='discovery and review only (Monorepo scope lane)')
parser.add_argument('--unattended', action='store_true', help='no operator approval gates (daemon path)')
parser.add_argument('--resume-from', type=Path, default=None,
                    help='a finished run directory whose accepted contract is executed; see --resume-mode')
parser.add_argument('--resume-mode', choices=['debug', 'reviewed'], default='debug',
                    help='debug (default, never gate evidence): no review. reviewed: gate evidence only after a fresh '
                         'independent review of the rebound contract accepts it in this run')
parser.add_argument('--resume-attempt', type=int, default=None, help='the source attempt-00N (default: the last accepted)')
parser.add_argument('--model', required=True, help='gateway model route for every author and reviewer')
parser.add_argument('--context-tokens', type=int, default=262144, help='model context window the harness plans for')
parser.add_argument('--resume-edit', type=Path, default=None,
                    help='debug resume only: JSON {reason, replace: [command records]} replacing existing commands by id')
parser.add_argument('--resume-max-repairs', type=int, default=0, help='execution repairs for a resumed run (default 0)')
# Maintainer ruling 2026-11-28: one trial at normal (medium) effort, compared against nare-native-043 (effort low).
parser.add_argument('--effort', choices=['low', 'medium', 'high'], default=None,
                    help='model reasoning effort for every phase (default low, as every earlier run; not sent with '
                         '--native-provider anthropic)')
parser.add_argument('--native-provider', choices=['openai', 'anthropic'], default='openai',
                    help='native agent transport: openai (the OpenAI-compatible gateway route, the default) or '
                         'anthropic (the gateway\'s Anthropic Messages endpoint, for a Claude --model)')
# Maintainer ruling 2026-11-28 (nare-native-048): medium effort outlasted the transport's 600 s read timeout.
parser.add_argument('--request-timeout', type=float, default=None,
                    help="per-request model read timeout in seconds (default: the transport's 600; at most 3600)")
parser.add_argument('--stream-requests', action='store_true',
                    help='read each native reply as a stream (openai route only), so --request-timeout bounds each '
                         'wait for bytes instead of the whole reply')
parser.add_argument('--resume-seconds', type=int, default=None,
                    help='attempt seconds for a resumed run (default one hour debug or three reviewed, plus one per '
                         'raised repair; at most 8 h)')
args = parser.parse_args()
ANTHROPIC = args.native_provider == 'anthropic'
if not ANTHROPIC and args.effort is None:
    args.effort = 'low'
# A reviewed resume's fresh scope merge review and divided executable review run before its installer.
RESUME_ATTEMPT_SECONDS = {'debug': 3600, 'reviewed': 10800}[args.resume_mode]
# An admission repair or execution repair authors again; a fresh run allows 2048 calls for eight repairs.
RESUME_MODEL_CALLS = min(2048, 512 + 256 * args.resume_max_repairs)

from dotenv import dotenv_values

from coordinare_service_inference.environment.runtime import RuntimePolicy
from scripts import validate_environment_repositories as validation
from scripts.environment_validation_image import candidate_image

STATE = ROOT/'.agents/state'
PRIOR_STATE = Path.home()/'Workspaces/ViviDynamics/coordinare-353-validation-recovery/.agents/state'
OUTPUT = STATE/'376-org-validation'/args.label
IMAGE_OUTPUT = STATE/'376-org-validation'/(args.label+'-image')
SNAPSHOTS = STATE/'376-snapshots'

# Refusals before any image creation or model charge. Explicit raises, never assert: python -O drops asserts.
def require(condition: object, message: str) -> None:
    if not condition:
        raise SystemExit('launch refused: ' + message)


require(not OUTPUT.exists() and not OUTPUT.is_symlink() and not IMAGE_OUTPUT.exists(),
        'fresh labeled profile required; never renew an attempt')
require((SNAPSHOTS/args.repo).is_dir(), 'pinned repository snapshot missing')
head = subprocess.check_output(['git', 'rev-parse', 'HEAD'], text=True).strip()
require(head == args.head, 'run checkout HEAD differs from the validated head')
require(not subprocess.check_output(['git', 'status', '--porcelain', '--untracked-files=no'], text=True).strip(),
        'tracked tree must be clean')
require(subprocess.run(['git', 'diff', '--quiet', head, '--', 'src', 'packages', 'scripts', 'agent']).returncode == 0,
        'product code differs from the validated head')
import coordinare
import coordinare_service_inference
import scripts.validate_environment_repositories as _harness
for _module in (coordinare, coordinare_service_inference, _harness):
    require(Path(_module.__file__).resolve().is_relative_to(ROOT.resolve()),
            f'{_module.__name__} imports from outside this checkout; use this checkout\'s .venv')
proof = json.loads((STATE/f'376-local-validation-{head}.json').read_text())
require(proof.get('head_sha') == head and proof.get('test_all') == 'pass' and proof.get('preflight') == 'pass',
        'exact-head full local suite and preflight must pass (CI may still be running; stop the run if it fails)')
if args.reuse_authored_scope_from is not None:
    require(args.reuse_scope_from is None, '--reuse-authored-scope-from cannot be combined with --reuse-scope-from')
    require(args.resume_from is None, '--reuse-authored-scope-from cannot be combined with --resume-from')
    require((args.reuse_authored_scope_from/args.repo/'environment-attempt.json').is_file(),
            'authored scope source journal missing')
if args.reuse_scope_from is not None:
    require((args.reuse_scope_from/args.repo/'environment-attempt.json').is_file(), 'scope source journal missing')
require(args.request_timeout is None or 60 <= args.request_timeout <= 3600, '--request-timeout must be 60 to 3600')
require(not (args.stream_requests and args.native_provider == 'anthropic'),
        '--stream-requests is for the openai native provider')
if ANTHROPIC:
    require(args.model.startswith('claude-'), '--native-provider anthropic needs a Claude --model, e.g. claude-sonnet-5-5')
    require(args.effort is None, '--effort is not sent with --native-provider anthropic; omit it')
    from nare.transport.anthropic import nonstreaming_ceiling
    MAX_TOKENS = str(min(32768, nonstreaming_ceiling(args.model)))
else:
    MAX_TOKENS = '32768'
if args.resume_from is not None:
    require(args.reuse_scope_from is None, '--resume-from cannot be combined with --reuse-scope-from')
    require(not args.no_execute, '--resume-from exists only to execute; it cannot be combined with --no-execute')
    require((args.resume_from/args.repo/'result.json').is_file(), 'resume source has no result.json (unfinished run)')
    require(0 <= args.resume_max_repairs <= 8, '--resume-max-repairs must be between 0 and 8')
    require(args.resume_seconds is None or 600 <= args.resume_seconds <= 28800, '--resume-seconds must be 600 to 28800')
    require(args.resume_edit is None or (args.resume_mode == 'debug' and args.resume_edit.is_file()),
            '--resume-edit needs an existing file and a debug resume (an edited manifest is never reviewed)')
    if args.resume_mode == 'reviewed':
        require((args.resume_from/args.repo/'environment-attempt.json').is_file(),
                'a reviewed resume reviews the source run\'s scope afresh; its environment-attempt.json is missing')
else:
    require(args.resume_attempt is None and args.resume_max_repairs == 0 and args.resume_seconds is None
            and args.resume_mode == 'debug' and args.resume_edit is None,
            '--resume-mode, --resume-attempt, --resume-max-repairs and --resume-seconds require --resume-from')
space = subprocess.run(['docker', 'run', '--rm', '--pull', 'never', '--network', 'none', '--read-only', '--cap-drop',
    'ALL', '--security-opt', 'no-new-privileges', '--entrypoint', 'python', args.base,
    '-c', 'import os; s=os.statvfs("/"); print(s.f_bavail*s.f_frsize)'], capture_output=True, text=True, check=True,
    timeout=45)
# The runtime admits its guest only with 8+16+16 GiB free; nare-native-035 launched with 47 GiB and was refused at its
# installer two hours later, after image builds grew the build cache. Maintainer ruling 2026-11-24: 10 GiB of headroom.
require(int(space.stdout.strip()) >= (8+16+16+10)*1024**3, 'need 50 GiB free: the 40 GiB cache/scratch/reserve policy plus 10 GiB headroom')

# 2026-11-26: the 353 checkout holding 353-haiku-route.json was deleted; its route fields live here now.
route = json.loads((STATE/'376-route.json').read_text())
# The gateway URL lives in the untracked route file, never in a tracked copy (no internal hostnames in the repo).
require(isinstance(route.get('base_url'), str) and route['base_url'].startswith('https://'), 'route base_url missing')
route['model'] = args.model
require(route['validated'] is True, 'route smoke test must have passed')
# The tracked copy names no private checkout: the operator points this at the file holding the gateway credential.
key = dotenv_values(os.environ['COORDINARE_GATEWAY_ENV_FILE']).get('LITELLM_MASTER_KEY')
require(key, 'LiteLLM credential missing')
os.environ[route['api_key_env']] = key
del key

# Maintainer ruling 2026-11-25 (nare-native-039): the installer's cache is a bind mount of the run directory, which on
# macOS is case-insensitive APFS, so a toolchain whose file names differ only in case (uv python install's terminfo)
# failed here though it installs on Linux. Each run directory lives on its own case-sensitive APFS sparse volume,
# linked from the usual place. Reattach after a reboot: hdiutil attach -nobrowse -mountpoint VOLUMES/LABEL IMAGE.
VOLUMES = STATE/'376-volumes'


def require_docker_reads(mount: Path) -> None:
    """Docker must see what the host wrote on the new volume, before a run depends on it.

    Dettmore resume-056f and 056g: Docker Desktop keeps file-sharing entries for a volume by its device number after
    the volume is detached, and macOS gives the next attached image the lowest free number. Containers then saw the new
    run volume's folders as empty, and the installer ended in two seconds with "execution source pinned Git object
    unavailable". Restarting Docker Desktop clears it; so does leaving the earlier volume attached."""
    token = os.urandom(16).hex()
    nested = mount/'docker-read-probe'/'nested'
    nested.mkdir(parents=True)
    (nested/'token').write_text(token)
    seen = subprocess.run(['docker', 'run', '--rm', '--pull', 'never', '--network', 'none', '--read-only', '--cap-drop',
        'ALL', '--security-opt', 'no-new-privileges', '-v', f'{mount}:/volume:ro', '--entrypoint', 'python', args.base,
        '-c', 'print(open("/volume/docker-read-probe/nested/token").read(), end="")'], capture_output=True, text=True,
        check=False, timeout=120)
    (nested/'token').unlink()
    nested.rmdir()
    nested.parent.rmdir()
    require(seen.returncode == 0 and seen.stdout == token,
            'Docker cannot read the new run volume (a stale file-sharing entry for its device number): restart Docker '
            'Desktop, or attach a placeholder image first so this run gets another device number')


def case_sensitive_output(label: str) -> Path:
    if sys.platform != 'darwin':
        return OUTPUT
    image, mount = VOLUMES/f'{label}.sparseimage', VOLUMES/label
    require(not image.exists() and not mount.exists(), 'fresh run volume required; never renew an attempt')
    mount.mkdir(parents=True)
    subprocess.run(['hdiutil', 'create', '-size', '300g', '-type', 'SPARSE', '-fs', 'Case-sensitive APFS',
                    '-volname', label[:27], str(image)], check=True, capture_output=True, timeout=300)
    subprocess.run(['hdiutil', 'attach', '-nobrowse', '-mountpoint', str(mount), str(image)], check=True,
                   capture_output=True, timeout=300)
    probe = mount/'case-probe'
    probe.write_text('')
    require(not (mount/'CASE-PROBE').exists(), 'run volume is not case-sensitive')
    probe.unlink()
    require_docker_reads(mount)
    OUTPUT.parent.mkdir(parents=True, exist_ok=True)
    OUTPUT.symlink_to(mount/label)
    return mount/label


RUN_OUTPUT = case_sensitive_output(args.label)

import faulthandler

_stacks = open(STATE/f'376-run-{args.label}.stacks', 'a')  # noqa: SIM115 - lives for the process
faulthandler.register(signal.SIGUSR1, file=_stacks, all_threads=True)


def interrupted(signum, frame):
    raise KeyboardInterrupt(f'controller interrupted: {signum}')


signal.signal(signal.SIGTERM, interrupted)
signal.signal(signal.SIGINT, interrupted)


@dataclass(frozen=True)
class TwoHourProfile(validation.Profile):
    installer_timeout: float = 7200  # Jason, 2026-10-27: two-hour guest sessions


validation.Profile = TwoHourProfile
original_write = validation._write


def annotated_write(path, value):
    if path.name == 'profile.json':
        serving = {'endpoint': route['base_url'], 'model': route['model'], 'kind': 'litellm',
                   **({'native_provider': 'anthropic'} if ANTHROPIC else {})}
        value = {**value, 'serving_route': serving,
                 'agent_runtime': 'nare', 'launcher': '376-launch-nonrails.py', 'label': args.label,
                 'validated_head': head}
        if args.resume_from is not None:
            value['resumed_from'] = {'source_dir': str(args.resume_from.resolve()), 'attempt': args.resume_attempt,
                                     'mode': args.resume_mode, 'max_execution_repairs': args.resume_max_repairs,
                                     'attempt_seconds': args.resume_seconds,
                                     'edit': str(args.resume_edit.resolve()) if args.resume_edit is not None else None}
            if args.resume_mode == 'debug':
                value['gate_eligible'] = False  # A reviewed resume's result.json decides, after its fresh review.
    original_write(path, value)


validation._write = annotated_write

os.environ['DOCKER_BUILDKIT'] = '0'  # local immutable image id; BuildKit reads it as a registry tag
with candidate_image(args.base, IMAGE_OUTPUT, allow_local_image_id=True) as image:
    identity = json.loads((IMAGE_OUTPUT/'identity.json').read_text())

    def measure(guest):
        run = subprocess.run(['docker', 'run', '--rm', '--network', 'none', '--read-only', '--cap-drop', 'ALL',
            '--security-opt', 'no-new-privileges', '--entrypoint', 'python', image,
            '-m', 'coordinare_service_inference.environment.runtime_bundle', guest],
            capture_output=True, text=True, timeout=45)
        if run.returncode:
            raise RuntimeError('platform identity measurement failed before model execution')
        return {'schema_version': 1, 'carrier_image': image, 'carrier_platform': identity['platform'],
                **json.loads(run.stdout)}

    native = identity['platform']
    foreign = 'linux/x86_64' if native == 'linux/aarch64' else 'linux/aarch64'
    policy = RuntimePolicy.model_validate({'schema_version': 1, 'kind': 'private_service_guest',
        'identity': measure(native), 'alternate_identity': measure(foreign),
        'resources': {'cpus': 8, 'memory_mib': 4096, 'cache_bytes': 8*1024**3,
                      'scratch_bytes': 16*1024**3, 'reserve_bytes': 16*1024**3, 'max_seconds': 7200},
        'control_port': 2222, 'max_endpoints': 16})
    policy_path = IMAGE_OUTPUT/'runtime-policy.json'
    policy_path.write_text(policy.model_dump_json(indent=2))
    sys.argv = [__file__, args.repo, '--snapshots', str(SNAPSHOTS), '--output', str(RUN_OUTPUT), '--image', image,
        '--runtime-policy', str(policy_path), '--model', route['model'], '--base-url', route['base_url'],
        '--api-key-env', route['api_key_env'], '--max-tokens', MAX_TOKENS,
        *(['--native-provider', 'anthropic'] if ANTHROPIC else ['--effort', args.effort]),
        *(['--request-timeout', str(args.request_timeout)] if args.request_timeout is not None else []),
        *(['--stream-requests'] if args.stream_requests else []),
        '--max-review-context-bytes', '1048576', '--phase-timeout', '7200',
        '--structured-transport', 'tool_call' if ANTHROPIC else 'json_object',
        '--max-total-reads', '8192', '--context-tokens', str(args.context_tokens),
        '--agent-concurrency', '12', '--max-schema-repairs', '16', '--max-coverage-revisions', '8',
        '--max-scope-revisions', '8', '--approval-timeout', '1800',
        '--save-transcripts',
        *(['--max-model-calls', '2048', '--attempt-timeout', '28800', '--max-execution-repairs', '8']
          if args.resume_from is None else
          ['--max-model-calls', str(RESUME_MODEL_CALLS),
           # Each raised repair needs its own discovery and execution time; the product caps an attempt at 8 h.
           '--attempt-timeout', str(args.resume_seconds if args.resume_seconds is not None
                                    else min(28800, RESUME_ATTEMPT_SECONDS + 3600 * args.resume_max_repairs)),
           '--max-execution-repairs', str(args.resume_max_repairs), '--resume-from', str(args.resume_from.resolve()),
           '--resume-mode', args.resume_mode,
           *(['--resume-attempt', str(args.resume_attempt)] if args.resume_attempt is not None else []),
           *(['--resume-edit', str(args.resume_edit.resolve())] if args.resume_edit is not None else [])]),
        *(['--reuse-scope-from', str(args.reuse_scope_from)] if args.reuse_scope_from is not None else []),
        *(['--reuse-authored-scope-from', str(args.reuse_authored_scope_from.resolve())]
          if args.reuse_authored_scope_from is not None else []),
        *([] if args.no_execute else ['--execute']),
        *(['--unattended'] if args.unattended else [])]
    raise SystemExit(validation.main())
