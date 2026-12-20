"""The dated price book that init-config registers: what it keeps, what it cites and what it must equal."""
from decimal import Decimal
from pathlib import Path
import json
import os
import re
import unittest

from workflow_auditor.cli import initial_config
from workflow_auditor.model import Event, Tokens, timestamp
from workflow_auditor.query import value

REPO = Path(__file__).resolve().parent.parent
BOOK = REPO / 'prices-20261220.json'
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
        self.assertEqual(self.book['as_of'], '2026-12-20')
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


if __name__ == '__main__':
    unittest.main()
