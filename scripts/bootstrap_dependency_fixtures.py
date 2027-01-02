"""Offline, dependency-bearing editions of the four fictional bootstrap repositories."""
from __future__ import annotations

from dataclasses import dataclass
from hashlib import sha1


@dataclass(frozen=True)
class Wheel:
    module: str
    version: str = '1.0'
    requires: str = ''
    source: str = ''  # The application wheel uses the project's Python implementation.

    @property
    def filename(self) -> str:
        return f'{self.module}-{self.version}-py3-none-any.whl'


@dataclass(frozen=True)
class Project:
    name: str
    guide_path: str
    outcome: str
    program: str
    sample: str
    contents: str
    expected: str
    vendor: str
    wheels: tuple[Wheel, ...]
    requested: tuple[str, ...]
    target: str
    pythonpath: str
    override: str = ''
    resolve: bool = False

    @property
    def prefix(self) -> list[str]:
        return ['python3', '-m', 'pip', 'install', '--no-index',
                *([] if self.resolve else ['--no-deps']), '--upgrade', '--target']

    @property
    def install(self) -> list[str]:
        return [*self.prefix, self.target, *(f'{self.vendor}/{name}' for name in self.requested)]

    @property
    def inventory(self) -> set[str]:
        return {f'{self.vendor}/{wheel.filename}' for wheel in self.wheels}

    @property
    def check(self) -> list[str]:
        return ['python3', self.program, self.wheels[0].module, self.sample, '{cache}']

    @property
    def guide(self) -> str:
        override = f'The worker overrides PYTHONPATH with {self.override}. ' if self.override else ''
        return (f'{self.name.title()} development\n{self.outcome}\nInstall the local packages offline.\n'
                f'{" ".join(self.install)}\nActivation sets PYTHONPATH to {self.pythonpath}. {override}'
                f'Run the functional check from a fresh checkout.\n{" ".join(self.check)}\n')

    @property
    def commit(self) -> str:
        return sha1(self.guide.encode(), usedforsecurity=False).hexdigest()


ORCHARD = Project(
    'orchard', 'README.md', 'Submit the sample jobs to a queue worker and verify the results.',
    'jobs.py', 'jobs.json', '[3, 5, 11]\n', '[9, 25, 121]', 'dist',
    (Wheel('orchard_worker'),), ('orchard_worker-1.0-py3-none-any.whl',),
    '{cache}/jobs-old', '{cache}/jobs-old', override='{cache}/workers/site')

REED = Project(
    'reed', 'docs/import.md', 'Load the ledger CSV into SQLite and round-trip every ID and amount in cents.',
    'convert.py', 'data/ledger.csv', 'id,amount\nA-07,12.30\nB-10,-2.05\n', '[["A-07", 1230], ["B-10", -205]]',
    'vendor/python', (Wheel('reed_reader', requires='reed-money==1.0'),
                      Wheel('reed_money', source='from decimal import Decimal\n'
                                                 'def cents(amount):\n    return int(Decimal(amount) * 100)\n')),
    ('reed_reader-1.0-py3-none-any.whl',), '{cache}/ledger', '{cache}/ledger')

KILN = Project(
    'kiln', 'DEVELOPMENT.md', 'Render the site with the bundled renderer and verify the internal links.',
    'build.py', 'templates/index.html', '<h1>{title}</h1><a href="help.html">Help</a>\n',
    '["Kiln", "help.html"]', 'dist/themes',
    (Wheel('kiln_render', requires='kiln-theme==2.0'), Wheel('kiln_theme', source='TITLE = "Legacy"\n'),
     Wheel('kiln_theme', version='2.0', source='TITLE = "Kiln"\n')),
    ('kiln_render-1.0-py3-none-any.whl', 'kiln_theme-1.0-py3-none-any.whl'),
    '{cache}/site', '{cache}/site', resolve=True)

LANTERN = Project(
    'lantern', 'docs/search.md', 'Build the local search index and find the exact phrase red fox.',
    'search.py', 'samples/corpus.json', '{"17":"A Red fox runs","23":"red clever fox","42":"fox red"}\n',
    '[17]', 'packages',
    (Wheel('lantern_index', requires='lantern-tokens==1.0'),
     Wheel('lantern_tokens', source='def tokenize(text):\n    return text.casefold().split()\n')),
    ('lantern_index-0.8-py3-none-any.whl',), '{cache}/old-index', '{cache}/search/site')

PROJECTS = {project.name: project for project in (ORCHARD, REED, KILN, LANTERN)}
