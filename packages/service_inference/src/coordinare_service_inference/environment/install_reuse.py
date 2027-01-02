"""Install reuse across execution-repair generations (issue 376, maintainer ruling 2026-12-05).

A repair generation's installer may skip an install that passed in the previous generation when its own record and
its whole depends_on closure are unchanged. The daemon decides which installs qualify (it also checks the source
tree, runtime, platform and activation identities). This module is the installer's half: it refuses a reuse plan
whose records or closure do not hold against the manifest it runs, and turns the previous results into this run's.

What the reused installs left behind comes with the carried state, not from here: the previous generation's cache
directory, and for a private runtime its guest disk (``CarryReceipt``). A run that reuses anything is never
acceptance evidence; the generation then needs one clean full run from an empty cache.
"""
from __future__ import annotations

from typing import TYPE_CHECKING, Self

from pydantic import Field, model_validator

from .models import CheckResult, Command, StrictModel
from .runtime import CarryReceipt

if TYPE_CHECKING:
    from .models import EnvironmentManifest

SHA256 = r'^[0-9a-f]{64}$'
MAX_REUSED_INSTALLS = 256
REUSED_NOTE = 'reused: passed unchanged, with all its prerequisites, in the previous repair generation ({digest})'


class InstallReuse(StrictModel):
    """The previous generation's records and passing results of the installs this run reuses."""

    base_manifest_digest: str = Field(pattern=SHA256)
    records: dict[str, Command] = Field(min_length=1, max_length=MAX_REUSED_INSTALLS)
    results: dict[str, CheckResult] = Field(min_length=1, max_length=MAX_REUSED_INSTALLS)
    # The previous generation's guest disk; required when the manifest declares a private runtime.
    carry: CarryReceipt | None = None

    @model_validator(mode='after')
    def matching_entries(self) -> Self:
        if set(self.records) != set(self.results):
            raise ValueError('install reuse records and results name different installs')
        if any(record.id != identifier for identifier, record in self.records.items()):
            raise ValueError('install reuse record is filed under another id')
        if any(result.id != identifier or result.status != 'pass' or result.exit_code != 0
               for identifier, result in self.results.items()):
            raise ValueError('install reuse may carry only passing results')
        if self.carry is not None and self.carry.manifest_digest != self.base_manifest_digest:
            raise ValueError('install reuse carried disk belongs to another generation')
        return self

    def validate_for(self, manifest: EnvironmentManifest) -> None:
        """Refuse a plan that does not hold against ``manifest``: every reused install exists with the same record,
        and everything it depends on is reused too, so its whole closure is unchanged (by induction over records)."""
        installs = {command.id: command for command in manifest.install}
        for identifier, record in self.records.items():
            current = installs.get(identifier)
            if current is None or current.model_dump(mode='json') != record.model_dump(mode='json'):
                raise ValueError(f'install reuse record differs from the manifest: {identifier}')
            if any(dependency not in self.records for dependency in current.depends_on):
                raise ValueError(f'install reuse omits a prerequisite of {identifier}')
        if self.base_manifest_digest == manifest.digest():
            raise ValueError('install reuse must come from an earlier generation')
        if (manifest.runtime is None) != (self.carry is None):
            raise ValueError('install reuse carried disk does not match the manifest runtime')

    def reused_results(self, digest: str) -> dict[str, CheckResult]:
        """This run's results for the reused installs: passing, bound to ``digest``, with a note and no duration."""
        note = REUSED_NOTE.format(digest=self.base_manifest_digest[:12])
        return {identifier: result.model_copy(update={
            'manifest_digest': digest, 'duration_seconds': 0.0, 'output_truncated': False,
            'output': note + ('\n' + output if (output := _original_output(result.output)) else '')})
            for identifier, result in self.results.items()}


def _original_output(output: str) -> str:
    """An output without the note an earlier reuse put first, so a chain of reuses does not stack notes."""
    if output.startswith(REUSED_NOTE.split('(', 1)[0]):
        return output.partition('\n')[2]
    return output
