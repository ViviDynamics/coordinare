"""Exercise the repository's installed application from a fresh checkout."""
from __future__ import annotations

import importlib
import json
import os
import sys
from pathlib import Path


def main(module: str, sample: Path, cache: Path) -> None:
    if Path.cwd() == Path('/tmp/repo'):
        raise SystemExit('expected fresh checkout')
    app = importlib.import_module(module)
    if not Path(app.__file__ or '').resolve().is_relative_to(cache.resolve()) or not os.statvfs(cache).f_flag & os.ST_RDONLY:
        raise SystemExit('expected application from read-only cache')
    sys.stdout.write(json.dumps(app.run(sample)) + '\n')


if __name__ == '__main__':
    main(sys.argv[1], Path(sys.argv[2]), Path(sys.argv[3]))
