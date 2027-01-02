"""An activation change invalidates only the installs it can reach (Jason, 2026-12-11).

Dettmore native-011: repair 1 added BUNDLER_AUDIT_DB to the activation. Reuse then required an identical activation,
so generation 1 ran every install again, including a 42 minute app image build that cannot read that variable.
"""
from __future__ import annotations

from coordinare.services.environment_install_reuse import activation_touches, changed_activation_env
from tests.unit.test_376_install_reuse import SOURCE, _carried, _manifest, _plan, _report

INSTALLS = [
    {'id': 'install-ruby', 'argv': ['bash', '-c', 'ruby-build 3.4.7 {cache}/ruby']},
    {'id': 'install-bundle', 'argv': ['bash', '-c', 'gem install bundler -v 2.7.0; bundle install'],
     'depends_on': ['install-ruby']},
    {'id': 'install-images', 'argv': ['bash', '-c', 'docker build --platform linux/aarch64 -t app:local .']},
]
BASE = {'path': ['{cache}/ruby/bin'], 'env': {'BUNDLE_PATH': '{cache}/vendor/bundle'}}


def _with(activation: dict) -> list[str]:
    return _manifest(INSTALLS, activation)


def test_native_011s_new_audit_db_variable_keeps_the_image_build_and_reruns_bundler(tmp_path) -> None:
    previous = _with(BASE)
    repaired = _with({**BASE, 'env': {**BASE['env'], 'BUNDLER_AUDIT_DB': '{cache}/xdg/ruby-advisory-db'}})
    plan = _plan(_carried(previous, _report(previous), tmp_path), repaired)
    assert plan == ['install-ruby', 'install-images']


def test_a_path_or_process_wide_change_reaches_every_install(tmp_path) -> None:
    previous = _with(BASE)
    carried = _carried(previous, _report(previous), tmp_path)
    assert _plan(carried, _with({**BASE, 'path': ['{cache}/ruby/bin', '{cache}/bin']})) == []
    for name in ('XDG_DATA_HOME', 'LANG', 'MAKEFLAGS', 'SSL_CERT_FILE', 'GOPATH', 'PG_HOST'):
        changed = _with({**BASE, 'env': {**BASE['env'], name: '{cache}/x'}})
        assert _plan(carried, changed) == [], name


def test_a_variable_reaches_installs_that_name_it_and_whatever_depends_on_them(tmp_path) -> None:
    previous = _with(BASE)
    carried = _carried(previous, _report(previous), tmp_path)
    # Named by tool: `ruby-build` names ruby; install-bundle depends on install-ruby, so it reruns too.
    assert _plan(carried, _with({**BASE, 'env': {**BASE['env'], 'RUBY_CONFIGURE_OPTS': '--disable-install-doc'}})) == [
        'install-images']


def test_a_variable_whose_value_expands_a_changed_one_counts_as_changed() -> None:
    assert changed_activation_env({'A_ROOT': '/x', 'B_DIR': '${A_ROOT}/b'}, {'A_ROOT': '/y', 'B_DIR': '${A_ROOT}/b'}) == {
        'A_ROOT', 'B_DIR'}
    assert changed_activation_env({'A_ROOT': '/x'}, {'A_ROOT': '/x', 'NEW_ONE': 'v'}) == {'NEW_ONE'}
    assert not activation_touches(set(), {'any': {'argv': ['true']}})


def test_an_unchanged_activation_still_reuses_as_before(tmp_path) -> None:
    previous = _with(BASE)
    changed_install = [*INSTALLS[:2], {**INSTALLS[2], 'argv': ['bash', '-c', 'docker build -t app:v2 .']}]
    repaired = _manifest(changed_install, BASE)
    assert _plan(_carried(previous, _report(previous, source=SOURCE), tmp_path), repaired) == [
        'install-ruby', 'install-bundle']
