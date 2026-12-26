"""`paid`: the list price of the logged use, per unit of the money paid. Every amount and name is invented."""
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from fractions import Fraction
from pathlib import Path
from unittest import mock
import json
import re
import threading

from test_folder import FolderCase
from test_paid import DOCS, row
from workflow_auditor import paid, quota, status_words
from workflow_auditor.model import Event, Tokens, timestamp
from workflow_auditor.store import Store

BOOKS = Path(paid.__file__).parent / 'prices'
DATES = ('--since', '2026-11-01', '--until', '2026-12-01')
OLD = '2026-10-28T09:00:00Z'  # Logged use before the dates, so that the logs do not begin in them.
FLAT = {'models': {name: {'unit': unit, 'tiers': [{'input': 1, 'read': 1, 'output': 1, 'write_5m': 1, 'write_1h': 1}]}
                   for name, unit in (('plain', 'USD_list'), ('credit', 'OpenAI_credits_list_estimate'))}}


def use(key, at='2026-11-07T10:00:00Z', million=0, provider='acme', model='plain', **more):
    """A response of so many million tokens, which cost 1 each with FLAT."""
    tokens = more.pop('tokens', Tokens(0, 0, 0, int(million * 10**6)))
    when = {'time_kind': 'point', 'at': timestamp(at)} if at else {'time_kind': 'point'}
    return Event(**{**dict(key=key, client='codex', provider=provider, provider_basis='fixture', model=model, repo='r', run=key, agent='a', parent=None,
                           role='lead', role_basis='fixture', tokens=tokens), **when, **more})


class PaidUseTests(FolderCase):
    def setUp(self):
        super().setUp()
        self.own.mkdir()
        self.file, self.db = self.own / 'payments.json', self.own / 'history.sqlite'

    def fill(self, *events, prices=FLAT, state='complete', files=(), newest='2026-11-30T09:00:00Z'):
        """A new database: one file with the events, one with a request of no tokens of another provider, and the others as (path, events, detail)."""
        self.db.unlink(missing_ok=True)
        store = Store(self.db)
        store.put_config({'sources': [{'name': 's', 'kind': 'codex'}], 'prices': prices}, {'state': state})
        for path, rows, detail in (('/s', events, {}), ('/end', [use('end', newest, provider='end')], {}), *files):
            store.replace_source(path, 's', path, 'ab' * 32, list(rows), {'kind': 'codex', **detail}, detail.get('primary', True))
        return store

    def asked(self, *more, rows=(row(),), dates=DATES):
        """The first provider in JSON, and the text."""
        self.file.write_text(json.dumps({'schema': paid.SCHEMA, 'payments': rows}))
        return json.loads(self.ok('paid', *dates, *more, '--format', 'json')[0])['providers'][0], self.ok('paid', *dates, *more)[0]

    def least(self, words, **asked):
        """The figure is only a minimum, for this reason."""
        one, text = self.asked(**asked)
        self.assertEqual((one['list_per_unit_paid']['max'], one['list_per_unit_paid']['why_no_max'], one['withheld']), (None, words, None))
        self.assertIn(f' at least {one["list_per_unit_paid"]["min"]} USD of list price; {words}\n', text)
        return one

    def withheld(self, words, *more, **asked):
        one, text = self.asked(*more, **asked)
        self.assertEqual((one['list_per_unit_paid'], one['withheld']), (None, words))
        self.assertIn(f' not given: {words}\n' if one['list_estimates'] else f'  logged use              {words}\n', text)
        self.assertEqual('of list price' in text, False)
        return one, text

    def test_the_example_of_the_documents(self):
        """Fault: the documents show another output; a figure is not that of `report --provider`; the minimum is divided by the minimum, or
        rounded up; credits are printed as USD; the use is called money saved or a multiple; or each provider loads the database again."""
        section = DOCS.read_text(encoding='utf-8').split('## Money paid\n')[1].split('\n## ')[0]
        file, shown = (re.search(rf'```{kind}\n(.*?)```', section, re.S).group(1) for kind in ('json', 'text'))
        claude = Tokens(48_110_000, 0, 8_110_000, 9_300_000)  # How long its cache writes live is not known: a range.
        self.fill(use('c0', OLD, 1, 'anthropic', 'claude-opus-5-5'), use('c1', provider='anthropic', model='claude-opus-5-5', tokens=claude),
                  use('o0', OLD, 1, 'openai', 'gpt-6.1-sol'), use('o1', provider='openai', model='gpt-6.1-sol', tokens=Tokens(25_490_000, 0, 0, 20_000_000)),
                  use('z1', '2026-11-30T08:00:00Z', 3, provider='z.ai', model='glm-5.3'), prices=json.loads((BOOKS / 'prices-20261022.json').read_text())).close()
        self.file.write_text(file)
        with mock.patch.object(Store, '_columns', autospec=True, side_effect=Store._columns) as loads:
            self.assertEqual(self.ok('paid', *DATES), (shown, f'Database: {self.db}\n'))
        self.assertEqual(loads.call_count, 1)
        result = json.loads(self.ok('paid', *DATES, '--format', 'json')[0])
        self.assertEqual(result['no_payment_written'], [])
        for one in result['providers']:
            report = json.loads(self.ok('report', '--since', '2026-11-01T00:00:00Z', '--until', '2026-12-01T00:00:00Z', '--provider', one['provider'], '--format', 'json')[0])
            self.assertEqual([(q['unit'], q['known_min'], q['known_max'], q['complete']) for q in one['list_estimates']],
                             [(q['unit'], q['known_min'], q['known_max'], q['complete_for_selection']) for q in report['summary']['list_estimates']])
        keys = ('list_estimates', 'logs_begin', 'list_per_unit_paid', 'withheld', 'problems_acknowledged')
        self.assertEqual({key: result['providers'][1][key] for key in keys}, {
            'list_estimates': [{'unit': 'OpenAI_credits_list_estimate', 'known_min': '6274.5', 'known_max': '6274.5', 'complete': True}],
            'logs_begin': '2026-10-28', 'list_per_unit_paid': {'min': '54.9', 'max': '120', 'why_no_max': None}, 'withheld': None, 'problems_acknowledged': 0})
        openai = shown.split('\nopenai\n')[1].split('\nz.ai\n')[0]
        self.assertNotIn('USD', openai)
        self.assertEqual((shown.count('saved'), shown.split('All of them')[0].count('saved')), (1, 0))
        self.assertIsNone(re.search(r'worth|saving|\d ?[x%]', shown))

    def test_three_digits_outwards(self):
        """Fault: a figure is rounded inwards, passes through a float, or loses a zero that is a digit."""
        for value, low, high in ((Fraction(9, 2), '4.50', '4.50'), (Fraction(2, 3), '0.666', '0.667'), (Fraction(12345), '12300', '12400'),
                                 (Fraction(9996, 1000), '9.99', '10.0'), (Fraction(0), '0.00', '0.00'), (Fraction(1, 7000), '0.000142', '0.000143')):
            self.assertEqual((paid._digits(value, paid.ROUND_FLOOR), paid._digits(value, paid.ROUND_CEILING)), (low, high))

    def test_only_a_minimum(self):
        """Fault: "at least" is missing with a model without a price, a run total across the edge, late first logs, credits that may not be
        used up, or dates that are not over; or a file that no longer counts says when the logs begin."""
        old, now = use('old', OLD, 5), use('now', million=136.2)
        self.fill(old, now).close()
        one, text = self.asked()
        self.assertEqual((one['list_per_unit_paid'], one['logs_begin']), ({'min': '2.00', 'max': '2.00', 'why_no_max': None}, '2026-10-28'))
        self.assertIn('  per 1 EUR of the cost   2.00 USD of list price\n', text)
        self.assertEqual(self.least('the credits may not be used up', rows=[row(amount=0), row(None, amount=70.37, credits=9, paid='2026-10-20')])['list_per_unit_paid']['min'], '1.93')
        self.fill(old, now, use('odd', million=1, model='odd\x1b')).close()
        one, text = self.asked()
        self.assertEqual((one['list_estimates'][0]['complete'], one['list_per_unit_paid']['why_no_max']), (False, 'no list price for odd\x1b'))
        self.assertIn('; no list price for odd?\n', text)
        self.fill(old, now, *(use(name, million=1, model=name) for name in 'vwxyz')).close()
        self.least('no list price for v, w, x and 2 more')
        self.fill(old, now, use('total', None, 1, time_kind='aggregate', start=timestamp(OLD), end=timestamp('2026-11-02T00:00:00Z'))).close()
        self.least('1 run total not counted, only in part inside these dates')
        self.withheld('no logged use in these dates; 1 run total not counted, only in part inside these dates', dates=('--since', '2026-11-01', '--until', '2026-11-02'), rows=[row()])
        store = self.fill(now, files=[('/gone', [old], {}), ('/copy', [old], {'primary': False})])
        with store.db:
            store.db.execute("UPDATE sources SET status='retired' WHERE id='/gone'")
        store.close()
        self.assertEqual(self.least('the logs begin on 7 Nov')['logs_begin'], '2026-11-07')
        self.fill(use('first', '2026-11-01T23:59:00Z', 1)).close()  # On the first day: not late.
        self.assertIsNone(self.asked()[0]['list_per_unit_paid']['why_no_max'])

    def test_dates_that_the_logs_do_not_reach(self):
        """Fault: "at least" is missing with today inside the dates, or with logs that were read last before they ended; or it comes when nothing is
        missing, or blames one provider for the days that another worked."""
        today = datetime.now(timezone.utc).date()
        day = lambda n: str(today + timedelta(n))
        rows = [row(day(-20), day(20))]
        self.fill(use('now', f'{day(-9)}T00:00:00Z', 1), newest=f'{day(-1)}T00:00:00Z').close()
        for until in (5, 1):
            self.least('these dates are not over', rows=rows, dates=('--since', day(-9), '--until', day(until)))
        self.assertIsNone(self.asked(rows=rows, dates=('--since', day(-9), '--until', day(0)))[0]['list_per_unit_paid']['why_no_max'])
        self.fill(use('old', OLD, 5), use('now', million=1), newest='2026-11-29T23:59:00Z').close()
        words = 'the newest logged use is of 29 Nov (ingest again if you worked later)'
        self.least(words)
        self.assertIsNone(self.asked(dates=('--since', '2026-11-01', '--until', '2026-11-30'))[0]['list_per_unit_paid']['why_no_max'])
        with mock.patch.object(paid, 'datetime', wraps=datetime) as clock:
            clock.now.side_effect = lambda zone: datetime(2026, 12, 2, tzinfo=zone)
            self.assertEqual(self.fixed_today('2026-12-05'), f'these dates are not over; {words}')

    def fixed_today(self, until):
        payments = [paid.Payment('acme', None, datetime(2026, 11, 1).date(), Decimal(10), 'EUR', None, datetime(2026, 11, 1).date(), datetime(2027, 1, 1).date())]
        days = [datetime.fromisoformat(day).date() for day in ('2026-11-01', until, '2026-12-02')]
        store = Store(self.db, readonly=True)
        self.addCleanup(store.close)
        return '; '.join(paid.logged(store, payments, *days[:2], 'UTC', days[2])[0]['acme']['why'])

    def test_no_figure(self):
        """Fault: a figure is given with a day without a payment, two currencies, two units or no use; or a cost of 0 or below divides."""
        self.fill(use('old', OLD, 5), use('now', million=100)).close()
        gap = 'the cost of some days is not known; write that payment, or choose dates that your payments cover'
        self.withheld(gap, rows=[row(until='2026-11-30')])
        self.assertIn('acme\n  no payment written for these dates\n  logged use              100.00 USD, by list price\nThe', self.asked(rows=[row('2027-01-01', '2027-02-01')])[1])
        self.withheld('you paid in more than one currency', rows=[row(), row(currency='USD')])
        for rows in ([row(amount=0)], [row(), row(amount=-68.10, name='back')], [row(), row(amount=-90.10, name='back')]):
            self.withheld('the cost of these dates is not above 0', rows=rows)
        self.withheld('no logged use in these dates', rows=[row(provider='zed')])
        self.fill(use('old', OLD, 5), use('now', million=100), use('more', million=2000, model='credit')).close()
        text = self.withheld('the list prices are in more than one unit')[1]
        self.assertIn('  logged use              2,000.00 credits, by list price\n                          100.00 USD, by list price\n', text)
        self.assertNotIn('per 1', self.asked(rows=[row(), row(currency='USD')])[1])
        store = self.fill(use('now', million=100), files=[('/bad', [use('bad', million=1)], {'issues': [{'code': 'new_code'}]})])
        store.close()
        with mock.patch.object(paid, 'causes', lambda *args: [('odd\x1b', '')]):
            self.assertIn(' not given: odd?\n', self.asked()[1])
        self.fill(use('now', million=100), prices={}).close()
        self.withheld('the database has no list prices')
        self.fill(use('now', million=100, model='odd\x1b')).close()
        self.assertIn('  logged use              no list price for odd?\n', self.asked()[1])

    def test_incomplete_logs(self):
        """Fault: a cause that can make the use too high gives a figure, one that cannot withholds it, or the figure hides that logs are incomplete."""
        old, now = use('old', OLD, 5), use('now', million=136.2)
        higher = {code for code, group in status_words.CODES.items() if group in ('retained', 'conflict', 'reset', 'fork')} | {'membership_unverifiable', 'new_code'}
        codex = higher | {code for code, group in status_words.CODES.items() if group in ('unreadable', 'identity')}
        for kind, raising in (('codex', codex), ('claude', higher)):
            for code in {*status_words.CODES, 'new_code'} - {'agent_parent_conflict', 'hierarchy_cycle'}:
                with self.subTest(code, kind=kind):
                    self.fill(old, now, files=[('/bad', [use('bad', million=68.1)], {'kind': kind, 'issues': [{'code': code, 'line': 4}, {'code': code, 'line': 9}]})]).close()
                    if code not in raising:
                        one = self.least('incomplete logs: 2 problems in these dates')
                        self.assertEqual((one['list_per_unit_paid']['min'], one['list_estimates'][0]['complete']), ('3.00', False))
                        continue
                    one, text = self.asked()
                    self.assertEqual((one['list_per_unit_paid'], one['list_estimates'][0]['complete']), (None, False))
                    self.assertIn(status_words.CAUSES[status_words.group_of(code)][1], one['withheld'])  # The words of report.
        window = lambda *when: {'code': 'missing_counter_identity', 'line': 4, 'when': [timestamp(at) for at in when]}
        broken = lambda *when, of='acme': ('/bad', [use('bad', million=68.1, provider=of)], {'issues': [window(*when), window(OLD, '2026-10-29T00:00:00Z')]})
        self.fill(old, now, files=[broken('2026-11-03T00:00:00Z', '2026-11-04T00:00:00Z')]).close()  # The next counter can be of another model.
        self.assertTrue(self.asked()[0]['withheld'].endswith(' The use that was read may also look higher than it was.'))
        self.fill(old, now, files=[broken(OLD, '2026-11-04T00:00:00Z', of='other')]).close()  # Of a file without this provider; the second is of other dates.
        self.least('incomplete logs: 1 problem in these dates')
        for code in ('missing_counter_identity', 'invalid_json'):  # A Codex log without any use has none that is wrong.
            self.fill(old, now, files=[('/bad', [], {'codex_copy': {'run': 'alone'}, 'issues': [{'code': code, 'line': 4}]})]).close()
            self.least('incomplete logs: 1 problem in these dates')
            self.fill(old, now, files=[('/bad', [], {'issues': [{'code': code, 'line': 4}]})]).close()  # Any other log can repeat its use.
            self.assertIsNotNone(self.asked()[0]['withheld'])
            self.fill(old, use('now', million=136.2, provider='zoo'), files=[('/bad', [], {'issues': [{'code': code, 'line': 4}]})]).close()
            self.assertIn('no logged use', self.asked()[0]['withheld'])
            self.fill(old, files=[('/bad', [], {'issues': [{'code': code, 'line': 4}]}), ('/claude', [now], {'kind': 'claude'})]).close()
            self.least('incomplete logs: 1 problem in these dates')  # Only a Codex log can.
        self.fill(old, now, files=[('/bad', [], {'issues': [{'code': 'counter_reset_unresolved', 'line': 4}]})]).close()
        self.assertIsNotNone(self.asked()[0]['withheld'])
        self.fill(old, now, files=[('/bad', [use('bad', OLD, 1)], {'issues': [window(OLD, '2026-10-29T00:00:00Z')]})]).close()
        self.assertIsNone(self.asked()[0]['list_per_unit_paid']['why_no_max'])
        two = [{'code': code, 'line': 4} for code in ('counter_reset_unresolved', 'invalid_json', 'new_code')]
        self.fill(old, now, files=[('/bad', [use('bad', million=1)], {'issues': two})]).close()
        self.assertRegex(self.asked()[0]['withheld'], r'^A token counter went backwards .* And 2 more: see report\.$')

    def test_a_log_whose_use_is_repeated(self):
        """Fault: a Codex log that was not read whole gives a figure when a fork, or another log of its session, repeats its use in the dates and for
        this provider; or it withholds one when nothing repeats it."""
        old, now = use('old', OLD, 5), use('now', million=136.2)
        words = ', so real use may be higher. '
        parts = ('newer_compressed_form_unread', 'compressed_form_unreadable', 'source_import_failed:OSError', 'source_omitted_by_discovery', 'known_path_stat_failed',
                 'registered_root_unavailable', 'source_disappeared_after_snapshot', 'zstd_unavailable', 'registered_root_missing', 'registered_root_unreadable')

        def filled(code, rows, *repeats, kind='codex'):
            self.fill(old, now, files=[('/part', rows, {'kind': kind, 'issues': [{'code': code}]}), *repeats]).close()
        part = [use('p', OLD, 1, run='session')]
        fork = lambda at='2026-11-09T10:00:00Z', of='acme', parent='session': (
            '/fork', [use('f', at, 1, of, run='forked')], {'codex_copy': {'parent': parent, 'meta_line': 1}})
        for code in parts:
            for rows in (part, []):  # Read in part, or never.
                with self.subTest(code, rows=len(rows)):
                    filled(code, rows, fork(), ('/parent', [use('q', OLD, 1, run='session')], {}))
                    withheld = self.asked()[0]['withheld']
                    self.assertIn(words, withheld)
                    self.assertTrue(withheld.endswith(' The use that was read may also look higher than it was.'))
        filled(parts[0], part, ('/again', [use('g', million=1, run='session')], {}))
        self.assertIn(words, self.asked()[0]['withheld'])
        same = ('/parent', [use('q', OLD, 1, run='other')], {})
        for repeats, kind in (([fork(at=OLD)], 'codex'), ([fork(of='zoo')], 'codex'), ([fork(parent='other'), same], 'codex'), ([fork()], 'claude')):
            filled(parts[0], part, *repeats, kind=kind)
            self.least('incomplete logs: 1 problem in these dates')
        filled('invalid_json', [use('t', None, 1)])  # Use without a time can be of these dates.
        self.assertIsNone(self.asked()[0]['list_per_unit_paid'])
        for code in ('no_matching_files', 'fork_parent_missing'):  # Nothing to repeat; and a fork of a fork that was read whole.
            filled(code, part, fork())
            self.least('incomplete logs: 1 problem in these dates')
        for code in ('zstd_unavailable', 'registered_root_unavailable'):  # Logs without a name do not hide the figure of everybody else.
            filled(code, [], ('/apart', [use('g', million=1, run='apart')], {}))
            self.least('incomplete logs: 1 problem in these dates')
        named = '/rollout-2026-10-20T10-00-00-0a1b2c3d-0000-4000-8000-00000000000%d.jsonl'
        for code in ('source_import_failed:OSError', 'invalid_json'):  # Its name tells the session of a log that could not be read.
            for parent, hidden in (('0a1b2c3d-0000-4000-8000-000000000001', True), ('0a1b2c3d-0000-4000-8000-000000000002', False)):
                self.fill(old, now, files=[(named % 1, [], {'issues': [{'code': code}]}), fork(parent=parent), (named % 2, [use('g', OLD, 1, run=parent[:-1] + '2')], {})]).close()
                self.assertEqual(self.asked()[0]['withheld'] is not None, hidden, (code, parent))
        filled('counter_base_missing', part)
        self.least('incomplete logs: 1 problem in these dates')
        filled('counter_base_missing', part, fork(), ('/fork2', [use('f2', million=1, run='forked2')], {'codex_copy': {'parent': 'session', 'meta_line': 1}}))
        self.assertIn(words, self.asked()[0]['withheld'])  # Each fork repeats what the earlier log held.
        store = self.fill(old, now, files=[fork(), ('/parent', part, {})])
        store.failed_source('new', 's', '/never', 'source_import_failed:OSError', True)  # It has no kind but that of its source.
        store.close()
        self.assertIn(words, self.asked()[0]['withheld'])

    def test_incomplete_without_an_issue(self):
        """Fault: an ingest that did not finish gives a figure; or use without a time, or a run that is counted in no way, is not told."""
        old, now = use('old', OLD, 5), use('now', million=136.2)
        self.fill(old, now, state='running').close()
        self.assertIn('The last ingest did not finish', self.asked()[0]['withheld'])
        self.fill(old, now, use('timeless', None, 1), use('timeless too', None, 1)).close()
        self.least('incomplete logs: 2 problems in these dates')
        both = dict(run='both', million=9)
        self.fill(old, now, use('x', **both), use('y', None, **both, time_kind='aggregate', start=timestamp('2026-11-03T00:00:00Z'), end=timestamp('2026-11-04T00:00:00Z'))).close()
        self.assertEqual(self.least('incomplete logs: 1 problem in these dates')['list_per_unit_paid']['min'], '2.00')
        store = self.fill(old, now)
        with store.db:
            store.db.execute("UPDATE sources SET status='unavailable' WHERE id='/s'")
        store.close()
        self.least('incomplete logs: 1 problem in these dates')

    def test_copies_that_disagree(self):
        """Fault: a conflict of this provider in the dates gives a figure; one of another provider or of other dates withholds it, or is told as a
        problem in these dates; or one that cannot be placed gives a figure."""
        old, now = use('old', OLD, 5), use('now', million=136.2)

        def filled(*copies, inside=None):
            files = [(f'/{n}', [copy], {}) for n, copy in enumerate(copies)]
            self.fill(old, now, files=[*files, *([('/in', [copies[0]] if copies else [], {'issues': [{'code': inside, 'event': 'c'}]})] if inside else [])]).close()
            return self.asked()[0]
        disagree = 'between copies, so figures may be wrong either way'
        outside = [use('c', OLD, 1, model=model) for model in ('plain', 'credit')]
        zoo = [use('c', million=1, provider='zoo', model=model) for model in ('plain', 'credit')]
        run = [use('c', None, 1, model=model, time_kind='aggregate', start=timestamp(OLD), end=timestamp('2026-10-30T00:00:00Z')) for model in ('plain', 'credit')]
        for copies in (outside, zoo, run):
            one = filled(*copies)
            self.assertEqual((one['list_per_unit_paid'], one['list_estimates'][0]['complete']), ({'min': '2.00', 'max': '2.00', 'why_no_max': None}, True))
        timeless = [use('c', None, 1, model=model) for model in ('plain', 'credit')]
        for copies in ([use('c', million=1), use('c', million=1, model='credit')], [outside[0], use('c', million=1, model='credit')], [zoo[0], use('c', million=1)], timeless):
            self.assertIn(disagree, filled(*copies)['withheld'])
        self.assertIn(disagree, filled(use('c', million=1), inside='attribution_conflict')['withheld'])
        self.assertIsNotNone(filled(outside[0], inside='attribution_conflict')['list_per_unit_paid']['max'])
        self.assertIsNotNone(filled(zoo[0], inside='attribution_conflict')['list_per_unit_paid']['max'])
        self.assertEqual(filled(zoo[0], inside='identity_conflict')['list_per_unit_paid']['why_no_max'], 'incomplete logs: 1 problem in these dates')
        self.assertIn(disagree, filled(inside='attribution_conflict')['withheld'])  # Nothing is known of it.
        twice = [use('c', OLD, 1, run=run) for run in ('r1', 'r2')]  # Stored under the key and the run.
        self.fill(old, now, files=[('/in', twice, {'kind': 'claude', 'issues': [{'code': 'attribution_conflict', 'event': 'c'}]})]).close()
        self.assertIsNotNone(self.asked()[0]['list_per_unit_paid']['max'])
        near = ('/near', [use('c:d', million=0)], {})  # The key of another record.
        second = ('/second', [use('c', million=1)], {'primary': False})  # Not counted.
        self.fill(old, now, files=[*((f'/{n}', [copy], {}) for n, copy in enumerate(zoo)), near, second]).close()
        self.assertIsNotNone(self.asked()[0]['list_per_unit_paid'])
        bad = ('/bad', [use('bad', million=1)], {'issues': [{'code': 'invalid_json', 'line': 4}]})
        self.fill(old, now, files=[*((f'/{n}', [copy], {}) for n, copy in enumerate(zoo)), bad]).close()
        self.assertNotIn('more: see report', self.asked()[0]['withheld'])  # Only the cause that counts.

    def test_an_acknowledgment(self):
        """Fault: an acknowledged record still withholds the figure, is not told, or is told when it is of other dates; or a wrong acknowledgments
        file passes in silence."""
        issues = [{'code': 'invalid_json', 'line': 4}, {'code': 'invalid_json', 'line': 9, 'when': [1, 2]}]
        bad = ('/bad', [use('now', million=136.2)], {'issues': issues})
        self.fill(use('old', OLD, 5), files=[bad]).close()
        one = self.asked()[0]
        self.assertEqual((one['list_per_unit_paid'], one['problems_acknowledged']), (None, 0))
        accepted = self.root / 'accepted.json'
        accepted.write_text(json.dumps({'schema': 'workflow_auditor.acknowledgments.v1', 'acknowledgments': [
            {'registration': 's', 'path': '/bad', 'sha256': 'ab' * 32, 'code': 'invalid_json', 'line': line, 'reason': 'seen'} for line in (4, 9)]}))
        one, text = self.asked('--acknowledgments', accepted)
        self.assertEqual((one['list_per_unit_paid'], one['problems_acknowledged']), ({'min': '2.00', 'max': '2.00', 'why_no_max': None}, 1))
        self.assertTrue(one['list_estimates'][0]['complete'])  # As in `report`: subject to what was accepted.
        self.assertIn(' 2.00 USD of list price; 1 problem acknowledged\n', text)
        self.fill(use('old', OLD, 5), files=[bad, ('/low', [], {'codex_copy': {'run': 'low'}, 'issues': [{'code': 'counter_base_missing', 'line': 1}]})]).close()  # Not accepted.
        self.assertEqual(self.asked('--acknowledgments', accepted)[0]['list_per_unit_paid']['why_no_max'], 'incomplete logs: 1 problem in these dates')
        self.assertIn('cannot be read', self.refused('paid', '--acknowledgments', self.root / 'none'))

    def test_the_days_are_those_of_the_zone(self):
        """Fault: the use is that of days in UTC, or the day that the clocks change ends an hour early or late."""
        edges = ('2026-10-24T21:59:59Z', '2026-10-24T22:00:00Z', '2026-10-25T22:59:59Z', '2026-10-25T23:00:00Z')
        self.fill(*(use(f'e{n}', at, 10**n) for n, at in enumerate(edges))).close()
        one = self.asked('--tz', 'Europe/Madrid', rows=[row('2026-10-01', '2026-11-01')], dates=('--since', '2026-10-25', '--until', '2026-10-26'))[0]
        self.assertEqual((Decimal(one['list_estimates'][0]['known_min']), one['logs_begin'], one['list_per_unit_paid']['why_no_max']), (110, '2026-10-24', None))

    def test_a_load_that_takes_long(self):
        """Fault: a long wait has no word, a short one has it, or the word reaches stdout."""
        self.fill(use('now', million=1)).close()
        self.asked()
        words = 'Reading the logged use, to compare it with the cost.\n'
        self.assertNotIn(words, self.ok('paid', *DATES)[1])
        self.assertFalse([t for t in threading.enumerate() if isinstance(t, threading.Timer) and not t.finished.is_set()])
        said, real = threading.Event(), paid.report
        with mock.patch.multiple(paid, PATIENCE=0, aside=lambda text: (quota.aside(text), said.set()), report=lambda *args, **more: said.wait(30) and real(*args, **more)):
            out, err = self.ok('paid', *DATES)
        self.assertEqual((err, words in out), (f'{words}Database: {self.db}\n', False))

    def test_an_older_layout(self):
        """Fault: a row that an earlier version stored whole, without a scope, is left out of what the logs hold."""
        store = self.fill(use('now', million=136.2), newest='2026-11-02T00:00:00Z')
        for key, at, name in (('whole', OLD, 'acme'), ('last', '2026-11-30T00:00:00Z', 'bolt')):
            with store.db:
                store.db.execute("INSERT INTO observations(source_id,event_key,more) VALUES ('/s',?,?)", (key, json.dumps(use(key, at, 1, name).data())))
        store.close()
        one = self.asked()[0]
        self.assertEqual((one['logs_begin'], one['list_per_unit_paid']['why_no_max']), ('2026-10-28', None))
        self.assertEqual(json.loads(self.ok('paid', *DATES, '--format', 'json')[0])['no_payment_written'], ['bolt'])

    def test_use_without_a_payment(self):
        """Fault: a provider that is not in the file is hidden, or one is named that has no use in these dates, no known token, or no name."""
        self.fill(use('now', million=1), use('b', million=1, provider='bolt'), use('c', OLD, 1, provider='core'), use('u', million=1, provider='unknown'),
                  use('n', provider='none', tokens=Tokens(None, None, None, None))).close()
        self.assertIn('\nno payment written for bolt, which has logged use in these dates\nThe', self.asked()[1])
        self.assertEqual(json.loads(self.ok('paid', *DATES, '--format', 'json')[0])['no_payment_written'], ['bolt'])
        self.assertNotIn('bolt', self.asked('--provider', 'acme')[1])

    def test_without_a_database(self):
        """Fault: without a database the money is hidden, its absence is not told, or a wrong --db passes in silence."""
        def shown():
            code, text, error = self.cli('paid', *DATES)
            self.assertEqual((code, 'cost of these dates     68.10 EUR' in text, 'logged use' in text, 'not money' in text), (0, True, False, False))
            return error
        one = self.asked()[0]
        self.assertEqual([one[key] for key in ('list_estimates', 'logs_begin', 'list_per_unit_paid', 'withheld')], [None, None, None, 'the logged use was not read'])
        self.assertRegex(shown(), r'^The logged use is not shown: No database at \S+; run init-config, then ingest, first\n$')
        self.assertIn('does not exist', self.refused('paid', '--db', self.root / 'none'))
        self.db.write_text('not a database')
        self.assertIn('Not an SQLite database', shown())
        self.assertIn('Not an SQLite database', self.refused('paid', '--db', self.db))
        self.db.unlink()
        store = self.fill(use('now', million=1))
        with store.db:
            store.db.execute("UPDATE scopes SET data='{'")
        store.close()
        self.assertIn('The logged use is not shown: ', shown())
        self.assertIn('Cannot read the logged use', self.refused('paid', '--db', self.db))
        for name, value in (('config', []), ('config', {'sources': [3]}), ('config', {'prices': [1]}), ('config', {'prices': {'models': [1]}}), ('import_state', [1])):
            store = self.fill(use('now', million=1))
            with store.db:
                store.db.execute('UPDATE metadata SET value=? WHERE key=?', (json.dumps(value), name))
            store.close()
            with self.subTest(value=value):
                self.assertIn('The logged use is not shown: ', shown())
                self.assertIn('Cannot read the logged use', self.refused('paid', *DATES, '--db', self.db))
        before = self.db.read_bytes()
        shown()
        self.assertTrue(self.db.read_bytes() == before)
