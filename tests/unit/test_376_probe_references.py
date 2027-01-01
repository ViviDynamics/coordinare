"""Dettmore resume-056d: two probes carried a tool's own format text (dpkg-query's ``${Package}``), the observer read
it as an environment reference, and the batch was lost as a probe machinery failure.

Two faults, each fixed on its own: an unresolved ``${NAME}`` in a probe is the author's to correct, as it is in a
manifest command; and the probe service raised on the unobserved batch before settling it, so the hold named a pending
effect instead of the batch that saw nothing.
"""
from __future__ import annotations

import hashlib
from typing import Any

import pytest
from pydantic import ValidationError

from coordinare.services.environment_attempt import EnvironmentDiscoveryError
from tests.unit.test_353_discovery_repair import PATH, SOURCE
from tests.unit.test_353_environment_probes import plan, report_data, request_data

FORMAT = "dpkg-query -W -f='${Package} ${Status}\\n' libssl-dev 2>&1"


def with_argv(*argv: str, **command: Any) -> dict[str, Any]:
    data = request_data()
    data['commands'][0].update(argv=list(argv), **command)
    return data


def test_a_probe_naming_a_variable_nothing_supplies_is_refused_before_it_runs() -> None:
    from coordinare.services.environment_probes import ProbeRequest

    with pytest.raises(ValidationError) as refused:
        ProbeRequest.model_validate(with_argv('/bin/sh', '-c', FORMAT))
    error = refused.value.errors()[0]
    assert error['type'] == 'probe_reference_unresolved'
    # The correction names the probe and the variable, and says how a shell-local name or a tool's own text is written.
    assert 'tool' in error['msg'] and '${Package}' in error['msg'] and '$name' in error['msg']


@pytest.mark.parametrize('data', [
    with_argv('/bin/sh', '-c', 'echo ${HOME} ${TMPDIR} ${PATH} ${LANG}'),
    with_argv('/bin/sh', '-c', 'echo ${TOOL_HOME}', env={'TOOL_HOME': '{cache}/tool'}),
    with_argv('/bin/sh', '-c', 'for t in git jq; do p=$(command -v "$t") && echo "$t: $p"; done'),
    with_argv('tool', '--version', cwd='{repo}', env={'TOOL_BIN': '${HOME}/bin', 'PATH': '${TOOL_BIN}:${PATH}'}),
])
def test_a_probe_whose_references_are_supplied_is_accepted(data: dict[str, Any]) -> None:
    from coordinare.services.environment_probes import ProbeRequest

    ProbeRequest.model_validate(data)


def test_a_private_service_probe_is_left_to_its_guest_which_knows_the_runtime_variables() -> None:
    from coordinare.services.environment_probes import ProbeRequest

    data = with_argv('/bin/sh', '-c', 'echo ${DATABASE_URL}')
    ProbeRequest.model_validate({**data, 'execution_context': 'private_service'})


def test_an_unresolved_reference_met_in_the_guest_is_that_probes_own_result(tmp_path: Any) -> None:
    from coordinare_service_inference.environment import observation

    roots = {'repo': str(tmp_path), 'cache': str(tmp_path), 'scratch': str(tmp_path)}
    result = observation.execute({'id': 'packages', 'argv': ['/bin/sh', '-c', FORMAT], 'timeout_seconds': 5}, 5,
                                 roots=roots)
    assert result['status'] == 'completed' and result['exit_code'] == 127, result
    assert '${Package}' in result['output'] and '$name' in result['output']
    # Any other failure to resolve the process stays a failure of the probe machinery.
    broken = observation.execute({'id': 'hook', 'argv': ['true'], 'env': {'BASH_ENV': '/x'}, 'timeout_seconds': 5}, 5,
                                 roots=roots)
    assert broken['status'] == 'execution_error'


@pytest.mark.asyncio
async def test_a_batch_that_saw_nothing_is_settled_and_the_next_batch_can_run(tmp_path: Any,
                                                                            monkeypatch: pytest.MonkeyPatch) -> None:
    from coordinare.services import environment_probe_service as service
    from coordinare.services.environment_discovery import DiscoveryLimits
    from coordinare.services.environment_probes import ProbeReport, validate_probe_observations
    from coordinare.services.environment_repair import begin_attempt, save_attempt
    from tests.unit.test_353_execution_repair import cache_fixture
    from tests.unit.test_353_execution_source_pipeline import bundle_fixture

    cache = cache_fixture(tmp_path)
    budget = begin_attempt(cache, DiscoveryLimits(), outer_seconds=600)

    async def checkpoint() -> None:
        save_attempt(cache, budget)

    budget.checkpoint = checkpoint
    inputs = {PATH: hashlib.sha256(SOURCE.encode()).hexdigest()}
    unseen = plan().model_copy(update={'inputs': inputs})
    seen = unseen.model_copy(update={'execution_id': 'e' * 32})

    async def fetch(path: str) -> str:
        return SOURCE

    async def execute(executed: Any, **kwargs: Any) -> ProbeReport:
        data = report_data(executed)
        if executed.execution_id == unseen.execution_id:
            data['results'][0].update(status='execution_error', exit_code=None,
                                      output='probe batch time ran out before this probe started')
        return ProbeReport.model_validate(data)

    async def prepare_source(*args: Any, **kwargs: Any) -> Any:
        return bundle_fixture(tmp_path, {PATH: (SOURCE.encode(), '100644')})

    monkeypatch.setattr(service, 'prepare_repository_source', prepare_source)
    monkeypatch.setattr(service, 'execute_environment_probe', execute)
    context = service.ProbeServiceContext(cache, {}, fetch, budget, DiscoveryLimits())
    budget.reserve_probe_batch()
    await budget.flush()
    # The batch ran and its guest is gone: the report comes back for the caller to settle its receipt on, and the
    # caller's own check of the observations names the probe and the cause.
    report = await service.run_owned_probe(unseen, context=context)
    with pytest.raises(EnvironmentDiscoveryError) as held:
        validate_probe_observations(report)
    assert held.value.code == 'probe_observation_incomplete'
    assert held.value.detail == 'tool: probe batch time ran out before this probe started'
    journal = cache.environment_attempt
    assert journal['probe_owner'] is None and journal['probe_plan'] is None and journal['probe_reports'] == []
    assert [item['reason'] for item in journal['probe_abandonments']] == ['observation_incomplete']
    assert journal['probe_abandonments'][0]['error_code'] == 'probe_observation_incomplete'
    budget.reserve_probe_batch()
    await budget.flush()
    assert (await service.run_owned_probe(seen, context=context)).results[0].status == 'completed'
    assert len(cache.environment_attempt['probe_reports']) == 1
