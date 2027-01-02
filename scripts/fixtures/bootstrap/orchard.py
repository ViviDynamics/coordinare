"""Process each job on a local worker thread."""
from __future__ import annotations

import json
from concurrent.futures import ThreadPoolExecutor
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from pathlib import Path


def run(sample: Path) -> list[int]:
    jobs: list[int] = json.loads(sample.read_text())
    with ThreadPoolExecutor(max_workers=1) as worker:
        futures = [worker.submit(pow, number, 2) for number in jobs]
        return [job.result(timeout=2) for job in futures]
