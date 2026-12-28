"""The tool's own folder, used when a path is left out. Every test here has a HOME of its own."""
from contextlib import redirect_stderr, redirect_stdout
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock
import io
import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import unittest

from workflow_auditor import folder
from workflow_auditor.cli import main

QUERIES = (('report',), ('runs',), ('context',), ('categories',), ('series', '--every', 'day', '--since', '2026-10-20T00:00:00Z', '--until', '2026-10-21T00:00:00Z'),
           ('compare', '--before-start', '2026-10-19T00:00:00Z', '--before-end', '2026-10-20T00:00:00Z',
            '--after-start', '2026-10-20T00:00:00Z', '--after-end', '2026-10-21T00:00:00Z'))
ROOT_USER = hasattr(os, 'geteuid') and os.geteuid() == 0


class FolderCase(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.home = self.root / 'home'
        self.own = self.home / '.tokens-and-hours'
        session = self.home / '.claude/projects/one'
        session.mkdir(parents=True)
        usage = {'input_tokens': 10, 'cache_creation_input_tokens': 0, 'cache_read_input_tokens': 0,
                 'output_tokens': 5}
        (session / 's1.jsonl').write_text(json.dumps(
            {'type': 'assistant', 'timestamp': '2026-10-20T12:00:00Z', 'sessionId': 's1', 'requestId': 'r1',
             'message': {'id': 'm1', 'model': 'claude-fable-5-2', 'usage': usage}}) + '\n')
        env = mock.patch.dict(os.environ, {'HOME': str(self.home), 'TOKENS_AND_HOURS_HOME': '', 'WORKFLOW_AUDITOR_HOME': '',
                                           'CLAUDE_CONFIG_DIR': '', 'CODEX_HOME': ''})
        env.start()
        self.addCleanup(env.stop)

    def cli(self, *argv):
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            code = main([str(a) for a in argv])
        return code, out.getvalue(), err.getvalue()

    def ok(self, *argv):
        code, out, err = self.cli(*argv)
        self.assertEqual(code, 0, err)
        return out, err

    def refused(self, *argv):
        """Exit 2, nothing on stdout, one JSON line on stderr; its message."""
        code, out, err = self.cli(*argv)
        self.assertEqual((code, out, len(err.splitlines())), (2, '', 1), err)
        return json.loads(err)['message']

    def filled(self):
        self.ok('init-config')
        self.ok('ingest')


class FolderTests(FolderCase):
    def test_where_the_folder_is(self):
        """Fault: the folder depends on where one stands, or the variable is not followed."""
        self.assertEqual(folder.folder(), self.own)
        for value, expected in (('~/elsewhere', self.home / 'elsewhere'), (str(self.root / 'x'), self.root / 'x')):
            with mock.patch.dict(os.environ, {'TOKENS_AND_HOURS_HOME': value}):
                self.assertEqual(folder.sources_file(), expected / 'sources.json')
                self.assertEqual(folder.database(), expected / 'history.sqlite')
        with mock.patch.dict(os.environ, {'TOKENS_AND_HOURS_HOME': 'relative'}):
            for argv in (('init-config',), ('ingest',), ('report',)):
                self.assertIn('must be an absolute path', self.refused(*argv))
        self.assertFalse(Path('relative').exists())
        with mock.patch.dict(os.environ, {'TOKENS_AND_HOURS_HOME': '~0no-such-user/x'}):
            self.assertIn('no home folder for ~0no-such-user/x', self.refused('init-config'))

    def test_the_folder_and_the_variable_of_the_earlier_name_still_work(self):
        """Fault: after the change of name, the history of the person seems lost, or an old folder hides the new one."""
        earlier = self.home / '.workflow-auditor'
        earlier.write_text('')  # Not a folder.
        self.assertEqual(folder.folder(), self.own)
        earlier.unlink()
        earlier.mkdir()
        self.filled()
        self.assertEqual(self.ok('report')[1], f'Database: {earlier}/history.sqlite\n')
        self.assertFalse(self.own.exists())
        self.own.symlink_to(self.root / 'away')  # The new name wins, also as a link whose target is not there.
        self.assertEqual(folder.folder(), self.own)
        self.own.unlink()
        self.own.mkdir()
        self.assertEqual(folder.folder(), self.own)
        self.assertIn(f'{earlier}, the folder of the tool\'s earlier name, holds a database', self.refused('report'))
        code, _, err = self.cli()
        self.assertEqual(code, 0, err)
        self.assertIn(f'set TOKENS_AND_HOURS_HOME to {earlier}.\n', err)
        with mock.patch.dict(os.environ, {'TOKENS_AND_HOURS_HOME': str(earlier)}):
            self.assertEqual(self.ok('report')[1], f'Database: {earlier}/history.sqlite\n')
        with mock.patch.dict(os.environ, {'WORKFLOW_AUDITOR_HOME': str(self.root / 'x')}):
            self.assertEqual(folder.folder(), self.root / 'x')
            with mock.patch.dict(os.environ, {'TOKENS_AND_HOURS_HOME': str(self.root / 'y')}):
                self.assertEqual(folder.folder(), self.root / 'y')
        with mock.patch.dict(os.environ, {'WORKFLOW_AUDITOR_HOME': 'relative'}):
            self.assertIn('WORKFLOW_AUDITOR_HOME must be an absolute path', self.refused('report'))

    def test_an_earlier_folder_on_a_disk_that_is_away_is_not_replaced(self):
        """Fault: one unattended reading while the disk is away makes a new folder, which then hides the history."""
        earlier = self.home / '.workflow-auditor'
        earlier.symlink_to(self.root / 'disk')
        soon = (datetime.now(timezone.utc) + timedelta(days=2)).isoformat(timespec='seconds')
        self.assertIn(f'{earlier} is not a folder', self.cli('note-quota', '--provider', 'anthropic', '--used', '35',
                                                             '--resets', soon)[2])
        self.assertFalse(self.own.exists())

    def test_a_linked_folder_is_named_as_written(self):
        """Fault: the person reads a path they never gave."""
        (self.root / 'real').mkdir()
        link = self.root / 'link'
        link.symlink_to(self.root / 'real')
        with mock.patch.dict(os.environ, {'TOKENS_AND_HOURS_HOME': str(link)}):
            self.filled()
            self.assertEqual(self.ok('report')[1], f'Database: {link}/history.sqlite\n')
        self.assertTrue((self.root / 'real/history.sqlite').is_file())

    def test_a_machine_without_a_home_folder(self):
        """Fault: a traceback, or a folder made at the root of the file system."""
        for moved in ('', '~/x', '~'):
            with mock.patch.dict(os.environ, {'HOME': '', 'TOKENS_AND_HOURS_HOME': moved}):
                self.assertIn('no home folder', self.refused('report'))
        del os.environ['HOME']  # the patch of setUp puts it back
        with mock.patch('pwd.getpwuid', side_effect=KeyError):
            for argv in (('init-config',), ('ingest',), ('report',)):
                self.assertIn('no home folder', self.refused(*argv))
            with mock.patch.dict(os.environ, {'TOKENS_AND_HOURS_HOME': str(self.root / 'moved')}):
                self.assertIn('no home folder', self.refused('init-config'))  # the usual log folders are under it
        self.assertFalse((self.root / 'moved').exists())


class InitAndIngestTests(FolderCase):
    def test_the_folder_is_made_private_and_an_existing_one_keeps_its_mode(self):
        """Fault: others can read the folder, or a folder of the person's is changed."""
        previous = os.umask(0)
        self.addCleanup(os.umask, previous)
        printed = json.loads(self.ok('init-config')[0])
        self.assertEqual(printed['config'], str(self.own / 'sources.json'))
        self.assertEqual(self.own.stat().st_mode & 0o777, 0o700)
        self.assertEqual(json.loads((self.own / 'sources.json').read_text())['price_book'], 'in-force')
        with mock.patch.dict(os.environ, {'TOKENS_AND_HOURS_HOME': str(self.root / 'a/b')}):
            self.ok('init-config')
        self.assertEqual((self.root / 'a/b').stat().st_mode & 0o777, 0o700)
        moved = self.root / 'moved'
        moved.mkdir()
        moved.chmod(0o755)
        with mock.patch.dict(os.environ, {'TOKENS_AND_HOURS_HOME': str(moved)}):
            self.ok('init-config')
        self.assertEqual(moved.stat().st_mode & 0o777, 0o755)
        self.assertTrue((moved / 'sources.json').is_file())

    def test_an_existing_file_or_symlink_is_neither_replaced_nor_followed(self):
        """Fault: init-config overwrites the person's sources, or writes where a link points."""
        self.own.mkdir()
        sources = self.own / 'sources.json'
        sources.write_text('mine')
        self.assertEqual(self.refused('init-config'), f'Configuration already exists: {sources}')
        self.assertEqual(sources.read_text(), 'mine')
        for target in (self.root / 'nowhere', self.home / '.claude/projects/one/s1.jsonl'):
            before = target.read_text() if target.exists() else None
            sources.unlink()
            sources.symlink_to(target)
            self.assertEqual(self.refused('init-config'), f'Configuration already exists: {sources}')
            self.assertEqual(target.read_text() if target.exists() else None, before)
            if before is None:  # Not "run init-config first", which would refuse.
                self.assertIn('is a link to a file that is not there', self.refused('ingest'))
                self.assertIn('; run ingest first', self.refused('report'))

    def test_a_failed_write_leaves_no_half_configuration(self):
        """Fault: a full disk leaves an empty file, which init-config then takes for the person's."""
        class Full(io.BytesIO):
            def write(self, data):
                raise OSError(28, 'No space left on device')

        def full(path, *args, **kwargs):
            Path(path).touch()
            return Full()

        with mock.patch('workflow_auditor.cli.open', full, create=True):
            self.assertIn('No space left on device', self.refused('init-config'))
        self.assertEqual(list(self.own.iterdir()), [])
        with mock.patch('workflow_auditor.cli.initial_config', return_value=({'root': '\udcff'}, [], [])):
            self.assertIn('surrogates not allowed', self.refused('init-config'))  # A folder name that is not UTF-8.
        self.assertEqual(list(self.own.iterdir()), [])
        self.ok('init-config')

    def test_a_file_where_the_folder_should_be(self):
        """Fault: a traceback."""
        self.own.write_text('a file')
        self.assertIn('is not a folder', self.refused('init-config'))
        for argv in (('ingest',), ('report',), ('html', '--output', self.root / 'p.html')):
            self.assertIn('Not a directory', self.refused(*argv))
        self.assertEqual(self.own.read_text(), 'a file')

    @unittest.skipIf(ROOT_USER, 'file modes do not bind root')
    def test_a_folder_that_cannot_be_made_read_or_searched(self):
        """Fault: a traceback."""
        locked = self.root / 'locked'
        locked.mkdir()
        self.addCleanup(locked.chmod, 0o700)
        locked.chmod(0o500)
        with mock.patch.dict(os.environ, {'TOKENS_AND_HOURS_HOME': str(locked / 'new')}):
            self.assertIn('Cannot make the folder', self.refused('init-config'))
        with mock.patch.dict(os.environ, {'TOKENS_AND_HOURS_HOME': str(locked)}):
            self.assertIn('Cannot write', self.refused('init-config'))
            locked.chmod(0o000)
            self.assertIn('Cannot write', self.refused('init-config'))
            for argv in (('ingest',), ('report',)):
                self.assertIn('Cannot reach', self.refused(*argv))

    @unittest.skipIf(ROOT_USER, 'file modes do not bind root')
    def test_ingest_into_a_folder_that_became_read_only(self):
        """Fault: a traceback."""
        self.filled()
        self.addCleanup(self.own.chmod, 0o700)
        self.own.chmod(0o500)
        self.assertIn('readonly database', self.refused('ingest'))

    def test_ingest_takes_both_paths_or_neither(self):
        """Fault: a second configuration over the default database retires what the first registered."""
        self.filled()
        before = (self.own / 'history.sqlite').read_bytes()
        for argv in (('--config', self.own / 'sources.json'), ('--db', self.own / 'history.sqlite')):
            self.assertIn('both --config and --db, or neither', self.refused('ingest', *argv))
        self.assertEqual((self.own / 'history.sqlite').read_bytes(), before)

    def test_ingest_without_sources_creates_nothing(self):
        """Fault: an empty database or folder appears."""
        message = self.refused('ingest')
        self.assertIn(str(self.own / 'sources.json'), message)
        self.assertIn('run init-config first', message)
        self.assertFalse(self.own.exists())
        self.own.mkdir()
        self.refused('ingest')
        self.assertEqual(list(self.own.iterdir()), [])


class QueryTests(FolderCase):
    def test_each_query_names_the_database_it_used_and_prints_the_same(self):
        """Fault: stdout changes, or the person cannot tell which database answered."""
        self.filled()
        db = self.own / 'history.sqlite'
        for query in QUERIES:
            for extra in ((), ('--format', 'markdown')):
                with self.subTest(command=query[0], extra=extra):
                    out, err = self.ok(*query, *extra)
                    self.assertEqual(err, f'Database: {db}\n')
                    self.assertEqual(self.ok(*query, *extra, '--db', db), (out, ''))
        self.assertEqual(self.ok('report', '--output', self.root / 'r.json'), ('', f'Database: {db}\n'))
        page = self.root / 'page.html'
        out, err = self.ok('html', '--output', page)
        self.assertEqual(err, f'Database: {db}\n')
        self.assertEqual(self.ok('html', '--output', page, '--db', db), (out, ''))

    @unittest.skipIf(os.name != 'posix', 'needs a POSIX shell')
    def test_a_closed_stderr_leaves_stdout_alone(self):
        """Fault: without stderr, the line goes to stdout and breaks its JSON."""
        self.filled()
        code = 'import sys; from workflow_auditor.cli import main; raise SystemExit(main(["report", "--format", "json"]))'
        done = subprocess.run(['sh', '-c', 'exec "$0" -c "$1" 2>&-', sys.executable, code], stdout=subprocess.PIPE,
                              cwd=Path(__file__).resolve().parent.parent)
        self.assertEqual(done.returncode, 0)
        self.assertEqual(json.loads(done.stdout)['summary']['events'], 1)

    def test_queries_open_the_database_read_only(self):
        """Fault: a query of the default database can write in it."""
        self.filled()
        with mock.patch('workflow_auditor.cli.Store', side_effect=ValueError('stop')) as opened:
            self.refused('report')
        self.assertEqual(opened.call_args, mock.call(self.own / 'history.sqlite', readonly=True))

    def test_an_error_stays_alone_on_stderr(self):
        """Fault: the line that names the database breaks the JSON of an error."""
        self.filled()
        self.assertIn('--every is required', self.refused('series'))

    def test_without_the_database_nothing_is_created(self):
        """Fault: a query makes the folder, or does not say what to run."""
        for query in (*QUERIES, ('html', '--output', self.root / 'page.html')):
            with self.subTest(command=query[0]):
                message = self.refused(*query)
                self.assertIn(str(self.own / 'history.sqlite'), message)
                self.assertIn('run init-config, then ingest, first', message)
        self.assertFalse(self.own.exists())
        self.assertFalse((self.root / 'page.html').exists())
        self.ok('init-config')  # Told to run it again, the person would only read that it exists.
        self.assertIn('; run ingest first', self.refused('report'))

    def test_the_pointer_to_report_does_not_ask_for_db(self):
        """Fault: a partial `runs` tells the person to repeat an option that was not given."""
        self.ok('init-config')
        (self.home / '.claude/projects/one/s1.jsonl').write_text('not json\n')
        self.ok('ingest')
        for command in ('runs', 'context', 'categories'):
            out = self.ok(command, '--format', 'markdown')[0]
            self.assertIn('To see why, run report.', out)
            out = self.ok(command, '--format', 'markdown', '--since', '2026-10-01T00:00:00Z')[0]
            self.assertIn('run report with the same --since option.', out)

    def test_a_database_of_a_later_schema_says_to_upgrade(self):
        """Fault: a newer database reads as broken."""
        self.filled()
        db = self.own / 'history.sqlite'
        for version, words in (('4', 'A newer version of tokens-and-hours wrote this database'),
                               ('other', 'Unsupported database schema')):
            connection = sqlite3.connect(db)
            connection.execute("UPDATE metadata SET value=? WHERE key='schema_version'", (version,))
            connection.commit()
            connection.close()
            for argv in (('report',), ('ingest',)):
                self.assertIn(words, self.refused(*argv))


class ExplicitPathTests(FolderCase):
    def test_no_command_with_explicit_paths_touches_the_folder(self):
        """Fault: a command that was given its paths still looks for, reads or makes the folder."""
        config, db = self.root / 'sources.json', self.root / 'db.sqlite'
        with mock.patch.object(folder, 'folder', side_effect=AssertionError('the folder was asked for')):
            self.ok('init-config', '--output', config)
            self.ok('ingest', '--config', config, '--db', db)
            for query in QUERIES:
                self.ok(*query, '--db', db)
            self.ok('html', '--db', db, '--output', self.root / 'page.html')
        self.assertFalse(self.own.exists())


if __name__ == '__main__':
    unittest.main()
