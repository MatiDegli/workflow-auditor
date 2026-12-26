"""`paid`: money from a file written by hand. Every amount and name is invented."""
from datetime import date, datetime, timedelta, timezone
from fractions import Fraction
from pathlib import Path
import argparse
import contextlib
import io
import json
import re

from test_folder import QUERIES, FolderCase
from workflow_auditor import paid
from workflow_auditor.cli import main

DOCS = Path(__file__).resolve().parent.parent / 'docs' / 'commands.md'
SECRET = '73519.42'


def row(since='2026-11-01', until='2026-12-01', amount=68.10, **more):
    """A payment of 2.27 a day, when nothing else is said."""
    days = {'since': since, 'until': until} if since else {}
    return {'provider': 'acme', 'paid': since or '2026-11-01', 'amount': amount, 'currency': 'EUR', **days, **more}


class PaidTests(FolderCase):
    def setUp(self):
        super().setUp()
        self.file = self.own / 'payments.json'
        self.own.mkdir()

    def write(self, *rows):
        self.file.write_text(json.dumps({'schema': paid.SCHEMA, 'payments': rows}))

    def asked(self, rows, since='2026-11-01', until='2026-12-01', *more):
        """The first provider in JSON, and the text."""
        self.write(*rows)
        dates = ('paid', '--since', since, '--until', until, *more)
        return json.loads(self.ok(*dates, '--format', 'json')[0])['providers'][0], self.ok(*dates)[0]

    def cost(self, rows, *dates):
        return [(cash['cost_of_dates_min'], cash['cost_of_dates_max']) for cash in self.asked(rows, *dates)[0]['billed_cash']]

    def test_the_example_of_the_documents(self):
        """Fault: a figure of the approved sample changes, the documents show another output, or a total adds rounded figures."""
        section = DOCS.read_text(encoding='utf-8').split('## Money paid\n')[1].split('\n## ')[0]
        file, shown = (re.search(rf'```{kind}\n(.*?)```', section, re.S).group(1) for kind in ('json', 'text'))
        self.file.write_text(file)
        dates = ('paid', '--since', '2026-11-01', '--until', '2026-12-01')
        use = re.compile('^  (?:logged use|per 1) .*\n|^(?:The list price|A plan may) .*\n', re.M)  # In test_paid_use.py.
        self.assertEqual(self.ok(*dates)[0], use.sub('', shown))
        cash = {'currency': 'EUR', 'paid_in_dates': '114.50', 'payments': 2, 'cost_of_dates_min': '52.37', 'cost_of_dates_max': '114.27'}
        self.assertEqual(json.loads(self.ok(*dates, '--provider', 'openai', '--format', 'json')[0]), {
            'schema': 'workflow_auditor.paid.v1', 'since': '2026-11-01', 'until': '2026-12-01', 'tz': 'UTC', 'billed_cash': [cash],
            'providers': [{'provider': 'openai', 'billed_cash': [cash], 'credits_bought': '700', 'days_without_payment': [], 'plans_ended': [],
                           'list_estimates': None, 'logs_begin': None, 'list_per_unit_paid': None, 'withheld': 'the logged use was not read',
                           'problems_acknowledged': None}],
            'no_payment_written': None})
        thirds = [row(until='2026-11-04', amount=0.01, provider=name) for name in 'abc']
        self.assertIn('All of them               0.03 EUR paid; cost 0.01 EUR\n', self.asked(thirds, '2026-11-01', '2026-11-02')[1])

    def test_the_example_of_the_help(self):
        """Fault: the file that --help shows is refused, or --help promises an option that is not there."""
        with contextlib.redirect_stdout(io.StringIO()) as out, self.assertRaises(SystemExit):
            main(['paid', '--help'])
        self.file.write_text(re.search(r'^  \{.*?\]\}$', paid.HELP, re.S | re.M).group())
        self.assertIn(paid.HELP.strip(), out.getvalue())
        self.assertIn('61.90 EUR, 1 payment\n  credits bought          700\n', self.ok('paid', '--since', '2026-11-20', '--until', '2026-11-21')[0])
        self.assertLessEqual({'--db', '--acknowledgments'}, set(re.findall('--[a-z]+', out.getvalue())))

    def test_the_days_of_a_payment(self):
        """Fault: `until` is counted as covered, a payment across the edge counts whole, or a day of 23 or 25 hours counts as 0 or 2."""
        for since, until, cost in (('2026-10-20', '2026-11-02', '2.27'), ('2026-11-30', '2026-12-15', '2.27'), ('2026-11-10', '2026-11-15', '11.35'),
                                   ('2026-10-01', '2027-01-01', '68.10')):
            self.assertEqual(self.cost([row()], since, until), [(cost, cost)])
        self.assertEqual(self.cost([row()], '2026-12-01', '2026-12-05') + self.cost([row()], '2026-10-01', '2026-11-01'), [])
        for since, until, day in (('2026-10-01', '2026-11-01', 25), ('2026-03-01', '2026-04-01', 29)):
            one, text = self.asked([row(since, until, 70.37)], f'{since[:8]}{day}', f'{since[:8]}{day + 1}', '--tz', 'Europe/Madrid')
            self.assertEqual((one['billed_cash'][0]['cost_of_dates_min'], one['days_without_payment']), ('2.27', []))
            self.assertIn('(1 day, Europe/Madrid)', text)

    def test_parts_add_up_exactly(self):
        """Fault: the shares over two joined ranges do not add up to the payment, an amount passes through a float, or a cost is
        rounded before it is written."""
        self.write(row('2026-11-03', '2026-12-04', 10.01), row(amount=0.1), row(amount=0.2))
        first = date(2026, 11, 1)
        for payment in paid.read(self.file):
            for n in range(40):
                middle = first + timedelta(n)
                parts = [payment.cost(first, middle)[0], payment.cost(middle, date(2026, 12, 9))[0]]
                self.assertEqual((sum(parts), {type(part) for part in parts}), (Fraction(payment.amount), {Fraction}))
        self.assertEqual(Fraction(paid.read(self.file)[1].amount), Fraction(1, 10))
        one, = paid.cash(paid.read(self.file)[:1], first, date(2026, 11, 13))
        self.assertEqual((one.paid, one.least, one.most), (Fraction(1001, 100), Fraction(1001, 310), Fraction(1001, 310)))
        big = [row(amount=900000000000.0001, name=name) for name in 'abc']
        one, text = self.asked(big)
        self.assertEqual({v for k, v in one['billed_cash'][0].items() if k[-1] in 'snx' and k != 'payments'}, {'2700000000000.0003'})
        self.assertIn('2,700,000,000,000.0003 EUR, 3 payments', text)

    def test_what_is_added(self):
        """Fault: a refund is added, two plans of one provider count once, two currencies are added, or a row with amount 0 counts as a payment."""
        refund = row('2026-11-21', '2026-12-01', -22.70)
        one, text = self.asked([row(), refund])
        self.assertEqual(one['billed_cash'][0], {'currency': 'EUR', 'paid_in_dates': '45.40', 'payments': 2, 'cost_of_dates_min': '45.40', 'cost_of_dates_max': '45.40'})
        self.assertEqual(self.cost([row(), refund], '2026-11-21', '2026-11-22'), [('0.00', '0.00')])
        self.assertEqual(self.cost([row(name='a'), row(name='b')]), [('136.20', '136.20')])
        one, text = self.asked([row(until='2026-11-11', amount=22.70), row('2026-11-11', '2026-12-01', 0)])
        self.assertEqual(one['billed_cash'][0]['payments'], 1)
        self.assertIn('  paid in these dates     22.70 EUR, 1 payment\n', text)
        one, text = self.asked([row(), row(currency='USD', amount=33.10), row(provider='other', currency='USD', amount=7.30)])
        self.assertEqual([(c['currency'], c['paid_in_dates'], c['cost_of_dates_max']) for c in one['billed_cash']], [('EUR', '68.10', '68.10'), ('USD', '33.10', '33.10')])
        self.assertIn('\n  paid in these dates     68.10 EUR, 1 payment\n                          33.10 USD, 1 payment\n', text)
        self.assertIn('\nAll of them               68.10 EUR paid; cost 68.10 EUR\n                          40.40 USD paid; cost 40.40 USD\n', text)

    def test_bought_credits(self):
        """Fault: open credits count before their purchase, or as a fact; credits with days are not divided as the rest; a purchase
        before the dates is told as one inside them; credits are joined to another currency; or a row with amount 0, as the tool advises for the
        days before, uncovers the days after or counts as the first purchase."""
        bought = row(None, amount=70.37, credits=700.5, paid='2026-11-10')
        for until, cost in (('2026-11-10', []), ('2026-11-11', [('0.00', '70.37')]), ('2027-06-01', [('0.00', '70.37')])):
            self.assertEqual(self.cost([bought], '2026-11-01', until), cost)
        self.assertEqual(self.cost([bought], '2027-01-01', '2027-01-02'), [('0.00', '70.37')])
        self.assertEqual(self.cost([row(), bought], '2026-11-01', '2026-11-10'), [('20.43', '20.43')])
        one, text = self.asked([bought])
        self.assertEqual((one['credits_bought'], one['days_without_payment']), ('700.5', [{'since': '2026-11-01', 'until': '2026-11-10'}]))
        self.assertIn('0.00 to 70.37 EUR (an estimate), for 21 of the 30 days; the credits may not be used up', text)
        for until, gaps in (('2026-11-10', []), ('2026-11-05', [{'since': '2026-11-05', 'until': '2026-11-10'}])):
            self.assertEqual(self.asked([bought, row(until=until, amount=0)])[0]['days_without_payment'], gaps)
        one, text = self.asked([bought], '2026-11-11')
        self.assertEqual((one['credits_bought'], 'credits bought' in text), ('0', False))
        self.assertIn(' 70.37 EUR, 1 payment\n                          7.30 USD, 1 payment\n  credits bought          700.5\n  cost',
                      self.asked([bought, row(currency='USD', amount=7.30)])[1])
        used = {**bought, 'since': '2026-11-10', 'until': '2026-12-11'}
        self.assertEqual(self.cost([used], '2026-11-10', '2026-11-12'), [('4.54', '4.54')])
        self.assertIn('cost of these dates     nothing\nThe', self.asked([used], '2027-01-01', '2027-01-05')[1])
        self.assertEqual(self.asked([row(until='2026-11-20'), bought])[0]['days_without_payment'], [{'since': '2026-11-20', 'until': '2026-12-01'}])

    def test_days_that_no_payment_covers(self):
        """Fault: a gap of one day is hidden, one is seen inside a longer payment, a refund fills one, the order of the rows matters, or
        the total hides that days are missing."""
        rows = [row(until='2026-11-09'), row('2026-11-02', '2026-11-05', 5.30), row('2026-11-10', '2026-11-20'), row('2026-11-09', '2026-11-10', -1.10),
                row('2026-11-25', '2026-11-28', 0)]
        one, text = self.asked(rows, '2026-10-30')
        self.assertEqual([(gap['since'][5:], gap['until'][5:]) for gap in one['days_without_payment']],
                         [('10-30', '11-01'), ('11-09', '11-10'), ('11-20', '11-25'), ('11-28', '12-01')])
        self.assertIn('  no payment covers 30 to 31 Oct, 9 Nov, 20 to 24 Nov, 28 to 30 Nov: write it', text)
        self.assertIn('for 21 of the 32 days\n', text)
        self.assertEqual(self.asked(rows[::-1], '2026-10-30'), (one, text))
        missing = ', without the days that no payment covers\n'
        self.assertIn('All of them               75.40 EUR paid; cost 75.40 EUR' + missing, self.asked([row(), row(until='2026-11-20', amount=7.30, provider='zed')])[1])
        self.assertNotIn(missing, self.asked([row(), row(provider='zed')])[1])
        self.assertIn('no payment covers 1 Dec 2026 to 1 Jan 2027:', self.asked([row()], until='2027-01-02')[1])
        text = self.asked([row(), row(provider='zed')], '2026-12-01', '2026-12-05')[1]
        self.assertEqual(text.count('no payment written for these dates'), 2)
        self.assertIn('no payment written', self.asked([row()], '2026-11-01', '2026-11-05', '--provider', 'acne')[1])
        self.write()
        self.assertIn('The file has no payments yet.', self.ok('paid')[0])

    def test_a_plan_that_ends(self):
        """Fault: a second plan ends in silence; the line comes for a renewed plan, a finished one, extra use on top of a plan, or days
        already named; the order of the rows matters; or a year is missing."""
        def ends(*rows, until='2026-12-01'):
            one, text = self.asked(rows, '2026-11-01', until)
            self.assertEqual(text.count('has no later row'), len(one['plans_ended']))
            self.assertEqual(self.asked(rows[::-1], '2026-11-01', until)[0]['plans_ended'], one['plans_ended'])
            return one['plans_ended']
        main, second = row(name='main'), row('2026-10-16', '2026-11-16', name='second')
        self.assertEqual(ends(main, second), ['2026-11-16'])
        self.assertIn('  a plan ends on 16 Nov and has no later row: ended, or not written?\n', self.asked([main, second])[1])
        self.assertIn('  a plan ends on 16 Nov 2026 and has', self.asked([row(until='2027-02-01', name='main'), second], until='2027-01-02')[1])
        self.assertEqual(ends(main, row('2026-10-01', '2026-11-01', name='second')), ['2026-11-01'])  # Not told by October.
        self.assertEqual(self.asked([row('2026-10-01', name='main'), row('2026-10-01', '2026-11-01', name='second')], '2026-10-01', '2026-11-01')[0]['plans_ended'], [])
        self.assertEqual(ends(main, row('2026-11-05', '2026-11-12', 9.70)) + ends(main, row('2026-11-05', '2026-11-12', 9.70, name='main')), [])
        self.assertEqual(ends(main, row('2026-10-16', '2026-11-16')), ['2026-11-16'])
        self.assertEqual(ends(main, second, row('2026-11-16', '2026-12-16', name='second')), [])
        self.assertEqual(ends(main, second, row('2026-11-16', '2026-11-20', 0, name='second')), [])
        self.assertEqual(ends(main, second, until='2026-11-16') + ends(second) + ends(main), [])
        self.assertEqual(ends(main, row('2026-10-16', '2026-11-16', -4.30, name='x'), row('2026-10-16', '2026-11-16', 4.30, credits=9, name='y')), [])

    def test_the_dates(self):
        """Fault: today is left out or taken in another zone, a time of day is cut in silence, or --until is blamed when nobody gave it."""
        self.write(row())
        parser = argparse.ArgumentParser()
        paid.options(parser, '')
        for argv, dates in (([], ('10-14', '11-11')), (['--tz=+02:00'], ('10-15', '11-12')), (['--until', '2026-11-05'], ('10-08', '11-05')),
                            (['--since', '2026-11-09'], ('11-09', '11-11'))):
            with contextlib.redirect_stdout(io.StringIO()) as out:
                paid.run(parser.parse_args([*argv, '--format', 'json']), datetime(2026, 11, 10, 23, 30, tzinfo=timezone.utc))
            self.assertEqual(tuple(json.loads(out.getvalue())[key][5:] for key in ('since', 'until')), dates)
        for value in ('2026-11-01T00:00:00Z', '20261101', '2026-11-31', SECRET):
            self.assertEqual(self.refused('paid', '--since', value), 'Write --since as a day, such as 2026-11-01: payments have no time of day')
        now = datetime(2026, 11, 10, 23, 30, tzinfo=timezone.utc)
        with self.assertRaisesRegex(ValueError, '^--since is after today, 2026-11-10: give --until too$'):
            paid.run(parser.parse_args(['--since', '2026-11-11']), now)
        with contextlib.redirect_stdout(io.StringIO()):
            paid.run(parser.parse_args(['--since', '2026-11-11', '--tz=+02:00']), now)
        self.assertIn('must be after --since', self.refused('paid', '--since', '2026-11-02', '--until', '2026-11-02'))
        self.assertIn('Unknown time zone', self.refused('paid', '--tz', 'Nowhere'))
        self.ok('paid', '--until', '0001-01-05')

    def test_a_file_that_is_wrong(self):
        """Fault: an amount is repeated in an error, an equal row or another wrong one is accepted, or one gives a traceback."""
        number = "write amount as a number with a point and no quotes, such as 17.35"
        good = json.dumps(row(amount=float(SECRET)))
        cases = [(good.replace(old, new, 1), words) for old, new, words in (
            (SECRET, f'"{SECRET}"', number), (SECRET, '"73519,42"', number), (SECRET, 'true', number), (SECRET, 'NaN', number), (SECRET, '-Infinity', number),
            (f'"amount": {SECRET}, ', '', number), (SECRET, SECRET + '001', 'too many digits'), (SECRET, '73519e9', 'too many digits'), (SECRET, '-73519e9', 'too many digits'), (SECRET, '73519e999999999', 'too many digits'),
            (SECRET, '73519e' + '9' * 30, 'too long to read'), (SECRET, '73519,42', 'not valid JSON'), (SECRET, SECRET + '"', 'not valid JSON'),
            ('"amount": ', f'"{SECRET}": 1, "amount": ', 'an unknown key: one with a digit'), ('"amount": ', '"amuont": 1, "amount": ', "an unknown key: 'amuont'"),
            ('"amount": ', '"amount": 73519, "amount": ', "duplicate JSON key: 'amount'"), ('"amount": ', '"73519": 1, "73519": 2, "amount": ', 'duplicate JSON key: one with'),
            ('"EUR"', SECRET, 'three capital letters'), ('"EUR"', '"eur"', 'three capital letters'), ('"acme"', SECRET, 'write provider'), ('"acme"', '""', 'write provider'),
            ('"until": "2026-12-01"', f'"until": {SECRET}', 'write until as a day, such as 2026-11-10'), ('"2026-12-01"', '"20261201"', 'write until as a day'),
            ('"paid": "2026-11-01"', '"paid": "2026-11-31"', 'write paid as a day'), ('"2026-12-01"', '"2026-11-01"', 'until must be after since'),
            (', "until": "2026-12-01"', '', 'write the days it covers, since and until'), (', "since": "2026-11-01", "until": "2026-12-01"', '', 'write the days it covers'),
            ('"EUR"', f'"EUR", "credits": "{SECRET}"', 'write credits as a number without quotes'), ('"EUR"', '"EUR", "credits": 0', 'above 0'),
            (SECRET, f'-{SECRET}, "credits": 5', 'write a refund'), ('"EUR"', f'"EUR", "name": {SECRET}', 'write name as text'), (good, SECRET, 'must be an object'))]
        for text, words in cases:
            with self.subTest(text=text):
                self.file.write_text(f'{{"schema": "{paid.SCHEMA}", "payments": [{json.dumps(row(provider="first"))}, {text}]}}')
                message = self.refused('paid')
                self.assertIn(words, message)
                self.assertNotIn('73519', message)
                self.assertTrue(message.startswith(('payment #2', 'Payments file')), message)
        whole = f'{{"schema": "{paid.SCHEMA}", "payments": [{good}, {good.replace(SECRET, SECRET + "0")}]}}'
        for data, words in ((whole, 'payments #1 and #2 are the same: delete one, or give each a name'), (whole.replace(', {', ', ', 1), 'not valid JSON'),
                            (whole.replace('}]', '},]'), 'not valid JSON'), (whole.replace('.v1', SECRET), 'schema must be'), (f'[{SECRET}]', 'must be a JSON object'),
                            (whole.replace('"payments"', f'"{SECRET}"'), 'unknown key'), (f'{{"schema": "{paid.SCHEMA}", "payments": {SECRET}}}', 'needs a list'),
                            (whole.replace('acme', 'acmé').encode('latin-1'), 'not valid JSON'), ('[' * 200_000, 'not valid JSON')):
            with self.subTest(words=words):
                self.file.write_bytes(data if isinstance(data, bytes) else data.encode())
                message = self.refused('paid')
                self.assertIn(words, message)
                self.assertNotIn('73519', message)
        self.file.unlink()
        self.assertEqual(self.refused('paid'), f'No payments at {self.file}. Write it by hand; paid --help shows an example')
        self.file.symlink_to(self.root / 'nowhere')
        self.assertEqual(self.refused('paid'), f'{self.file} is a link to a file that is not there')
        self.assertIn('directory', self.refused('paid', '--file', self.own))

    def test_a_name_that_a_terminal_cannot_show(self):
        """Fault: a name of the file sends control codes to the terminal, or a letter that the output cannot hold gives a traceback."""
        self.write(row(provider='ac\x1b[31mmé'))
        out = io.TextIOWrapper(io.BytesIO(), 'ascii')
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(main(['paid', '--since', '2026-11-01', '--until', '2026-12-01']), 0)
        out.flush()
        self.assertIn(b'\nac?[31mm\\xe9\n', out.buffer.getvalue())

    def test_no_other_command_knows_the_file(self):
        """Fault: an amount reaches the database or another command's output, or that output changes; or `paid` writes something."""
        page, database = self.root / 'page.html', self.own / 'history.sqlite'
        until = ('--until', '2026-10-21T00:00:00Z')

        def outputs():
            self.ok('ingest', '--full')
            self.ok('html', '--output', page, *until)
            return [self.cli(*argv) for argv in (*QUERIES, ('report', '--format', 'text'), ('quota',))], page.read_text()
        self.ok('init-config')
        before = outputs()
        self.write(row(amount=float(SECRET), name='sentinel-plan', provider='sentinel-provider'))
        self.assertEqual(outputs(), before)
        files = {path: path.read_bytes() for path in self.own.iterdir()}
        self.assertIn('73,519.42 EUR', self.ok('paid', '--since', '2026-11-01', '--until', '2026-12-01')[0])
        self.assertEqual({path: path.read_bytes() for path in self.own.iterdir()}, files)
        for path in (*set(files) - {self.file}, page):
            for word in (b'73519', b'73,519', b'sentinel'):
                self.assertNotIn(word, path.read_bytes(), path)
        self.assertIn(database, files)
