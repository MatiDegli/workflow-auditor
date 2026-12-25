from contextlib import redirect_stderr, redirect_stdout
from decimal import Decimal
from pathlib import Path
import io
import json
import re
import tempfile
import unittest

from workflow_auditor.cli import main
from workflow_auditor.model import MISMATCH, Event, Tokens, timestamp
from workflow_auditor.query import (BREAKDOWN_INTERPRETATION, CATEGORIES, Selection, category_breakdown, category_split,
                                    known_zero_usage, price, report, value)
from workflow_auditor.store import Store

START = timestamp('2026-10-20T10:00:00Z')
TIER = {'input': 3, 'read': 0.3, 'output': 15, 'write_5m': 3.75, 'write_1h': 6}
BOOK = {'as_of': '2026-10-22', 'source': 'synthetic test rates, not a provider price',
        'models': {'flat': {'unit': 'u1', 'tiers': [TIER]},
                   # Two tiers with context bounds: an event of 150 tokens falls in the first only, one of 2,000,000 in the second.
                   'tiered': {'unit': 'u1', 'tiers': [{**TIER, 'max_context': 1000000},
                                                      {'input': 6, 'read': 0.6, 'output': 22, 'write_5m': 7, 'write_1h': 9, 'min_context': 1000000}]},
                   # Overlapping bounds: an event in both has a range from tiers and from write lifetimes.
                   'overlap': {'unit': 'u1', 'tiers': [{**TIER, 'min_context': 0, 'max_context': 3000000},
                                                       {'input': 1, 'read': 2, 'output': 40, 'write_5m': 1, 'write_1h': 1, 'min_context': 1000000, 'max_context': 4000000}]},
                   'other': {'unit': 'u2', 'tiers': [{'input': 1, 'read': 1, 'output': 1}]},
                   # No write rates, and a read rate unlike the input rate; zero at the minimum, positive at the maximum.
                   'nowrite': {'unit': 'u4', 'tiers': [{'input': 2, 'read': 5, 'output': 1}]},
                   'zerolow': {'unit': 'u3', 'tiers': [{'input': 0, 'read': 0, 'output': 0, 'write_5m': 0, 'write_1h': 2}]},
                   'free': {'unit': 'u1', 'tiers': [{'input': 0, 'read': 0, 'output': 0}]}}}
M = 10 ** 6
AGGREGATE = dict(time_kind='aggregate', at=None, start=START, end=START + 3600,
                 activity_start=None, activity_end=None, activity_basis=None)


def category_costs(e, book):
    """The quote, then the split of its cheapest and of its dearest reading."""
    quote = price(e, book, {})
    return None if isinstance(quote, str) else (*quote[:3], category_split(e, quote.cheapest), category_split(e, quote.dearest))


def event(key, model='flat', tokens=None, provider='test', **kw):
    at = START + (kw.get('at') or 0)
    return Event(**{'key': key, 'client': 'test', 'provider': provider, 'provider_basis': 'fixture', 'model': model,
                    'repo': 'repo', 'run': key, 'agent': 'root', 'parent': None, 'role': 'builder', 'role_basis': 'fixture',
                    'tokens': tokens or Tokens(M, 0, 0, 0), 'time_kind': 'point', 'at': at,
                    'activity_start': at, 'activity_end': at + 60, 'activity_basis': 'own', **kw})


# input_total, cache_read, cache_write, output, reasoning, write_5m, write_1h
WRITES = Tokens(1000000, 100000, 600000, 50000, None, 100000, 200000)  # 300,000 of unknown lifetime.
VARIED = [
    event('plain', tokens=Tokens(150, 0, 0, 10)),
    event('reads', tokens=Tokens(1000, 400, 0, 20), at=1),
    event('writes', tokens=WRITES, at=2),
    event('only5m', tokens=Tokens(1000, 0, 300, 5, None, 300, 0), at=3),
    event('only1h', tokens=Tokens(1000, 0, 300, 5, None, 0, 300), at=4),
    event('unknown-only', tokens=Tokens(1000, 0, 300, 5), at=5),
    event('tier-two', 'tiered', Tokens(2 * M, 500000, 300000, 100), at=6),
    event('tier-one', 'tiered', Tokens(900000, 100000, 100000, 100), at=7),
    event('both-tiers', 'overlap', Tokens(2 * M, 500000, 300000, 700), at=8),
    event('aggregate', 'overlap', Tokens(2 * M, 500000, 300000, 700), run='agg', **AGGREGATE),
    event('fast', tokens=WRITES, client='claude_code', speed='fast', at=9),
    event('geo', tokens=WRITES, client='claude_code', geo='us', at=10),
    event('fast-geo', 'tiered', Tokens(2 * M, 500000, 300000, 100), client='claude_code', speed='fast', geo='us', at=11),
    event('geo-elsewhere', tokens=WRITES, client='codex', speed='fast', geo='us', at=12),  # The factors are Claude Code's.
    event('second-unit', 'other', Tokens(500, 100, 50, 7), at=13),
    event('second-provider', tokens=Tokens(1000, 0, 0, 10), provider='alpha', at=14),
    event('free', 'free', Tokens(1000, 100, 100, 10), at=15),
]
UNPRICEABLE = [
    event('no-model', 'mystery', at=20),
    event('no-counter', tokens=Tokens(None, 0, 0, 0), at=21),
    event('mismatch', speed=MISMATCH, at=22),
    event('no-tier', 'overlap', Tokens(5 * M, 0, 0, 1), at=23),
]


class CategoryTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.db = Path(self.tmp.name) / 'accounting.sqlite'
        self.store = Store(self.db)
        self.addCleanup(self.store.close)
        self.store.put_config({'sources': [{'name': 'test'}], 'prices': BOOK})

    def put(self, events):
        self.store.replace_source('test', 'test', 'fixture', 'fixture-hash', events, {'issues': []})
        self.store.set_import_state('complete')

    def breakdown(self, book=None, **selection):
        return category_breakdown(self.store, Selection(**selection), book)

    def test_the_activity_method_changes_the_status_alone(self):
        """Fault: the option is ignored, an amount depends on it, or the help does not say what it does here."""
        self.put([event('a', activity_start=None, activity_end=None, activity_basis=None)])
        found = {method: json.loads(self.command('--activity', method)[1]) for method in ('buckets', 'observed', 'recorded')}
        self.assertEqual({method: result.pop('status') for method, result in found.items()},
                         {'buckets': 'ready', 'observed': 'ready_with_missing_metrics', 'recorded': 'ready'})
        self.assertEqual(found['buckets'], found['observed'])
        self.assertEqual(found['buckets'], found['recorded'])
        self.assertIn('No amount here depends on it', ' '.join(self.command('--help')[1].split()))

    def command(self, *args):
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            try:
                code = main(['categories', '--db', str(self.db), *args])
            except SystemExit as raised:
                code = raised.code
        return code, out.getvalue(), err.getvalue()

    def sums(self, categories):
        return (sum(Decimal(categories[n]['at_min']) for n in CATEGORIES), sum(Decimal(categories[n]['at_max']) for n in CATEGORIES))

    def assert_shares(self, categories, low, high):
        for c in categories.values():
            self.assertEqual((c['share_at_min'], c['share_at_max']),
                             (str(Decimal(c['at_min']) / low) if low else None, str(Decimal(c['at_max']) / high) if high else None))

    def assert_adds_up(self, result):
        for t in result['totals']:
            self.assert_shares(t['categories'], Decimal(t['total']['known_min']), Decimal(t['total']['known_max']))
        for g in result['groups']:
            for q in g['estimates']:
                self.assert_shares(q['categories'], Decimal(q['known_min']), Decimal(q['known_max']))
        for t in result['totals']:
            self.assertEqual(list(t['categories']), list(CATEGORIES))
            self.assertEqual(self.sums(t['categories']), (Decimal(t['total']['known_min']), Decimal(t['total']['known_max'])), t['unit'])
        for g in result['groups']:
            for q in g['estimates']:
                self.assertEqual(self.sums(q['categories']), (Decimal(q['known_min']), Decimal(q['known_max'])), (g['model'], q['unit']))

    def test_every_event_adds_up_to_value(self):
        for e in VARIED:
            with self.subTest(e.key):
                quote, split = value(e, BOOK), category_costs(e, BOOK)
                self.assertEqual(split[:3], quote)
                self.assertEqual((sum(split[3].values()), sum(split[4].values())), quote[1:])
                self.assertEqual([list(s) for s in split[3:]], [list(CATEGORIES)] * 2)

    def test_none_exactly_when_value_is(self):
        for e in UNPRICEABLE:
            with self.subTest(e.key):
                self.assertIsNone(value(e, BOOK))
                self.assertIsNone(category_costs(e, BOOK))
        self.assertIsNone(category_costs(VARIED[0], {}))
        for e in VARIED:
            self.assertIsNotNone(category_costs(e, BOOK))

    def test_the_split_of_one_event(self):
        # 100,000 5-minute writes at 3.75, 200,000 one-hour writes at 6, 300,000 unknown at 3.75 or 6.
        split = category_costs(event('x', tokens=WRITES), BOOK)
        self.assertEqual(split[3], {'fresh_input': Decimal('0.9'), 'cache_read': Decimal('0.03'),
                                    'cache_write': Decimal('0.375') + Decimal('1.2') + Decimal('1.125'), 'output': Decimal('0.75')})
        self.assertEqual(split[4]['cache_write'], Decimal('0.375') + Decimal('1.2') + Decimal('1.8'))
        self.assertEqual((split[4]['fresh_input'], split[4]['cache_read'], split[4]['output']), (Decimal('0.9'), Decimal('0.03'), Decimal('0.75')))

    def test_the_first_reading_whose_total_matches_is_picked(self):
        # Two tiers with the same total but different splits: the first tier's split is returned at both ends.
        book = {'models': {'m': {'unit': 'u', 'tiers': [{'input': 1, 'read': 0, 'output': 0, 'write_5m': 1, 'write_1h': 1},
                                                        {'input': 0, 'read': 0, 'output': 0, 'write_5m': 2, 'write_1h': 2}]}}}
        e = event('t', 'm', Tokens(M, 0, M // 2, 0, None, M // 2, 0))
        self.assertEqual(value(e, book), ('u', Decimal(1), Decimal(1)))
        split = category_costs(e, book)
        for end in split[3:]:
            self.assertEqual((end['fresh_input'], end['cache_write']), (Decimal('0.5'), Decimal('0.5')))

    def test_a_category_at_min_can_exceed_at_max(self):
        split = category_costs(event('x', 'overlap', Tokens(2 * M, 500000, 300000, 700)), BOOK)
        self.assertTrue(any(split[3][n] > split[4][n] for n in CATEGORIES))
        self.assertTrue(any(split[3][n] < split[4][n] for n in CATEGORIES))

    def put_all(self):
        self.put(VARIED + UNPRICEABLE + [event('zero', tokens=Tokens(0, 0, 0, 0), at=30)])

    def test_totals_and_groups_add_up_on_the_varied_fixtures(self):
        self.put_all()
        result = self.breakdown()
        self.assert_adds_up(result)
        self.assertEqual([t['unit'] for t in result['totals']], ['u1', 'u2'])
        self.assertFalse(result['complete'])
        self.assertEqual(result['unpriced_events'], 4)
        summary = report(self.store, Selection(group_by=()))['summary']['list_estimates']
        self.assertEqual([(t['unit'], t['total']['known_min'], t['total']['known_max'], t['priced_events']) for t in result['totals']],
                         [(q['unit'], q['known_min'], q['known_max'], q['priced_events']) for q in summary])
        self.assertEqual(sum(t['priced_events'] for t in result['totals']), len(VARIED))  # The zero-usage event is in no count.
        self.assertEqual(json.dumps(result), json.dumps(self.breakdown()))

    def test_tokens_per_category(self):
        self.put([event('a', tokens=WRITES), event('b', tokens=Tokens(1000, 400, 0, 20), at=1),
                  event('c', 'other', Tokens(500, 100, 50, 7), at=2)])
        result = self.breakdown()
        tokens = {t['unit']: {n: t['categories'][n]['tokens'] for n in CATEGORIES} for t in result['totals']}
        self.assertEqual(tokens['u1'], {'fresh_input': 300000 + 600, 'cache_read': 100400, 'cache_write': 600000, 'output': 50020})
        self.assertEqual(tokens['u2'], {'fresh_input': 350, 'cache_read': 100, 'cache_write': 50, 'output': 7})

    def test_group_order_and_units(self):
        self.put([event('a', 'other', provider='zeta'), event('b', provider='zeta', at=1), event('c', 'tiered', provider='alpha', at=2),
                  event('d', 'flat', provider='alpha', at=3), event('e', 'free', provider='zeta', at=4)])
        groups = self.breakdown()['groups']
        self.assertEqual([(g['provider'], g['model'], [q['unit'] for q in g['estimates']]) for g in groups],
                         [('alpha', 'flat', ['u1']), ('alpha', 'tiered', ['u1']), ('zeta', 'flat', ['u1']),
                          ('zeta', 'free', ['u1']), ('zeta', 'other', ['u2'])])

    def test_shares_and_their_null_case(self):
        self.put([event('a', 'free', Tokens(M, 0, 0, 0)), event('b', 'flat', Tokens(M, 0, 0, 0), at=1)])
        result = self.breakdown()
        c = result['totals'][0]['categories']
        self.assertEqual((c['fresh_input']['share_at_min'], c['fresh_input']['share_at_max'], c['output']['share_at_min']), ('1', '1', '0E+2'))
        groups = {g['model']: g['estimates'][0] for g in result['groups']}
        self.assertEqual(groups['free']['known_max'], '0')
        self.assertTrue(all(v['share_at_min'] is None and v['share_at_max'] is None for v in groups['free']['categories'].values()))
        self.put([event('a', 'free', Tokens(M, 0, 0, 0))])
        zero = self.breakdown()['totals'][0]['categories']
        self.assertTrue(all(v['share_at_min'] is None and v['share_at_max'] is None for v in zero.values()))
        # Shares are of the group's own amounts in a group.
        self.put([event('a', 'flat', Tokens(M, 0, 0, 0)), event('b', 'other', Tokens(M, 0, 0, M), at=1)])
        other = next(g for g in self.breakdown()['groups'] if g['model'] == 'other')['estimates'][0]['categories']
        self.assertEqual((other['fresh_input']['share_at_min'], other['output']['share_at_min']), ('0.5', '0.5'))

    def test_a_zero_usage_event_is_in_no_amount_or_count(self):
        self.put([event('a', tokens=Tokens(0, 0, 0, 0)), event('b', tokens=Tokens(M, 0, 0, 0), at=1)])
        self.assertTrue(known_zero_usage(event('a', tokens=Tokens(0, 0, 0, 0))))
        result = self.breakdown()
        self.assertEqual((result['totals'][0]['priced_events'], result['groups'][0]['estimates'][0]['priced_events'], result['unpriced_events']), (1, 1, 0))
        self.assertTrue(result['complete'])

    def test_a_run_held_back_for_an_aggregate_overlap_is_in_nothing(self):
        self.put([event('a', tokens=Tokens(M, 0, 0, 0), run='both'), event('b', tokens=Tokens(M, 0, 0, 0), run='both', at=1),
                  event('total', tokens=Tokens(2 * M, 0, 0, 0), run='both', **AGGREGATE), event('c', tokens=Tokens(M, 0, 0, 0), at=2)])
        result = self.breakdown()
        self.assert_adds_up(result)
        self.assertEqual((result['status'], result['totals'][0]['priced_events'], result['totals'][0]['categories']['fresh_input']['tokens'],
                          result['totals'][0]['total']['known_min'], result['complete']), ('partial', 1, M, '3.00', False))

    def test_an_aggregate_priced_over_two_tiers(self):
        self.put([event('agg', 'overlap', Tokens(2 * M, 500000, 300000, 700), **AGGREGATE)])
        result = self.breakdown()
        self.assert_adds_up(result)
        total = result['totals'][0]['total']
        self.assertNotEqual(total['known_min'], total['known_max'])

    def test_an_empty_selection(self):
        self.put(VARIED)
        result = self.breakdown(since=START + 10 ** 6)
        self.assertEqual((result['totals'], result['groups'], result['schema'], result['complete']),
                         ([], [], 'workflow_auditor.categories.v1', True))
        code, out, err = self.command('--since', '2030-01-01T00:00:00Z', '--format', 'markdown')
        self.assertEqual((code, err, out), (0, '', '# List estimate by token category\n\nStatus: ready; unpriced events: 0; complete: yes.\n\nNo priced event in this selection.\n'))
        self.assertEqual(json.loads(self.command('--since', '2030-01-01T00:00:00Z')[1])['groups'], [])

    def test_a_partial_import_is_not_complete(self):
        self.put([event('a')])
        self.assertTrue(self.breakdown()['complete'])
        self.store.set_import_state('running')
        result = self.breakdown()
        self.assertEqual((result['status'], result['complete']), ('partial', False))

    def test_unpriced_events_and_a_crossing_aggregate_break_complete(self):
        self.put([event('a'), event('b', 'mystery', at=1)])
        result = self.breakdown()
        self.assertEqual((result['unpriced_events'], result['complete'], len(result['totals'])), (1, False, 1))
        self.put([event('a'), event('cross', **{**AGGREGATE, 'start': START - 100, 'end': START + 100})])
        crossing = self.breakdown(since=START)
        self.assertEqual((crossing['omitted']['aggregate_crosses_boundary'], crossing['complete']), (1, False))

    def test_prices_change_amounts_and_not_tokens(self):
        self.put(VARIED)
        base = self.breakdown()
        doubled = {**BOOK, 'models': {k: {**v, 'tiers': [{**t, **{r: Decimal(str(t[r])) * 2 for r in t if r in ('input', 'read', 'output', 'write_5m', 'write_1h')}}
                                                         for t in v['tiers']]} for k, v in BOOK['models'].items()}, 'as_of': '2030-01-01'}
        other = self.breakdown(doubled)
        self.assert_adds_up(other)
        for a, b in zip(base['totals'], other['totals']):
            for n in CATEGORIES:
                self.assertEqual(a['categories'][n]['tokens'], b['categories'][n]['tokens'])
                self.assertEqual(Decimal(b['categories'][n]['at_max']), 2 * Decimal(a['categories'][n]['at_max']))
        self.assertEqual(other['price_basis']['as_of'], '2030-01-01')
        path = Path(self.tmp.name) / 'prices.json'
        path.write_text(json.dumps({'as_of': 'x', 'source': 'y', 'models': {'flat': {'unit': 'u1', 'tiers': [{'input': 1, 'read': 1, 'output': 1}]}}}))
        code, out, err = self.command('--prices', str(path))
        self.assertEqual((code, err), (0, ''))
        self.put([event('a', tokens=Tokens(M, 0, 0, 0))])
        code, out, err = self.command('--prices', str(path))
        self.assertEqual((json.loads(out)['totals'][0]['total']['known_max'], json.loads(out)['price_basis']['as_of']), ('1', 'x'))

    def test_markdown_tables_and_escaping(self):
        self.put([event('a', 'pipe|model\nx', Tokens(M, 0, 0, 0), provider='p|q'), event('b', 'flat', WRITES, at=1)])
        book = {**BOOK, 'models': {**BOOK['models'], 'pipe|model\nx': {'unit': 'u|1', 'tiers': [{'input': 1, 'read': 1, 'output': 1}]}}}
        self.store.put_config({'sources': [{'name': 'test'}], 'prices': book})
        code, out, err = self.command('--format', 'markdown')
        self.assertEqual((code, err), (0, ''))
        self.assertTrue(out.startswith('# List estimate by token category\n\nStatus: ready; unpriced events: 0; complete: yes.\n'))
        self.assertIn('## u\\|1\n\n| Category | Tokens | List estimate | Share |\n| --- | ---: | --- | --- |\n| Fresh input | 1000000 | 1.000000 | 1.000000 |', out)
        self.assertIn('| Total | 1000000 | 1.000000 | - |', out)
        self.assertIn('| Provider | Model | Unit | Fresh input | Cache read | Cache write | Output | Total |', out)
        self.assertIn('| p\\|q | pipe\\|model&#10;x | u\\|1 | 1.000000 | 0.000000 | 0.000000 | 0.000000 | 1.000000 |', out)
        self.assertIn('## u\\|1', out)
        self.assertIn('at min', out)  # The writes of unknown lifetime give two readings.

    def cells(self, line):
        return len(re.split(r'(?<!\\)\|', line.strip())) - 2

    def assert_tables_aligned(self, out):
        blocks, block = [], []
        for line in out.split('\n') + ['']:
            if line.startswith('|'):
                block.append(line)
            elif block:
                blocks.append(block)
                block = []
        for block in blocks:
            self.assertEqual(len({self.cells(line) for line in block}), 1, block)
        return blocks

    def test_markdown_two_readings_exact_rows(self):
        self.put([event('a', tokens=WRITES)])
        out = self.command('--format', 'markdown')[1]
        self.assertIn('\n\nTwo readings, not a range: the first amount is the split in the cheapest reading of each event and the second '
                      'in the dearest; a share is taken within its own reading, so it is not a bound.\n\n## u1\n\n', out)
        self.assertIn('| Category | Tokens | At minimum | Share | At maximum | Share |\n| --- | ---: | --- | --- | --- | --- |\n'
                      '| Fresh input | 300000 | 0.900000 | 0.205479 | 0.900000 | 0.178042 |\n'
                      '| Cache read | 100000 | 0.030000 | 0.006849 | 0.030000 | 0.005935 |\n'
                      '| Cache write | 600000 | 2.700000 | 0.616438 | 3.375000 | 0.667656 |\n'
                      '| Output | 50000 | 0.750000 | 0.171233 | 0.750000 | 0.148368 |\n'
                      '| Total | 1050000 | 4.380000 | - | 5.055000 | - |\n', out)
        self.assertIn('| test | flat | u1 | 0.900000 | 0.030000 | 2.700000 at min, 3.375000 at max | 0.750000 | 4.380000 at min, 5.055000 at max |\n', out)
        self.assert_tables_aligned(out)

    def test_markdown_one_reading_form_and_aligned_tables(self):
        self.put([event('a', 'pipe|model\nx', Tokens(M, 0, 0, 0), provider='p|q'), event('b', 'other', Tokens(500, 100, 50, 7), at=1)])
        book = {**BOOK, 'models': {**BOOK['models'], 'pipe|model\nx': {'unit': 'u|1', 'tiers': [{'input': 1, 'read': 1, 'output': 1}]}}}
        self.store.put_config({'sources': [{'name': 'test'}], 'prices': book})
        out = self.command('--format', 'markdown')[1]
        self.assertNotIn('Two readings', out)
        self.assertNotIn('At minimum', out)
        self.assertEqual([len(b) for b in self.assert_tables_aligned(out)], [7, 7, 4])

    def test_a_null_share_at_one_end_hides_nothing(self):
        self.put([event('z', 'zerolow', Tokens(M, 0, M, 0))])
        result = self.breakdown()
        total = next(t for t in result['totals'] if t['unit'] == 'u3')
        self.assertEqual((total['total']['known_min'], total['total']['known_max']), ('0', '2'))
        write = total['categories']['cache_write']
        self.assertEqual((write['share_at_min'], write['share_at_max']), (None, '1'))
        self.assertEqual(total['categories']['fresh_input']['share_at_max'], '0')
        group = result['groups'][0]['estimates'][0]['categories']['cache_write']
        self.assertEqual((group['share_at_min'], group['share_at_max']), (None, '1'))
        out = self.command('--format', 'markdown')[1]
        self.assertIn('| Cache write | 1000000 | 0.000000 | - | 2.000000 | 1.000000 |\n', out)
        self.assertIn('| Fresh input | 0 | 0.000000 | - | 0.000000 | 0.000000 |\n', out)
        self.assertIn('| Total | 1000000 | 0.000000 | - | 2.000000 | - |\n', out)

    def test_an_aggregate_outside_every_tier_bound_is_priced_over_all_tiers(self):
        e = event('agg', 'overlap', Tokens(5 * M, 500000, 300000, 700), **AGGREGATE)
        quote, split = value(e, BOOK), category_costs(e, BOOK)
        self.assertIsNotNone(quote)
        self.assertEqual((split[:3], sum(split[3].values()), sum(split[4].values())), (quote, quote[1], quote[2]))
        self.put([e])
        self.assert_adds_up(self.breakdown())

    def test_default_write_rates_are_the_input_rate(self):
        e = event('n', 'nowrite', Tokens(M, 0, M // 2, 0, None, M // 4, 0))
        split = category_costs(e, BOOK)
        for end in split[3:]:
            self.assertEqual(end['cache_write'], Decimal('1'))  # 500,000 writes at the input rate 2, not the read rate 5.
        self.assertEqual((split[1], split[2]), (Decimal('2'), Decimal('2')))

    def test_a_unit_sums_the_tokens_of_all_its_groups(self):
        self.put([event('a', tokens=Tokens(1000, 100, 50, 10)), event('b', 'tiered', Tokens(2000, 200, 70, 20), at=1),
                  event('c', 'flat', Tokens(3000, 300, 30, 30), provider='alpha', at=2)])
        result = self.breakdown()
        self.assertEqual(len(result['groups']), 3)
        self.assertEqual({n: c['tokens'] for n, c in result['totals'][0]['categories'].items()},
                         {'fresh_input': 850 + 1730 + 2670, 'cache_read': 600, 'cache_write': 150, 'output': 60})
        self.assert_adds_up(result)

    def test_markdown_flags_incomplete(self):
        self.put([event('a'), event('b', 'mystery', at=1)])
        out = self.command('--format', 'markdown')[1]
        self.assertIn('Status: ready_with_missing_metrics; unpriced events: 1; complete: no (known amounts only).\n', out)

    def test_cli_refuses_group_by_and_defaults_to_json(self):
        self.put([event('a')])
        code, out, err = self.command('--group-by', 'repo')
        self.assertEqual((code, out), (2, ''))
        self.assertIn('unrecognized arguments: --group-by repo', err)
        for args in (('--labels', 'x'), ('--acknowledgments', 'x'), ('--label', 'x')):
            code, out, err = self.command(*args)
            self.assertEqual((code, out), (2, ''))
            self.assertIn(f'unrecognized arguments: {args[0]} x', err)
        code, out, err = self.command('--format', 'text')
        self.assertEqual((code, out), (2, ''))
        self.assertIn("invalid choice: 'text'", err)
        code, out, err = self.command()
        self.assertEqual((code, err), (0, ''))
        self.assertEqual(json.loads(out)['schema'], 'workflow_auditor.categories.v1')
        self.assertEqual(list(json.loads(out)), ['schema', 'status', 'selection', 'price_basis', 'unpriced_events', 'omitted',
                                                 'complete', 'totals', 'groups', 'interpretation'])
        self.assertEqual(json.loads(out)['interpretation'], list(BREAKDOWN_INTERPRETATION))


if __name__ == '__main__':
    unittest.main()
