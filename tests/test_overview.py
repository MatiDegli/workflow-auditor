"""The command without arguments, its progress and Ctrl-C. Every test has a HOME of its own."""
from contextlib import closing
from datetime import datetime, timedelta, timezone
from unittest import mock
import io
import json
import os
import shlex
import shutil
import sqlite3
import subprocess
import sys
import unittest

from test_folder import FolderCase, ROOT_USER
from workflow_auditor import overview, progress
from workflow_auditor.adapters import zstd_module
from workflow_auditor.store import Store

WEEK = tuple(datetime(2026, 10, day, tzinfo=timezone.utc).timestamp() for day in (19, 26))
REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


class Terminal(io.StringIO):
    def isatty(self):
        return True


class OverviewCase(FolderCase):
    def setUp(self):
        super().setUp()
        window = mock.patch('workflow_auditor.cli.week', return_value=WEEK)
        window.start()
        self.addCleanup(window.stop)
        self.skipping(False)

    def skipping(self, on):
        """Whether files just written count as settled, so that the next ingest may skip them."""
        settled = mock.patch('workflow_auditor.adapters.SETTLED_NS', -10**18 if on else 10**18)
        settled.start()
        self.addCleanup(settled.stop)

    def codex(self, name='rollout-a.jsonl', data=None):
        total = {'input_tokens': 100, 'cached_input_tokens': 0, 'cache_write_input_tokens': 0,
                 'output_tokens': 10, 'reasoning_output_tokens': 0}
        rows = [{'type': 'session_meta', 'timestamp': '2026-10-20T12:00:00Z', 'payload': {'id': name}},
                {'type': 'event_msg', 'timestamp': '2026-10-20T12:01:00Z',
                 'payload': {'type': 'token_count', 'info': {'total_token_usage': total}}}]
        path = self.home / '.codex/sessions' / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data if data is not None else ''.join(json.dumps(r) + '\n' for r in rows).encode())

    def registered(self):
        return [s['name'] for s in json.loads((self.own / 'sources.json').read_text())['sources']]

    def events(self):
        return json.loads(self.ok('report')[0])['summary']['events']

    def process(self, redirect=''):
        return subprocess.Popen(['sh', '-c', f'exec "$0" audit.py {redirect}', sys.executable], cwd=REPO,
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE)


class BareCommandTests(OverviewCase):
    def test_a_first_run_makes_imports_and_reports_and_a_second_prints_the_same(self):
        """Fault: the page depends on the run, or the sources are written again."""
        self.codex()
        out, err = self.ok()
        self.assertIn('which reads ~/.claude/projects and ~/.codex/sessions', err)
        self.assertEqual(len(err.splitlines()), 1)
        text = self.ok('report', '--format', 'text', '--since', '2026-10-19T00:00:00Z',
                       '--until', '2026-10-26T00:00:00Z', '--db', self.own / 'history.sqlite')[0]
        head = text.removesuffix('--format json\n')
        self.assertTrue(out.startswith(head), out)
        exact, rest = out[len(head):].split('\n', 1)
        self.assertEqual(rest.split('\n')[1], f'Data: {self.own}')
        # Fault: the footer names a command that does not run, or gives other figures.
        asked = shlex.split(exact[exact.index(' report ') + 1:])
        self.assertEqual(json.loads(self.ok(*asked)[0])['summary'],
                         json.loads(self.ok('report', '--since', '2026-10-19T00:00:00Z',
                                            '--until', '2026-10-26T00:00:00Z')[0])['summary'])
        self.assertIn(' html --output tokens-and-hours.html\n', out)
        self.assertNotIn('No events', out)
        sources = (self.own / 'sources.json').read_bytes()
        self.assertEqual(self.ok(), (out, ''))
        self.assertEqual((self.own / 'sources.json').read_bytes(), sources)
        self.assertEqual(self.events(), 2)

    def test_without_a_log_nothing_is_created(self):
        """Fault: a folder or an empty report for a person the tool found nothing of."""
        (self.home / '.claude/projects/one/s1.jsonl').unlink()
        code, out, err = self.cli()
        self.assertEqual((code, out), (1, ''))
        for words in ('~/.claude/projects or ~/.codex/sessions', 'init-config', str(self.own / 'sources.json')):
            self.assertIn(words, err)
        self.assertFalse(self.own.exists())

    def test_an_empty_folder_is_left_out_until_it_has_logs(self):
        """Fault: partial for a client the person does not use, or silent about one installed later."""
        (self.home / '.codex/sessions').mkdir(parents=True)
        out, err = self.ok()
        self.assertEqual(self.registered(), ['claude'])
        self.assertNotIn('partial', out)
        sources = (self.own / 'sources.json').read_bytes()
        self.codex()
        out, err = self.ok()
        self.assertEqual(len(err.splitlines()), 1)
        self.assertIn('does not read ~/.codex/sessions', err)
        self.assertEqual((self.own / 'sources.json').read_bytes(), sources)
        config = json.loads(sources)
        config['sources'].append(json.loads(err[err.index('{'):]))  # what the line says to add
        (self.own / 'sources.json').write_text(json.dumps(config))
        self.assertEqual(self.ok()[1], '')
        self.assertEqual(self.events(), 2)

    def test_the_suggested_name_is_free_and_a_parent_folder_covers(self):
        """Fault: the suggested source makes ingest fail, or a folder already read is asked for."""
        usual = [('claude', '~/.claude/projects', '~/.claude/projects')]
        other = [{'name': 'claude', 'kind': 'claude', 'roots': [str(self.root)]}]
        self.assertEqual(overview.not_registered(other, usual), [])  # a parent folder
        other[0]['roots'] = [str(self.root / 'elsewhere')]
        self.assertEqual(overview.not_registered(other, usual)[0]['name'], 'claude-2')

    def test_logs_outside_the_week_name_a_wider_command(self):
        """Fault: an empty table with no way on."""
        with mock.patch('workflow_auditor.cli.week', return_value=(0.0, 86400.0)):
            self.assertRegex(self.ok()[0], r'No events in these 7 days\. For all the history: .+ report\n')

    def test_the_week_is_seven_utc_days_ending_today(self):
        """Fault: today's work is left out, or the window moves within a day."""
        day = lambda d, h=0: datetime(2026, 10, d, h, tzinfo=timezone.utc)
        for hour in (0, 23):
            self.assertEqual(overview.week(day(20, hour)), (day(14).timestamp(), day(21).timestamp()))

    def test_the_weekly_limits_end_the_page(self):
        """Fault: a limit is hidden or said in other words than `quota` or docs/, one of hours is shown, the way to
        record Claude's is said without its use or beside its reading, or a page without limits changed."""
        at = datetime(2026, 10, 20, 12, tzinfo=timezone.utc).timestamp()
        self.enterContext(mock.patch('time.time', return_value=at + 3600))
        self.enterContext(mock.patch('workflow_auditor.quota.started_as', return_value='tokens-and-hours'))
        hint = 'Claude Code does not log its percentage; `tokens-and-hours note-quota --help` shows how to record it'
        self.assertTrue(self.ok()[0].endswith(' report --group-by repo,model\n\n' + hint + '\n'))
        limits = {'limit_id': 'codex', 'primary': {'used_percent': 3, 'window_minutes': 300, 'resets_at': at + 7200},
                  'secondary': {'used_percent': 57, 'window_minutes': 10080, 'resets_at': at + 94 * 3600}}
        self.codex(data=json.dumps({'type': 'event_msg', 'timestamp': '2026-10-20T12:00:00Z', 'payload': {
            'type': 'token_count', 'info': None, 'rate_limits': limits}}).encode() + b'\n')
        shutil.rmtree(self.own)
        lines = self.ok()[0].split('\n\n')[-1]
        first, second = lines.splitlines()
        self.assertEqual((first, second), ('Codex, weekly limit      57% used, 44% of the week gone: 13 points above an even pace', hint))
        with open(os.path.join(REPO, 'docs/commands.md'), encoding='utf-8') as docs:
            self.assertIn('\n\n' + lines + '```', docs.read())
        self.assertIn(first + '\n', self.ok('quota')[0])
        self.ok('note-quota', '--provider', 'anthropic', '--used', '50', '--resets', '2026-10-24T00:00:00Z')
        self.assertRegex(self.ok()[0], r'\n\nClaude Code, weekly limit  50% .*\nCodex, weekly limit      57% .*\n\Z')
        (self.own / 'quota.jsonl').unlink()
        (self.home / '.claude/projects/one/s1.jsonl').unlink()
        shutil.rmtree(self.own)
        self.assertTrue(self.ok()[0].endswith('\n\n' + first + '\n'))  # No use of Claude.
        self.codex()  # No reading.
        self.assertTrue(self.ok()[0].endswith(' report --group-by repo,model\n'))

    def test_limits_that_cannot_be_read_never_stop_the_page(self):
        """Fault: a damaged file or table of the limits fails the command, or is said on the page or not at all."""
        self.ok()
        notes = self.own / 'quota.jsonl'
        notes.write_text('[' * 10**5 + '\n')
        out, err = self.ok()
        self.assertEqual(err, 'Skipped 1 damaged row of quota.jsonl, which note-quota writes\n')
        self.assertNotIn('note-quota', out)  # The damaged row may be the reading of Claude.
        notes.unlink()
        notes.symlink_to(self.root / 'elsewhere')
        self.assertRegex(self.ok()[1], r'\ACannot read what note-quota recorded: .* is not a regular file.*\n\Z')
        read, write = os.pipe()
        os.close(read)
        full = '/dev/full' if os.path.exists('/dev/full') else os.devnull  # macOS has no full device.
        with open(write, 'wb') as cut, open(full, 'wb') as full:
            for stderr in (cut, full):
                run = subprocess.run([sys.executable, 'audit.py'], cwd=REPO, stdout=subprocess.PIPE, stderr=stderr, timeout=60)
                self.assertEqual((run.returncode, run.stdout.count(b'\nVisual page: ')), (0, 1))
        notes.unlink()
        self.ok('note-quota', '--provider', 'anthropic', '--used', '50', '--resets', f'{datetime.now(timezone.utc) + timedelta(days=2):%Y-%m-%dT%H:%MZ}')
        closed = self.process('quota >&-')
        self.assertEqual((closed.communicate(timeout=60)[1].count(b'Traceback'), closed.returncode), (0, 0))
        with closing(sqlite3.connect(self.own / 'history.sqlite')) as db:
            db.execute('DROP TABLE quota')
        with mock.patch('workflow_auditor.cli.import_logs', side_effect=OSError('invented')):
            self.assertIn("\nCodex's limits are not shown: This database holds no readings", self.ok()[1])

    def test_a_compressed_rollout(self):
        """Fault: without zstd it vanishes from a report that says ready."""
        zstd = zstd_module()
        self.codex()
        plain = (self.home / '.codex/sessions/rollout-a.jsonl').read_bytes()
        (self.home / '.codex/sessions/rollout-a.jsonl').unlink()
        self.codex('rollout-a.jsonl.zst', zstd.compress(plain) if zstd else b'packed')
        out = self.ok()[0]
        self.assertEqual(self.registered(), ['claude', 'codex'])
        self.assertEqual('partial' in out, zstd is None)
        self.assertEqual('no zstd' in out, zstd is None)

    @unittest.skipIf(ROOT_USER, 'file modes do not bind root')
    def test_what_cannot_be_read_or_written(self):
        """Fault: a traceback, or a missing folder reads as ready."""
        sessions = self.home / '.codex/sessions'
        sessions.mkdir(parents=True)
        self.addCleanup(sessions.chmod, 0o700)
        self.addCleanup(self.home.chmod, 0o700)
        sessions.chmod(0)
        self.home.chmod(0o500)
        code, out, err = self.cli()
        self.assertEqual((code, out), (2, ''))
        self.assertIn('Cannot make the folder', json.loads(err.splitlines()[-1])['message'])
        self.home.chmod(0o700)
        out = self.ok()[0]
        self.assertIn('partial', out)
        self.own.chmod(0o500)
        self.addCleanup(self.own.chmod, 0o700)
        out, err = self.ok()  # the database cannot be written: what it holds is still shown
        self.assertIn('readonly database', err)
        self.assertIn('This ingest failed', err)
        # Fault: the page of a failed ingest reads like any other.
        self.assertRegex(' '.join(out.split()), r"Status partial.* This run's ingest failed: these figures may be incomplete or from an "
                         r"earlier one\. Not read, in whole or in part, so some use may be missing here: ~/\.codex/sessions\.")
        # Fault: a report is promised and none comes.
        with mock.patch('workflow_auditor.cli.Store', side_effect=ValueError('no database')):
            code, out, err = self.cli()
        self.assertEqual((code, out), (2, ''))
        self.assertNotIn('the report shows', err)

    @unittest.skipIf(ROOT_USER or os.name != 'posix', 'needs file modes and links')
    def test_a_folder_that_cannot_be_read_is_named_on_every_run(self):
        """Fault: logs behind a permission or a dead link are dropped without a word."""
        codex, inner = self.home / '.codex', self.home / '.codex/sessions/2026'

        def named(expected=0):
            code, out, err = self.cli()
            self.assertEqual(code, expected, err)
            self.assertEqual('so some use may be missing here: ~/.codex/sessions.' in ' '.join(out.split()), 'Not read' in err and not expected)
            return [line for line in err.splitlines() if line.startswith('Not read, no permission or not reachable:')]

        inner.mkdir(parents=True)
        for closed in (codex, inner):
            closed.chmod(0)
            try:
                for run in ('first', 'later'):
                    with self.subTest(closed=closed.name, run=run):
                        self.assertEqual(named(), ['Not read, no permission or not reachable: ~/.codex/sessions.'])
            finally:
                closed.chmod(0o700)
            shutil.rmtree(self.own)
        shutil.rmtree(codex)
        self.assertEqual(named(), [])  # not there at all
        codex.symlink_to(self.root / 'not-mounted')
        self.assertIn('~/.codex/sessions', named()[0])
        codex.unlink()
        shutil.rmtree(self.own)
        claude = self.home / '.claude'
        claude.chmod(0)
        self.addCleanup(claude.chmod, 0o700)
        self.assertIn('~/.claude/projects', named(expected=1)[0])  # nothing else to read

    @unittest.skipIf(os.name != 'posix', 'needs a POSIX shell')
    def test_a_folder_name_the_locale_cannot_hold(self):
        """Fault: the page ends in UnicodeEncodeError."""
        with mock.patch.dict(os.environ, {'TOKENS_AND_HOURS_HOME': str(self.root / 'caf\u00e9'),
                                          'PYTHONIOENCODING': 'ascii'}):
            run = self.process()
            out, err = run.communicate()
        self.assertEqual(run.returncode, 0, err)
        self.assertIn(b'caf\\xe9', out)
        self.assertFalse(self.own.exists())  # TOKENS_AND_HOURS_HOME is followed

    def test_the_suggested_commands_start_the_program_as_it_was_started(self):
        """Fault: a printed command does not run: wrong program, unquoted space, or a name not on PATH."""
        script = self.root / 'a b' / 'tokens-and-hours'
        script.parent.mkdir()
        script.touch()
        earlier = script.with_name('workflow-auditor')
        earlier.touch()
        for argv0, on_path, expected in (
                ('/x/workflow_auditor/__main__.py', None, 'py -m workflow_auditor'),
                ('a b/audit.py', None, "py 'a b/audit.py'"),
                (str(script), str(script), 'tokens-and-hours'),
                (str(earlier), str(earlier), 'workflow-auditor'),
                (str(script), None, shlex.quote(str(script)))):
            with self.subTest(argv0=argv0, on_path=on_path), mock.patch('sys.argv', [argv0]), \
                    mock.patch('sys.orig_argv', ['py']), mock.patch('shutil.which', return_value=on_path):
                self.assertEqual(overview.started_as(), expected)

    def test_only_a_source_of_the_kind_covers_a_folder_and_a_link_is_followed(self):
        """Fault: another client's source hides the logs, or a folder read through a link is asked for."""
        usual = [('claude', '~/.claude/projects', '~/.claude/projects')]
        other = [{'name': 'n', 'kind': 'normalized', 'roots': [str(self.home)]}]
        self.assertEqual(len(overview.not_registered(other, usual)), 1)
        link = self.root / 'link'
        link.symlink_to(self.home / '.claude/projects')
        self.assertEqual(overview.not_registered([{'name': 'c', 'kind': 'claude', 'roots': [str(link)]}], usual), [])
        real = [{'name': 'c', 'kind': 'claude', 'roots': [str(self.home / '.claude/projects')]}]
        self.assertEqual(overview.not_registered(real, [('claude', str(link), str(link))]), [])

    def test_bad_sources_are_an_error_like_ingest_s(self):
        """Fault: an old report passes for the answer to a configuration that was never read."""
        self.ok()
        (self.own / 'sources.json').write_text('{}')
        self.assertIn('nonempty sources list', self.refused())

    def test_an_unknown_command_or_option_stays_a_usage_error(self):
        """Fault: a typing error imports the logs."""
        for argv in (['reprot'], ['--since', '2026-10-20T00:00:00Z']):
            with self.assertRaises(SystemExit) as stop:
                self.cli(*argv)
            self.assertEqual(stop.exception.code, 2)
        self.assertFalse(self.own.exists())

    @unittest.skipIf(os.name != 'posix', 'needs a POSIX shell')
    def test_a_reader_that_leaves_and_a_closed_stderr(self):
        """Fault: a traceback when piped to head, or notes mixed into the page."""
        early = self.process()
        early.stdout.close()
        self.assertNotIn(b'Error', early.stderr.read())
        early.stderr.close()
        self.assertEqual(early.wait(), 0)
        (self.own / 'sources.json').unlink()
        closed = self.process('2>&-')
        out = closed.communicate()[0]
        self.assertEqual(closed.returncode, 0)
        self.assertTrue(out.startswith(b'Tokens and hours'), out)

    @unittest.skipIf(os.name != 'posix', 'needs a POSIX shell')
    def test_two_runs_at_once(self):
        """Fault: one of two first runs reads half a configuration or database, or loses files."""
        for n in range(40):
            self.codex(f'rollout-{n}.jsonl')
        runs = [self.process(), self.process()]
        for run in runs:
            out, err = run.communicate()
            self.assertEqual(run.returncode, 0, err)
            self.assertIn(b'Tokens and hours', out)
            self.assertNotIn(b'partial', out)
        self.assertEqual(self.events(), 41)


class InterruptAndProgressTests(OverviewCase):
    def stop_at_second_file(self):
        stored = Store.replace_source
        calls = []

        def replace(*args, **kwargs):
            calls.append(args)
            if len(calls) == 2:
                raise KeyboardInterrupt
            stored(*args, **kwargs)
        return mock.patch.object(Store, 'replace_source', replace)

    def test_ctrl_c_keeps_what_was_stored_and_the_report_stays_partial_until_a_run_ends(self):
        """Fault: a traceback, a broken database, or a half import that reads as ready."""
        self.codex()
        self.ok('init-config')
        for argv in ((), ('ingest',)):
            with self.subTest(argv=argv), self.stop_at_second_file():
                code, out, err = self.cli(*argv)
                self.assertEqual((code, out, len(err.splitlines())), (130, '', 1), err)
                self.assertIn('Interrupted', err)
            report = json.loads(self.ok('report')[0])
            self.assertEqual((report['status'], report['summary']['events'] > 0), ('partial', True))
            self.assertNotIn('partial', self.ok()[0])

    def test_progress_is_for_a_terminal_and_names_nothing(self):
        """Fault: a scheduled run's output changes, a name is shown, or the line is left behind."""
        self.codex()
        self.ok('init-config')
        quiet = self.ok('ingest')
        screen = Terminal()
        with mock.patch('sys.stderr', screen), mock.patch('time.monotonic', side_effect=range(100)):
            out = io.StringIO()
            with mock.patch('sys.stdout', out):
                from workflow_auditor.cli import main
                self.assertEqual(main(['ingest']), 0)
        self.assertEqual((out.getvalue(), quiet[1]), (quiet[0], ''))
        lines = screen.getvalue().split('\r')
        self.assertEqual(lines[1], 'Reading logs: 0 of 2 files, 0% of bytes')
        self.assertIn(': 1 of 2 files', lines[2])
        self.assertEqual((lines[-2].strip(), lines[-1]), ('', ''))
        for name in ('rollout', 's1', str(self.home)):
            self.assertNotIn(name, screen.getvalue())

    def test_a_run_that_reads_nothing_says_what_a_first_one_does(self):
        """Fault: "0 files read" passes for a failure or an empty history, or the progress stops short."""
        self.codex()
        self.skipping(True)
        page, pages = self.ok()[0], []
        self.ok('ingest', '--full')
        for argv, counts in ((('ingest', '--full'), (2, None)), (('ingest',), (0, 2))):
            receipt = json.loads(self.ok(*argv)[0])
            self.assertEqual((receipt['imported_files'], receipt.get('unchanged_files')), counts)
            self.ok('html', '--output', self.root / 'page.html')
            pages.append((self.root / 'page.html').read_bytes())
            (self.root / 'page.html').unlink()
        self.assertEqual((self.ok(), pages[0]), ((page, ''), pages[1]))
        screen = Terminal()
        with mock.patch('sys.stderr', screen), mock.patch('sys.stdout', io.StringIO()):
            from workflow_auditor.cli import main
            self.assertEqual(main(['ingest']), 0)
        self.assertEqual(screen.getvalue().split('\r')[-3], 'Reading logs: 2 of 2 files, 100% of bytes')

    def test_the_byte_share_is_of_the_files_done(self):
        """Fault: the share counts files, or the current file as done."""
        paths = [self.root / 'logs' / name for name in ('a.jsonl', 'b.jsonl')]
        paths[0].parent.mkdir()
        for path, size in zip(paths, (30, 70)):
            path.write_bytes(b'x' * size)
        source = {'name': 'n', 'kind': 'claude', 'roots': [str(paths[0].parent)]}
        screen = Terminal()
        with mock.patch('time.monotonic', side_effect=range(10)):
            list(progress.Progress([source], screen)(source, paths))
        self.assertEqual(screen.getvalue().split('\r')[1:], ['Reading logs: 0 of 2 files, 0% of bytes',
                                                             'Reading logs: 1 of 2 files, 30% of bytes',
                                                             'Reading logs: 2 of 2 files, 100% of bytes'])

    def test_the_line_fits_the_terminal_as_it_is_now_and_a_dumb_one_gets_none(self):
        """Fault: a narrow terminal fills with one line per draw, or a dumb one with control characters."""
        screen = Terminal()
        screen.fileno = lambda: 0
        shown = progress.Progress([], screen)
        sizes = [os.terminal_size((columns, 24)) for columns in (200, 20, 20, 20)]
        with mock.patch('os.get_terminal_size', side_effect=sizes), \
                mock.patch('time.monotonic', side_effect=range(10)):
            list(shown({'name': 'a'}, [1, 2]))
            shown.erase()
        self.assertEqual(screen.getvalue().split('\r')[2:], ['Reading logs: 1 of ', 'Reading logs: 2 of ', ' ' * 19, ''])
        with mock.patch('sys.stderr', Terminal()), mock.patch.dict(os.environ, {'TERM': 'dumb'}):
            with progress.on_terminal([]) as none:
                self.assertIsNone(none)

    def test_ctrl_c_is_caught_only_where_it_is_promised(self):
        """Fault: a query that is interrupted says that imported files are kept."""
        self.filled()
        with mock.patch('workflow_auditor.cli.report', side_effect=KeyboardInterrupt), \
                self.assertRaises(KeyboardInterrupt):
            self.cli('report')

    def test_progress_passes_every_path_in_order_and_at_most_ten_times_a_second(self):
        """Fault: the ingest's files change, or drawing costs time."""
        screen, shown = Terminal(), progress.Progress([], Terminal())
        shown.stream = screen
        with mock.patch('time.monotonic', return_value=5.0):
            self.assertEqual(list(shown({'name': 'a'}, [3, 1, 2])), [3, 1, 2])
        self.assertEqual(screen.getvalue(), '\rReading logs: 0 of 0 files, 0% of bytes'
                                            '\rReading logs: 3 of 3 files, 0% of bytes')
        self.assertEqual(shown.done, 3)  # files that appeared after the count are counted all the same


if __name__ == '__main__':
    unittest.main()
