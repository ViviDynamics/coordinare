"""Index adjacent words and query the sample documents."""
from __future__ import annotations

import json
from collections import defaultdict
from itertools import pairwise
from typing import TYPE_CHECKING

from lantern_tokens import tokenize  # type: ignore[import-not-found]

if TYPE_CHECKING:
    from pathlib import Path


def run(sample: Path) -> list[int]:
    index: dict[tuple[str, str], set[int]] = defaultdict(set)
    for number, text in json.loads(sample.read_text()).items():
        for pair in pairwise(tokenize(text)):
            index[pair].add(int(number))
    return sorted(index['red', 'fox'])
