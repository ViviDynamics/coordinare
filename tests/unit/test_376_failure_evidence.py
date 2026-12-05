"""A failed command's evidence keeps its exception line (issue 376, maintainer ruling 2026-12-05).

Dettmore scope-012: an install's trailing sanity line, ``bundle exec ruby -e 'require ...'``, raised a NameError inside
a library. The runner kept only the last 4096 bytes, and Ruby states the exception first, so the kept tail held only
the traceback's frames. Neither the repair authors nor the reviewer ever saw what failed. The excerpt now keeps the
output's first lines and its tail within the same budget, marks the cut, keeps a Ruby exception line from the middle,
and every failed result names its error line.
"""
from __future__ import annotations

import json
import sys

import pytest
from coordinare_service_inference.environment.models import EnvironmentManifest
from coordinare_service_inference.environment.runner import (
    OUTPUT_LIMIT,
    exception_line,
    run_manifest,
)

from coordinare.services.environment_repair import (
    FEEDBACK_MAX_BYTES,
    execution_review_evidence,
    repair_attempt_history,
    repair_feedback,
)
from coordinare.services.environment_repeated_failure import error_line

CACHE = '/devenv/acme-ledger-482910-0f1e2d3c4b5a-r2-9a8b7c6d5e4f'
EXCEPTION = (f"{CACHE}/opt/bundle/ruby/3.4.0/gems/actionview-8.1.3.1/lib/action_view/template/handlers/erb.rb:9:in "
             "'<module:Handlers>': uninitialized constant ActionView::Template::Handlers::ERB::ENCODING_FLAG (NameError)")
SNIPPET = ['      ENCODING_TAG = Regexp.new("\\\\A(<%#{ENCODING_FLAG}-?%>)[ \\\\t]*")',
           '                                         ^^^^^^^^^^^^^']
FRAME = f"\tfrom {CACHE}/ruby/lib/ruby/3.4.0/bundled_gems.rb:82:in 'Kernel.require'"
LAST_FRAME = "\tfrom -e:1:in '<main>'"


def traceback(frames: int = 60) -> str:
    """A Ruby traceback shaped like scope-012's: the exception line first, then only frames."""
    return '\n'.join([EXCEPTION, *SNIPPET, *([FRAME] * frames), LAST_FRAME]) + '\n'


def contract(checks: list[dict[str, object]]) -> EnvironmentManifest:
    return EnvironmentManifest.model_validate({
        'schema_version': 1, 'symphony_name': 'fixture', 'source_commit': 'a' * 40, 'inputs': {}, 'requirements': [],
        'install': [], 'checks': checks, 'activation': {}, 'services': [], 'empty_reason': 'uses base image',
        'policy_version': '351-v1'})


def printing(text: str, *, code: int = 1) -> list[str]:
    return [sys.executable, '-c', f'import sys\nsys.stdout.write({text!r})\nsys.exit({code})\n']


@pytest.mark.asyncio
async def test_a_long_traceback_keeps_its_exception_line_at_the_head_and_its_frames_at_the_tail(tmp_path):
    output_text = traceback()
    assert len(output_text.encode()) > OUTPUT_LIMIT
    report = await run_manifest(contract([{'id': 'bundle', 'argv': printing(output_text)}]),
                                cache=tmp_path, repo=tmp_path, scratch=tmp_path)
    result = report.results[0]
    assert result.status == 'fail' and result.output_truncated
    assert len(result.output.encode()) <= OUTPUT_LIMIT
    assert result.output.startswith(EXCEPTION)
    assert '[... middle of the output cut]' in result.output and '[... output tail]' in result.output
    assert result.output.rstrip().endswith(LAST_FRAME.strip())
    assert error_line(result.output) == ("erb.rb:9:in '<module:Handlers>': uninitialized constant "
                                         "ActionView::Template::Handlers::ERB::ENCODING_FLAG (NameError)")


@pytest.mark.asyncio
async def test_an_exception_line_in_the_cut_middle_is_kept_among_the_earlier_error_lines(tmp_path):
    """scope-012's whole output: bundle install's progress, then the traceback, longer than the budget."""
    chatter = ''.join(f'Fetching gem-{index} 1.0.{index}\nInstalling gem-{index} 1.0.{index}\n' for index in range(120))
    report = await run_manifest(contract([{'id': 'bundle', 'argv': printing(chatter + traceback())}]),
                                cache=tmp_path, repo=tmp_path, scratch=tmp_path)
    output = report.results[0].output
    assert len(output.encode()) <= OUTPUT_LIMIT
    assert output.startswith('Fetching gem-0 1.0.0\n')
    assert '[error lines from earlier output]' in output
    # The kept exception line drops the cache directories before its frame location.
    excerpt = output.split('[error lines from earlier output]\n')[1].split('\n[... output tail]')[0]
    assert excerpt.startswith("erb.rb:9:in '<module:Handlers>'") and 'ENCODING_FLAG (NameError)' in excerpt
    assert error_line(output).endswith('ENCODING_FLAG (NameError)')


@pytest.mark.asyncio
async def test_a_short_output_is_kept_whole_and_unmarked(tmp_path):
    report = await run_manifest(contract([{'id': 'short', 'argv': printing(traceback(frames=2))}]),
                                cache=tmp_path, repo=tmp_path, scratch=tmp_path)
    result = report.results[0]
    assert not result.output_truncated and result.output == traceback(frames=2)


@pytest.mark.asyncio
async def test_the_kept_head_never_ends_in_part_of_a_secret(tmp_path, monkeypatch):
    monkeypatch.setenv('TEST_SECRET', 'sensitive-value-919')
    text = 'x' * 1015 + 'sensitive-value-919' + '\n' + 'frame line\n' * 600
    report = await run_manifest(contract([{'id': 'leaky', 'argv': printing(text)}]),
                                cache=tmp_path, repo=tmp_path, scratch=tmp_path)
    output = report.results[0].output
    assert report.results[0].output_truncated
    assert 'sensitive' not in output and len(output.encode()) <= OUTPUT_LIMIT


def test_a_python_traceback_names_its_final_exception_line():
    output = ('Collecting acme-ledger\nTraceback (most recent call last):\n  File "<string>", line 1, in <module>\n'
              "    import acme_ledger.settings\nModuleNotFoundError: No module named 'acme_ledger'\n")
    assert exception_line(output) == "ModuleNotFoundError: No module named 'acme_ledger'"
    chained = output + '\nDuring handling of the above exception, another exception occurred:\n\nRuntimeError: setup failed\n'
    assert exception_line(chained) == 'RuntimeError: setup failed'


def test_a_ruby_load_error_and_the_fallback_heuristics():
    load_error = f"{CACHE}/ruby/lib/ruby/3.4.0/bundled_gems.rb:82:in 'Kernel.require': cannot load such file -- rspec (LoadError)"
    assert error_line(f'Bundle complete!\n{load_error}\n{FRAME}\n') == (
        "bundled_gems.rb:82:in 'Kernel.require': cannot load such file -- rspec (LoadError)")
    # No traceback: the first line that states an error, else the last line, as before.
    assert error_line('checking...\nfatal: repository not found\nlast') == 'fatal: repository not found'
    assert error_line('just output\nlast line\n') == 'last line'
    # A long exception line keeps its end, where the class is.
    long_line = 'lib/x.rb:1:in \'m\': ' + 'y' * 400 + ' (ArgumentError)'
    assert error_line(long_line).endswith('(ArgumentError)') and len(error_line(long_line)) == 256


def test_authors_and_reviewers_see_the_error_line_even_when_the_output_is_halved():
    output = '[error lines from earlier output]\n' + exception_line(traceback()) + '\n[... output tail]\n' + traceback(400)
    results = [{'id': 'install-bundle', 'status': 'fail', 'required': True, 'exit_code': 1, 'output': output,
                'output_truncated': True},
               {'id': 'c00-rspec', 'status': 'not_run', 'required': True, 'output': 'prerequisite did not pass'}]
    feedback = repair_feedback('d' * 64, results, install_ids={'install-bundle'})
    assert len(json.dumps(feedback).encode()) <= FEEDBACK_MAX_BYTES
    by_id = {item['id']: item for item in feedback['results']}
    assert by_id['install-bundle']['error_line'].endswith('ENCODING_FLAG (NameError)')
    assert 'error_line' not in by_id['c00-rspec']
    entry = {'manifest_digest': 'd' * 64, 'manifest': {'install': [{'id': 'install-bundle', 'argv': ['x']}]},
             'report': {'results': results}}
    review = execution_review_evidence([entry])[0]['failure_output']
    assert review[0]['error_line'].endswith('ENCODING_FLAG (NameError)')
    assert repair_attempt_history([entry])[0]['summary'].endswith('ENCODING_FLAG (NameError)')
