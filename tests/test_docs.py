"""The README and docs/: their links, the section the reports name, and the example the README shows."""
import contextlib
import io
import re
import tempfile
import unittest
from pathlib import Path

import demo_month
from workflow_auditor import cli, status_words

REPO = Path(__file__).resolve().parent.parent
PAGES = [REPO / 'README.md', *sorted((REPO / 'docs').glob('*.md'))]
BLOB = 'https://github.com/MatiDegli/workflow-auditor/blob/main/'
RAW = 'https://raw.githubusercontent.com/MatiDegli/workflow-auditor/main/'


def prose(page: Path) -> str:
    return re.sub(r'^```.*?^```$', '', page.read_text(encoding='utf-8'), flags=re.S | re.M)


def anchors(page: Path) -> set:
    """GitHub's names for the headings of a page."""
    return {re.sub(r'[^\w\- ]', '', title.lower()).replace(' ', '-')
            for title in re.findall(r'^#+ (.+)$', prose(page), flags=re.M)}


def links(page: Path) -> list:
    text = prose(page)
    return [*re.findall(r'\]\(([^)\s]+)\)', text), *re.findall(r'^\[[^\]]+\]: (\S+)$', text, flags=re.M),
            *re.findall(r'(?:src|srcset)="([^"]+)"', text)]


class DocsTests(unittest.TestCase):
    def test_every_link_leads_to_a_file_and_a_heading(self):
        """Fault: a page or heading was moved or renamed and a link still names the old one."""
        checked = 0
        for page in PAGES:
            for link in links(page):
                own = next((link[len(base):] for base in (BLOB, RAW) if link.startswith(base)), None)
                if own is None and '://' in link or own == 'LICENSE':  # The license is only in the public repository.
                    continue
                name, _, anchor = (link if own is None else own).partition('#')
                target = (page.parent if own is None else REPO) / name if name else page
                with self.subTest(page=page.name, link=link):
                    self.assertTrue(target.is_file())
                    if anchor:
                        self.assertIn(anchor, anchors(target))
                checked += 1
        self.assertGreater(checked, 15)

    def test_the_readme_has_only_whole_addresses(self):
        """Fault: a relative link or picture in the README, which PyPI shows broken."""
        self.assertEqual([link for link in links(REPO / 'README.md') if not link.startswith('https://')], [])

    def test_every_reference_of_the_readme_is_defined(self):
        """Fault: `[text][name]` without its address shows as brackets."""
        text = prose(REPO / 'README.md')
        used = set(re.findall(r'\]\[([a-z]+)\]', text))
        self.assertEqual(used, set(re.findall(r'^\[([^\]]+)\]: ', text, flags=re.M)))

    def test_the_readme_has_the_section_that_reports_name(self):
        """Fault: a partial report sends the reader to a section of the README that is not there."""
        section = re.search(r'"(.+)"', status_words.README).group(1)
        self.assertIn(f'### {section}\n', (REPO / 'README.md').read_text(encoding='utf-8'))

    def test_the_readme_shows_what_the_example_prints(self):
        """Fault: the tool's output changed and the README shows the old one."""
        with tempfile.TemporaryDirectory() as tmp:
            db, demo = str(Path(tmp) / 'demo.sqlite'), Path(tmp) / 'demo'
            demo_month.month(demo)
            for argv in (['ingest', '--config', str(demo / 'sources.json'), '--db', db],
                         ['report', '--db', db, '--group-by', 'provider,role', '--since', '2026-11-21T00:00:00Z', '--format', 'text']):
                with contextlib.redirect_stdout(io.TextIOWrapper(io.BytesIO(), encoding='utf-8')) as out:
                    self.assertEqual(cli.main(argv), 0)
        out.seek(0)
        self.assertIn(f'```text\n{out.read()}```\n', (REPO / 'README.md').read_text(encoding='utf-8'))


if __name__ == '__main__':
    unittest.main()
