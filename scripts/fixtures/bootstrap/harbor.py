"""Install and use a command whose server and computation come from the activated wheel."""
from __future__ import annotations

import os
import shutil
import sys
from pathlib import Path


def main(action: str, directory: Path) -> None:
    import canopy_core  # type: ignore[import-not-found]
    from canopy_core.beacon import run  # type: ignore[import-not-found]

    script = Path(__file__).resolve()
    binary = directory / 'harbor' if action == 'provision' else script
    packages = binary.parent.parent / 'packages'
    if (os.environ.get('PYTHONPATH') != str(packages)
            or not Path(canopy_core.__file__).resolve().is_relative_to(packages)):
        raise SystemExit('wheel came from outside activated packages')
    total = canopy_core.total([17, 25])
    if total != 42:
        raise SystemExit('runtime unusable')
    if action == 'provision':
        directory.mkdir(exist_ok=True)
        binary.write_bytes(b'#!/usr/bin/env python3\n' + script.read_bytes())
        binary.chmod(0o755)
        return
    if (shutil.which('harbor') != str(binary) or Path.cwd() == Path('/tmp/repo')
            or not os.statvfs(binary).f_flag & os.ST_RDONLY):
        raise SystemExit('expected activated command, fresh checkout and read-only cache')
    with (directory / 'activated').open('a') as log:
        log.write(action + '\n')
    run(action, directory, sample=f'harbor-{total}'.encode())


if __name__ == '__main__':
    main(sys.argv[1], Path(sys.argv[2]))
