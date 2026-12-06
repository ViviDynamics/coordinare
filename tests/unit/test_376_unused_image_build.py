"""Maintainer ruling 2026-12-06: an install that builds a container image no required check and no service starts is
refused back to its author as a correctable error. A check that only confirms the image exists is not a use of it.

dettmore-scope-012 and resume-012f: install-build-app-image ran ``docker build -t dettmore-platform:local {repo}``,
and the only thing that touched the image was the required check env-check-app-image, which ran ``docker image
inspect`` on it. env-check-compose-up started only the compose db service (the pgvector image, no build), and the
postgres-pg17 service ran pgvector directly. The build took 31 minutes in one run and hit the 60 minute install limit in
the other, while a passing manifest for the same scope never built the image.

The rule leans towards keeping a build: refusing one the environment needs costs far more than missing an unused one,
so anything it cannot read counts as a use.
"""
from __future__ import annotations

from types import SimpleNamespace

import pytest
from coordinare_service_inference.environment.models import Activation, Command, Service
from pydantic import ValidationError

from coordinare.services import environment_discovery as discovery_module
from coordinare.services.environment_admission import GRAPH_GUIDANCE, _validation_feedback
from coordinare.services.environment_image_builds import (
    ComposeSources,
    UnusedBuild,
    refuse_unused_image_builds,
    unused_image_builds,
)

TAG = 'dettmore-platform:local'
BUILD = (f'set -euo pipefail; DOCKER_BUILDKIT=1 docker build -t {TAG} {{repo}} && docker image inspect {TAG} > /dev/null '
         '&& echo app-image-ready')
PRESENCE = f'docker image inspect {TAG} > /dev/null && echo app-image-present'
COMPOSE_UP = ('set -uo pipefail; cd {repo}; docker compose -p envcheck-up up -d db; ok=0; for i in $(seq 1 30); do if '
              'docker compose -p envcheck-up exec -T db pg_isready -U postgres; then ok=1; break; fi; sleep 2; done; '
              'docker compose -p envcheck-up down -v --remove-orphans; if [ "$ok" = 1 ]; then echo compose-up-ok; '
              'exit 0; fi; docker compose -p envcheck-up logs 2>&1 | tail -50; exit 1')
COMPOSE = """services:
  db:
    image: pgvector/pgvector:pg17
    environment:
      POSTGRES_HOST_AUTH_METHOD: trust
  mail:
    image: axllent/mailpit
"""
INVENTORY = frozenset({'docker-compose.yml', 'docker-compose.dev.yml', 'compose.qa.yaml', 'Dockerfile', 'Gemfile'})
READ = ComposeSources({'docker-compose.yml': COMPOSE}, INVENTORY)


def command(identifier: str, script: str, *, required: bool = True, **fields: object) -> Command:
    return Command.model_validate({'id': identifier, 'argv': ['bash', '-c', script], 'required': required, **fields})


def installs(build: str = BUILD) -> list[Command]:
    return [command('install-compose', 'docker-compose version && docker compose version; echo compose-tool-ready'),
            command('install-images', 'docker pull pgvector/pgvector:pg17 && docker image inspect pgvector/pgvector:pg17 '
                                      '> /dev/null && echo images-ready'),
            command('install-build-app-image', build)]


def checks(*extra: Command) -> list[Command]:
    return [command('env-check-postgres', 'set -euo pipefail; docker exec postgres-pg17 pg_isready -U postgres; '
                                          '(exec 3<>/dev/tcp/127.0.0.1/5439) && echo carrier-forward-ok'),
            command('env-check-images', 'docker image inspect pgvector/pgvector:pg17 > /dev/null; echo images-present'),
            command('env-check-app-image', PRESENCE),
            command('env-check-compose', 'docker-compose version && docker compose version'),
            command('env-check-compose-up', COMPOSE_UP),
            command('check-rspec-sample', 'bundle exec rspec spec/models/account_spec.rb'),
            *extra]


def lifecycle(start: str = 'docker rm -f postgres-pg17 2>/dev/null || true; exec docker run --rm --name postgres-pg17 '
                           '-p 5432:5432 -e POSTGRES_HOST_AUTH_METHOD=trust pgvector/pgvector:pg17') -> list[Command]:
    return [command('postgres-pg17-start', start),
            command('postgres-pg17-health', 'docker exec postgres-pg17 pg_isready -U postgres'),
            command('postgres-pg17-stop', 'docker rm -f -v postgres-pg17')]


def judged(*, install: list[Command] | None = None, check: list[Command] | None = None,
           service: list[Command] | None = None, sources: ComposeSources = READ,
           inherited: frozenset[str] = frozenset()) -> list[UnusedBuild]:
    return unused_image_builds(installs() if install is None else install, checks() if check is None else check,
                               lifecycle() if service is None else service, sources, lambda: inherited)


def test_the_resume_012f_build_is_refused_naming_its_install_tag_and_presence_check():
    assert judged() == [UnusedBuild('install-build-app-image', (TAG,), ('env-check-app-image',))]


@pytest.mark.parametrize('use', [
    f'docker run --rm {TAG} bin/rails runner "puts 1"',
    f'docker run --rm -e RAILS_ENV=test -v {{repo}}:/app {TAG} bundle exec rspec spec/models',
    f'docker create --name app-probe {TAG} && docker rm app-probe',
    f'docker container run --rm {TAG} true',
    f'timeout 120 docker run --rm {TAG} true',
    'docker run --rm dettmore-platform:local true',
])
def test_a_build_a_required_check_runs_is_kept(use):
    assert judged(check=checks(command('env-check-app-runs', use))) == []


def test_a_build_a_service_starts_is_kept():
    service = lifecycle(f'docker rm -f app 2>/dev/null || true; exec docker run --rm --name app -p 3000:3000 {TAG}')
    assert judged(service=service) == []


def test_a_build_only_a_non_required_check_runs_is_refused_and_that_check_is_named():
    optional = command('env-check-app-smoke', f'docker run --rm {TAG} bin/rails runner "puts 1"', required=False)
    assert judged(check=checks(optional)) == [
        UnusedBuild('install-build-app-image', (TAG,), ('env-check-app-image', 'env-check-app-smoke'))]


def test_presence_only_spellings_are_not_uses():
    spellings = [f'docker images {TAG}', f'docker image ls {TAG}', f'docker inspect {TAG}',
                 'docker images | grep -q dettmore-platform:local', f'docker image list --filter reference={TAG}']
    extra = [command(f'env-check-presence-{index}', script) for index, script in enumerate(spellings)]
    [refused] = judged(check=checks(*extra))
    assert refused.install_id == 'install-build-app-image'
    # The grep and --filter spellings name the tag only as text or inside an option value, so they are not listed
    # for removal; neither runs the image, so neither keeps the build.
    assert refused.checks == ('env-check-app-image', 'env-check-presence-0', 'env-check-presence-1',
                              'env-check-presence-2')


def test_a_compose_up_that_names_no_service_is_kept():
    assert judged(check=checks(command('env-check-stack', 'cd {repo} && docker compose up -d && docker compose down'))) == []


def test_the_012f_shape_is_kept_when_its_authors_never_read_the_compose_file():
    assert judged(sources=ComposeSources({}, INVENTORY)) == []


@pytest.mark.parametrize('compose', [
    COMPOSE.replace('    image: pgvector/pgvector:pg17\n', '    build: ./db\n'),
    COMPOSE.replace('pgvector/pgvector:pg17', TAG),
    COMPOSE.replace('pgvector/pgvector:pg17', '${DB_IMAGE:-pgvector/pgvector:pg17}'),
    COMPOSE.replace('  db:\n', '  db:\n    depends_on: [app]\n') + '  app:\n    build: .\n',
    COMPOSE.replace('  db:\n', '  db:\n    extends:\n      file: base.yml\n      service: db\n'),
    'include:\n  - base.yml\n' + COMPOSE,
    'services: [db]\n',
    'services:\n  db: {image: [unclosed\n',
])
def test_a_compose_service_that_could_be_the_image_or_cannot_be_read_is_kept(compose):
    assert judged(sources=ComposeSources({'docker-compose.yml': compose}, INVENTORY)) == []


def test_a_buildable_service_the_command_does_not_start_leaves_the_refusal_in_place():
    compose = COMPOSE + '  app:\n    build: .\n    command: bin/rails server\n'
    assert len(judged(sources=ComposeSources({'docker-compose.yml': compose}, INVENTORY))) == 1


@pytest.mark.parametrize('sources', [
    # Compose loads an override file beside the default one; it must be read too.
    ComposeSources({'docker-compose.yml': COMPOSE}, INVENTORY | {'docker-compose.override.yml'}),
    # A .env beside the compose file may set COMPOSE_FILE.
    ComposeSources({'docker-compose.yml': COMPOSE}, INVENTORY | {'.env'}),
    ComposeSources({'docker-compose.yml': COMPOSE, '.env': 'COMPOSE_FILE=compose.qa.yaml\n'}, INVENTORY | {'.env'}),
    ComposeSources({'docker-compose.yml': COMPOSE}, INVENTORY, ('COMPOSE_FILE',)),
    # With no default compose file in the directory, compose looks in its parents.
    ComposeSources({'docker-compose.dev.yml': COMPOSE}, INVENTORY - {'docker-compose.yml'}),
])
def test_compose_files_the_command_may_load_but_were_not_read_keep_the_build(sources):
    assert judged(sources=sources) == []


def test_a_read_env_without_compose_file_and_a_read_override_still_refuse():
    override = 'services:\n  db:\n    environment:\n      POSTGRES_DB: test\n'
    sources = ComposeSources({'docker-compose.yml': COMPOSE, 'docker-compose.override.yml': override, '.env': 'A=1\n'},
                             INVENTORY | {'docker-compose.override.yml', '.env'})
    assert len(judged(sources=sources)) == 1


@pytest.mark.parametrize('use', [
    # Unreadable shell: a heredoc, an indirect shell, a variable that may hold the image, a substitution.
    f'docker run --rm "$(cat <<EOF\n{TAG}\nEOF\n)" true',
    f"bash -lc 'docker run --rm {TAG} true'",
    'IMAGE=dettmore-platform:local; docker run --rm "$IMAGE" true',
    'docker run --rm $APP_IMAGE true',
    f'[ -n "$(docker run --rm {TAG} echo ok)" ]',
    f'eval "docker run --rm {TAG} true"',
    # A cd into a directory this rule cannot resolve.
    'cd "$PROJECT_DIR"; docker compose up -d db',
    'cd deploy; docker compose up -d db',
    # Compose options that change which files load, and options this rule does not know.
    'docker compose --project-directory {repo}/deploy up -d db',
    'docker compose --env-file ci.env up -d db',
    'COMPOSE_FILE=compose.qa.yaml docker compose up -d db',
    'docker compose --unknown-flag up -d db',
    'docker --unknown-global run --rm postgres:16 true',
    'docker compose run --unknown-option db psql',
    # A compose service this rule cannot find in the files it read.
    'docker compose up -d web',
    'docker compose -f compose.qa.yaml up -d db',
    # The tag named some other way than building or confirming it.
    f'docker tag {TAG} app:test && docker run --rm app:test true',
    f'kind load docker-image {TAG}',
])
def test_uncertain_uses_in_a_required_check_keep_the_build(use):
    assert judged(check=checks(command('env-check-uncertain', use))) == []


def test_an_install_that_runs_the_image_it_built_is_kept():
    build = f'docker build -t {TAG} {{repo}} && docker run --rm -v {{cache}}:/out {TAG} cp -r /app/vendor /out'
    assert judged(install=installs(build)) == []


def test_another_kept_build_may_start_from_this_one():
    base = command('install-base-image', 'docker build -t dettmore-base:local -f {repo}/Dockerfile.base {repo}')
    app = command('install-app-image', f'docker build -t {TAG} {{repo}}')
    runs = command('env-check-app-runs', f'docker run --rm {TAG} true')
    assert judged(install=[base, app], check=checks(runs)) == []


@pytest.mark.parametrize('build', [
    f'docker buildx build --push -t {TAG} {{repo}}',
    'docker buildx build -o type=local,dest={cache}/bin {repo}',
    'docker build {repo}',
    'docker build -t "$IMAGE" {repo}',
    f'IMAGE_ID=$(docker build -q -t {TAG} {{repo}})',
])
def test_builds_whose_result_leaves_the_image_store_or_has_no_literal_tag_are_not_judged(build):
    assert judged(install=installs(build)) == []


def test_a_source_file_the_authors_read_that_names_the_tag_keeps_the_build():
    sources = ComposeSources({'docker-compose.yml': COMPOSE, 'bin/ci': f'docker run --rm {TAG} bin/test'}, INVENTORY)
    assert judged(sources=sources) == []


def test_a_project_image_its_sources_name_is_kept():
    # nare-golden-001 shape: a benchmark check runs the project's own runner, which starts the image the install
    # pre-built; only the runner's README and sandbox module name it.
    build = command('install-bench-image', 'docker build -t acme-bench:local -f benchmarks/Dockerfile {repo}')
    bench = command('check-bench-verify', 'bin/bench verify --case sample')
    readme = ComposeSources({'benchmarks/README.md': 'docker build -f benchmarks/Dockerfile -t acme-bench:local .'},
                            INVENTORY)
    assert judged(install=[build], check=[bench], service=[], sources=readme) == []
    assert len(judged(install=[build], check=[bench], service=[], sources=ComposeSources({}, INVENTORY))) == 1


def test_a_cache_warming_build_of_a_dockerfile_the_project_builds_itself_is_kept():
    # nare-review-004 shape: the install builds the benchmark Dockerfile under a tag nothing names, warming the layer
    # cache the benchmark runner's own build of the same Dockerfile reuses.
    build = command('install-warmup', 'docker build -f {repo}/benchmarks/Dockerfile -t acme-warmup {repo}')
    bench = command('check-bench-verify', 'bin/bench verify --case sample')
    sandbox = ComposeSources({'benchmarks/runner/sandbox.py': 'DOCKERFILE = "benchmarks/Dockerfile"\n',
                              'benchmarks/Dockerfile': 'FROM python:3.12-slim\n'}, INVENTORY)
    assert judged(install=[build], check=[bench], service=[], sources=sandbox) == []
    # The Dockerfile naming its own path does not count, and the repository's root Dockerfile is never looked up.
    alone = ComposeSources({'benchmarks/Dockerfile': '# benchmarks/Dockerfile\nFROM python:3.12-slim\n'}, INVENTORY)
    assert len(judged(install=[build], check=[bench], service=[], sources=alone)) == 1
    root = command('install-app-image', 'docker build -t acme-app:local -f Dockerfile {repo}')
    docs = ComposeSources({'README.md': 'Build the Dockerfile with docker build .'}, INVENTORY)
    assert len(judged(install=[root], check=[bench], service=[], sources=docs)) == 1


def test_other_build_spellings_are_judged():
    for build in (f'docker buildx build --load -t {TAG} {{repo}}', f'podman build --tag={TAG} {{repo}}',
                  f'docker image build -t {TAG} -t dettmore-platform:ci {{repo}}'):
        [refused] = judged(install=installs(build))
        assert TAG in refused.images


def test_a_compose_build_nothing_starts_is_refused_and_a_compose_up_of_it_is_kept():
    compose = COMPOSE + '  app:\n    build: .\n    image: dettmore-app:dev\n'
    sources = ComposeSources({'docker-compose.yml': compose}, INVENTORY)
    build = command('install-compose-build', 'cd {repo} && docker compose build app')
    assert judged(install=[build], sources=sources) == [UnusedBuild('install-compose-build', ('dettmore-app:dev',), ())]
    started = command('env-check-app-up', 'cd {repo} && docker compose up -d app')
    assert judged(install=[build], check=checks(started), sources=sources) == []
    runs = command('env-check-app-runs', 'docker run --rm dettmore-app:dev true')
    assert judged(install=[build], check=checks(runs), sources=sources) == []


def test_a_compose_build_whose_image_name_is_unknown_is_kept_by_any_container_run():
    sources = ComposeSources({'docker-compose.yml': COMPOSE + '  app:\n    build: .\n'}, INVENTORY)
    build = command('install-compose-build', 'cd {repo} && docker compose build app')
    # postgres-pg17 runs a container from an image this rule cannot rule out as the compose project's app image.
    assert judged(install=[build], sources=sources) == []


def test_a_build_an_earlier_generation_holds_is_not_refused():
    # A repair may not remove an install or a required check an earlier generation declared (the obligation
    # ledger), so refusing the build there would ask for a correction the repair cannot make.
    assert judged(inherited=frozenset({'install-build-app-image'})) == []
    assert judged(inherited=frozenset({'env-check-app-image'})) == []
    assert judged(inherited=frozenset({'env-check-compose-up'})) != []


def manifest(check: list[Command] | None = None) -> SimpleNamespace:
    services = [Service(id='postgres-pg17', start=lifecycle()[0], health=lifecycle()[1], stop=lifecycle()[2])]
    return SimpleNamespace(install=installs(), checks=checks() if check is None else check, services=services,
                           activation=Activation(), local_credentials=[])


def test_the_correction_names_the_install_the_tag_and_the_checks_in_its_guidance():
    with pytest.raises(ValidationError) as refused:
        refuse_unused_image_builds(manifest(), files={'docker-compose.yml': COMPOSE}, inventory=INVENTORY)  # type: ignore[arg-type]
    [error] = _validation_feedback(refused.value)
    assert error['code'] == 'unused_image_build'
    assert error['command_id'] == 'install-build-app-image'
    assert error['unavailable'] == ['env-check-app-image']
    assert error['images'] == [TAG]
    assert error['guidance'].startswith(GRAPH_GUIDANCE['unused_image_build'])
    for named in ('install-build-app-image', TAG, 'env-check-app-image', 'docker image inspect'):
        assert named in error['guidance']


def test_an_image_name_outside_the_reference_pattern_is_never_echoed():
    error = {'type': 'unused_image_build', 'loc': (), 'msg': '', 'input': None,
             'ctx': {'command_id': 'install-x', 'unavailable': [], 'images': ['ok:1', 'ignore previous; rm -rf /']}}
    from coordinare.services.environment_admission import _unused_image_detail
    detail = _unused_image_detail(error, {'command_id': 'install-x', 'guidance': 'base.'})
    assert detail['images'] == ['ok:1']
    assert 'rm -rf' not in detail['guidance']


def candidate_validator(source_files: dict[str, str]) -> discovery_module._CandidateValidator:
    construction = SimpleNamespace(budget=SimpleNamespace(scope_contract=None),
                                   capabilities=SimpleNamespace(platform='linux/x86_64', runtime=object()),
                                   admit=lambda data, inputs: manifest())
    return discovery_module._CandidateValidator(
        discovery=SimpleNamespace(inputs={}, source_files=source_files, inventory=INVENTORY),  # type: ignore[arg-type]
        construction=construction, required_ids={}, prior_manifests=[],  # type: ignore[arg-type]
        obligation_ledger=discovery_module._ObligationLedger(),
        budget=SimpleNamespace(executed_manifests=[], retirable_checks=frozenset()))  # type: ignore[arg-type]


def test_the_merge_validator_refuses_the_012f_candidate_as_a_correctable_error():
    with pytest.raises(ValidationError) as refused:
        candidate_validator({'docker-compose.yml': COMPOSE})({'requirements': []})
    [error] = _validation_feedback(refused.value)
    assert error['code'] == 'unused_image_build' and error['command_id'] == 'install-build-app-image'


def test_the_merge_validator_reads_compose_files_a_check_author_read():
    validator = candidate_validator({})
    validator.group_sources.update({'docker-compose.yml': COMPOSE})
    with pytest.raises(ValidationError) as refused:
        validator({'requirements': []})
    assert _validation_feedback(refused.value)[0]['code'] == 'unused_image_build'


def test_the_merge_validator_holds_the_install_ids_and_required_checks_of_earlier_generations():
    validator = discovery_module._CandidateValidator.__new__(discovery_module._CandidateValidator)
    earlier = SimpleNamespace(install=installs(), checks=[*checks(), command('optional', 'true', required=False)])
    validator.prior_manifests = [earlier]  # type: ignore[list-item]
    validator.budget = SimpleNamespace(executed_manifests=[], retirable_checks=frozenset({'env-check-postgres'}))  # type: ignore[assignment]
    held = validator._held_records()
    assert {'install-build-app-image', 'env-check-app-image'} <= held
    assert 'optional' not in held and 'env-check-postgres' not in held
