"""`note-quota`: readings typed or handed by Claude Code. Every number and name is invented."""
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest import mock
import fcntl
import json
import os
import random
import resource
import subprocess
import sys
import tomllib

from test_folder import FolderCase
from workflow_auditor import quota, quota_notes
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

    def test_what_a_cut_keeps_of_a_week(self):
        """Fault: a fall after a rise of the same day vanishes, an idle session's old value becomes a fall or the
        first reading of its value, the time when a week was used up moves, the row that shows
        an old value as a jump goes, a slow rise becomes a jump, a later cut keeps fewer rows, or a 5-hour or typed
        row stays."""
        day, reset = NOW // 86400 * 86400, NOW + 5 * 86400

        def row(hours, used, moved=0, minutes=10080, how='status_line'):
            return day + hours * 3600, 'anthropic', None, minutes, used, reset + moved, how
        for name, rows, kept in (
                ('a day', [row(1, 30), row(2, 31), row(3, 31), row(4, 30), row(25, 30), row(26, 33)], [0, 1, 4, 5]),
                ('a value repeated after another window began', [row(11, 80), row(13, 80), row(14, 80)], [0, 1, 2]),
                ('a value held until a fall', [row(1, 80), row(2, 80), row(3, 80), row(4, 9)], [0, 1, 2, 3]),
                ('used up, and more on the same day', [row(1, 99), row(2, 100), row(3, 101), row(4, 104)], [0, 1, 2, 3]),
                ('a clock that went back', [row(5, 60), row(1, 10), row(50, 62)], [0, 1, 2]),
                ('a fall that the last rows of the days hide', [row(1, 30), row(30, 60), row(31, 20), row(32, 35)], [0, 1, 2, 3]),
                ('a fall, and most of it used again after a day', [row(23, 89), row(25, 3), row(47, 50), row(70, 88)], [0, 1, 2, 3]),
                ('an idle session last in the day', [row(1, 55), row(22, 60), row(23, 40), row(26, 60), row(48, 75)], [0, 1, 2, 3, 4]),
                ('an old value after a fall', [row(1, 60), row(2, 5), row(3, 6), row(4, 60)], [0, 2, 3]),
                ('a slow rise after a fall', [row(1, 60), row(2, 5), row(3, 20), row(4, 39), row(5, 40)], [0, 1, 3, 4]),
                ('rows that tell nothing', [row(1, 10), row(2, 11), row(3, 11), row(4, 12), row(5, 13)], [3, 4]),
                ('two resets', [row(1, 80, 500), row(2, 90, 7200), row(3, 81), row(4, 91, 7200)], [0, 1, 2, 3]),
                ('not of the status line, or of 5 hours', [row(1, 5, minutes=300), row(2, 9, how='typed')], [])):
            with self.subTest(name):
                expected = {rows[number] for number in kept}
                self.assertEqual(quota_notes._telling(rows), expected)
                self.assertEqual(quota_notes._telling([row for row in rows if row in expected]), expected, 'at the next cut')
        self.assertEqual((quota_notes.FALL, quota_notes.DAY), (quota.FALL, quota.DAY))

    def test_a_year_of_cuts(self):
        """Fault: a closed week, a day, a fall or the time of 100% goes at some cut, an earlier cut's rows go at the next one, or the
        file grows without end."""
        rng, week, first = random.Random(5), 7 * 86400, NOW // 86400 * 86400 - 60 * 7 * 86400
        weeks, cuts, buffer = {}, 0, b''

        def told(rows):
            high, fell, points = quota._used(rows)
            return high, fell, next((at for at, value in points if value >= 100), None)
        self.typed(limit='Fable')
        with mock.patch.object(quota_notes, 'LARGEST', 1 << 18):
            for start in range(first, first + 52 * week, week):
                used, falls = 0.0, rng.sample(range(24, 168), rng.choice((0, 0, 1, 2)))
                for hour in range(168):
                    used = 0.0 if hour in falls else min(104.0, used + rng.choice((0, 0, 0.5, 3)))
                    shown = max(0.0, used - 9) if rng.random() < 0.05 else used  # An idle session's old value.
                    rows = [(start + hour * 3600 + 60, 'anthropic', None, minutes, shown, end, 'status_line')
                            for minutes, end in ((300, start + hour * 3600 + 9000), (10080, start + week))]
                    weeks.setdefault(start + week, []).append(rows[1])
                    buffer += quota_notes._lines(rows)
                    if self.file.stat().st_size + len(buffer) > (1 << 18) - 500:  # Only the row that cuts goes one by one.
                        with open(self.file, 'ab') as file:
                            file.write(buffer)
                        before, buffer = self.file.stat().st_size, b''
                        while self.file.stat().st_size >= before:
                            quota_notes._store([(rows[0][0], 'z.ai', None, 300, 5, rows[0][5], 'typed')])
                        cuts += 1
                        self.assertLess(self.file.stat().st_size, (1 << 17) + 130_000)
            with open(self.file, 'ab') as file:
                file.write(buffer)
            rows, damaged = noted()
            self.assertTrue(damaged == 0 and cuts > 15, cuts)
            self.assertIn('Fable', {row[2] for row in rows})
            for end, all_rows in weeks.items():
                left = [row for row in rows if row[3] == 10080 and row[5] == end]
                self.assertEqual(told(left), told([(*row[:6], None, row[6]) for row in all_rows]))
                self.assertEqual({row[0] // 86400 for row in left}, {row[0] // 86400 for row in all_rows})
            with mock.patch.object(quota_notes, 'PAST', 50), mock.patch.object(quota_notes, 'LARGEST', self.file.stat().st_size):
                self.typed()
            days = sorted({row[0] // 86400 for row in noted()[0] if row[3] == 10080 and row[7] == 'status_line'})
            self.assertEqual(days, list(range(days[0], days[-1] + 1)), 'not the oldest went')
            self.assertGreater(days[0], first // 86400 + 100)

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
        self.assertEqual(project['project']['scripts'], dict.fromkeys(('tokens-and-hours', 'workflow-auditor'), 'workflow_auditor.__main__:main'))
        code = ('import sys; sys.argv[1:] = ["note-quota", "--status-line"]; from workflow_auditor.__main__ import main; main();'
                'print(*sorted(m for m in sys.modules if m.startswith("workflow_auditor.") or m in ("argparse", "sqlite3")))')
        self.assertEqual(self.status(b'', sys.executable, '-c', code).split(),
                         ['workflow_auditor.' + name for name in ('__main__', 'folder', 'quota_notes', 'quota_readings')])

    def test_the_settings_of_the_help_work(self):
        """Fault: the text to paste is not JSON, or its command does not run in a plain shell."""
        done = subprocess.run([sys.executable, '-m', 'workflow_auditor', 'note-quota', '--help'], cwd=REPO, capture_output=True, text=True)
        alone, piped = (json.loads('{' + line + '}')['statusLine']['command']
                        for line in done.stdout.splitlines() if line.startswith('  "'))
        for path, text in ((self.root / 'tokens-and-hours', f'exec "{sys.executable}" -m workflow_auditor "$@"'),
                           (self.home / '.claude/statusline.sh', "printf mine:; wc -c | tr -d ' '")):
            path.write_text('#!/bin/sh\n' + text + '\n')
            path.chmod(0o755)
        with mock.patch.dict(os.environ, {'PATH': f"{self.root}:{os.environ['PATH']}"}):
            self.assertEqual(self.status(payload(), 'sh', '-c', alone), '5h 24% · 7d 81%\n')
            self.assertEqual(self.status(payload(five=30), 'sh', '-c', piped).split(), f'mine:{len(payload())}'.split())
        self.assertEqual([row[4] for row in noted()[0]], [24, 81.4, 30])
