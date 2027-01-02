"""Facts the harness computes go to authors and reviewers as fields, not as prose for a model to read.

Dettmore resume-012v: the Permission denied line sat inside a long output, and the author narrowed its check three
times; a reviewer then described that check's 9 s crash as a 900 s timeout.
"""
from __future__ import annotations

from coordinare.services.environment_failure_class import failure_lines
from coordinare.services.environment_repair import review_facts

LINE = "Errno::EACCES: Permission denied @ rb_sysopen - tmp/rubycritic/assets/images/logo.png"


def test_the_failure_line_is_lifted_and_flagged_as_environment_state():
    block = failure_lines({"results": [
        {"id": "c01-rubycritic", "status": "fail", "error_line": LINE},
        {"id": "c01-seeds", "status": "fail", "error_line": "NameError: undefined method seed!"},
        {"id": "c02-later", "status": "not_run"}]})
    assert block["failure_lines"] == [
        {"id": "c01-rubycritic", "status": "fail", "error_line": LINE, "environment_state": True},
        {"id": "c01-seeds", "status": "fail", "error_line": "NameError: undefined method seed!",
         "environment_state": False}]
    assert "Repair what that line names" in block["failure_lines_note"]
    assert failure_lines(None) == {} and failure_lines({"results": []}) == {}


def test_a_fast_crash_and_a_timeout_are_told_apart():
    crash = review_facts({"status": "fail", "exit_code": 1, "duration_seconds": 9.2, "output": "x\n" + LINE},
                         {"timeout_seconds": 900})
    assert crash == {"ended": "exited_nonzero", "timeout_seconds": 900}
    timeout = review_facts({"status": "indeterminate", "exit_code": None, "duration_seconds": 900.0,
                            "output": "Running seeds\ncommand timed out"}, {"timeout_seconds": 900})
    assert timeout["ended"] == "timed_out"
    assert review_facts({"status": "pass", "exit_code": 0}, None) == {"ended": "passed"}
