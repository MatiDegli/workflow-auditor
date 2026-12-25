"""The dated price book that init-config registers: what it keeps, what it cites and what it must equal."""
from decimal import Decimal
from contextlib import closing, redirect_stderr, redirect_stdout
from pathlib import Path
import io
import itertools
import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import tracemalloc
import unittest
from unittest import mock

from workflow_auditor import cli
from workflow_auditor.cli import initial_config, main, price_book_in_force, resolve_price_book
from workflow_auditor.model import Event, Tokens, timestamp
from workflow_auditor.query import value

REPO = Path(__file__).resolve().parent.parent
BOOK = price_book_in_force()
PRICES = REPO / 'workflow_auditor' / 'prices'
PREVIOUS = PRICES / 'prices-20261220.json'
RATES = ('input', 'output', 'write_5m', 'write_1h', 'read')
UNITS = {'claude-': 'USD_list', 'gpt-': 'OpenAI_credits_list_estimate'}
SOURCES = {'claude-': ('https://platform.claude.com/',),
           'gpt-': ('https://help.openai.com/', 'https://learn.chatgpt.com/')}
# Claude list prices as an external price ledger listed them on 2026-12-20. Optional: set
# CLAUDE_LEDGER_PRICES to that JSON file, whose `models` maps each Claude model to its list of tiers,
# to compare with it directly.
LEDGER_ROWS = {
    'claude-opus-5-5': [{'input': 4, 'output': 20, 'write_5m': 5, 'write_1h': 8, 'read': 0.2}],
    'claude-sonnet-5-5': [{'input': 2, 'output': 10, 'write_5m': 2.5, 'write_1h': 4, 'read': 0.1}],
    'claude-haiku-5-5': [
        {'max_context': 100000, 'input': 0.1, 'output': 0.5, 'write_5m': 0.125, 'write_1h': 0.2, 'read': 0.01},
        {'min_context': 100001, 'input': 0.5, 'output': 2.5, 'write_5m': 0.625, 'write_1h': 1, 'read': 0.05}],
    'claude-haiku-4-5-20251001': [{'input': 1, 'output': 5, 'write_5m': 1.25, 'write_1h': 2, 'read': 0.1}],
    'claude-fable-5-2': [{'input': 8, 'output': 40, 'write_5m': 10, 'write_1h': 16, 'read': 0.2}],
}
# Models the price page listed on 2026-12-23 and that ledger did not list yet. Empty this once it does.
AHEAD_OF_LEDGER = {
    'claude-opus-5-6': [{'input': 4, 'output': 20, 'write_5m': 5, 'write_1h': 8, 'read': 0.2}],
    'claude-sonnet-5-6': [{'input': 2, 'output': 10, 'write_5m': 2.5, 'write_1h': 4, 'read': 0.1}],
}
# Codex credits per 1M tokens at Standard speed, as its rate card read on 2026-12-20: input, cached input,
# output. The card charges nothing extra for cache writes, so both write rates equal the input rate.
CODEX_ROWS = {
    'gpt-6.1-sol': (50, 2.5, 250),
    'gpt-6.2-sol': (50, 2.5, 250),
    'gpt-6.2-astra': (200, 10, 1000),
    'gpt-6.3-astra': (200, 10, 1000),
    'gpt-6.1-terra': (25, 1.25, 125),
    'gpt-6-luna': (2.5, 0.25, 12.5),
    'gpt-5.6-luna': (5, 0.5, 30),
    'gpt-5.6-sol': (125, 12.5, 750),
}
START = timestamp('2026-12-20T10:00:00Z')
CONFIG = {'sources': [{'name': 'a', 'kind': 'claude', 'roots': ['no-such-folder']}]}


def load(path):
    return json.loads(path.read_text(encoding='utf-8'))


def event(model, client, tokens, **kw):
    fields = dict(key='one', client=client, provider='test', provider_basis='fixture', model=model,
                  repo='repo', run='run', agent='root', parent=None, role='builder', role_basis='fixture',
                  tokens=tokens, time_kind='point', at=START,
                  activity_start=START, activity_end=START+3600, activity_basis='own')
    fields.update(kw)
    return Event(**fields)


class PriceBookTests(unittest.TestCase):
    def setUp(self):
        self.book = load(BOOK)
        self.models = self.book['models']

    def test_init_config_registers_this_book(self):
        config, _, _ = initial_config()
        self.assertEqual(config['price_book'], 'in-force')
        self.assertEqual(self.book['as_of'], '-'.join((BOOK.name[7:11], BOOK.name[11:13], BOOK.name[13:15])))
        self.assertTrue(self.book['source'].startswith('https://'))

    def test_every_model_has_a_unit_complete_rates_and_a_dated_source(self):
        for name, entry in self.models.items():
            with self.subTest(model=name):
                prefix = next(p for p in UNITS if name.startswith(p))
                self.assertEqual(entry['unit'], UNITS[prefix])
                self.assertTrue(entry['tiers'])
                for tier in entry['tiers']:
                    self.assertLessEqual(set(RATES), set(tier))
                    self.assertLessEqual(set(tier), set(RATES) | {'min_context', 'max_context'})
                    for rate in RATES:
                        self.assertNotIsInstance(tier[rate], bool)
                        self.assertIsInstance(tier[rate], (int, float))
                        self.assertGreater(tier[rate], 0)
                self.assertTrue(entry['source'].startswith(SOURCES[prefix]))
                self.assertRegex(entry['basis'], r'\b2026-\d{2}-\d{2}\b')

    def test_tiers_of_a_model_leave_no_context_size_out_or_priced_twice(self):
        for name, entry in self.models.items():
            with self.subTest(model=name):
                tiers = entry['tiers']
                self.assertNotIn('min_context', tiers[0])
                self.assertNotIn('max_context', tiers[-1])
                for lower, upper in zip(tiers, tiers[1:]):
                    self.assertEqual(upper['min_context'], lower['max_context'] + 1)

    def test_models_of_the_previous_book_keep_their_unit_and_rates(self):
        for name, entry in load(PREVIOUS)['models'].items():
            with self.subTest(model=name):
                self.assertEqual(self.models[name]['unit'], entry['unit'])
                self.assertEqual(self.models[name]['tiers'], entry['tiers'])

    def test_claude_rows_equal_the_ledger_rows_and_the_newer_ones(self):
        claude = {name: entry['tiers'] for name, entry in self.models.items() if name.startswith('claude-')}
        self.assertEqual(claude, {**LEDGER_ROWS, **AHEAD_OF_LEDGER})
        self.assertFalse(set(LEDGER_ROWS) & set(AHEAD_OF_LEDGER))

    def test_codex_rows_equal_the_rate_card_rows(self):
        codex = {name: entry['tiers'] for name, entry in self.models.items() if name.startswith('gpt-')}
        expected = {name: [{'input': i, 'read': r, 'output': o, 'write_5m': i, 'write_1h': i}]
                    for name, (i, r, o) in CODEX_ROWS.items()}
        self.assertEqual(codex, expected)

    @unittest.skipUnless(os.environ.get('CLAUDE_LEDGER_PRICES'), 'CLAUDE_LEDGER_PRICES names no external price file')
    def test_claude_rows_equal_the_ledger_price_file(self):
        """Optional local check against the external file: the same Claude models and tiers, except
        those AHEAD_OF_LEDGER names, which must match once it lists them."""
        ledger = load(Path(os.environ['CLAUDE_LEDGER_PRICES']))['models']
        claude = {name: entry['tiers'] for name, entry in self.models.items() if name.startswith('claude-')}
        self.assertEqual(claude, {**AHEAD_OF_LEDGER, **ledger})

    def test_models_new_in_this_book_are_priced_by_it(self):
        tokens = Tokens(4000000, 1000000, 2000000, 1000000, write_5m=1000000, write_1h=1000000)
        for model, amount in (('claude-opus-5-6', '37.2'), ('claude-sonnet-5-6', '18.6')):
            with self.subTest(model=model):
                new = event(model, 'claude_code', tokens)
                self.assertIsNone(value(new, load(PREVIOUS)))
                self.assertEqual(value(new, self.book), ('USD_list', Decimal(amount), Decimal(amount)))

    def test_models_of_earlier_books_are_priced_by_it(self):
        fable = event('claude-fable-5-2', 'claude_code', Tokens(4000000, 1000000, 2000000, 1000000,
                                                                write_5m=1000000, write_1h=1000000))
        sol = event('gpt-6.2-sol', 'codex', Tokens(2000000, 1000000, 0, 1000000))
        self.assertEqual(value(fable, self.book), ('USD_list', Decimal('74.2'), Decimal('74.2')))
        self.assertEqual(value(sol, self.book), ('OpenAI_credits_list_estimate', Decimal('302.5'), Decimal('302.5')))
        fast = event('claude-fable-5-2', 'claude_code', Tokens(1000000, 0, 0, 1000000), speed='fast')
        self.assertEqual(value(fast, self.book), ('USD_list', Decimal('96'), Decimal('96')))
        writes = event('gpt-6.3-astra', 'codex', Tokens(3000000, 1000000, 1000000, 1000000))
        self.assertEqual(value(writes, self.book), ('OpenAI_credits_list_estimate', Decimal('1410'), Decimal('1410')))


class AnotherModelTests(unittest.TestCase):
    """"What another model would have cost" in docs/accounting.md, against the book in force."""

    def setUp(self):
        page = (REPO / 'docs' / 'accounting.md').read_text(encoding='utf-8')
        self.section = re.search(r'^### What another model would have cost\n(.*?)(?=^##)', page, re.S | re.M).group(1)

    def test_the_printed_ratios_are_those_of_the_book_in_force(self):
        """Fault: a new book is in force and the page keeps the date or a ratio of the old one."""
        book, pairs = load(BOOK), 0
        self.assertIn(f"the book of {book['as_of']}:", self.section)
        for sides, ratio, read_ratio in re.findall(r'^\| (`.+) \| ([\d.]+) \| ([\d.]+) \|$', self.section, re.M):
            old_side, new_side = sides.split(' → ')
            for old, new in itertools.product(*(re.findall('`(.+?)`', side) for side in (old_side, new_side))):
                with self.subTest(old=old, new=new, row=sides):
                    (before,), tiers = book['models'][old]['tiers'], book['models'][new]['tiers']
                    self.assertEqual(book['models'][old]['unit'], book['models'][new]['unit'])
                    if len(tiers) > 1:
                        self.assertIn(f"up to {tiers[0]['max_context']:,} tokens" if 'up to' in sides else 'larger requests', sides)
                    after = tiers[-1 if 'larger' in sides else 0]
                    for rate in RATES:
                        self.assertEqual(Decimal(str(after[rate])) / Decimal(str(before[rate])),
                                         Decimal(read_ratio if rate == 'read' else ratio), rate)
                pairs += 1
        self.assertEqual(pairs, 14)  # 4 + 2 + 4 + 1 + 1 + 1 + 1: every row was read.

    def test_the_example_is_computed_with_the_printed_ratios(self):
        """Fault: a ratio of the table changes and the example keeps the old one, or its sum is wrong."""
        ratio, read_ratio = re.search(r'`claude-fable-5-2` → `claude-sonnet-5-6` \| (\S+) \| (\S+) \|', self.section).groups()
        total, reads = Decimal('8.08'), Decimal('1.20')
        new = Decimal(ratio) * (total - reads) + Decimal(read_ratio) * reads
        self.assertIn(f'`{ratio} × ({total} − {reads}) + {read_ratio} × {reads} = {new:.2f}` USD', self.section)
        self.assertIn(f'not a saving of {total - new:.2f}: Sonnet costs the same if it needs {total / new:.2f} times', self.section)


class RevaluedTests(unittest.TestCase):
    """Fault: a report made with an invented book looks like one made with the stored prices."""
    COMMANDS = {'report': [], 'runs': [], 'context': [], 'categories': [],
                'series': ['--since', '2026-10-20T00:00:00Z', '--until', '2026-10-21T00:00:00Z', '--every', 'day'],
                'compare': ['--before-start', '2026-10-19T00:00:00Z', '--before-end', '2026-10-20T00:00:00Z',
                            '--after-start', '2026-10-20T00:00:00Z', '--after-end', '2026-10-21T00:00:00Z']}

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name) / 'private-folder'
        self.root.mkdir()
        self.output('ingest', '--config', str(REPO / 'examples' / 'history' / 'sources.json'))  # It has prices-20261022.json.

    def output(self, command, *argv):
        with redirect_stdout(io.StringIO()) as out, redirect_stderr(io.StringIO()) as err:
            self.assertEqual(main([command, '--db', str(self.root / 'db.sqlite'), *argv]), 0, err.getvalue())
        return out.getvalue()

    def book(self, name, **fields):
        (self.root / name).write_text(json.dumps({**load(PRICES / ResolverTests.OLD), **fields}))
        return str(self.root / name)

    def test_every_command_says_it_once_and_only_with_the_option(self):
        """Fault: a command says nothing, says it without `--prices`, prints the folder, or changes anything else."""
        book = self.book('mine.json')  # The stored prices under another name: only the line can differ.
        date = '2026-10-22'
        lines = {'markdown': f'Revalued with --prices: book `mine.json`, dated `{date}`.\n\n',
                 'text': f'Prices      Revalued with --prices: book mine.json, dated {date}.\n'}
        for command, extra in self.COMMANDS.items():
            for style in ('json', 'markdown') + (('text',) if command in ('report', 'series', 'compare') else ()):
                with self.subTest(command=command, style=style):
                    plain, revalued = (self.output(command, *extra, '--format', style, *more) for more in ((), ('--prices', book)))
                    self.assertNotIn('Revalued', plain)
                    self.assertNotIn('private-folder', revalued)
                    if style == 'json':
                        self.assertEqual(revalued.replace('"revaluation_override": true', '"revaluation_override": false'), plain)
                    else:
                        self.assertEqual(revalued.count(lines[style]), 1)
                        self.assertEqual(revalued.replace(lines[style], ''), plain)

    def test_the_book_is_named_as_it_is(self):
        """Fault: `in-force` hides which book it was, a missing date shows as None, or a name breaks out of its line."""
        self.assertIn(f'book `{BOOK.name}`, dated', self.output('runs', '--format', 'markdown', '--prices', 'in-force'))
        self.assertIn('book mine.json, without a date.', self.output('report', '--format', 'text', '--prices', self.book('mine.json', as_of=None)))
        self.assertEqual(cli.with_book('# T\n\nrest\n', ('a`b\n# c.json', '2026')),
                         "# T\n\nRevalued with --prices: book `a'b?# c.json`, dated `2026`.\n\nrest\n")


class PointerTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)

    def pointer(self, text, book='prices-20260101.json'):
        (self.root / book).write_text('{}')
        (self.root / 'PRICE_BOOK').write_text(text)

    def test_pointer_is_one_line_naming_an_existing_book_dated_as_its_name(self):
        text = (PRICES / 'PRICE_BOOK').read_bytes().decode()
        self.assertRegex(text, r'\Aprices-[0-9]{8}\.json\r?\n\Z')  # CRLF: a Windows checkout with autocrlf
        self.assertEqual(price_book_in_force(), PRICES / text.strip())
        self.assertTrue(BOOK.is_file())
        digits = BOOK.name[7:15]
        self.assertEqual(load(BOOK)['as_of'], f'{digits[:4]}-{digits[4:6]}-{digits[6:]}')

    def test_no_shipped_book_is_dated_later_than_the_pointer(self):
        names = [p.name for p in PRICES.glob('prices-*.json') if re.fullmatch(r'prices-[0-9]{8}\.json', p.name)]
        self.assertIn(BOOK.name, names)  # fails if the glob looks where there is no book
        self.assertEqual([n for n in names if n > BOOK.name], [])

    def test_reader_returns_the_named_book(self):
        self.pointer('prices-20260101.json\n')
        self.assertEqual(price_book_in_force(self.root), self.root / 'prices-20260101.json')

    def test_reader_accepts_the_line_ending_of_a_windows_checkout_and_no_other_carriage_return(self):
        self.pointer('')
        (self.root / 'PRICE_BOOK').write_bytes(b'prices-20260101.json\r\n')
        self.assertEqual(price_book_in_force(self.root), self.root / 'prices-20260101.json')

    def test_reader_refuses_a_bad_pointer_with_one_message(self):
        message = 'is missing, is not a regular file, or is not one line naming a book'
        for label, text in (('empty', ''), ('two crs', 'prices-20260101.json\r\r\n'), ('cr inside', 'prices-2026\r0101.json\n'), ('lone cr', 'prices-20260101.json\r'),
                            ('too long', 'prices-20260101.json' + ' ' * 300 + '\n'), ('no newline', 'prices-20260101.json'), ('two lines', 'prices-20260101.json\nx\n'),
                            ('trailing junk', 'prices-20260101.json \n'), ('blank second line', 'prices-20260101.json\n\n'),
                            ('dotdot', '../prices-20260101.json\n'), ('directory', 'a/prices-20260101.json\n'),
                            ('backslash', 'a\\prices-20260101.json\n'), ('short date', 'prices-2026.json\n'),
                            ('suffix', 'prices-20260101.json.bak\n'), ('prefix', 'xprices-20260101.json\n'),
                            ('non-ascii digits', 'prices-\u0662\u0660\u0662\u0666\u0660\u0661\u0660\u0661.json\n')):
            with self.subTest(label):
                self.pointer(text)
                with self.assertRaises(ValueError) as caught:
                    price_book_in_force(self.root)
                self.assertIn(message, str(caught.exception))

    def test_reader_refuses_a_missing_pointer_and_a_missing_book(self):
        with self.assertRaisesRegex(ValueError, 'is missing, is not a regular file, or is not one line'):
            price_book_in_force(self.root)
        (self.root / 'PRICE_BOOK').write_text('prices-20260202.json\n')
        with self.assertRaisesRegex(ValueError, 'names prices-20260202.json, which is missing or is not a regular file'):
            price_book_in_force(self.root)

    def test_reader_refuses_a_book_that_is_not_a_regular_file_and_names_the_directory(self):
        (self.root / 'PRICE_BOOK').write_text('prices-20260303.json\n')
        (self.root / 'prices-20260303.json').mkdir()
        with self.assertRaisesRegex(ValueError, 'not a regular file') as caught:
            price_book_in_force(self.root)
        self.assertIn(str(self.root), str(caught.exception))
        self.assertEqual(len(str(caught.exception).splitlines()), 1)

    def test_reader_refuses_a_symlinked_book_and_a_symlinked_pointer(self):
        real = self.root / 'real.json'
        real.write_text('{}')
        (self.root / 'PRICE_BOOK').write_text('prices-20260404.json\n')
        try:
            (self.root / 'prices-20260404.json').symlink_to(real)
        except OSError:
            self.skipTest('no symlinks here')
        with self.assertRaisesRegex(ValueError, 'not a regular file'):
            price_book_in_force(self.root)
        other = self.root / 'other'
        other.mkdir()
        (other / 'prices-20260101.json').write_text('{}')
        (other / 'target').write_text('prices-20260101.json\n')
        (other / 'PRICE_BOOK').symlink_to(other / 'target')
        with self.assertRaisesRegex(ValueError, 'is missing, is not a regular file'):
            price_book_in_force(other)

    def test_a_long_pointer_is_not_read_whole(self):
        """Fault: the reader has no limit, and a huge file in the pointer's place fills the memory."""
        self.pointer('')
        with open(self.root / 'PRICE_BOOK', 'wb') as handle:
            handle.truncate(8_000_000)
        tracemalloc.start()
        self.addCleanup(tracemalloc.stop)
        with self.assertRaisesRegex(ValueError, 'is not one line'):
            price_book_in_force(self.root)
        self.assertLess(tracemalloc.get_traced_memory()[1], 1_000_000)

    def test_an_executable_book_is_a_book(self):
        """Fault: a book with mode 755, which every file of a Windows disk can have under WSL, is refused."""
        self.pointer('prices-20260101.json\n')
        for name in ('PRICE_BOOK', 'prices-20260101.json'):
            (self.root / name).chmod(0o755)
        self.assertEqual(price_book_in_force(self.root), self.root / 'prices-20260101.json')
        with mock.patch.object(cli, 'PRICES', self.root):
            self.assertEqual(resolve_price_book('prices-20260101.json', self.root / 'none' / 'prices-20260101.json'), self.root / 'prices-20260101.json')

    def test_in_force_is_resolved_from_the_pointer_at_each_ingest(self):
        """Fault: the book's name is still written in code, or `in-force` is fixed when the configuration is written."""
        copy = self.root / 'copy'
        shutil.copytree(REPO / 'workflow_auditor', copy / 'workflow_auditor', ignore=shutil.ignore_patterns('__pycache__'))
        prices = copy / 'workflow_auditor' / 'prices'
        (copy / 'config.json').write_text(json.dumps({**CONFIG, 'price_book': 'in-force'}))
        for date in ('20990101', '20990202'):
            (prices / f'prices-{date}.json').write_text(json.dumps({'as_of': date, 'source': 'test', 'models': {}}))
            (prices / 'PRICE_BOOK').write_text(f'prices-{date}.json\n')
            done = subprocess.run([sys.executable, '-c', 'from workflow_auditor.cli import main, price_book_in_force; '
                                   'print(price_book_in_force().name); raise SystemExit(main('
                                   '["ingest", "--config", "config.json", "--db", "db.sqlite"]))'],
                                  cwd=copy, capture_output=True, text=True)
            self.assertEqual(done.returncode, 0, done.stderr)
            self.assertEqual(done.stdout.splitlines()[0], f'prices-{date}.json')
            with closing(sqlite3.connect(copy / 'db.sqlite')) as db:
                stored = '\n'.join(db.iterdump())
            self.assertIn(date, stored)


class ResolverTests(unittest.TestCase):
    """Fault: a shipped name shadows a user's file, or a dead path fails without saying what to write."""
    OLD = 'prices-20261022.json'

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)

    def resolve(self, value):
        return resolve_price_book(value, self.root / value)

    def test_in_force_the_bare_name_and_a_path(self):
        self.assertEqual(self.resolve('in-force'), BOOK)
        self.assertEqual(self.resolve(self.OLD), PRICES / self.OLD)
        (self.root / self.OLD).write_text('{}')
        self.assertEqual(self.resolve(self.OLD), self.root / self.OLD)  # the user's file wins
        for value in ('mine.json', 'prices-20990101.json', 'sub/mine.json'):
            self.assertEqual(self.resolve(value), self.root / value)  # left to fail as any missing file

    def test_a_missing_path_named_like_a_shipped_book_says_what_to_write(self):
        for value in (f'gone/{self.OLD}', f'./gone/{self.OLD}', str(self.root / 'gone' / self.OLD)):
            with self.subTest(value), self.assertRaises(ValueError) as caught:
                self.resolve(value)
            self.assertIn(f'write "in-force" or "{self.OLD}"', str(caught.exception))
            self.assertEqual(len(str(caught.exception).splitlines()), 1)

    def test_the_command_line_takes_the_same_names(self):
        db = self.root / 'db.sqlite'
        (self.root / 'config.json').write_text(json.dumps({**CONFIG, 'price_book': 'in-force'}))

        def run(*argv):
            with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()) as err:
                return main(list(argv)), err.getvalue()

        self.assertEqual(run('ingest', '--config', str(self.root / 'config.json'), '--db', str(db))[0], 0)
        for value in ('in-force', self.OLD, str(PRICES / self.OLD)):
            code, err = run('report', '--db', str(db), '--prices', value)
            self.assertEqual(code, 0, f'{value}: {err}')
        for value in (f'gone/{self.OLD}', ''):
            self.assertEqual(run('report', '--db', str(db), '--prices', value)[0], 2, value)

    def command(self, *argv):
        with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()) as err:
            return main(list(argv)), err.getvalue()

    def test_ingest_reads_the_configured_path_from_the_configurations_folder(self):
        """Fault: a path is read against the working folder, keeps its `~`, or loses its folders."""
        folder, home, elsewhere = (self.root / name for name in ('config', 'home', 'elsewhere'))
        for each in (folder, home, elsewhere):
            each.mkdir()
        self.addCleanup(os.chdir, os.getcwd())
        os.chdir(elsewhere)

        def ingest(value):
            (folder / 'config.json').write_text(json.dumps({**CONFIG, 'price_book': value}))
            db = self.root / 'db.sqlite'
            db.unlink(missing_ok=True)
            with mock.patch.dict(os.environ, {'HOME': str(home), 'USERPROFILE': str(home)}):
                code, err = self.command('ingest', '--config', str(folder / 'config.json'), '--db', str(db))
            if code:
                return code, err
            with closing(sqlite3.connect(db)) as stored:  # Or its warning lands in a later `err`.
                return code, '\n'.join(stored.iterdump())

        for where, value in ((folder, 'mine.json'), (home, '~/mine.json')):
            (where / 'mine.json').write_text(json.dumps({'as_of': f'mark-{where.name}', 'source': 'test', 'models': {}}))
            code, out = ingest(value)
            self.assertEqual(code, 0, out)
            self.assertIn(f'mark-{where.name}', out)
        dead = str(self.root / 'gone' / self.OLD)
        code, err = ingest(dead)
        self.assertEqual(code, 2)
        self.assertEqual(json.loads(err)['message'].split(':')[0], f'No price book at {dead}')

    def test_the_sentence_names_the_value_as_written(self):
        """Fault: `./name` is told to write what the sentence already shows it wrote."""
        self.addCleanup(os.chdir, os.getcwd())
        os.chdir(self.root)
        (self.root / 'config.json').write_text(json.dumps(CONFIG))
        self.assertEqual(self.command('ingest', '--config', 'config.json', '--db', 'db.sqlite')[0], 0)
        code, err = self.command('report', '--db', 'db.sqlite', '--prices', f'./{self.OLD}')
        self.assertEqual(code, 2)
        self.assertIn(f'No price book at ./{self.OLD}: write', err)

    def test_in_force_wins_over_a_file_of_that_name(self):
        """Fault: `in-force` is looked up after the file check."""
        (self.root / 'in-force').write_text('{}')
        self.assertEqual(self.resolve('in-force'), BOOK)

    def test_only_a_book_name_is_taken_from_the_shipped_folder(self):
        """Fault: any file of the shipped folder answers to its bare name."""
        self.assertTrue((PRICES / 'PRICE_BOOK').is_file())
        self.assertEqual(self.resolve('PRICE_BOOK'), self.root / 'PRICE_BOOK')

    def test_a_dead_symlink_is_a_file_the_person_named(self):
        """Fault: the shipped book silently replaces it."""
        try:
            (self.root / self.OLD).symlink_to(self.root / 'nowhere')
        except OSError:
            self.skipTest('no symlinks here')
        self.assertEqual(self.resolve(self.OLD), self.root / self.OLD)
        self.addCleanup(os.chdir, os.getcwd())
        os.chdir(self.root)
        self.assertEqual(resolve_price_book(self.OLD, Path(self.OLD)), Path(self.OLD))

    def test_a_symlink_in_the_shipped_folder_is_not_a_shipped_book(self):
        """Fault: the symlink check is dropped."""
        (self.root / 'real.json').write_text('{}')
        shipped = self.root / 'shipped'
        shipped.mkdir()
        try:
            (shipped / self.OLD).symlink_to(self.root / 'real.json')
        except OSError:
            self.skipTest('no symlinks here')
        with mock.patch.object(cli, 'PRICES', shipped):
            self.assertEqual(self.resolve(self.OLD), self.root / self.OLD)

    @unittest.skipIf(not hasattr(os, 'geteuid') or os.geteuid() == 0, 'root can read every folder')
    def test_an_unreadable_folder_keeps_its_own_reason(self):
        """Fault: a file that may be there is taken for a missing one."""
        locked = self.root / 'locked'
        locked.mkdir()
        (self.root / 'config.json').write_text(json.dumps(CONFIG))
        db = str(self.root / 'db.sqlite')
        self.assertEqual(self.command('ingest', '--config', str(self.root / 'config.json'), '--db', db)[0], 0)
        locked.chmod(0)
        try:
            code, err = self.command('report', '--db', db, '--prices', str(locked / self.OLD))
        finally:
            locked.chmod(0o755)
        self.assertEqual(code, 2)
        self.assertIn('Permission denied', err)


if __name__ == '__main__':
    unittest.main()
