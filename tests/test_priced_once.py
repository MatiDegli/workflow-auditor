from collections import Counter
from contextlib import redirect_stdout
from decimal import Decimal
from pathlib import Path
from unittest import mock
import io
import os
import tempfile
import unittest

from workflow_auditor import query
from workflow_auditor.cli import main
from workflow_auditor.model import Event, Tokens, timestamp
from workflow_auditor.store import Store

START, DAY = timestamp('2026-12-01T00:00:00Z'), 86400
RATES = {'input': 1, 'read': .1, 'output': 2, 'write_5m': 3, 'write_1h': 5}
BOOK = {'models': {'flat': {'unit': 'u', 'tiers': [RATES]},
                   'tiered': {'unit': 'v', 'tiers': [{**RATES, 'max_context': 1000}, {**RATES, 'min_context': 2000, 'input': 7}]}}}
WINDOW = ['--since', '2026-12-01T00:00:00Z', '--until', '2026-12-11T00:00:00Z']
COMMANDS = {'report': ['--group-by', 'repo,model'], 'series': [*WINDOW, '--every', 'day', '--group-by', 'model'], 'runs': [], 'context': [],
            'categories': [], 'html': [],
            'compare': ['--before-start', WINDOW[1], '--before-end', '2026-12-08T00:00:00Z', '--after-start', '2026-12-04T00:00:00Z', '--after-end', WINDOW[3]]}


def event(i, model='flat', tokens=Tokens(900, 200, 300, 40), **kw):
    return Event(**{**dict(key=f'e{i}', client='claude_code', provider=('anthropic', 'openai')[i % 2], provider_basis='fixture', model=model, repo=f'repo{i % 3}',
                           run=f'run{i % 4}', agent=f'a{i % 5}', parent=None, role='lead', role_basis='fixture', tokens=tokens,
                           time_kind='point', at=START + i * DAY / 4), **kw})


EVENTS = [event(i, ('flat', 'tiered', 'absent')[i % 3], Tokens((900, 1500, 2500)[i % 4 % 3], 200, 300, 40)) for i in range(39)]
ZERO = event(39, tokens=Tokens(0, 0, 0, 0))


class PricedOnce(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.folder = Path(folder.name)
        self.enterContext(mock.patch.dict(os.environ, {'WORKFLOW_AUDITOR_HOME': folder.name}))  # Not the person's own readings.
        self.store = Store(self.folder / 'db')
        self.addCleanup(self.store.close)
        self.store.put_config({'sources': [{'name': 's', 'kind': 'claude'}], 'prices': BOOK}, {'state': 'complete'})
        self.store.replace_source('s', 's', '/s', 'x', [*EVENTS, ZERO], {'kind': 'claude'})

    def test_each_command_prices_each_event_once_and_converts_each_tier_once(self):
        """Fault: a group, a period, a view or the list of unpriced models prices its events again."""
        for command, options in COMMANDS.items():
            output = ['--output', str(self.folder / 'page.html')] if command == 'html' else []
            with self.subTest(command), mock.patch.object(query, 'price', wraps=query.price) as price, \
                 mock.patch.object(query, 'readings', wraps=query.readings) as readings, redirect_stdout(io.StringIO()):
                self.assertEqual(main([command, '--db', str(self.folder / 'db'), *options, *output]), 0)
                self.assertEqual(Counter(call.args[0].key for call in price.call_args_list), Counter(e.key for e in EVENTS))
                self.assertEqual(readings.call_count, 3)  # The tiers of BOOK.

    def test_nothing_outlives_a_report(self):
        """Fault: a second report repeats the prices of the first after its caller changed the book or an event."""
        book = {'models': {'flat': {'unit': 'u', 'tiers': [dict(RATES)]}}}
        ask = lambda: Decimal(query.report(self.store, query.Selection(models=('flat',)), book)['summary']['list_estimates'][0]['known_min'])
        with self.store.read_snapshot():  # Both read the same event objects.
            first = ask()
            book['models']['flat']['tiers'][0].update(input=2, read=.2, output=4, write_5m=6, write_1h=10)
            self.assertEqual(ask(), 2 * first)
            for e in self.store.events()[0]:
                object.__setattr__(e, 'speed', 'fast')
            self.assertEqual(ask(), 4 * first)

    def test_a_wrong_rate_is_an_error_only_when_an_event_needs_it(self):
        """Fault: preparing the book converts rates no event uses, or the prepared rates hide a wrong one."""
        wrong = {'models': {**BOOK['models'], 'unused': {'tiers': [{'input': 'x'}]},
                            'tiered': {'unit': 'v', 'tiers': [RATES, {**RATES, 'min_context': 9000, 'read': -1}]}}}
        self.assertEqual(query.report(self.store, query.Selection(), wrong)['summary']['unpriced_events'], 13)
        self.store.replace_source('t', 's', '/t', 'y', [event(50, 'tiered', Tokens(9000, 0, 0, 1))], {'kind': 'claude'})
        with self.assertRaisesRegex(ValueError, '^Invalid monetary estimate$'):
            query.report(self.store, query.Selection(), wrong)

    def test_the_sum_is_written_with_the_decimals_of_every_rate(self):
        """Fault: a term of 0 tokens is dropped, or two equal rates written differently are taken as one: the amount prints otherwise."""
        def written(tokens, **rates):
            tier = {'input': 1, 'read': 1, 'output': 1, 'write_5m': 1, 'write_1h': 1, **rates}
            quote = query.value(event(0, tokens=tokens), {'models': {'flat': {'unit': 'u', 'tiers': [tier]}}})
            return [str(x) for x in quote[1:]]

        only_input = Tokens(1000000, 0, 0, 0)
        for name in ('read', 'output', 'write_5m', 'write_1h'):
            with self.subTest(name):
                self.assertEqual(written(only_input, **{name: '2.0000'}), ['1.0000'] * 2)
        self.assertEqual(written(only_input, **dict.fromkeys(RATES, '1E+1')), ['10'] * 2)
        self.assertEqual(written(Tokens(1000000, 0, 1000000, 0), write_5m='1.00'), ['1.00'] * 2)  # The first of two equal rates.

    def test_compare_uses_the_book_it_is_given(self):
        """Fault: both periods are priced with the stored book while the output says they were revalued."""
        book = {'models': {'flat': {'unit': 'w', 'tiers': [RATES]}}}
        half = [query.Selection(since=START + n * DAY, until=START + (n + 5) * DAY) for n in (0, 5)]
        result = query.compare_periods(self.store, *half, price_book=book)
        for period in ('before', 'after'):
            self.assertEqual([x['unit'] for x in result[period]['summary']['list_estimates']], ['w'])

    def test_runs_leaves_out_what_an_overlap_withholds(self):
        """Fault: a run lists the repository and model of requests that its amounts do not have."""
        self.store.replace_source('s', 's', '/s', 'x', [
            event(0, run='r', repo='withheld'), event(2, run='r', repo='withheld', time_kind='aggregate', at=None),
            event(4, 'tiered', run='r', repo='kept')], {'kind': 'claude'})
        [unit] = query.run_ranking(self.store, query.Selection())['rankings']
        self.assertEqual([(x['repos'], x['models']) for x in unit['top']], [(['kept'], ['tiered'])])

    def test_an_aggregate_spans_every_tier(self):
        """Fault: only the first tier is priced, so the maximum is too low."""
        quote = query.price(event(0, 'tiered', time_kind='aggregate', at=None), BOOK, {})
        self.assertEqual([str(x) for x in quote[1:3]], [str(query.value(event(0, 'tiered', time_kind='aggregate'), {
            'models': {'tiered': {'unit': 'v', 'tiers': [tier]}}})[i]) for i, tier in zip((1, 2), BOOK['models']['tiered']['tiers'])])
        self.assertLess(quote.low, quote.high)


if __name__ == '__main__':
    unittest.main()
