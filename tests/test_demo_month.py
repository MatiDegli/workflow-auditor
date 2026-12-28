"""demo_month.py: the invented logs of the README and its pictures."""
import contextlib
import hashlib
import io
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import demo_month
from workflow_auditor import cli

# Of every log and the labels. A change here is a change of the README's example and of both pictures.
DIGEST = '2f9e8dcfacf2937e699d949bb8eb24f57ce032c7632818b22f8221720e21f5a1'


def quiet(call, *args):
    """The code and what was written to the standard output and to the error output."""
    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        return call(*args), out.getvalue(), err.getvalue()


class DemoMonthTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        homes = {'HOME': str(self.root), 'USERPROFILE': str(self.root), 'CLAUDE_CONFIG_DIR': str(self.root / 'claude-home'),
                 'CODEX_HOME': '', 'TOKENS_AND_HOURS_HOME': '', 'WORKFLOW_AUDITOR_HOME': ''}
        patch = mock.patch.dict(os.environ, homes)
        patch.start()
        self.addCleanup(patch.stop)

    def test_the_logs_are_the_same_on_every_python(self):
        """Fault: a figure depends on the run or on the Python version, so the README and the pictures go stale."""
        folder = self.root / 'demo'
        self.assertEqual(quiet(demo_month.main, [str(folder)])[0], 0)
        digest = hashlib.sha256()
        for path in sorted(p for p in folder.rglob('*') if p.is_file() and p.name != 'sources.json'):  # It has the folder's path.
            digest.update(path.relative_to(folder).as_posix().encode() + b'\0' + path.read_bytes())
        self.assertEqual(digest.hexdigest(), DIGEST)

    def test_the_only_gap_of_the_reports_is_the_price_of_glm(self):
        """Fault: the logs lost their times, a model has no price in the shipped book, or a tool starts too late to compare."""
        folder, db, page = self.root / 'demo', str(self.root / 'demo.sqlite'), self.root / 'demo.html'
        self.assertEqual(quiet(demo_month.main, [str(folder)])[0], 0)
        self.assertEqual(quiet(cli.main, ['ingest', '--config', str(folder / 'sources.json'), '--db', db])[0], 0)
        code, out, _ = quiet(cli.main, ['report', '--db', db, '--group-by', 'provider', '--format', 'json'])
        report = json.loads(out)
        self.assertEqual((code, report['status']), (0, 'ready_with_missing_metrics'))
        groups = {group['group']['provider']: group for group in report['groups']}
        self.assertEqual({p: g['unpriced_events'] > 0 for p, g in groups.items()}, {'anthropic': False, 'openai': False, 'z.ai': True})
        self.assertTrue(all(g['activity']['agent_hours'] for g in groups.values()))
        code, out, _ = quiet(cli.main, ['html', '--db', db, '--labels', str(folder / 'labels.json'), '--output', str(page)])
        self.assertEqual(code, 0)
        text = page.read_text(encoding='utf-8')
        self.assertIn('Faster start page', text)
        self.assertNotIn('"why":"start"', text.replace(' ', ''))

    def test_real_or_used_folders_are_refused_and_stay_as_they_were(self):
        """Fault: invented logs among the real ones, where every later report would count them."""
        used = self.root / 'used'
        used.mkdir()
        (used / 'mine.txt').write_text('mine')
        (self.root / 'link').symlink_to(self.root / '.codex')
        for folder in ('.claude', '.claude/projects/demo', '.codex/sessions', 'claude-home/demo', 'link/demo', 'used', 'used/mine.txt'):
            with self.subTest(folder=folder):
                code, _, err = quiet(demo_month.main, [str(self.root / folder)])
                self.assertEqual(code, 2)
                self.assertIn('demo_month: ', err)
        self.assertEqual(sorted(p.name for p in self.root.rglob('*')), ['link', 'mine.txt', 'used'])

    def test_links_to_the_real_logs_are_followed(self):
        """Fault: `projects` or `sessions` is a link to another disk, and that disk, or a folder over it, is accepted."""
        disk = self.root / 'disk'
        for home, part in (('.claude', 'projects'), ('claude-home', 'projects'), ('.codex', 'sessions')):
            real = disk / home / 'logs'  # Not there yet: a link to a disk that is not mounted.
            (self.root / home).mkdir()
            (self.root / home / part).symlink_to(real)
            for folder in (self.root / home / part / 'demo', real, real / 'demo', disk / home):
                with self.subTest(folder=folder):
                    code, _, err = quiet(demo_month.main, [str(folder)])
                    self.assertEqual((code, 'overlaps the folders of real logs' in err), (2, True))
        self.assertFalse(disk.exists())

    def test_a_folder_that_cannot_be_used_gives_one_sentence(self):
        """Fault: a traceback, or for an empty name the logs in the current folder."""
        (self.root / 'file').write_text('mine')
        (self.root / 'closed').mkdir(mode=0o500)
        folders = ['', ' ', '~nosuchuser', str(self.root / 'file' / 'demo')]
        if os.geteuid():  # Root can write anywhere.
            folders += [str(self.root / 'closed'), str(self.root / 'closed' / 'demo')]
        (self.root / 'here').mkdir()
        with contextlib.chdir(self.root / 'here'):
            for folder in folders:
                with self.subTest(folder=folder):
                    code, out, err = quiet(demo_month.main, [folder])
                    self.assertEqual((code, out, err.count('\n')), (2, '', 1))
        self.assertEqual(list((self.root / 'here').iterdir()), [])

    def test_an_empty_folder_is_accepted(self):
        """Fault: the folder has to be deleted first."""
        (self.root / 'empty').mkdir()
        self.assertEqual(quiet(demo_month.main, [str(self.root / 'empty')])[0], 0)
        self.assertTrue((self.root / 'empty' / 'sources.json').is_file())


if __name__ == '__main__':
    unittest.main()
