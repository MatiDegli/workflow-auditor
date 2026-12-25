from contextlib import redirect_stderr, redirect_stdout
from decimal import Decimal
from pathlib import Path
import io
import json
import tempfile
import unittest

from workflow_auditor.cli import main, markdown
from workflow_auditor.model import Event, Tokens, timestamp
from workflow_auditor.query import Selection, report, run_ranking
from workflow_auditor.store import Store

START = timestamp('2026-10-20T10:00:00Z')
RATES = {'input': 1, 'read': 0, 'output': 0}
BOOK = {'as_of': '2026-10-22', 'source': 'synthetic test rates, not a provider price',
        'models': {'exact': {'unit': 'u1', 'tiers': [RATES]},
                   # Unknown cache-write TTL: the low rate bounds below, the high rate above.
                   'ranged': {'unit': 'u1', 'tiers': [{**RATES, 'write_5m': 1, 'write_1h': 3}]},
                   'free': {'unit': 'u1', 'tiers': [{'input': 0, 'read': 0, 'output': 0}]},
                   'zero-low': {'unit': 'u1', 'tiers': [{'input': 0, 'read': 0, 'output': 0, 'write_5m': 0, 'write_1h': 2}]},
                   'other': {'unit': 'u2', 'tiers': [RATES]}}}
MILLION = 10 ** 6
ZERO = Tokens(0, 0, 0, 0)


def priced(m):
    """Known list estimate exactly m (in the unit's rate) for model 'exact'."""
    return Tokens(m * MILLION, 0, 0, 0)


def ranged(m):
    """A cache write of unknown TTL: 'ranged' quotes it from 2m to 4m."""
    return Tokens(2 * m * MILLION, 0, m * MILLION, 0)


def event(key, run, model='exact', tokens=None, repo='repo', provider='test', at=0):
    return Event(key=key, client='test', provider=provider, provider_basis='fixture', model=model,
                 repo=repo, run=run, agent='root', parent=None, role='builder', role_basis='fixture',
                 tokens=tokens or priced(1), time_kind='point', at=START + at,
                 activity_start=START + at, activity_end=START + at + 60, activity_basis='own')


def runs_of(pairs):
    """One run per (min, max) pair, in the order given: equal pairs are exact, (2m, 4m) ranged."""
    events = []
    for i, (low, high) in enumerate(pairs):
        if low == high:
            events.append(event(f'e{i}', f'r{i:02d}', tokens=priced(low), at=i))
        else:
            assert high == 2 * low and low % 2 == 0
            events.append(event(f'e{i}', f'r{i:02d}', 'ranged', ranged(low // 2), at=i))
    return events


def exact(n, *extra):
    return [(v, v) for v in range(1, n + 1)] + list(extra)


class RunsTests(unittest.TestCase):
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

    def rank(self, top=10, book=None, **selection):
        return run_ranking(self.store, Selection(**selection), book, top)

    def ranking(self, unit='u1', **kw):
        return next(r for r in self.rank(**kw)['rankings'] if r['unit'] == unit)

    def cli(self, *args, code=0):
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            if code:
                with self.assertRaises(SystemExit) as raised:
                    main(['runs', '--db', str(self.db), *args])
                self.assertEqual(raised.exception.code, code)
            else:
                self.assertEqual(main(['runs', '--db', str(self.db), *args]), 0)
        return out.getvalue(), err.getvalue()

    def test_order_and_tie_breaks(self):
        # Ids are put in an order that is neither the ranking nor the alphabet.
        self.put([event('a', 'y-range', 'ranged', ranged(1), at=1),       # 2-4
                  event('b', 'x-exact', tokens=priced(4), at=2),           # 4-4: same max, higher min
                  event('c', 'b2', tokens=priced(3), at=3), event('d', 'b1', tokens=priced(3), at=4),
                  event('e', 'z-top', tokens=priced(9), at=5)])
        top = self.ranking()['top']
        self.assertEqual([(r['rank'], r['run']) for r in top],
                         [(1, 'z-top'), (2, 'x-exact'), (3, 'y-range'), (4, 'b1'), (5, 'b2')])

    def test_total_equals_the_report_summary_exactly(self):
        self.put([event('a', 'r1', tokens=priced(3)), event('b', 'r1', 'ranged', ranged(1), at=1),
                  event('c', 'r2', 'other', priced(5), at=2), event('d', 'r3', 'mystery', priced(2), at=3),
                  event('e', 'r3', tokens=priced(7), at=4), event('f', 'zero-run', tokens=ZERO, at=5),
                  event('g', 'r4', tokens=Tokens(1234567, 0, 0, 89), at=6)])
        result = self.rank()
        summary = {q['unit']: q for q in report(self.store, Selection())['summary']['list_estimates']}
        self.assertEqual([r['unit'] for r in result['rankings']], ['u1', 'u2'])
        for ranking in result['rankings']:
            quote = summary[ranking['unit']]
            self.assertEqual(ranking['total'], {'known_min': quote['known_min'], 'known_max': quote['known_max']})
        self.assertEqual(Decimal(result['rankings'][0]['total']['known_min']), Decimal(12) + Decimal(1234567) / MILLION)
        self.assertEqual(result['runs'], 5)
        self.assertEqual(result['runs_without_priced_events'], 1)  # The zero-usage run.

    def test_nearest_rank_percentiles(self):
        cases = {1: ([(6, 12)], {'p50': (6, 12), 'p90': (6, 12), 'p99': (6, 12)}),
                 10: (exact(9, (6, 12)),
                      {'p50': (5, 5), 'p90': (8, 9), 'p99': (9, 12)}),
                 11: (exact(10, (6, 12)), {'p50': (6, 6), 'p90': (9, 10), 'p99': (10, 12)})}
        for n, (runs, expected) in cases.items():
            with self.subTest(n=n):
                self.put(runs_of(runs))
                got = self.ranking()['percentiles']
                self.assertEqual({k: (Decimal(v['known_min']), Decimal(v['known_max'])) for k, v in got.items()}, expected)

    def test_costliest_tenth(self):
        cases = {1: ([(6, 12)], 1, 6, 12, Decimal(6) / 12, Decimal(1)),  # 12 / 6 is capped at 1.
                 10: (exact(9, (6, 12)), 1, 9, 12, Decimal(9) / 57, Decimal(12) / 51),
                 11: (exact(10, (6, 12)), 2, 19, 22, Decimal(19) / 67, Decimal(22) / 61)}
        for n, (runs, k, low, high, share_min, share_max) in cases.items():
            with self.subTest(n=n):
                self.put(runs_of(runs))
                tenth = self.ranking()['costliest_tenth']
                self.assertEqual((tenth['runs'], Decimal(tenth['known_min']), Decimal(tenth['known_max'])), (k, low, high))
                self.assertEqual((Decimal(tenth['share_min']), Decimal(tenth['share_max'])), (share_min, share_max))
        self.assertEqual(Decimal(self.ranking()['costliest_tenth']['share_max']), Decimal(22) / 61)

    def test_shares_are_null_when_a_total_is_zero(self):
        self.put([event('a', 'r1', 'free', priced(5))])  # Known estimate 0 to 0.
        tenth = self.ranking()['costliest_tenth']
        self.assertEqual((tenth['share_min'], tenth['share_max']), (None, None))
        self.put([event('a', 'r1', 'zero-low', Tokens(MILLION, 0, MILLION, 0))])  # Known estimate 0 to 2.
        tenth = self.ranking()['costliest_tenth']
        self.assertEqual((Decimal(tenth['known_min']), Decimal(tenth['known_max'])), (0, 2))
        self.assertEqual((Decimal(tenth['share_min']), tenth['share_max']), (0, None))

    def test_unpriced_events_rank_as_a_lower_bound_and_unpriced_only_runs_do_not(self):
        self.put([event('a', 'clean', tokens=priced(5)),
                  event('b', 'mixed', tokens=priced(3), at=1), event('c', 'mixed', 'mystery', priced(9), at=2),
                  event('d', 'only-unpriced', 'mystery', priced(4), at=3)])
        result = self.rank()
        ranking = result['rankings'][0]
        self.assertEqual((ranking['ranked_runs'], ranking['runs_with_unpriced_events']), (2, 1))
        self.assertFalse(ranking['complete'])
        self.assertEqual({r['run']: (r['events'], r['priced_events'], r['unpriced_events']) for r in ranking['top']},
                         {'clean': (1, 1, 0), 'mixed': (2, 1, 1)})
        self.assertEqual(result['runs'], 3)
        self.assertEqual(result['runs_without_priced_events'], 1)
        self.put([event('a', 'clean', tokens=priced(5)), event('b', 'clean-too', tokens=priced(3), at=1)])
        self.assertTrue(self.ranking()['complete'])

    def test_repos_providers_and_models_of_a_run(self):
        self.put([event('a', 'r', 'ranged', ranged(1)), event('b', 'r', 'exact', priced(1), at=1),
                  event('c', 'r', 'exact', priced(1), at=2, repo='other-repo', provider='other-provider')])
        row = self.ranking()['top'][0]
        self.assertEqual((row['repos'], row['providers'], row['models']),
                         (['other-repo', 'repo'], ['other-provider', 'test'], ['exact', 'ranged']))
        self.put([event('a', 'r', 'ranged', ranged(1)), event('b', 'r', 'exact', priced(1), at=1)])
        row = self.ranking()['top'][0]
        self.assertEqual((row['repos'], row['providers'], row['models']), (['repo'], ['test'], ['exact', 'ranged']))

    def test_top_limits_the_list_only(self):
        self.put(runs_of(exact(5)))
        for top, listed in ((0, 0), (3, 3), (10, 5)):
            ranking = self.ranking(top=top)
            self.assertEqual((len(ranking['top']), ranking['ranked_runs']), (listed, 5))
            self.assertEqual(Decimal(ranking['total']['known_max']), 15)
        self.assertEqual([r['run'] for r in self.ranking(top=3)['top']], ['r04', 'r03', 'r02'])
        out, _ = self.cli('--top', '3')
        self.assertEqual(len(json.loads(out)['rankings'][0]['top']), 3)
        out, _ = self.cli()
        self.assertEqual(len(json.loads(out)['rankings'][0]['top']), 5)
        err = io.StringIO()
        with redirect_stderr(err), redirect_stdout(io.StringIO()):
            self.assertEqual(main(['runs', '--db', str(self.db), '--top=-1']), 2)
        self.assertEqual(json.loads(err.getvalue())['error'], 'ValueError')
        with self.assertRaises(ValueError):
            self.rank(top=-1)

    def test_markdown_keeps_run_values_inside_the_table_cell(self):
        self.put([event('a', 'x|y\nz', 'exact', priced(2), repo='r|1'), event('b', 'plain', 'ranged', ranged(1), at=1)])
        text = markdown(self.rank(activity='buckets'))
        rows = [line for line in text.split('\n') if line.startswith('| ') and 'Rank' not in line and '---' not in line]
        self.assertEqual(len(rows), 2)
        self.assertIn('x\\|y&#10;z', rows[0] if 'x' in rows[0] else rows[1])
        self.assertTrue(all(len(line.replace('\\|', '').split('|')) == 9 for line in rows))
        self.assertTrue(text.startswith('# Runs ranked by list estimate\n'))
        self.assertIn('## u1', text)
        self.assertIn('2.000000', text)
        self.assertIn('2.000000–4.000000', text)  # A range, against a single exact value above.
        self.assertTrue(text.endswith(self.rank()['interpretation'] + '\n'))

    def test_markdown_empty_case(self):
        self.put([])
        self.assertEqual(self.rank()['rankings'], [])
        self.assertIn('No priced run in this selection.', markdown(self.rank()))

    def test_cli_options_and_output_encoding(self):
        self.put([event('a', 'run-é', tokens=priced(2))])
        self.cli('--group-by', 'run', code=2)
        self.cli('--format', 'text', code=2)
        self.cli('--format', 'auto', code=2)
        out = Path(self.tmp.name) / 'runs.json'
        stdout, _ = self.cli('--output', str(out))
        self.assertEqual(stdout, '')
        text = out.read_bytes().decode('utf-8')
        self.assertIn('run-é', text)
        self.assertEqual(json.loads(text)['schema'], 'workflow_auditor.runs.v1')
        md = Path(self.tmp.name) / 'runs.md'
        self.cli('--format', 'markdown', '--output', str(md))
        self.assertIn('run-é', md.read_bytes().decode('utf-8'))

    def test_complete_is_about_the_whole_selection(self):
        # An unpriced-only run beside a clean run: the known amounts are lower bounds.
        self.put([event('a', 'clean', tokens=priced(5)), event('b', 'only-unpriced', 'mystery', priced(4), at=1)])
        self.assertFalse(self.ranking()['complete'])
        # An unpriced event in a run priced only in u2 leaves u1 incomplete too, and the value is shared.
        self.put([event('a', 'clean', tokens=priced(5)), event('b', 'x', 'other', priced(2), at=1),
                  event('c', 'x', 'mystery', priced(1), at=2)])
        self.assertEqual({r['unit']: r['complete'] for r in self.rank()['rankings']}, {'u1': False, 'u2': False})
        # One run fully priced in two units: complete in both.
        self.put([event('a', 'both', tokens=priced(5)), event('b', 'both', 'other', priced(2), at=1)])
        self.assertEqual({r['unit']: r['complete'] for r in self.rank()['rankings']}, {'u1': True, 'u2': True})
        # An aggregate crossing the window boundary is withheld, so the amounts are not the selection.
        crossing = event('c', 'agg', tokens=priced(7), at=0)
        crossing = Event(**{**{f: getattr(crossing, f) for f in Event.__dataclass_fields__},
                            'time_kind': 'aggregate', 'at': None, 'start': START, 'end': START + 3600,
                            'activity_start': None, 'activity_end': None, 'activity_basis': None})
        self.put([event('a', 'inside', tokens=priced(5), at=100), crossing])
        window = dict(since=START + 50, until=START + 1000)
        self.assertEqual(self.rank(**window)['omitted']['aggregate_crosses_boundary'], 1)
        self.assertFalse(self.ranking(**window)['complete'])
        self.assertTrue(self.ranking()['complete'])
        # A partial status, here an import that did not finish, is never complete, though every event is priced;
        # the row then shows the report's withheld agent-hours, not its known subtotal.
        self.put([event('a', 'clean', tokens=priced(5))])
        self.store.set_import_state('running')
        result, whole = self.rank(), report(self.store, Selection(group_by=('run',)))
        self.assertEqual((result['status'], result['unpriced_events']), ('partial', 0))
        self.assertFalse(result['rankings'][0]['complete'])
        self.assertIsNone(result['rankings'][0]['top'][0]['agent_hours'])
        self.assertGreater(whole['groups'][0]['activity']['known_agent_hours'], 0)

    def test_zero_usage_event_is_not_an_unpriced_event(self):
        self.put([event('a', 'r', tokens=priced(3)), event('b', 'r', 'mystery', ZERO, at=1)])
        ranking = self.ranking()
        self.assertEqual(ranking['runs_with_unpriced_events'], 0)
        self.assertTrue(ranking['complete'])

    def test_rows_and_keys_agree_with_the_report(self):
        self.put([event('a', 'r1', tokens=priced(3)), event('b', 'r1', tokens=priced(1), at=700),
                  event('c', 'r2', 'mystery', priced(2), at=1), event('d', 'r3', 'ranged', ranged(1), at=2)])
        result, whole = self.rank(), report(self.store, Selection(group_by=('run',)))
        hours = {g['group']['run']: g['activity']['agent_hours'] for g in whole['groups']}
        self.assertEqual({r['run']: r['agent_hours'] for r in result['rankings'][0]['top']},
                         {run: hours[run] for run in ('r1', 'r3')})
        self.assertGreater(hours['r1'], 0)
        self.assertEqual(result['unpriced_events'], whole['summary']['unpriced_events'])
        self.assertEqual(result['unpriced_events'], 1)
        self.assertEqual(result['omitted'], whole['coverage']['omitted'])

    def test_markdown_cells_amounts_and_endings(self):
        self.put([event('a', 'c\rd', tokens=priced(2)), event('b', 'a\\|b', 'ranged', ranged(1), at=1)])
        text = markdown(self.rank())
        rows = {line.split(' | ')[1]: line for line in text.split('\n') if line.startswith('| ') and line[2].isdigit()}
        self.assertEqual(set(rows), {'c&#13;d', 'a\\\\\\|b'})
        self.assertTrue(rows['c&#13;d'].startswith('| 2 | c&#13;d | '))
        self.assertTrue(rows['c&#13;d'].endswith(' | 2.000000 |'))
        self.assertTrue(rows['a\\\\\\|b'].endswith(' | 2.000000–4.000000 |'))
        self.assertIn('; complete: yes.\n', text)
        self.put([event('a', 'r', tokens=priced(2)), event('b', 's', 'mystery', priced(1), at=1)])
        self.assertIn('; complete: no (known amounts only: lower bounds).\n', markdown(self.rank()))

    def test_markdown_unit_heading_and_unknown_share(self):
        book = {'as_of': '2026-10-22', 'models': {'exact': {'unit': 'u|3', 'tiers': [{'input': 0, 'read': 0, 'output': 0}]}}}
        self.put([event('a', 'r', tokens=priced(2))])
        text = markdown(self.rank(book=book))
        self.assertIn('\n## u\\|3\n', text)
        self.assertIn('costliest tenth: 1 run, share unknown;', text)
        self.assertNotIn('unknown–unknown', text)

    def test_cli_lists_ten_runs_by_default(self):
        self.put(runs_of(exact(12)))
        out, _ = self.cli()
        ranking = json.loads(out)['rankings'][0]
        self.assertEqual((len(ranking['top']), ranking['ranked_runs']), (10, 12))

    def test_report_is_unchanged_by_the_ranking(self):
        self.put([event('a', 'r1', tokens=priced(3)), event('b', 'r2', 'mystery', priced(2), at=1),
                  event('c', 'r3', tokens=ZERO, at=2)])
        before = report(self.store, Selection())
        self.rank()
        self.assertEqual(report(self.store, Selection()), before)
        result = self.rank()
        self.assertEqual(result['status'], before['status'])
        self.assertEqual(result['selection'], report(self.store, Selection(group_by=('run',)))['selection'])
        self.assertEqual(result['price_basis'], before['price_basis'])


if __name__ == '__main__':
    unittest.main()
