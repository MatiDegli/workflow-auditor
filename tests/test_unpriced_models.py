from collections import Counter
from contextlib import redirect_stdout
from dataclasses import replace
from pathlib import Path
import io
import json
import tempfile
import unittest

import frozen_output
from workflow_auditor.cli import main, markdown
from workflow_auditor.model import Event, Tokens, timestamp
from workflow_auditor.query import Selection, price, report, series, value
from workflow_auditor.store import Store

START = timestamp('2026-10-20T10:00:00Z')
RANGE = ['--since', '2026-10-20T10:00:00Z', '--until', '2026-10-20T12:00:00Z']
COMPARE = ['--before-start', '2026-10-20T10:00:00Z', '--before-end', '2026-10-20T11:00:00Z',
           '--after-start', '2026-10-20T11:00:00Z', '--after-end', '2026-10-20T12:00:00Z']
MODELS = ('priced-model', 'tiered-model', 'capped-model', 'example-model')
TIERS = [{'max_context': 1000, 'input': 1, 'read': .1, 'output': 2},
         {'min_context': 2000, 'input': 2, 'read': .2, 'output': 4}]  # No tier accepts 1001 to 1999 input tokens.
BOOK = {'as_of': '2026-10-22', 'source': 'synthetic test rates, not a provider price',
        'models': {'priced-model': {'unit': 'test_units', 'tiers': [{'input': 1, 'read': .1, 'output': 2}]},
                   'tiered-model': {'unit': 'test_units', 'tiers': TIERS},
                   'capped-model': {'unit': 'test_units', 'tiers': TIERS[:1]}}}  # Nothing above 1000 input tokens.
WITH_EXAMPLE = {**BOOK, 'models': {**BOOK['models'], 'example-model': {'unit': 'test_units', 'tiers': TIERS}}}
OVERRIDE = {'models': {'example-model': BOOK['models']['priced-model']}}
NO_MODELS = {'as_of': '2026-10-22', 'models': {}}  # A book that lists no model.
ZERO = Tokens(0, 0, 0, 0)
GAP = Tokens(1500, 0, 0, 10)  # Inside the gap between TIERS.
AGGREGATE = dict(time_kind='aggregate', at=None, start=START, end=START+3600,
                 activity_start=None, activity_end=None, activity_basis=None)
BASELINES = ('compare-markdown', 'report-json', 'report-markdown', 'series-json', 'series-markdown')
# Each output as cli.main wrote it before the unpriced_models field existed.
frozen_output.declare('unpriced_models', BASELINES)
LISTED = [{'provider': 'test', 'model': 'example-model', 'unpriced_events': 3, 'known_input_tokens': 600,
           'known_output_tokens': 60, 'reasons': {'model_not_in_price_book': 3}},
          {'provider': 'test', 'model': 'priced-model', 'unpriced_events': 3, 'known_input_tokens': 150,
           'known_output_tokens': 15, 'reasons': {'missing_counter': 2, 'speed_geo_mismatch': 1}},
          {'provider': 'other', 'model': 'example-model', 'unpriced_events': 1, 'known_input_tokens': 40,
           'known_output_tokens': 4, 'reasons': {'model_not_in_price_book': 1}},
          {'provider': 'test', 'model': 'tiered-model', 'unpriced_events': 1, 'known_input_tokens': 1500,
           'known_output_tokens': 10, 'reasons': {'no_matching_tier': 1}}]
BULLET = ('- Models with unpriced events: example-model (test, 3 events, not in the price book); '
          'priced-model (test, 3 events, missing counter); example-model (other, 1 event, not in the price book); '
          'tiered-model (test, 1 event, no matching tier).')


def unpriced_reason(e, book):
    quote = price(e, book, {})
    return quote if isinstance(quote, str) else None


def event(key='one', model='priced-model', provider='test', tokens=Tokens(100, 0, 0, 10), **kw):
    fields = dict(key=key, client='test', provider=provider, provider_basis='fixture', model=model,
                  repo='repo', run='run', agent='root', parent=None, role='builder', role_basis='fixture',
                  tokens=tokens, time_kind='point', at=START,
                  activity_start=START, activity_end=START+3600, activity_basis='own')
    fields.update(kw)
    return Event(**fields)


def zero_usage(e):
    # The rule spelled out, so it stays a reading independent of query's helper.
    return all(getattr(e.tokens, f) == 0 for f in ('input_total', 'cache_read', 'cache_write', 'output_total'))


def priced():
    """Nothing unpriced: two priced models, a tiered one inside its tier and known zero usage."""
    return [event('p1', at=START+100), event('p2', tokens=Tokens(200, 50, 0, 20), at=START+3700),
            event('t1', 'tiered-model', tokens=Tokens(500, 100, 0, 10), at=START+3700),
            event('z', 'example-model', tokens=ZERO, at=START+3800)]


def mixed():
    """Unpriced events of four provider/model pairs, met in an order other than the listed one;
    z is known zero usage and p1 is priced."""
    return [event('t1', 'tiered-model', tokens=GAP, at=START+100),
            event('o1', 'example-model', provider='other', tokens=Tokens(40, 0, 0, 4), at=START+200),
            event('s1', speed='mismatch', at=START+300),
            event('c1', tokens=Tokens(None, None, None, None), at=START+400),
            event('c2', tokens=Tokens(50, None, 0, 5), at=START+500),
            event('m3', 'example-model', tokens=Tokens(300, 0, 0, 30), at=START+600),
            event('z', 'example-model', tokens=ZERO, at=START+700),
            event('m1', 'example-model', at=START+800),
            event('m2', 'example-model', tokens=Tokens(200, 0, 0, 20), at=START+900),
            event('p1', at=START+1000)]


def sweep():
    """Every model under every token shape, service state and time kind, one run each."""
    events = []
    # Input tokens on each bound of TIERS and one beyond it, so the inclusive bounds and the gap are met.
    shapes = (Tokens(1000, 0, 0, 10), Tokens(1001, 0, 0, 10), Tokens(1999, 0, 0, 10), Tokens(2000, 0, 0, 10),
              Tokens(100, 0, 0, 10), Tokens(1500, 0, 0, 10), Tokens(3000, 0, 0, 10), Tokens(50, 20, 10, 5), ZERO,
              Tokens(0, 0, None, 0), Tokens(None, None, None, None), Tokens(50, None, 0, 5), Tokens(100, 0, 0, None), Tokens(0, 0, 0, 7))
    for model in MODELS:
        for tokens in shapes:
            for speed, geo in (('unknown', 'unknown'), ('mismatch', 'unknown'), ('unknown', 'mismatch'), ('standard', 'us')):
                for kind in ('point', 'aggregate'):
                    i = len(events)
                    events.append(event(f'e{i}', model, tokens=tokens, speed=speed, geo=geo, run=f'r{i}',
                                        **(AGGREGATE if kind == 'aggregate' else {})))
    return events


class UnpricedModelsTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.db = self.root/'accounting.sqlite'
        self.store = Store(self.db)
        self.addCleanup(self.store.close)
        self.store.put_config({'sources': [{'name': 'test'}], 'prices': BOOK})

    def put(self, events):
        self.store.replace_source('test', 'test', 'fixture', 'fixture-hash', events, {'issues': []})
        self.store.set_import_state('complete')

    def view(self, book=None, **selection):
        return report(self.store, Selection(**selection), book)

    def cli(self, command, *extra):
        out = io.StringIO()
        with redirect_stdout(out):
            self.assertEqual(main([command, '--db', str(self.db), *extra]), 0)
        return out.getvalue()

    def priced_outputs(self):
        self.put(priced())
        for name, command, extra in (('report-json', 'report', ['--format', 'json']),
                                     ('report-markdown', 'report', ['--format', 'markdown']),
                                     ('series-json', 'series', ['--every', '1h', '--format', 'json']),
                                     ('series-markdown', 'series', ['--every', '1h', '--format', 'markdown']),
                                     ('compare-markdown', 'compare', [*COMPARE, '--format', 'markdown'])):
            yield name, self.cli(command, *RANGE, *extra, '--activity', 'buckets').replace(str(self.root), '<TMP>')

    def test_only_the_model_missing_from_the_book_is_listed(self):
        self.put([event('a'), event('b'), event('c', 'example-model')])
        result = self.view()
        self.assertEqual(result['summary']['unpriced_events'], 1)
        self.assertEqual(result['coverage']['unpriced_models'], [
            {'provider': 'test', 'model': 'example-model', 'unpriced_events': 1, 'known_input_tokens': 100,
             'known_output_tokens': 10, 'reasons': {'model_not_in_price_book': 1}}])
        self.assertEqual([(g['group']['model'], g['unpriced_events']) for g in report(self.store, Selection(group_by=('model',)))['groups']],
                         [('example-model', 1), ('priced-model', 0)])

    def test_each_reason_is_named(self):
        for reason, events in (('model_not_in_price_book', [event('a', 'example-model')]),
                               ('missing_counter', [event(f'a{i}', tokens=t) for i, t in enumerate((Tokens(None, None, None, None), Tokens(100, None, 0, 10),
                                                                                                   Tokens(100, 0, None, 10), Tokens(100, 0, 0, None)))]),
                               ('speed_geo_mismatch', [event('a', speed='mismatch'), event('b', geo='mismatch')]),
                               ('no_matching_tier', [event('a', 'tiered-model', tokens=GAP), event('b', 'capped-model', tokens=Tokens(3000, 0, 0, 10))])):
            with self.subTest(reason=reason):
                self.put(events)
                for e in events:
                    self.assertEqual((unpriced_reason(e, BOOK), value(e, BOOK)), (reason, None))
                result = self.view()
                self.assertEqual(result['summary']['unpriced_events'], len(events))
                self.assertEqual(sorted((x['model'], x['unpriced_events'], x['reasons']) for x in result['coverage']['unpriced_models']),
                                 [(model, n, {reason: n}) for model, n in sorted(Counter(e.model for e in events).items())])

    def test_the_first_reason_in_order_wins_when_several_apply(self):
        """Fault: a later defect is named while an earlier one still applies."""
        broken = event('e', 'example-model', tokens=Tokens(1500, None, 0, None), speed='mismatch')
        in_book = replace(broken, key='in-book', model='tiered-model')  # Same gap tiers: unknown counters, a mismatch and a context size no tier takes.
        steps = [(broken, 'model_not_in_price_book'), (in_book, 'missing_counter'),
                 (replace(in_book, tokens=GAP), 'speed_geo_mismatch'),
                 (replace(in_book, tokens=GAP, speed='unknown'), 'no_matching_tier'),
                 (replace(in_book, tokens=Tokens(500, 0, 0, 10), speed='unknown'), None)]
        for e, reason in steps:
            with self.subTest(reason=reason):
                self.assertEqual(unpriced_reason(e, BOOK), reason)
                self.assertEqual(value(e, BOOK) is None, reason is not None)
        self.put([broken, in_book])
        self.assertEqual([x['reasons'] for x in self.view()['coverage']['unpriced_models']],
                         [{'model_not_in_price_book': 1}, {'missing_counter': 1}])
        # Tier bounds choose among rates for requests; an aggregate takes every tier.
        gap, small = steps[3][0], steps[4][0]
        self.assertIsNone(unpriced_reason(replace(gap, **AGGREGATE), BOOK))
        empty = {'models': {'tiered-model': {'unit': 'test_units', 'tiers': []}}}
        self.assertEqual(unpriced_reason(replace(small, **AGGREGATE), empty), 'no_matching_tier')

    def test_known_zero_usage_is_not_unpriced_whatever_the_model(self):
        """Fault: zero-usage events join the list, or an unknown counter reads as zero usage."""
        self.put([event('a'), event('z', 'example-model', tokens=ZERO), event('z2', 'example-model', tokens=Tokens(0, 0, 0, 0))])
        result = self.view()
        self.assertEqual((result['summary']['unpriced_events'], result['summary']['zero_usage_events']), (0, 2))
        self.assertNotIn('unpriced_models', result['coverage'])
        # Zero usage is the list's rule, as metrics'; the function itself answers for the event.
        self.assertEqual(unpriced_reason(event('z', 'example-model', tokens=ZERO), BOOK), 'model_not_in_price_book')
        self.put([event('u', 'example-model'), event('z', 'example-model', tokens=ZERO), event('u2', 'example-model', tokens=Tokens(200, 0, 0, 20))])
        result = self.view()
        self.assertEqual(result['summary']['zero_usage_events'], 1)
        self.assertEqual(result['coverage']['unpriced_models'], [
            {'provider': 'test', 'model': 'example-model', 'unpriced_events': 2, 'known_input_tokens': 300,
             'known_output_tokens': 30, 'reasons': {'model_not_in_price_book': 2}}])
        self.put([event('a'), event('z', 'example-model', tokens=Tokens(0, 0, None, 0))])
        self.assertEqual([x['known_input_tokens'] for x in self.view()['coverage']['unpriced_models']], [0])

    def test_entries_are_sorted_and_summarize_their_unpriced_events(self):
        """Fault: insertion order leaks, a priced or zero-usage event joins a subtotal, or reasons
        follow the order the events were met in."""
        self.put(mixed())
        result = self.view()
        self.assertEqual((result['summary']['events'], result['summary']['unpriced_events']), (10, 8))
        self.assertEqual(result['coverage']['unpriced_models'], LISTED)
        keys = list(result['coverage'])
        self.assertEqual(keys[keys.index('unpriced_models') - 1], 'omitted')
        self.assertEqual([list(x['reasons']) for x in result['coverage']['unpriced_models']],
                         [['model_not_in_price_book'], ['missing_counter', 'speed_geo_mismatch'],
                          ['model_not_in_price_book'], ['no_matching_tier']])
        self.assertEqual(json.loads(json.dumps(result))['coverage']['unpriced_models'], LISTED)

    def test_a_tie_on_the_count_is_broken_by_the_provider_before_the_model(self):
        """Fault: the tie is broken by the model first, by the provider alone, or by the order the
        events were met in; here the provider order and the model order disagree."""
        self.put([event('a', 'z-model', provider='test'), event('b', 'a-model', provider='test'), event('c', 'z-model', provider='other')])
        self.assertEqual([(x['provider'], x['model']) for x in self.view()['coverage']['unpriced_models']],
                         [('other', 'z-model'), ('test', 'a-model'), ('test', 'z-model')])

    def test_reasons_keep_the_order_of_the_checks(self):
        """Fault: reasons follow the order the events were met in (gap, mismatch, unknown counter)
        or the alphabet; all three orders differ here."""
        self.put([event('a', 'tiered-model', tokens=GAP), event('b', 'tiered-model', speed='mismatch'),
                  event('c', 'tiered-model', tokens=Tokens(100, None, 0, 10))])
        self.assertEqual([list(x['reasons']) for x in self.view()['coverage']['unpriced_models']],
                         [['missing_counter', 'speed_geo_mismatch', 'no_matching_tier']])

    def test_the_entries_sum_to_the_summary_unpriced_events(self):
        """Fault: the list and the summary count different events."""
        self.put(mixed())
        for selection in (Selection(), Selection(group_by=('provider', 'model')), Selection(models=('example-model',)),
                          Selection(providers=('other',)), Selection(since=START+750), Selection(until=START+750),
                          Selection(roles=('reviewer',))):
            with self.subTest(selection=selection):
                result = report(self.store, selection)
                entries = result['coverage'].get('unpriced_models', [])
                self.assertEqual(sum(x['unpriced_events'] for x in entries), result['summary']['unpriced_events'])
                self.assertTrue(all(x['unpriced_events'] for x in entries))

    def test_events_the_summary_withholds_are_not_listed(self):
        """Fault: the list reads events the summary withheld as an aggregate/detail overlap or as crossing."""
        total = event('total', 'example-model', run='detail-run', **AGGREGATE)
        self.put([event('detail', 'example-model', run='detail-run'), total])
        result = self.view()
        self.assertEqual((result['coverage']['withheld_overlap_events'], result['summary']['unpriced_events']), (2, 0))
        self.assertNotIn('unpriced_models', result['coverage'])
        crossing = event('cross', 'example-model', **{**AGGREGATE, 'start': START-100, 'end': START+100})
        self.put([event('a'), crossing])
        result = self.view(since=START, until=START+600)
        self.assertEqual((result['coverage']['omitted']['aggregate_crosses_boundary'], result['summary']['unpriced_events']), (1, 0))
        self.assertNotIn('unpriced_models', result['coverage'])

    def test_nothing_unpriced_keeps_the_bytes_it_had(self):
        """Fault: an empty unpriced_models list or bullet appears in a report with nothing unpriced."""
        outputs = dict(self.priced_outputs())
        self.assertEqual(sorted(outputs), sorted(BASELINES))
        frozen_output.check_all(self, 'unpriced_models', BASELINES, [outputs[name] for name in BASELINES])
        result = self.view()
        self.assertEqual((result['summary']['unpriced_events'], result['summary']['zero_usage_events']), (0, 1))
        self.assertNotIn('unpriced_models', result['coverage'])
        self.assertNotIn('unpriced_models', json.loads(self.cli('report', '--format', 'json'))['coverage'])
        self.assertNotIn('Models with unpriced events', markdown(result))

    def test_series_carries_the_field_in_its_coverage_and_leaves_periods_unchanged(self):
        selection = Selection(since=START, until=START+7200)
        self.put(priced())
        shapes = [{k: type(v) for k, v in p.items()} for p in series(self.store, selection, '1h', 'UTC')['periods']]
        self.put(mixed() + [event('late', 'example-model', at=START+3700), event('late-gap', 'tiered-model', tokens=GAP, at=START+3800)])
        result = series(self.store, selection, '1h', 'UTC')
        self.assertEqual([(x['provider'], x['model'], x['unpriced_events']) for x in result['coverage']['unpriced_models']],
                         [('test', 'example-model', 4), ('test', 'priced-model', 3), ('test', 'tiered-model', 2), ('other', 'example-model', 1)])
        self.assertEqual(result['coverage'], self.view(since=START, until=START+7200)['coverage'])
        self.assertEqual([p['summary']['unpriced_events'] for p in result['periods']], [8, 2])
        self.assertEqual([{k: type(v) for k, v in p.items()} for p in result['periods']], shapes)
        self.assertNotIn('Models with unpriced events', markdown(result))

    def test_the_field_follows_an_overriding_price_book(self):
        """Fault: the list reads the stored book while the summary was revalued, or the reverse."""
        self.put(mixed())
        path = self.root/'other-book.json'
        path.write_text(json.dumps(OVERRIDE))
        result = self.view(OVERRIDE)
        self.assertEqual(result['coverage']['unpriced_models'], [
            {'provider': 'test', 'model': 'priced-model', 'unpriced_events': 4, 'known_input_tokens': 250,
             'known_output_tokens': 25, 'reasons': {'model_not_in_price_book': 4}},
            {'provider': 'test', 'model': 'tiered-model', 'unpriced_events': 1, 'known_input_tokens': 1500,
             'known_output_tokens': 10, 'reasons': {'model_not_in_price_book': 1}}])
        self.assertEqual(result['summary']['unpriced_events'], 5)
        self.assertEqual([(x['model'], x['unpriced_events']) for x in self.view()['coverage']['unpriced_models']],
                         [('example-model', 3), ('priced-model', 3), ('example-model', 1), ('tiered-model', 1)])
        self.assertEqual(json.loads(self.cli('report', '--prices', str(path), '--format', 'json'))['coverage']['unpriced_models'],
                         result['coverage']['unpriced_models'])
        self.put(priced())
        self.assertEqual([(x['model'], x['unpriced_events'], x['reasons']) for x in self.view(OVERRIDE)['coverage']['unpriced_models']],
                         [('priced-model', 2, {'model_not_in_price_book': 2}), ('tiered-model', 1, {'model_not_in_price_book': 1})])

    def test_a_report_with_no_price_book_names_no_model(self):
        """Fault: a report with no price book, or one listing no model, names models it never looked up."""
        self.store.put_config({'sources': [{'name': 'test'}]})
        self.put(mixed())
        path = self.root/'no-models.json'
        path.write_text(json.dumps(NO_MODELS))
        for book, extra in ((None, []), (NO_MODELS, ['--prices', str(path)])):  # No book at all, then one listing no model.
            result = self.view(book)
            self.assertEqual(result['summary']['unpriced_events'], 9)  # p1 joins the eight: nothing was looked up.
            text = self.cli('report', '--format', 'markdown', *extra)
            self.assertIn('- Unpriced events: 9; zero-usage events priced at 0: 1.', text.splitlines())
            for form, needle, output in (('view', 'unpriced_models', result['coverage']),
                                         ('json', 'unpriced_models', self.cli('report', '--format', 'json', *extra)),
                                         ('markdown', 'Models with unpriced events', text)):
                with self.subTest(extra=extra, form=form):
                    self.assertNotIn(needle, output)

    def test_markdown_names_each_model_with_its_main_reason(self):
        self.put(mixed())
        lines = markdown(self.view()).splitlines()
        self.assertEqual(lines[lines.index('- Unpriced events: 8; zero-usage events priced at 0: 1.') + 1], BULLET)
        self.assertIn(BULLET, self.cli('report', '--format', 'markdown').splitlines())
        compared = self.cli('compare', *COMPARE, '--format', 'markdown')
        self.assertEqual((compared.count(BULLET), compared.index(BULLET) < compared.index('## After')), (1, True))

    def test_markdown_says_event_or_events_and_escapes_pipes(self):
        head = '- Models with unpriced events: '
        for model, provider, text in (('example-model', 'test', 'example-model (test, 1 event, not in the price book)'),
                                      ('example|model', 'pro|vider', 'example\\|model (pro\\|vider, 1 event, not in the price book)')):
            with self.subTest(model=model):
                self.put([event('a', model, provider)])
                [line] = [x for x in markdown(self.view()).splitlines() if x.startswith(head)]
                self.assertEqual(line, head + text + '.')
        self.put([event('a', 'example-model'), event('b', 'example-model')])
        self.assertIn('(test, 2 events, not in the price book)', markdown(self.view()))

    def test_markdown_keeps_a_line_break_in_a_name_inside_the_bullet(self):
        """Fault: a line break in a model or provider name ends the bullet, and what follows it
        starts a line, here a heading. The other characters of a name stay as they are."""
        head = '- Models with unpriced events: '
        for model, provider, text in (('example-model\n# heading', 'test', 'example-model&#10;# heading (test, 1 event, not in the price book)'),
                                      ('example-model', 'pro\r\nvider', 'example-model (pro&#13;&#10;vider, 1 event, not in the price book)'),
                                      ('example-model\r# heading', 'test', 'example-model&#13;# heading (test, 1 event, not in the price book)'),
                                      ('example_model*v2#1', 'a&b', 'example_model*v2#1 (a&b, 1 event, not in the price book)')):
            with self.subTest(model=model):
                self.put([event('a', model, provider)])
                [line] = [x for x in markdown(self.view()).splitlines() if x.startswith(head)]
                self.assertEqual(line, head + text + '.')

    def test_markdown_keeps_a_backslash_in_a_name(self):
        """Fault: Markdown takes a backslash of a name as its own: it hides it, or the escaped pipe after it is a bare one."""
        for model, text in (('example\\_model', 'example\\\\_model'), ('example\\|model', 'example\\\\\\|model')):
            with self.subTest(model=model):
                self.put([event('a', model)])
                self.assertIn(f'- Models with unpriced events: {text} (test, 1 event, not in the price book).', markdown(self.view()).splitlines())

    def test_markdown_keeps_a_group_name_in_its_cell(self):
        """Fault: a backslash or a line break in a repository's name changes the name, or breaks the table's row."""
        self.put([event('a', 'known-model', repo='a\\_b\n# H|c')])
        cell = 'repo=a\\\\_b&#10;# H\\|c |'
        self.assertIn(f'\n| {cell} 1 |', markdown(report(self.store, Selection(group_by=('repo',)))))
        dated = Selection(since=START, until=START + 86400, group_by=('repo',))
        self.assertIn(f'| {cell} ', markdown(series(self.store, dated, 'day', 'UTC')))

    def test_markdown_breaks_ties_in_reason_order_and_follows_the_larger_count(self):
        self.put([event('a', 'tiered-model', tokens=GAP, speed='mismatch'), event('b', 'tiered-model', tokens=GAP, geo='mismatch'),
                  event('c', 'tiered-model', tokens=GAP), event('d', 'tiered-model', tokens=GAP)])
        self.assertIn('tiered-model (test, 4 events, speed or geo mismatch)', markdown(self.view()))
        self.put([event('a', 'priced-model', tokens=Tokens(50, None, 0, 5)), event('b', 'priced-model', tokens=Tokens(50, 0, 0, 5), speed='mismatch')])
        self.assertIn('priced-model (test, 2 events, missing counter)', markdown(self.view()))
        self.put([event('a', 'tiered-model', tokens=Tokens(50, None, 0, 5)), event('c', 'tiered-model', tokens=GAP),
                  event('d', 'tiered-model', tokens=GAP)])
        self.assertIn('tiered-model (test, 3 events, no matching tier)', markdown(self.view()))

    def test_unpriced_reason_is_none_exactly_when_value_quotes(self):
        """Fault: a reason comes with a quote, or the list counts events the summary does not."""
        events = sweep()
        self.put(events)
        no_tiers = {'models': {m: {'unit': 'test_units', 'tiers': []} for m in MODELS}}
        for book in (BOOK, {'models': {}}, WITH_EXAMPLE, no_tiers):
            for e in events:
                with self.subTest(book=len(book['models']), key=e.key):
                    self.assertEqual(unpriced_reason(e, book) is None, value(e, book) is not None)
        # A bound belongs to its tier, and 1001 to 1999 input tokens is the gap.
        at = lambda model, n: unpriced_reason(event('e', model, tokens=Tokens(n, 0, 0, 10)), BOOK)
        self.assertEqual([[at(m, n) for n in (1000, 1001, 1999, 2000)] for m in ('tiered-model', 'capped-model')],
                         [[None, 'no_matching_tier', 'no_matching_tier', None], [None] + ['no_matching_tier'] * 3])
        result = self.view()
        summary, entries = result['summary'], result['coverage']['unpriced_models']
        counted = [e for e in events if not zero_usage(e) and value(e, BOOK) is None]
        self.assertEqual(Counter({(x['provider'], x['model'], r): n for x in entries for r, n in x['reasons'].items()}),
                         Counter((e.provider, e.model, unpriced_reason(e, BOOK)) for e in counted))
        self.assertEqual((summary['unpriced_events'], summary['zero_usage_events']), (len(counted), sum(map(zero_usage, events))))
        for x in entries:
            mine = [e for e in counted if (e.provider, e.model) == (x['provider'], x['model'])]
            self.assertEqual((x['unpriced_events'], x['known_input_tokens'], x['known_output_tokens']),
                             (len(mine), sum(e.tokens.input_total or 0 for e in mine), sum(e.tokens.output_total or 0 for e in mine)))
        self.assertEqual(entries, sorted(entries, key=lambda x: (-x['unpriced_events'], x['provider'], x['model'])))
