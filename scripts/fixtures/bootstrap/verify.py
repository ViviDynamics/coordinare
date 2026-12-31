"""Check the installed artifact in a fresh checkout, including its location and behavior."""
from __future__ import annotations

import os
import sys
from pathlib import Path


def verify(packages: Path) -> None:
    if Path.cwd() == Path('/tmp/repo') or not os.statvfs(packages).f_flag & os.ST_RDONLY:
        raise SystemExit('expected fresh checkout and read-only cache')
    sys.stdout.write('fresh checkout and read-only cache\n')
    sys.stdout.flush()
    import canopy_core  # type: ignore[import-not-found]

    if not Path(canopy_core.__file__).resolve().is_relative_to(packages.resolve()):
        raise SystemExit('package loaded from outside the cache')
    if canopy_core.total([17, 25]) != 42:
        raise SystemExit('wrong total')
    sys.stdout.write('cached package returned 42\n')


if __name__ == '__main__':
    verify(Path(sys.argv[1]))
