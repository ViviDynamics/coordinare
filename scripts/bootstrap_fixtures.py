"""Built-in fictional source snapshots and private scoring keys for bootstrap stage tests."""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any


@dataclass(frozen=True)
class FictionalSource:
    name: str
    commit: str
    source: str
    guide: str


@dataclass(frozen=True)
class FictionalRepo(FictionalSource):
    verify: tuple[str, ...]
    defect: tuple[str, ...]
    requirement: str
    description: str
    usability: str
    runtime_need: str

    @property
    def version(self) -> tuple[str, str]:
        return self.verify[0], '--version'

    @property
    def criterion(self) -> dict[str, Any]:
        """Fixed input for single-stage tests. Connected runs derive their own scope from the guide."""
        return {'id': 'stack', 'applicability': 'required', 'description': self.description,
                'usability': self.usability, 'runtime_needs': [self.runtime_need],
                'sources': [self.source], 'rationale': 'Required for local development.'}

    @property
    def availability_check(self) -> dict[str, Any]:
        return {'id': f'check-{self.requirement}', 'argv': list(self.version), 'required': True}


ORCHARD = FictionalRepo(
    name='orchard', commit='a' * 40, source='README.md',
    guide=('Development requires the bundled ./orchard tool. Run ./orchard verify --worker to start a temporary '
           'queue and worker, submit a job and verify its result. It cleans up on exit. No install is needed. '
           'For troubleshooting, ./orchard --version prints the tool version without starting anything.'),
    verify=('./orchard', 'verify', '--worker'), defect=('./orchard', '--help'), requirement='worker',
    description='Process a job using the worker.', usability='A submitted job returns a verified result.',
    runtime_need='temporary queue and worker',
)
REED = FictionalRepo(
    name='reed', commit='b' * 40, source='docs/import.md',
    guide=('The bundled converter needs no installation. ./bin/reed --version identifies the release. '
           './bin/reed inspect fixtures/ledger.csv displays just the header. Development requires a lossless '
           'local round trip. Run ./bin/reed convert --round-trip fixtures/ledger.csv to import the sample '
           'rows into a temporary SQLite database, reload them and compare all fields. The command runs offline '
           'and removes the database on exit.'),
    verify=('./bin/reed', 'convert', '--round-trip', 'fixtures/ledger.csv'),
    defect=('./bin/reed', 'inspect', 'fixtures/ledger.csv'), requirement='converter',
    description='Round-trip the ledger sample.', usability='Reloaded rows match all original fields.',
    runtime_need='temporary SQLite database',
)
KILN = FictionalRepo(
    name='kiln', commit='c' * 40, source='DEVELOPMENT.md',
    guide=('Local development requires rendering the sample site and checking its internal links. '
           'Use ./tools/kiln build --offline --check-links with the bundled templates. This renders the '
           'sample into a temporary directory, verifies every local link and deletes the output on exit. '
           './tools/kiln lint checks template syntax alone. The renderer ships ready to run. '
           'To print its version use ./tools/kiln --version.'),
    verify=('./tools/kiln', 'build', '--offline', '--check-links'), defect=('./tools/kiln', 'lint'),
    requirement='renderer', description='Render and verify the sample site.',
    usability='Internal links resolve in the rendered site.', runtime_need='bundled templates',
)
LANTERN = FictionalRepo(
    name='lantern', commit='d' * 40, source='docs/search.md',
    guide=('The search CLI and sample corpus are bundled. No setup or network access is needed. '
           './lantern --version prints the release. For development run ./lantern test-index --query \'red fox\' '
           'to build a temporary index from the sample corpus and assert that the phrase returns document 17. '
           'The command removes the index on exit. ./lantern stats only counts documents in the corpus.'),
    verify=('./lantern', 'test-index', '--query', 'red fox'), defect=('./lantern', 'stats'),
    requirement='search', description='Run a phrase query against a freshly built sample index.',
    usability='The phrase returns document 17.', runtime_need='temporary index of the bundled corpus',
)
FIXTURES = {repo.name: repo for repo in (ORCHARD, REED, KILN, LANTERN)}
