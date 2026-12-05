"""libssl's usr/lib/ssl/cert.pem -> /etc/ssl/certs/ca-certificates.crt left the cache. Dettmore scope-009 and scope-012
each spent their first generation's repair copying the certificate bundle into the cache by hand, as the escaping link
warning says to; the daemon's system-package command now does it."""

from __future__ import annotations

import os

from coordinare_service_inference.environment import system_packages as packages


def test_a_link_to_a_carrier_file_gets_a_copy_in_the_cache(tmp_path):
    into, carrier = (tmp_path / 'cache' / 'deps').absolute(), tmp_path / 'carrier'
    (carrier / 'etc' / 'ssl' / 'certs').mkdir(parents=True)
    bundle = carrier / 'etc' / 'ssl' / 'certs' / 'ca-certificates.crt'
    bundle.write_text('-----BEGIN CERTIFICATE-----\n')
    (into / 'usr' / 'lib' / 'ssl').mkdir(parents=True)
    (into / 'usr' / 'lib' / 'ssl' / 'cert.pem').symlink_to('/etc/ssl/certs/ca-certificates.crt')
    (into / 'usr' / 'lib' / 'ssl' / 'certs').symlink_to('/etc/ssl/certs')  # a directory: left and reported
    (into / 'usr' / 'lib' / 'ssl' / 'gone').symlink_to('/etc/ssl/missing.cnf')  # nothing to copy
    (into / 'usr' / 'lib' / 'base').symlink_to('/usr/lib/os-release')  # a base-image path is allowed as is

    assert packages.localize_carrier_files(into, carrier) == ['usr/lib/ssl/cert.pem']

    link = into / 'usr' / 'lib' / 'ssl' / 'cert.pem'
    assert os.readlink(link) == '../../../etc/ssl/certs/ca-certificates.crt'
    assert link.read_text() == bundle.read_text()
    assert not (into / 'etc' / 'ssl' / 'certs' / 'ca-certificates.crt').is_symlink()
    assert os.readlink(into / 'usr' / 'lib' / 'base') == '/usr/lib/os-release'
    assert packages.escaping_links(into) == ['usr/lib/ssl/certs -> /etc/ssl/certs', 'usr/lib/ssl/gone -> /etc/ssl/missing.cnf']


def test_a_large_carrier_file_is_left_for_the_author(tmp_path, monkeypatch):
    into, carrier = (tmp_path / 'deps').absolute(), tmp_path / 'carrier'
    (carrier / 'etc').mkdir(parents=True)
    (carrier / 'etc' / 'big').write_bytes(b'x' * 32)
    (into / 'usr').mkdir(parents=True)
    (into / 'usr' / 'big').symlink_to('/etc/big')
    monkeypatch.setattr(packages, 'LOCALIZE_MAX_BYTES', 16)
    assert packages.localize_carrier_files(into, carrier) == []
    assert packages.escaping_links(into) == ['usr/big -> /etc/big']
