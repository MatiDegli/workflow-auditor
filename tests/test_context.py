from contextlib import redirect_stderr, redirect_stdout
from decimal import Decimal
from pathlib import Path
import hashlib
import io
import json
import subprocess
import sys
import tempfile
import unittest

from workflow_auditor.cli import main, markdown
from workflow_auditor.model import Event, Tokens, timestamp
from workflow_auditor.query import CONTEXT_INTERPRETATION, Selection, context_sizes, report
from workflow_auditor.store import Store

START = timestamp('2026-10-20T10:00:00Z')
RATES = {'input': 1, 'read': 0, 'output': 0}
BOOK = {'as_of': '2026-10-22', 'source': 'synthetic test rates, not a provider price',
        'models': {'exact': {'unit': 'u1', 'tiers': [RATES]},
                   # Unknown cache-write TTL: the low rate bounds below, the high rate above.
                   'ranged': {'unit': 'u1', 'tiers': [{**RATES, 'write_5m': 1, 'write_1h': 3}]},
                   'zero-low': {'unit': 'u1', 'tiers': [{**RATES, 'write_5m': 0, 'write_1h': 2}]},
                   'free': {'unit': 'u1', 'tiers': [{'input': 0, 'read': 0, 'output': 0}]},
                   'other': {'unit': 'u2', 'tiers': [RATES]}}}
MILLION = 10 ** 6
RANGED = Tokens(2 * MILLION, 0, MILLION, 0)  # 'ranged' quotes it 2 to 4.
WRITE = Tokens(MILLION, 0, MILLION, 0)  # 'zero-low' quotes it 0 to 2.
AGGREGATE = dict(time_kind='aggregate', at=None, start=START, end=START + 3600,
                 activity_start=None, activity_end=None, activity_basis=None)
TITLE = '# Context size per request\n\n'
HELD = 'events of runs listed in aggregate_detail_overlaps'  # The Markdown words of the third count.
COUNTS = f'Threshold: 200000 tokens; requests: 0; above the threshold: 0; excluded: 0 aggregate events, 0 events of unknown input size, 0 {HELD}; unpriced events: 0.\n'
TABLE = ('| Provider | Model | Basis | Requests | p50 | p90 | p99 | Max | Above | Share above |\n'
         '| --- | --- | --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |\n')
NO_REQUEST = 'No request with a known input size in this selection.\n'
LOWER_BOUNDS = '; complete: no (known amounts only: lower bounds).\n'
NOTHING_LEFT_OUT = {'aggregate_events': 0, 'unknown_input_events': 0, 'aggregate_detail_overlap_events': 0}
RUNS_BASELINES = {  # SHA-256 of `runs` output as cli.main wrote it before the context view existed.
    'json': 'f2ead85e5b7736411f93294dfce0f02bc1c8e8e480b81c8d41f74116970a987b',
    'markdown': '3b980c8203b85227c792db10ea6b447ab9beb3b5b851389c654174bcd78a5dff'}


def sized(m):
    """m million input tokens: worth exactly m at rate 1."""
    return Tokens(m * MILLION, 0, 0, 0)


def event(key, model='exact', tokens=None, provider='test', **kw):
    """One request at START plus kw['at'] seconds, in a run of its own, unless kw names another."""
    at = START + (kw.get('at') or 0)
    return Event(**{'key': key, 'client': 'test', 'provider': provider, 'provider_basis': 'fixture', 'model': model,
                    'repo': 'repo', 'run': key, 'agent': 'root', 'parent': None, 'role': 'builder', 'role_basis': 'fixture',
                    'tokens': sized(1) if tokens is None else tokens, 'time_kind': 'point', 'at': at,
                    'activity_start': at, 'activity_end': at + 60, 'activity_basis': 'own', **kw})


class ContextTests(unittest.TestCase):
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

    def context(self, book=None, threshold=200000, **selection):
        return context_sizes(self.store, Selection(**selection), book, threshold)

    def total(self, result, unit='u1'):
        return next(t for t in result['totals'] if t['unit'] == unit)

    def amounts(self, entry):
        """The known min and max of an amount, as Decimals."""
        return Decimal(entry['known_min']), Decimal(entry['known_max'])

    def command(self, *args):
        """The exit code (returned by main, or argparse's), stdout and stderr of one context command."""
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            try:
                code = main(['context', '--db', str(self.db), *args])
            except SystemExit as raised:
                code = raised.code
        return code, out.getvalue(), err.getvalue()

    def cli(self, *args):
        code, out, err = self.command(*args)
        self.assertEqual((code, err), (0, ''))
        return out

    def test_nearest_rank_percentiles_and_max(self):
        cases = {1: (1, 1, 1), 10: (5, 9, 10), 11: (6, 10, 11)}  # Sizes 1..n million tokens, put in reverse.
        for n, expected in cases.items():
            with self.subTest(n=n):
                self.put([event(f'e{i}', tokens=sized(i), at=i) for i in range(n, 0, -1)])
                group = self.context(threshold=0)['groups'][0]
                self.assertEqual((*[v // MILLION for v in group['percentiles'].values()], group['max'] // MILLION), (*expected, n))
                self.assertEqual(group['above_threshold'], {'requests': n, 'share_of_requests': '1'})

    def test_a_request_at_the_threshold_is_not_above(self):
        self.put([event('a', tokens=Tokens(199999, 0, 0, 0)), event('b', tokens=Tokens(200000, 0, 0, 0), at=1),
                  event('c', tokens=Tokens(200001, 0, 0, 0), at=2)])
        result = self.context()
        self.assertEqual((result['threshold'], result['groups'][0]['above_threshold']),
                         (200000, {'requests': 1, 'share_of_requests': str(Decimal(1) / 3)}))
        total = self.total(result)
        self.assertEqual((self.amounts(total['total']), self.amounts(total['above']), total['complete']),
                         ((Decimal('0.6'),) * 2, (Decimal('0.200001'),) * 2, True))
        self.assertEqual((total['share_min'], total['share_max']), (str(Decimal('0.200001') / Decimal('0.6')),) * 2)
        self.assertEqual(self.amounts(self.total(self.context(threshold=200001))['above']), (0, 0))

    def test_threshold_zero_leaves_only_empty_requests_below(self):
        self.put([event('a', tokens=Tokens(0, 0, 0, 0)), event('b', tokens=Tokens(5, 0, 0, 0), at=1),
                  event('c', tokens=Tokens(10, 0, 0, 0), at=2)])
        group = self.context(threshold=0)['groups'][0]
        self.assertEqual((group['requests'], group['percentiles'], group['max'], group['above_threshold']),
                         (3, {'p50': 5, 'p90': 10, 'p99': 10}, 10, {'requests': 2, 'share_of_requests': str(Decimal(2) / 3)}))
        self.assertEqual([json.loads(self.cli(*args))['threshold'] for args in ((), ('--threshold', '0'))], [200000, 0])

    def test_aggregates_and_unknown_sizes_are_left_out_and_counted(self):
        self.put([event('a', tokens=sized(1)), event('b', tokens=sized(3), at=1), event('c', tokens=sized(4), at=2),
                  event('total', tokens=sized(7), **AGGREGATE),  # Priced: in the total, not a request.
                  event('d', tokens=Tokens(None, 0, 0, 0), at=3), event('e', tokens=Tokens(None, None, None, None), at=4)])
        result = self.context(threshold=2 * MILLION)
        self.assertEqual((result['requests'], result['excluded'], result['unpriced_events'], [(g['model'], g['size_basis'], g['requests']) for g in result['groups']]),
                         (3, {**NOTHING_LEFT_OUT, 'aggregate_events': 1, 'unknown_input_events': 2}, 2, [('exact', 'response', 3)]))
        total = self.total(result)
        self.assertEqual((self.amounts(total['total']), self.amounts(total['above']), total['complete']), ((15,) * 2, (7,) * 2, False))
        self.assertEqual((Decimal(total['share_min']), Decimal(total['share_max'])), (Decimal(7) / 15,) * 2)

    def test_an_unpriced_model_is_sized_but_not_priced_and_breaks_complete(self):
        self.put([event('a', tokens=sized(1)), event('b', tokens=sized(3), at=1),
                  event('c', 'mystery', sized(3), at=2), event('d', 'mystery', sized(4), at=3)])
        result = self.context(threshold=2 * MILLION)
        mystery, exact = result['groups']  # More requests above the threshold, so first.
        self.assertEqual((mystery['model'], mystery['requests'], mystery['above_threshold'], mystery['estimates']),
                         ('mystery', 2, {'requests': 2, 'share_of_requests': '1'}, []))
        self.assertEqual({k: v // MILLION for k, v in mystery['percentiles'].items()}, {'p50': 3, 'p90': 4, 'p99': 4})
        self.assertEqual([(e['unit'], *self.amounts(e), *self.amounts(e['above'])) for e in exact['estimates']], [('u1', 4, 4, 3, 3)])
        total = self.total(result)
        self.assertEqual((self.amounts(total['total']), self.amounts(total['above']), total['complete'], result['unpriced_events'], result['status']),
                         ((4,) * 2, (3,) * 2, False, 2, 'ready_with_missing_metrics'))

    def test_a_zero_usage_event_is_sized_and_adds_no_estimate(self):
        """Fault: a zero-usage event is priced here, and its group names a unit the report's totals do not have."""
        self.put([event('a', tokens=Tokens(0, 0, 0, 0)), event('b', 'ranged', RANGED, at=1)])
        ranged, exact = self.context(threshold=0)['groups']  # Only the ranged request is above.
        self.assertEqual((ranged['requests'], ranged['estimates']), (1, [{'unit': 'u1', 'known_min': '2', 'known_max': '4', 'above': {'known_min': '2', 'known_max': '4'}}]))
        self.assertEqual((exact['requests'], exact['percentiles'], exact['max'], exact['estimates']), (1, {'p50': 0, 'p90': 0, 'p99': 0}, 0, []))
        self.put([event('a', tokens=Tokens(0, 0, 0, 0))])
        result = self.context()
        self.assertEqual((result['requests'], result['groups'][0]['requests'], result['groups'][0]['estimates'], result['totals'], result['unpriced_events']),
                         (1, 1, [], [], 0))

    def test_two_units_kept_apart(self):
        self.put([event('a', tokens=sized(3)), event('b', 'other', sized(2), at=1), event('c', 'other', sized(5), at=2)])
        result = self.context(threshold=2 * MILLION + 1)
        self.assertEqual(list(result['groups'][0]), ['provider', 'model', 'size_basis', 'requests', 'percentiles', 'max', 'above_threshold', 'estimates'])
        self.assertEqual(list(result['totals'][0]), ['unit', 'total', 'above', 'share_min', 'share_max', 'complete'])
        self.assertEqual([(t['unit'], self.amounts(t['total']), self.amounts(t['above']), t['share_min'], t['share_max'], t['complete']) for t in result['totals']],
                         [('u1', (3,) * 2, (3,) * 2, '1', '1', True),
                          ('u2', (7,) * 2, (5,) * 2, str(Decimal(5) / 7), str(Decimal(5) / 7), True)])
        self.assertEqual([(g['model'], g['estimates']) for g in result['groups']],
                         [('other', [{'unit': 'u2', 'known_min': '7', 'known_max': '7', 'above': {'known_min': '5', 'known_max': '5'}}]),
                          ('exact', [{'unit': 'u1', 'known_min': '3', 'known_max': '3', 'above': {'known_min': '3', 'known_max': '3'}}])])

    def test_groups_are_ordered_by_requests_above_then_p99_then_names(self):
        # (provider, model) -> (requests above the default threshold, p99 in millions), put in neither order.
        self.put([event('a', 'm-a', sized(3), provider='p-b'), event('b', 'm-a', sized(3), provider='p-b', at=1),
                  event('c', 'm-z', sized(3), provider='p-a', at=2), event('d', 'm-z', sized(3), provider='p-a', at=3),
                  event('e', 'm-d', sized(3), provider='p-a', at=4),
                  event('f', 'm-e', sized(9), provider='p-a', at=5), event('g', 'm-e', Tokens(100000, 0, 0, 0), provider='p-a', at=6),
                  event('h', 'm-b', sized(3), provider='p-a', at=7), event('i', 'm-b', sized(3), provider='p-a', at=8),
                  event('j', 'm-c', sized(4), provider='p-b', at=9), event('k', 'm-c', sized(2), provider='p-b', at=10)])
        self.assertEqual([(g['provider'], g['model'], g['above_threshold']['requests'], g['percentiles']['p99'] // MILLION) for g in self.context()['groups']],
                         [('p-b', 'm-c', 2, 4), ('p-a', 'm-b', 2, 3), ('p-a', 'm-z', 2, 3), ('p-b', 'm-a', 2, 3),
                          ('p-a', 'm-e', 1, 9), ('p-a', 'm-d', 1, 3)])

    def test_two_bases_of_one_provider_and_model_are_kept_apart_and_ordered(self):
        """Fault: bases of one provider and model share a group or its amounts, or the basis is not the last sort key."""
        # Keys, so also insertion order: router_request, response, counter_delta.
        self.put([event('a', tokens=sized(3), unit='router_request'), event('b', tokens=sized(3), unit='response', at=1),
                  event('c', tokens=sized(3), unit='counter_delta', at=2), event('d', tokens=sized(3), unit='counter_delta', at=3)])
        self.assertEqual([(g['provider'], g['model'], g['size_basis'], g['requests'], g['above_threshold']['requests'], g['estimates'][0]['known_min']) for g in self.context()['groups']],
                         [('test', 'exact', 'counter_delta', 2, 2, '6'), ('test', 'exact', 'response', 1, 1, '3'), ('test', 'exact', 'router_request', 1, 1, '3')])

    def test_empty_selection(self):
        self.put([])
        result = self.context()
        self.assertEqual(list(result), ['schema', 'status', 'selection', 'price_basis', 'threshold', 'requests', 'excluded',
                                        'unpriced_events', 'omitted', 'complete', 'groups', 'totals', 'interpretation'])
        self.assertEqual((result['schema'], result['status'], result['requests'], result['excluded'], result['unpriced_events'], result['groups'], result['totals'], result['complete'], result['interpretation']),
                         ('workflow_auditor.context.v1', 'ready', 0, NOTHING_LEFT_OUT, 0, [], [], True, list(CONTEXT_INTERPRETATION)))
        self.assertEqual(json.loads(self.cli()), json.loads(json.dumps(result)))
        self.assertEqual(self.cli('--format', 'markdown'), TITLE + COUNTS + '\n' + NO_REQUEST)

    def test_the_top_level_complete_is_there_with_empty_totals(self):
        """Fault: with no priced unit, nothing says whether the selection is complete."""
        self.put([event('a', 'mystery', sized(3))])
        self.assertEqual((self.context()['totals'], self.context()['complete']), ([], False))
        self.put([event('a', tokens=Tokens(0, 0, 0, 0))])
        self.assertEqual((self.context()['complete'], self.context()['totals'], self.context()['unpriced_events']), (True, [], 0))
        self.put([event('a', tokens=sized(3))])
        result = self.context()
        self.assertEqual((result['complete'], result['complete'] == self.total(result)['complete']), (True, True))

    def test_markdown_without_a_request_still_shows_the_totals(self):
        self.put([event('total', tokens=sized(7), **AGGREGATE)])  # Priced: in the total, and no request.
        self.assertEqual(self.cli('--format', 'markdown'), TITLE
                         + f'Threshold: 200000 tokens; requests: 0; above the threshold: 0; excluded: 1 aggregate event, 0 events of unknown input size, 0 {HELD}; unpriced events: 0.\n\n'
                         '- u1: total 7.000000; above the threshold: 0.000000; share 0.000000' + LOWER_BOUNDS + '\n' + NO_REQUEST)

    def test_partial_status_or_a_crossing_aggregate_is_never_complete(self):
        self.put([event('a', tokens=sized(3))])
        self.assertTrue(self.total(self.context())['complete'])
        self.store.set_import_state('running')
        result = self.context()
        self.assertEqual((result['status'], result['unpriced_events'], result['excluded'], self.total(result)['complete']),
                         ('partial', 0, NOTHING_LEFT_OUT, False))
        self.store.set_import_state('complete')
        self.put([event('a', tokens=sized(3)), event('cross', tokens=sized(7), **{**AGGREGATE, 'start': START - 100, 'end': START + 100})])
        crossing = self.context(since=START)
        self.assertEqual((crossing['omitted']['aggregate_crosses_boundary'], crossing['excluded'], self.total(crossing)['complete']),
                         (1, NOTHING_LEFT_OUT, False))

    def test_events_the_report_withholds_are_counted_and_in_no_amount(self):
        """Fault: a held-back detailed request is sized or priced here while the report keeps it out of its totals, or is left out uncounted.

        Two requests and one aggregate are held back, so 3: the count is of either time kind."""
        self.put([event('a', tokens=sized(3), run='both'), event('b', tokens=sized(9), run='both', at=1),
                  event('total', tokens=sized(7), run='both', **AGGREGATE), event('c', tokens=sized(1), at=2)])
        result = self.context()
        self.assertEqual((result['status'], result['requests'], result['excluded'], self.amounts(self.total(result)['total']), self.amounts(self.total(result)['above']), self.total(result)['complete'], result['complete']),
                         ('partial', 1, {**NOTHING_LEFT_OUT, 'aggregate_detail_overlap_events': 3}, (1,) * 2, (1,) * 2, False, False))
        self.assertIn(f'excluded: 0 aggregate events, 0 events of unknown input size, 3 {HELD}; unpriced events: 0.\n', self.cli('--format', 'markdown'))

    def test_only_the_overlapping_model_of_a_run_is_held_back(self):
        """Fault: the overlap is keyed by provider and run, so the other model of the same run is left out too."""
        self.put([event('a', 'exact', sized(3), run='shared'), event('b', 'other', sized(5), run='shared', at=1),
                  event('total', 'other', sized(7), run='shared', **AGGREGATE)])
        result = self.context()
        self.assertEqual((result['requests'], result['excluded'], [(g['model'], g['size_basis']) for g in result['groups']], [(t['unit'], *self.amounts(t['total'])) for t in result['totals']]),
                         (1, {**NOTHING_LEFT_OUT, 'aggregate_detail_overlap_events': 2}, [('exact', 'response')], [('u1', 3, 3)]))

    def test_shares_over_a_zero_total_are_null_and_never_above_one(self):
        self.put([event('a', 'free', sized(3))])  # Known estimate 0 to 0.
        total = self.total(self.context())
        self.assertEqual((total['share_min'], total['share_max']), (None, None))
        self.put([event('a', 'zero-low', WRITE)])  # Known estimate 0 to 2: no upper share.
        total = self.total(self.context(threshold=0))
        self.assertEqual((self.amounts(total['total']), self.amounts(total['above']), total['share_min'], total['share_max']), ((0, 2), (0, 2), '0', None))
        self.put([event('a', 'ranged', RANGED), event('b', 'zero-low', WRITE, at=1)])  # 2 to 4 above the threshold, then 0 to 2 below.
        total = self.total(self.context(threshold=1500000))
        self.assertEqual((self.amounts(total['total']), self.amounts(total['above']), total['share_min'], total['share_max']), ((2, 6), (2, 4), str(Decimal(1) / 3), '1'))

    def test_a_groups_maximum_sums_the_maxima(self):
        """Fault: a group's maximum, or the maximum above the threshold, adds the minima."""
        below = Tokens(MILLION, 0, MILLION, 0)  # 'ranged' quotes it 1 to 3: below the threshold.
        self.put([event('a', 'ranged', RANGED), event('b', 'ranged', RANGED, at=1), event('c', 'ranged', below, at=2)])
        [entry] = self.context(threshold=1500000)['groups'][0]['estimates']
        self.assertEqual((self.amounts(entry), self.amounts(entry['above'])), ((5, 11), (4, 8)))

    def test_markdown_totals_lines_show_ranges_and_an_unknown_share(self):
        """Fault: a totals line shows only the minimum of a ranged amount, or a number for an unknown share."""
        self.put([event('a', 'ranged', RANGED), event('b', 'zero-low', WRITE, at=1)])  # 2 to 4 above the threshold, then 0 to 2 below.
        self.assertIn('- u1: total 2.000000–6.000000; above the threshold: 2.000000–4.000000; share 0.333333–1.000000; complete: yes.\n', markdown(self.context(threshold=1500000)))
        self.put([event('a', 'free', sized(3))])  # Known estimate 0 to 0: no share.
        self.assertIn('- u1: total 0.000000; above the threshold: 0.000000; share unknown; complete: yes.\n', markdown(self.context()))

    def test_keys_agree_with_the_report(self):
        self.put([event('a', tokens=sized(3)), event('b', 'other', sized(5), at=1), event('c', 'mystery', sized(2), at=2),
                  event('total', tokens=sized(7), **AGGREGATE)])
        result, whole = self.context(threshold=2 * MILLION), report(self.store, Selection())
        self.assertEqual([t['total'] for t in result['totals']], [{k: q[k] for k in ('known_min', 'known_max')} for q in whole['summary']['list_estimates']])
        self.assertEqual((result['status'], result['selection'], result['price_basis'], result['unpriced_events'], result['omitted']),
                         (whole['status'], whole['selection'], whole['price_basis'], whole['summary']['unpriced_events'], whole['coverage']['omitted']))
        cli = json.loads(self.cli('--threshold', '2000000'))
        self.assertEqual((cli['groups'], cli['totals'], cli['interpretation']), (result['groups'], result['totals'], list(CONTEXT_INTERPRETATION)))
        self.assertEqual((json.loads(self.cli('--model', 'exact'))['omitted']['filters'], self.context(models=('exact',))['requests']), (2, 1))

    def test_the_interpretation_says_what_a_sized_event_is(self):
        """Fault: the output still calls every point event a request without saying what the event is."""
        text = ' '.join(CONTEXT_INTERPRETATION)
        for words in ('counter_delta', 'cumulative counter', 'one reading per request', 'per iteration', 'billedInputTokens',
                      'aggregate_detail_overlaps', 'neither the sizes nor the totals'):
            self.assertIn(words, text)

    def test_prices_change_the_amounts_and_never_the_sizes(self):
        self.put([event('a', tokens=sized(1)), event('b', tokens=sized(3), at=1), event('c', 'mystery', sized(2), at=2)])
        path = Path(self.tmp.name) / 'book.json'
        path.write_text(json.dumps({'as_of': '2026-12-20', 'models': {'exact': {'unit': 'u2', 'tiers': [{**RATES, 'input': 5}]},
                                                                       'mystery': {'unit': 'u2', 'tiers': [RATES]}}}))
        before, after = (json.loads(self.cli('--threshold', '2000000', *extra)) for extra in ((), ('--prices', str(path))))
        sizes = lambda r: [(g['model'], g['requests'], g['percentiles'], g['max'], g['above_threshold']) for g in r['groups']]
        self.assertEqual(sizes(before), sizes(after))
        read = lambda r: [(t['unit'], *self.amounts(t['total']), *self.amounts(t['above']), t['complete']) for t in r['totals']]
        self.assertEqual((read(before), read(after)), ([('u1', 4, 4, 3, 3, False)], [('u2', 22, 22, 15, 15, True)]))
        self.assertEqual((after['price_basis']['as_of'], after['price_basis']['revaluation_override']), ('2026-12-20', True))

    def test_cli_refuses_a_negative_or_non_integer_threshold(self):
        self.put([event('a', tokens=sized(3))])
        refused = '{"error": "ValueError", "message": "--threshold must be a non-negative integer of tokens"}\n'
        for bad in (['--threshold', '-1'], ['--threshold=-1']):
            with self.subTest(bad=bad):
                self.assertEqual(self.command(*bad), (2, '', refused))
        for bad in ('abc', '1.5', ''):
            with self.subTest(bad=bad):
                code, out, err = self.command('--threshold', bad)
                self.assertEqual((code, out, err.startswith('usage:')), (2, '', True))  # argparse's own message.
        for bad in (-1, 2.5, True, '5'):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                self.context(threshold=bad)

    def test_cli_takes_the_options_of_runs_and_json_or_markdown_only(self):
        self.put([event('a', 'modèle-é', sized(3), provider='fournisseur')])
        for option in (['--group-by', 'model'], ['--format', 'text'], ['--acknowledgments', 'x'], ['--labels', 'x'], ['--top', '3']):
            with self.subTest(option=option):
                code, out, err = self.command(*option)
                self.assertEqual((code, out, err.startswith('usage:')), (2, '', True))
        out = Path(self.tmp.name) / 'context.md'
        self.assertEqual(self.cli('--format', 'markdown', '--output', str(out)), '')
        self.assertIn('| fournisseur | modèle-é | response | 1 | 3000000 | 3000000 | 3000000 | 3000000 | 1 | 1.000000 |\n', out.read_bytes().decode('utf-8'))
        done = subprocess.run([sys.executable, '-m', 'workflow_auditor', 'context', '--db', str(self.db)], capture_output=True, text=True, check=True,
                              cwd=Path(__file__).resolve().parent.parent)
        self.assertEqual(json.loads(done.stdout)['schema'], 'workflow_auditor.context.v1')

    def test_the_markdown_table_has_one_delimiter_cell_per_column(self):
        header, delimiter = TABLE.splitlines()
        self.assertEqual(header.count('|'), delimiter.count('|'))

    def test_markdown_lists_the_counts_the_totals_then_the_groups(self):
        self.put([event('a', tokens=sized(1)), event('b', tokens=sized(3), at=1), event('c', 'other', sized(2), at=2), event('d', 'mystery', sized(4), at=3)])
        self.assertEqual(markdown(self.context(threshold=2 * MILLION)), TITLE
                         + f'Threshold: 2000000 tokens; requests: 4; above the threshold: 2; excluded: 0 aggregate events, 0 events of unknown input size, 0 {HELD}; unpriced events: 1.\n\n'
                         '- u1: total 4.000000; above the threshold: 3.000000; share 0.750000' + LOWER_BOUNDS
                         + '- u2: total 2.000000; above the threshold: 0.000000; share 0.000000' + LOWER_BOUNDS + '\n'
                         + TABLE
                         + '| test | mystery | response | 1 | 4000000 | 4000000 | 4000000 | 4000000 | 1 | 1.000000 |\n'
                         + '| test | exact | response | 2 | 1000000 | 3000000 | 3000000 | 3000000 | 1 | 0.500000 |\n'
                         + '| test | other | response | 1 | 2000000 | 2000000 | 2000000 | 2000000 | 0 | 0.000000 |\n')
        self.put([event('a', tokens=sized(1))])
        self.assertEqual(markdown(self.context()), TITLE
                         + f'Threshold: 200000 tokens; requests: 1; above the threshold: 1; excluded: 0 aggregate events, 0 events of unknown input size, 0 {HELD}; unpriced events: 0.\n\n'
                         '- u1: total 1.000000; above the threshold: 1.000000; share 1.000000; complete: yes.\n\n'
                         + TABLE + '| test | exact | response | 1 | 1000000 | 1000000 | 1000000 | 1000000 | 1 | 1.000000 |\n')

    def test_markdown_keeps_names_inside_their_cells(self):
        self.put([event('a', 'x|y\nz', sized(3), provider='p\\1\r', unit='we|ird\nu'), event('b', 'plain', sized(2), at=1)])
        text = markdown(self.context())
        rows = [line for line in text.split('\n') if line.startswith('| ') and 'Provider' not in line and '---' not in line]
        self.assertEqual(len(rows), 2)
        self.assertIn('\n| p\\\\1&#13; | x\\|y&#10;z | we\\|ird&#10;u | 1 | 3000000 | 3000000 | 3000000 | 3000000 | 1 | 1.000000 |\n', text)
        self.assertTrue(all(len(line.replace('\\|', '').split('|')) == 12 for line in rows))

    def test_runs_keeps_its_bytes(self):
        """Fault: a helper moved for the context view, or a parser option it shares, moves a byte of `runs`."""
        self.put([event('a', tokens=sized(2), run='run|1'), event('b', 'ranged', RANGED, at=1, run='plain'),
                  event('c', 'other', sized(3), at=2, run='run-é'), event('d', 'mystery', sized(4), at=3, run='m')])
        for fmt, expected in RUNS_BASELINES.items():
            out = io.StringIO()
            with redirect_stdout(out):
                self.assertEqual(main(['runs', '--db', str(self.db), '--format', fmt]), 0)
            with self.subTest(fmt=fmt):
                self.assertEqual(hashlib.sha256(out.getvalue().encode()).hexdigest(), expected)


if __name__ == '__main__':
    unittest.main()
