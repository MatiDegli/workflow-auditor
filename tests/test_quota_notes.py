"""`note-quota`: readings typed or handed by Claude Code. Every number and name is invented."""
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest import mock
import fcntl
import json
import os
import resource
import subprocess
import sys
import tomllib

from test_folder import FolderCase
from workflow_auditor import quota_notes
from workflow_auditor.quota_notes import KEYS, noted

REPO = Path(__file__).resolve().parent.parent
NOW = int(quota_notes.time.time())
SECRET = 'not to be stored'


def iso(seconds):
    return quota_notes.time.strftime('%Y-%m-%dT%H:%M:%SZ', quota_notes.time.gmtime(seconds))


def payload(five=24, week=81.4, moved=0):
    """The shape of code.claude.com/docs/en/statusline on 2026-12-24, cut, with fields that must not be kept."""
    limits = {'five_hour': {'used_percentage': five, 'resets_at': NOW + 9000 + moved, 'token': SECRET},
              'seven_day': {'used_percentage': week, 'resets_at': NOW + 90000 + moved}, SECRET: {'used_percentage': 7}}
    return json.dumps({'session_id': SECRET, 'cwd': '/' + SECRET, 'transcript_path': SECRET, 'rate_limits': limits}).encode()


class NoteQuotaTests(FolderCase):
    def setUp(self):
        super().setUp()
        self.file = self.own / 'quota.jsonl'

    def status(self, data, *command):
        done = subprocess.run(command or [sys.executable, '-m', 'workflow_auditor', 'note-quota', '--status-line'],
                              input=data, capture_output=True, env={**os.environ, 'PYTHONPATH': str(REPO)}, timeout=60)
        self.assertEqual((done.returncode, done.stderr), (0, b''))
        return done.stdout.decode()

    def typed(self, call=None, **changed):
        options = {'provider': 'z.ai', 'used': '81', 'resets': iso(NOW + 90000), **changed}
        return (call or self.ok)('note-quota', *(f'--{name}={value}' for name, value in options.items()))

    def test_a_typed_reading(self):
        """Fault: a value is lost or changed between the command, the file and what `quota` reads."""
        self.typed(limit='Fable 5.2', window='1500')
        self.typed(used='1000')
        rows, damaged = noted()
        self.assertEqual([row[1:] for row in rows], [('z.ai', 'Fable 5.2', 1500, 81.0, NOW + 90000, None, 'typed'),
                                                     ('z.ai', None, 10080, 1000.0, NOW + 90000, None, 'typed')])
        self.assertTrue(damaged == 0 and all(0 <= row[0] - NOW < 600 for row in rows))
        self.typed(used='1000', provider='openai', resets=iso(NOW + 7 * 86400 + 500), limit='Codex')
        self.typed(used='1000', provider='openai', limit='other')
        self.typed(used='1000')
        self.assertEqual([row[1:3] for row in noted()[0][2:]], [('openai', 'codex'), ('openai', 'other'), ('z.ai', None)])

    def test_what_is_refused(self):
        """Fault: a guess at the zone, a finished window or an impossible value is recorded as a reading."""
        for option, values, words in (
                ('resets', ('2027-03-05T18:00', '2027-03-05', 'Sunday', ''), 'its zone, such as 2027-03-05T18:00+02:00'),
                ('resets', (iso(NOW - 60), '0001-01-01T00:00+14:00'), 'write the next reset'),
                ('resets', (iso(NOW + 7 * 86400 + 1200), '9999-12-31T23:59-14:00'), 'more than one window'),
                ('used', ('-1', '1000.1', 'nan', '81%', ''), 'from 0 to 1000'),
                ('limit', ('', 'x' * 41, 'a/b', ' a', 'a\n', 'ñ'), 'at most 40 letters'),
                ('provider', ('claude', ''), 'anthropic, openai, z.ai'), ('window', ('0', 'month', '-5'), 'minutes')):
            for value in values:
                with self.subTest(option=option, value=value):
                    self.assertIn(words, self.typed(self.refused, **{option: value}))
        self.assertIn('--status-line alone', self.refused('note-quota', '--status-line', '--provider', 'z.ai'))
        self.assertFalse(self.own.exists())
        self.assertEqual(noted(), ([], 0))

    def test_the_status_line_keeps_only_its_numbers(self):
        """Fault: a session, a path or a secret of the payload reaches the file, stdout or stderr."""
        previous = os.umask(0)
        self.addCleanup(os.umask, previous)
        self.assertEqual(self.status(payload()), '5h 24% · 7d 81%\n')
        rows = [json.loads(line) for line in self.file.read_text().splitlines()]
        self.assertEqual([tuple(row) for row in rows], [KEYS, KEYS])
        self.assertEqual([tuple(row.values())[1:] for row in rows],
                         [('anthropic', None, 300, 24, NOW + 9000, 'status_line'),
                          ('anthropic', None, 10080, 81.4, NOW + 90000, 'status_line')])
        self.assertEqual((self.file.stat().st_mode & 0o777, self.own.stat().st_mode & 0o777), (0o600, 0o700))
        self.status(payload(moved=500))
        self.assertEqual(len(noted()[0]), 2, 'a row without a change')
        self.status(payload(five=25))
        self.assertEqual([row[4] for row in noted()[0]], [24, 81.4, 25])

    def test_when_a_row_is_due(self):
        """Fault: a value held for days looks old, a late session looks like a fall, or rows without news fill the file."""
        last = (NOW, 'anthropic', None, 300, 60, NOW + 9000, 'status_line')
        self.assertTrue(quota_notes._due([], last))
        for wait, used, moved in ((0, 61, 0), (0, 61, -600), (0, 0, 601), (600, 60, 0), (600, 60.9, 0), (600, 60, 600), (600, 60, -600),
                                  (1200, 59.9, 0), (1200, 24, 0), (1200, 99, -601)):
            for at in {0, wait - 1, wait, -wait}:  # Minus: the clock went back.
                new = (NOW + at, *last[1:4], used, last[5] + moved, last[6])
                due = quota_notes._due([last, (*last[:2], 'Fable', *last[3:])], new)
                self.assertIs(due, abs(at) >= wait, (at, used, moved))

    def test_whatever_arrives(self):
        """Fault: an odd payload breaks the client's line, or is stored."""
        window = '{"rate_limits": {"five_hour": {"used_percentage": %s, "resets_at": %s}}}'
        odd = [window % pair for pair in (('"24"', NOW + 9000), ('true', NOW + 9000), ('NaN', NOW + 9000), (-1, NOW + 9000),
                                          (1000.5, NOW + 9000),
                                          (24, NOW - 5), (24, NOW + 300 * 60 + 1200), (24, NOW * 1000), (24, 'null'), ('9' * 5000, NOW + 9000))]
        for data in (b'', b'{}', b'null', b'[1]', b'\xff\xfe', b'{"rate_limits": [1]}', b'{"rate_limits": {"five_hour": 3}}',
                     payload()[:-9], b'[' * 900_000, payload() + b' ' * (1 << 20), *(text.encode() for text in odd)):
            with self.subTest(data=data[:90]):
                self.assertEqual(self.status(data), '\n')
        self.assertFalse(self.own.exists())
        self.assertEqual(self.status((window % (1000, NOW + 300 * 60 + 500)).encode()), '5h 1000%\n')
        self.file.unlink()
        self.own.rmdir()
        self.own.write_text('a file where the folder goes')
        self.assertEqual(self.status(payload()), '5h 24% · 7d 81%\n')

    def test_a_link_or_an_odd_file_is_refused(self):
        """Fault: a link gets another file cut or read, a pipe hangs the command, a device is read without end."""
        self.own.mkdir()
        other = self.root / 'notes.txt'
        other.write_text('mine\n' * 9)
        for make in (lambda path: path.symlink_to(other), lambda path: path.symlink_to('/dev/full'), os.mkfifo, os.mkdir):
            make(self.file)
            self.assertIn('is not a regular file', self.typed(self.refused))
            self.assertRaisesRegex(ValueError, 'is not a regular file', noted)
            self.assertEqual(self.status(payload()), '5h 24% · 7d 81%\n')
            (os.rmdir if self.file.is_dir() else os.unlink)(self.file)
        self.typed()
        before = self.file.read_bytes()
        self.file.with_name('quota.jsonl.new').symlink_to(other)
        with mock.patch.object(quota_notes, 'LARGEST', 100):
            self.assertIn('quota.jsonl.new is not a regular file', self.typed(self.refused))
        self.assertEqual((other.read_text(), self.file.read_bytes()), ('mine\n' * 9, before))
        with mock.patch.object(quota_notes.stat, 'S_ISREG', return_value=False):  # As a device would be.
            self.assertRaisesRegex(ValueError, 'is not a regular file', noted)

    def test_a_full_disk(self):
        """Fault: half a row is reported as kept, or the cut replaces the file by a part of it."""
        self.typed()
        self.typed()
        before = self.file.read_bytes()
        soft, hard = resource.getrlimit(resource.RLIMIT_FSIZE)
        for largest, room in ((200, 50), (1 << 20, len(before) + 50)):  # The cut file, then the row, do not fit.
            with mock.patch.object(quota_notes, 'LARGEST', largest):
                resource.setrlimit(resource.RLIMIT_FSIZE, (room, hard))
                try:
                    message = self.typed(self.refused)
                finally:
                    resource.setrlimit(resource.RLIMIT_FSIZE, (soft, hard))
            self.assertIn('is the disk full?', message)
            self.assertEqual(self.file.read_bytes()[:len(before)], before)
        self.typed()
        self.assertEqual((len(noted()[0]), noted()[1]), (3, 1))

    def test_the_cut(self):
        """Fault: a reader finds the file half cut, or the only typed reading of a limit goes with the old rows."""
        self.typed(used='70')
        self.typed(used='71')
        self.typed(limit='Fable')
        row = (NOW, 'anthropic', None, 300, 5, NOW + 9000, 'status_line')
        typed, line = self.file.read_bytes(), quota_notes._lines([row])
        for spaces in range(len(line)):  # Wherever the cut falls in a row.
            before = typed + line * 40 + b' ' * spaces + line
            self.file.write_bytes(before)
            with open(self.file, 'rb') as reader, mock.patch.object(quota_notes, 'LARGEST', len(before)):
                quota_notes._store([(NOW, 'openai', 'codex', 300, 9, NOW + 9000, 'typed')])
                self.assertEqual(reader.read(), before)
            rows, damaged = noted()
            self.assertEqual((damaged, [r[4] for r in rows if r[7] == 'typed']), (0, [71, 81, 9]))
            self.assertLess(self.file.stat().st_size, 3500)

    def test_the_wait_for_another_writer(self):
        """Fault: a lock held by another process keeps the status line from the screen, or a typed row gives up at once."""
        self.typed()
        with open(self.file) as holder:
            fcntl.flock(holder, fcntl.LOCK_EX)
            for how, seconds in (('status_line', 0.2), ('typed', 2)):
                clock = mock.Mock(now=0.0, monotonic=lambda: clock.now)
                clock.sleep = lambda pause: setattr(clock, 'now', clock.now + pause)
                with mock.patch.object(quota_notes, 'time', clock), self.assertRaises(TimeoutError):
                    quota_notes._store([(NOW, 'z.ai', None, 300, 5, NOW + 9000, how)])
                self.assertAlmostEqual(clock.now, seconds, delta=0.02)
            self.assertEqual(self.status(payload()), '5h 24% · 7d 81%\n')

    def test_an_interrupted_command(self):
        """Fault: Ctrl-C while it waits for stdin prints a traceback."""
        with mock.patch.object(quota_notes, 'status_line', side_effect=KeyboardInterrupt):
            self.assertEqual(self.cli('note-quota', '--status-line'), (130, '', ''))

    def test_ten_writers_and_a_bounded_file(self):
        """Fault: writers at once mix or lose rows, also while the file is cut; or it grows without end."""
        def write(number):
            for used in range(20):
                quota_notes._store([(NOW, 'z.ai', f'w{number}', 300, used, NOW + 9000, 'typed')])
        for largest in (1 << 20, 6000):
            with mock.patch.object(quota_notes, 'LARGEST', largest), mock.patch.dict(quota_notes.WAIT, typed=60), \
                    ThreadPoolExecutor(10) as pool:
                list(pool.map(write, range(10)))
            rows, damaged = noted()
            self.assertEqual((damaged, len({row[2:5] for row in rows})), (0, 200 if largest > 6000 else len(rows)))
            self.assertTrue(len(rows) > 15 and self.file.stat().st_size <= largest)
            self.file.unlink()
        alone, cut = quota_notes._alone, [self.file.with_name('cut')]

        def replaced(file):  # Another writer cuts the file between this one's opening and its lock.
            if cut:
                cut[0].touch()
                os.replace(cut.pop(), self.file)
            return alone(file)
        with mock.patch.object(quota_notes, '_alone', replaced):
            self.typed()
        self.assertEqual(len(noted()[0]), 1, 'the row went to the file that was replaced')

    def test_a_killed_writer(self):
        """Fault: half a row spoils the next one, or a dead writer's lock or cut file stops the others."""
        self.typed()
        self.file.with_name('quota.jsonl.new').write_text('half')
        code = 'import fcntl, sys, time; f = open(sys.argv[1], "a"); fcntl.flock(f, 2); f.write(\'{"at": 17\'); f.flush(); print(1, flush=True); time.sleep(60)'
        with subprocess.Popen([sys.executable, '-c', code, str(self.file)], stdout=subprocess.PIPE) as holder:
            holder.stdout.read(1)
            with mock.patch.dict(quota_notes.WAIT, typed=0):
                self.assertIn('in use by another process', self.typed(self.refused))
            holder.kill()
        self.status(payload())
        with open(self.file, 'a') as file:  # A field of another type, and a line that is no object.
            for odd in ((5, 1, 'typed'), (None, 1001, 'typed'), (None, '1', 'typed'), (None, 1, 'guess')):
                file.write(json.dumps(dict(zip(KEYS, (NOW, 'z.ai', odd[0], 300, odd[1], NOW, odd[2])))) + '\n')
            file.write('[]\n')
        rows, damaged = noted()
        self.assertEqual(([row[4] for row in rows], damaged), ([81, 24, 81.4], 6))

    def test_it_loads_nothing_of_the_reports(self):
        """Fault: every refresh of the status line pays for the import of the reports."""
        project = tomllib.loads((REPO / 'pyproject.toml').read_text())
        self.assertEqual(project['project']['scripts']['workflow-auditor'], 'workflow_auditor.__main__:main')
        code = ('import sys; sys.argv[1:] = ["note-quota", "--status-line"]; from workflow_auditor.__main__ import main; main();'
                'print(*sorted(m for m in sys.modules if m.startswith("workflow_auditor.") or m in ("argparse", "sqlite3")))')
        self.assertEqual(self.status(b'', sys.executable, '-c', code).split(),
                         ['workflow_auditor.' + name for name in ('__main__', 'folder', 'quota_notes', 'quota_readings')])

    def test_the_settings_of_the_help_work(self):
        """Fault: the text to paste is not JSON, or its command does not run in a plain shell."""
        done = subprocess.run([sys.executable, '-m', 'workflow_auditor', 'note-quota', '--help'], cwd=REPO, capture_output=True, text=True)
        alone, piped = (json.loads('{' + line + '}')['statusLine']['command']
                        for line in done.stdout.splitlines() if line.startswith('  "'))
        for path, text in ((self.root / 'workflow-auditor', f'exec "{sys.executable}" -m workflow_auditor "$@"'),
                           (self.home / '.claude/statusline.sh', 'printf mine:; wc -c')):
            path.write_text('#!/bin/sh\n' + text + '\n')
            path.chmod(0o755)
        with mock.patch.dict(os.environ, {'PATH': f"{self.root}:{os.environ['PATH']}"}):
            self.assertEqual(self.status(payload(), 'sh', '-c', alone), '5h 24% · 7d 81%\n')
            self.assertEqual(self.status(payload(five=30), 'sh', '-c', piped).split(), f'mine:{len(payload())}'.split())
        self.assertEqual([row[4] for row in noted()[0]], [24, 81.4, 30])
