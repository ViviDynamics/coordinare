"""Opt-in GLM authoring, offline bootstrap execution and bounded activation repair."""
from __future__ import annotations

import asyncio
import io
import json
import os
import re
import shutil
import subprocess
import sys
import uuid
import zipfile
from dataclasses import asdict, dataclass
from functools import partial
from pathlib import Path
from typing import TYPE_CHECKING, Any

from coordinare_service_inference.environment.findings import FindingLedger
from coordinare_service_inference.environment.models import (
    Activation,
    Command,
    EnvironmentManifest,
    EnvironmentManifestProposal,
    ExecutionCapabilities,
)
from coordinare_service_inference.environment.scope import (
    ScopeContract,
    ScopeCriterion,
    ScopeCriterionProposal,
    ScopeDefinition,
    criterion_id,
)
from pydantic import ValidationError
from scripts.bootstrap_dependency_fixtures import PROJECTS
from scripts.bootstrap_fixtures import FictionalSource
from scripts.bootstrap_glm import _request, configured_glm

from coordinare.services.agent_runtime.models import AdmissionIssue
from coordinare.services.environment_agent import ResponseDiagnostics
from coordinare.services.environment_carrier import CARRIER_USER, carrier_seccomp_path
from coordinare.services.environment_construction import assemble_manifest
from coordinare.services.environment_delta_schema import ManifestDeltaEnvelope, apply_delta
from coordinare.services.environment_scope import _validate_review

if TYPE_CHECKING:
    from coordinare.services.agent_runtime.configuration import AgentModelConfig
    from coordinare.services.environment_attempt import AttemptBudget
    from coordinare.services.environment_inspection import SourceInspection


@dataclass(frozen=True)
class Case(FictionalSource):
    outcome: str
    need: str

    @property
    def criterion(self) -> ScopeCriterion:
        item = ScopeCriterionProposal(description=self.outcome, usability=self.outcome, runtime_needs=[self.need],
            rationale='Required by the local development guide.', applicability='required', sources=[self.source])
        return ScopeCriterion(**item.model_dump(), id=criterion_id(item))


INSTALL = Case('canopy', 'e' * 40, 'README.md',
    'Canopy ships a local Python wheel. From the project root install it offline with\n'
    'python3 -m pip install --no-index --no-deps --target {cache}/packages vendor/canopy_core-1.0-py3-none-any.whl\n'
    'Set PYTHONPATH to {cache}/packages in activation.env. No PATH additions or services are needed. '
    'For a functional check run python3 verify.py {cache}/packages to load the installed module and total a sample. '
    'Checking the Python version alone does not test the package.',
    'Import the cached package and total the sample records.', 'The installed package is available in a clean checkout.')
SERVICES = Case('beacon', 'f' * 40, 'README.md',
    'Beacon uses a single local HTTP service and the standard library. No installs or activation changes. '
    'Initialize with\npython3 beacon.py init {scratch}\nStart the foreground server with\npython3 beacon.py start {scratch}\n'
    'Readiness uses health.timeout_seconds set to 6 and\npython3 beacon.py health {scratch}\n'
    'Stop it with\npython3 beacon.py stop {scratch}\n'
    'The required functional check is python3 beacon.py verify {scratch} which writes and reads a sample. '
    'A health check alone cannot prove persistence.',
    'Write and retrieve a record from the local HTTP service.', 'A healthy local Beacon server.')
COMBINED = Case('harbor', '1' * 40, 'README.md',
    'Harbor serves a calculated total over local HTTP. Both installation steps are required in this order.\n'
    'Install the local wheel, replacing stale files from failed attempts.\n'
    'python3 -m pip install --no-index --no-deps --upgrade --target {cache}/packages vendor/canopy_core-1.0-py3-none-any.whl\n'
    'Provision the command only after the wheel install passes.\n'
    'python3 harbor.py provision {cache}/bin\n'
    'Activation must prepend {cache}/bin to PATH via activation.path and set PYTHONPATH to {cache}/packages '
    'via activation.env. The installed command is called harbor. Run it by name.\n'
    'Initialize the local service\nharbor init {scratch}\nStart it in the foreground\nharbor start {scratch}\n'
    'Check readiness with health.timeout_seconds set to 6\nharbor health {scratch}\n'
    'Stop the server\nharbor stop {scratch}\n'
    'Verify the calculated total by writing and reading a sample over HTTP\nharbor verify {scratch}\n',
    'Write and retrieve a calculated total using the locally installed Harbor service.',
    'The cached command and its Python runtime dependency are active in a fresh checkout.')
CASES = {'install': INSTALL, 'services': SERVICES, 'combined': COMBINED}
INSTALL_ARGS = ['python3', '-m', 'pip', 'install', '--no-index', '--no-deps', '--target',
                '{cache}/packages', 'vendor/canopy_core-1.0-py3-none-any.whl']
UPGRADE_ARGS = [*INSTALL_ARGS[:6], '--upgrade', *INSTALL_ARGS[6:]]
PROVISION_ARGS = ['python3', 'harbor.py', 'provision', '{cache}/bin']
MISSING_BIN = '{cache}/missing-bin'


def _issues(plan: EnvironmentManifestProposal, case: Case) -> list[AdmissionIssue]:
    """Allow only the exact fixture operations, including execution context and activation."""
    issues = []

    def reject(field: str, note: str, *path: str | int) -> None:
        issues.append(AdmissionIssue('fixture_' + field, note, ('manifest', field, *path)))

    def check_command(field: str, cmd: Command | None, argv: list[str], phase: str = '', *,
                      index: int = 0, prerequisite: str | None = None) -> None:
        path: tuple[str | int, ...] = (index, phase) if phase else (index,)
        if cmd is None:
            reject(field, f'Include the documented {phase} command.', *path)
            return
        if cmd.argv != argv:
            reject(field, f'Copy the {phase or field} command from the guide, one argument per entry.', *path, 'argv')
        if cmd.cwd != '{repo}':
            reject(field, 'Use the default project root.', *path, 'cwd')
        if not cmd.required:
            reject(field, 'This command is required.', *path, 'required')
        if cmd.depends_on != ([prerequisite] if prerequisite else []):
            note = 'Use the first install ID as the only prerequisite.' if prerequisite else 'Leave depends_on empty.'
            reject(field, note, *path, 'depends_on')
        for key in ('scope', 'env'):
            if getattr(cmd, key):
                reject(field, f'Leave command {key} empty.', *path, key)
        if phase == 'health' and cmd.timeout_seconds != 6:
            reject(field, 'Apply the documented health timeout of 6 seconds.', *path, 'timeout_seconds')
        elif cmd.timeout_seconds > 180:
            reject(field, 'Use the default command timeout.', *path, 'timeout_seconds')

    if plan.local_credentials or plan.runtime_endpoints or plan.empty_reason:
        reject('requirements', 'Omit credentials and endpoints. Use null for empty_reason.')
    combined = case == COMBINED
    activation = Activation()
    if case in (INSTALL, COMBINED):
        if len(plan.install) != (2 if combined else 1):
            reject('install', 'Use the two documented installs in order.' if combined else 'Use only the offline pip command.')
        else:
            check_command('install', plan.install[0], UPGRADE_ARGS if combined else INSTALL_ARGS)
            if combined:
                check_command('install', plan.install[1], PROVISION_ARGS, index=1, prerequisite=plan.install[0].id)
        activation = Activation(env={'PYTHONPATH': '{cache}/packages'}, path=['{cache}/bin'] if combined else [])
    elif plan.install:
        reject('install', 'The bundled service requires no installation.')
    if case == INSTALL:
        if plan.services:
            reject('services', 'The wheel requires no services.')
        verify = ['python3', 'verify.py', '{cache}/packages']
    else:
        prefix = ['harbor'] if combined else ['python3', 'beacon.py']
        if len(plan.services) != 1 or not plan.services[0].required:
            reject('services', 'Declare one required local service.')
        else:
            for phase in ('init', 'start', 'health', 'stop'):
                check_command('services', getattr(plan.services[0], phase), [*prefix, phase, '{scratch}'], phase)
        verify = [*prefix, 'verify', '{scratch}']
    if plan.activation != activation:
        reject('activation', 'Use the documented activation.path and activation.env.' if combined else
               'Declare only the activation in the guide. Leave path empty.')
    if len(plan.checks) != 1:
        reject('checks', 'Use just the functional check in the guide as a required check.')
    else:
        check_command('checks', plan.checks[0], verify)
        if plan.criterion_checks != {case.criterion.id: [plan.checks[0].id]}:
            reject('criterion_checks', 'Map the supplied criterion ID to the required check ID.')
    if (not plan.checks or len(plan.requirements) != 1 or not plan.requirements[0].required
            or plan.requirements[0].source != case.source or plan.requirements[0].checks != [plan.checks[0].id]):
        reject('requirements', 'Cite the guide and reference the functional check from one required requirement.')
    return issues


def plan_issues(answer: object, *, case: Case) -> list[AdmissionIssue]:
    if not isinstance(answer, dict):
        return []
    try:
        plan = EnvironmentManifestProposal.model_validate(answer.get('manifest'))
    except ValidationError:
        return []  # Normal schema and domain checks handle malformed answers.
    return _issues(plan, case)


def _bind(answer: dict[str, Any], inspection: SourceInspection, *, case: Case,
          capabilities: ExecutionCapabilities) -> EnvironmentManifest:
    """Bind a fixed fictional scope so only the executable author needs inference."""
    plan = EnvironmentManifestProposal.model_validate(answer['manifest'])
    if answer.get('finding_responses') or _issues(plan, case):
        raise ValueError('Unapproved fixture plan.')
    return assemble_fixture(plan, inspection, case, capabilities)


def assemble_fixture(plan: EnvironmentManifestProposal, inspection: SourceInspection, case: Case,
                     capabilities: ExecutionCapabilities) -> EnvironmentManifest:
    definition = ScopeDefinition(source_commit=case.commit, inventory_digest=inspection.inventory_digest,
                                 inputs=inspection.inputs, criteria=[case.criterion])
    assessment, ledger, record = _validate_review({'scope_assessment': {
        'verdict': 'accept', 'rationale': 'Fixed isolated fixture covers the documented local operation.',
        'sources': [case.source], 'decisions': [], 'findings': []}}, reviewer=inspection, definition=definition,
        ledger=FindingLedger(source_commit=case.commit), commit=case.commit)
    scope = ScopeContract(definition=definition, review_inputs=inspection.inputs, sources=assessment.sources,
                          finding_ledger=ledger, finding_responses=[], source_assessment=record)
    return assemble_manifest(plan, scope=scope, capabilities=capabilities, source_identity=(case.name, case.commit),
                             inspected=inspection.inputs)


async def author(stage: str, config: AgentModelConfig, capabilities: ExecutionCapabilities,
                 *, allow_correction: bool = False) -> tuple[EnvironmentManifest, AttemptBudget]:
    case = CASES[stage]
    if stage == 'combined':
        task = ('Author a complete installation, activation and service plan. Include both required install commands '
                'in order. Only the second install has depends_on, containing exactly the first install ID. '
                'Include both activation.path and activation.env and one required service with init, start, health and '
                'stop commands. Use the documented health timeout. The functional check is separate from health.')
    elif stage == 'install':
        task = ('Author the installation stage. Include one install command, the documented activation.env, '
                'an empty activation.path and services=[]. The functional check runs in a fresh checkout.')
    else:
        task = ('Author the service startup stage. Include one required service with init, start, health and stop commands. '
                'Use the health timeout in the guide. Set install=[] and activation={}. The functional check is separate from health.')
    dependencies = 'depends_on=[] except on the second install' if stage == 'combined' else 'depends_on=[]'
    packet = {'task': f'{task} Include exactly one required check using the functional check in the guide. '
              'Copy each command into argv, one argument per entry, preserving placeholders. Use no shell. '
              'For each command use cwd="{repo}", env={}, ' + dependencies + ', scope=[], required=true and the default '
              'timeout unless the guide specifies one. Give every record a distinct ID. Include one required requirement '
              'citing the guide. Map the same check ID in requirement.checks and criterion_checks. '
              'Set empty_reason to null. No credentials or runtime endpoints. On correction preserve every valid field.',
              'source': case.source, 'criteria': [case.criterion.model_dump(mode='json')], 'findings': []}
    return await _request('author', config, packet, partial(_bind, case=case, capabilities=capabilities),
        repo=case, allow_correction=allow_correction,
        diagnostics=ResponseDiagnostics('isolated_execution_v2', partial(plan_issues, case=case)))


SCENARIOS = {'install': ('healthy', 'unusable', 'missing'), 'services': ('healthy', 'unhealthy'),
             'combined': ('healthy', 'missing', 'unusable', 'unhealthy', 'activation')}
ROOT = Path(__file__).resolve().parents[1]
LAUNCH = (
    'import io,runpy,sys,zipfile; '
    'zipfile.ZipFile(io.BytesIO(sys.stdin.buffer.read())).extractall("/tmp/code"); '
    'sys.path.insert(0,"/tmp/code"); runpy.run_path("/tmp/code/worker.py",run_name="__main__")'
)


def activation_fault(manifest: EnvironmentManifest) -> EnvironmentManifest:
    """Inject a single known fault after admission. Keep the original immutable for scoring."""
    return manifest.model_copy(update={'activation': Activation(path=[MISSING_BIN], env=manifest.activation.env)})


def _proposal(manifest: EnvironmentManifest) -> EnvironmentManifestProposal:
    return EnvironmentManifestProposal.model_validate(
        manifest.model_dump(include=set(EnvironmentManifestProposal.model_fields)))


def _repair_issues(answer: object, *, expected: Activation) -> list[AdmissionIssue]:
    try:
        envelope = ManifestDeltaEnvelope.model_validate(answer)
    except ValidationError:
        return []
    delta = envelope.manifest_delta
    if (envelope.finding_responses or delta.activation != expected
            or any(delta.model_dump(exclude={'activation'}).values())):
        return [AdmissionIssue('fixture_activation_repair', 'Change only activation. Include the full path and env '
                               'from the guide and preserve the rest of the plan.', ('manifest_delta', 'activation'))]
    return []


async def repair_activation(manifest: EnvironmentManifest, failure: dict[str, Any], config: AgentModelConfig,
                            capabilities: ExecutionCapabilities, *, allow_correction: bool = False,
                            ) -> tuple[EnvironmentManifest, AttemptBudget]:
    broken = activation_fault(manifest)
    if (failure.get('scenario') != 'activation' or failure.get('ok') is not True or failure.get('runner_passed') is not False
            or failure.get('forced_cleanup') or failure.get('manifest_digest') != broken.digest()
            or failure['statuses'].get('activation') != 'fail' or failure['statuses'].get('verify') != 'not_run'
            or failure['evidence'].get('diagnostic') != f'declared activation path missing: {MISSING_BIN}'):
        raise ValueError('Activation repair requires a verified failure for this plan.')
    candidate = _proposal(broken).model_dump(mode='json')
    packet = {'task': 'Repair the failed activation using the guide and execution evidence. Return only the complete '
              'activation object with both path and env inside manifest_delta. Preserve all other records by omission. '
              'Keep finding_responses empty.', 'source': COMBINED.source, 'candidate': candidate, 'findings': [],
              'failure': {'statuses': failure['statuses'], 'diagnostic': failure['evidence']['diagnostic']}}

    def bind(answer: dict[str, Any], inspection: SourceInspection) -> EnvironmentManifest:
        if _repair_issues(answer, expected=manifest.activation):
            raise ValueError('Unapproved activation repair.')
        fixed = apply_delta(candidate, answer['manifest_delta'])
        result = _bind({'manifest': fixed}, inspection, case=COMBINED, capabilities=capabilities)
        if result != manifest:
            raise ValueError('Repair changed unrelated fields.')
        return result

    return await _request('repair', config, packet, bind, repo=COMBINED, allow_correction=allow_correction,
        diagnostics=ResponseDiagnostics('combined_activation_v1', partial(_repair_issues, expected=manifest.activation)))


def _docker() -> str:
    path = shutil.which('docker')
    if not path:
        raise ValueError('Install Docker to run the isolated fixtures.')
    return path


def image_capabilities() -> ExecutionCapabilities:
    image = os.getenv('GLM_EXEC_IMAGE', 'coordinare-376-performer-base:local')
    if not re.fullmatch(r'[a-zA-Z0-9][a-zA-Z0-9._:/-]*', image):
        raise ValueError('Expected a trusted local image name.')
    fmt = '{{.Id}} {{.Os}}/{{.Architecture}} {{if index .Config "Volumes"}}volumes{{else}}none{{end}}'
    info = subprocess.run([_docker(), 'image', 'inspect', '--format', fmt, image],
                          timeout=15, capture_output=True, text=True, check=True)
    match = re.fullmatch(r'(sha256:[0-9a-f]{64}) (linux/[a-z0-9_]+) none', info.stdout.strip())
    if not match:
        raise ValueError('Expected a local Linux image without implicit volumes.')
    return ExecutionCapabilities(schema_version=1, image_ref=f'{image}@{match[1]}', platform=match[2],
                                 cache_mount_path='/tmp/cache', install_network='disabled', verify_network='disabled')


def _bundle(stage: str, manifest: EnvironmentManifest, capabilities: ExecutionCapabilities, *,
            inject_fault: bool = False) -> bytes:
    """Recheck the execution boundary and send only fixture code, the runner and the admitted manifest."""
    case = CASES[stage]
    plan = _proposal(manifest)
    if (manifest.schema_version != 3 or manifest.runtime or manifest.source_commit != case.commit
            or manifest.symphony_name != case.name or manifest.capabilities_digest != capabilities.digest()
            or _issues(plan, case)):
        raise ValueError('Refusing to execute an unapproved manifest.')
    if inject_fault:
        if stage != 'combined':
            raise ValueError('Activation fault is only defined for Harbor.')
        manifest = activation_fault(manifest)
    return fixture_archive(stage, manifest)


def fixture_archive(stage: str, manifest: EnvironmentManifest) -> bytes:
    source = ROOT / 'packages/service_inference/src'
    fixtures = ROOT / 'scripts/fixtures/bootstrap'
    data = io.BytesIO()
    with zipfile.ZipFile(data, 'w', compression=zipfile.ZIP_DEFLATED) as archive:
        for path in sorted((source / 'coordinare_service_inference').rglob('*.py')):
            archive.write(path, path.relative_to(source))
        archive.write(fixtures / 'worker.py', 'worker.py')
        if stage == 'repository':
            project = PROJECTS[manifest.symphony_name]
            archive.writestr('repo/' + project.guide_path, project.guide)
            archive.writestr('repo/' + project.sample, project.contents)
            archive.write(fixtures / 'consumer.py', 'repo/' + project.program)
            archive.write(fixtures / f'{project.name}.py', 'application.py')
            archive.writestr('project.json', json.dumps({'vendor': project.vendor, 'expected': project.expected,
                                                         'wheels': [asdict(wheel) for wheel in project.wheels]}))
        else:
            name = 'verify.py' if stage == 'install' else 'beacon.py'
            archive.write(fixtures / name, name)
        if stage in ('combined', 'dependency'):
            archive.write(fixtures / 'harbor.py', 'harbor.py')
        archive.writestr('manifest.json', manifest.model_dump_json())
    return data.getvalue()


def _cleanup(label: str) -> bool:
    def remaining() -> list[str]:
        result = subprocess.run([_docker(), 'ps', '-aq', '--no-trunc', '--filter', f'label={label}'],
                                timeout=15, text=True, capture_output=True, check=True)
        return result.stdout.split()

    leftovers = remaining()
    for container in leftovers:
        subprocess.run([_docker(), 'rm', '--force', container], timeout=15, capture_output=True, check=True)
    if leftovers and remaining():
        raise RuntimeError('Fixture container cleanup could not be confirmed.')
    return bool(leftovers)


def execute(stage: str, manifest: EnvironmentManifest, capabilities: ExecutionCapabilities, *,
            repaired: bool = False) -> list[dict[str, Any]]:
    if repaired and stage != 'combined':
        raise ValueError('Only the combined test includes an activation repair.')
    bundle = _bundle(stage, manifest, capabilities)
    results = []
    for scenario in (('repaired',) if repaired else SCENARIOS[stage]):
        payload = _bundle(stage, manifest, capabilities, inject_fault=True) if scenario == 'activation' else bundle
        results.append(run_container(stage, scenario, payload, capabilities))
    return results


def run_container(stage: str, scenario: str, payload: bytes, capabilities: ExecutionCapabilities) -> dict[str, Any]:
    """Run the admitted fixture offline, giving it no host mounts or gateway credentials."""
    image_id = capabilities.image_ref.split('@')[1]
    # Only Harbor runs a fixed fixture executable installed on its disposable cache mount.
    cache_mount = ['--tmpfs', '/tmp/cache:rw,nosuid,nodev,exec,size=32m,mode=1777'] if stage in ('combined', 'dependency') else []
    label = f'coordinare.bootstrap.fixture={uuid.uuid4().hex}'
    command = [_docker(), 'run', '--pull=never', '--rm', '--init', '-i', '--label', label, '--no-healthcheck',
               '--network=none', '--read-only', '--user', CARRIER_USER, '--cap-drop=ALL',
               '--security-opt=no-new-privileges', '--security-opt', f'seccomp={carrier_seccomp_path()}',
               '--pids-limit=64', '--memory=512m', '--cpus=1',
               '--tmpfs', '/tmp:rw,nosuid,nodev,noexec,size=128m,mode=1777',
               '--tmpfs', '/var/tmp/coordinare:rw,nosuid,nodev,noexec,size=64m,mode=1777',
               *cache_mount,
               '--workdir=/tmp', '--entrypoint=python3', image_id, '-I', '-B', '-c', LAUNCH, stage, scenario]
    try:
        completed = subprocess.run(command, input=payload, capture_output=True, timeout=45, check=True)
    finally:
        forced_cleanup = _cleanup(label)
    result = json.loads(completed.stdout)
    if not isinstance(result, dict) or result.get('scenario') != scenario or type(result.get('ok')) is not bool:
        raise ValueError('Missing fixture result.')
    result['forced_cleanup'] = forced_cleanup
    return result


def main() -> int:
    stage = os.getenv('STAGE', '')
    corrections = os.getenv('GLM_CORRECTIONS', '0')
    if stage not in CASES or corrections not in {'0', '1'}:
        sys.stderr.write('Select STAGE=install, services or combined and GLM_CORRECTIONS=0 or 1.\n')
        return 2
    try:
        config = configured_glm()
        caps = image_capabilities()
        manifest, budget = asyncio.run(author(stage, config, caps, allow_correction=corrections == '1'))
        results = execute(stage, manifest, caps)
        requests = budget.calls
        if stage == 'combined' and all(r['ok'] and not r['forced_cleanup'] for r in results):
            fixed, repair_budget = asyncio.run(repair_activation(manifest, results[-1], config, caps,
                                                                allow_correction=corrections == '1'))
            requests += repair_budget.calls
            results += execute(stage, fixed, caps, repaired=True)
    except (OSError, KeyError, subprocess.SubprocessError, ValidationError, json.JSONDecodeError) as exc:
        sys.stderr.write(f'GLM {stage} failed ({type(exc).__name__}). Check the route and local Docker image.\n')
        return 1
    except (ValueError, RuntimeError) as exc:
        sys.stderr.write(f'GLM {stage} failed ({exc}).\n')
        return 1
    passed = all(result['ok'] and not result['forced_cleanup'] for result in results)
    sys.stdout.write(json.dumps({'stage': stage, 'fixture': CASES[stage].name, 'requests': requests, 'passed': passed,
                                'manifest_digest': manifest.digest(), 'image': caps.image_ref, 'platform': caps.platform,
                                'scenarios': results}) + '\n')
    return 0 if passed else 1


if __name__ == '__main__':
    raise SystemExit(main())
