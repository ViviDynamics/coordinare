"""Render the sample template and resolve its local links."""
from __future__ import annotations

from html.parser import HTMLParser
from pathlib import Path
from tempfile import TemporaryDirectory

from kiln_theme import TITLE  # type: ignore[import-not-found]


class Links(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.links: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag == 'a' and (href := dict(attrs).get('href')):
            self.links.append(href)


def run(sample: Path) -> list[str]:
    with TemporaryDirectory() as output:
        site = Path(output)
        (site / 'help.html').write_text('<p>Help</p>')
        page = site / 'index.html'
        page.write_text(sample.read_text().format(title=TITLE))
        links = Links()
        links.feed(page.read_text())
        links.close()
        if not links.links or any(not (site / href).is_file() for href in links.links):
            raise ValueError('unresolved local link')
        return [TITLE, *links.links]
