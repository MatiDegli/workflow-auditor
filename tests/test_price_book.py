"""The dated price book that init-config registers: what it keeps, what it cites and what it must equal."""
from decimal import Decimal
from pathlib import Path
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import unittest

from workflow_auditor.cli import initial_config, price_book_in_force
from workflow_auditor.model import Event, Tokens, timestamp
from workflow_auditor.query import value

REPO = Path(__file__).resolve().parent.parent
BOOK = price_book_in_force()
PREVIOUS = REPO / 'prices-20261022.json'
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
        self.assertEqual(Path(config['price_book']), BOOK)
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

    def test_claude_rows_equal_the_ledger_rows(self):
        claude = {name: entry['tiers'] for name, entry in self.models.items() if name.startswith('claude-')}
        self.assertEqual(claude, LEDGER_ROWS)

    def test_codex_rows_equal_the_rate_card_rows(self):
        codex = {name: entry['tiers'] for name, entry in self.models.items() if name.startswith('gpt-')}
        expected = {name: [{'input': i, 'read': r, 'output': o, 'write_5m': i, 'write_1h': i}]
                    for name, (i, r, o) in CODEX_ROWS.items()}
        self.assertEqual(codex, expected)

    @unittest.skipUnless(os.environ.get('CLAUDE_LEDGER_PRICES'), 'CLAUDE_LEDGER_PRICES names no external price file')
    def test_claude_rows_equal_the_ledger_price_file(self):
        """Optional local check against the external file: both list the same Claude models and tiers."""
        ledger = load(Path(os.environ['CLAUDE_LEDGER_PRICES']))['models']
        claude = {name: entry['tiers'] for name, entry in self.models.items() if name.startswith('claude-')}
        self.assertEqual(claude, ledger)

    def test_models_new_in_this_book_are_priced_by_it(self):
        fable = event('claude-fable-5-2', 'claude_code', Tokens(4000000, 1000000, 2000000, 1000000,
                                                                write_5m=1000000, write_1h=1000000))
        sol = event('gpt-6.2-sol', 'codex', Tokens(2000000, 1000000, 0, 1000000))
        self.assertEqual(value(fable, self.book), ('USD_list', Decimal('74.2'), Decimal('74.2')))
        self.assertEqual(value(sol, self.book), ('OpenAI_credits_list_estimate', Decimal('302.5'), Decimal('302.5')))
        fast = event('claude-fable-5-2', 'claude_code', Tokens(1000000, 0, 0, 1000000), speed='fast')
        self.assertEqual(value(fast, self.book), ('USD_list', Decimal('96'), Decimal('96')))
        writes = event('gpt-6.3-astra', 'codex', Tokens(3000000, 1000000, 1000000, 1000000))
        self.assertEqual(value(writes, self.book), ('OpenAI_credits_list_estimate', Decimal('1410'), Decimal('1410')))


class PointerTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)

    def pointer(self, text, book='prices-20260101.json'):
        (self.root / book).write_text('{}')
        (self.root / 'PRICE_BOOK').write_text(text)

    def test_pointer_is_one_line_naming_an_existing_book_dated_as_its_name(self):
        text = (REPO / 'PRICE_BOOK').read_bytes().decode()
        self.assertRegex(text, r'\Aprices-[0-9]{8}\.json\r?\n\Z')  # CRLF: a Windows checkout with autocrlf
        self.assertEqual(price_book_in_force(), REPO / text.strip())
        self.assertTrue(BOOK.is_file())
        digits = BOOK.name[7:15]
        self.assertEqual(load(BOOK)['as_of'], f'{digits[:4]}-{digits[4:6]}-{digits[6:]}')

    def test_no_book_in_the_root_is_dated_later_than_the_pointer(self):
        later = [p.name for p in REPO.glob('prices-*.json') if re.fullmatch(r'prices-[0-9]{8}\.json', p.name)
                 and p.name > BOOK.name]
        self.assertEqual(later, [])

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

    def test_init_config_registers_the_book_the_pointer_names(self):
        """Fault: the book's name is still written in code."""
        copy = self.root / 'copy'
        shutil.copytree(REPO / 'workflow_auditor', copy / 'workflow_auditor', ignore=shutil.ignore_patterns('__pycache__'))
        shutil.copy(REPO / 'audit.py', copy / 'audit.py')
        (copy / 'prices-20990101.json').write_text('{}')
        (copy / 'PRICE_BOOK').write_text('prices-20990101.json\n')
        out = copy / 'sources.json'
        env = {**os.environ, 'HOME': str(self.root), 'USERPROFILE': str(self.root), 'CLAUDE_CONFIG_DIR': '', 'CODEX_HOME': ''}
        done = subprocess.run([sys.executable, str(copy / 'audit.py'), 'init-config', '--output', str(out)],
                              cwd=copy, env=env, capture_output=True, text=True)
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual(Path(json.loads(out.read_text())['price_book']).name, 'prices-20990101.json')


if __name__ == '__main__':
    unittest.main()
