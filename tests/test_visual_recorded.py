"""`html` with recorded times, the default: every hour of the page comes from them, and `--activity buckets` gives the page of before."""
from contextlib import redirect_stderr, redirect_stdout
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock
from zoneinfo import ZoneInfo
import base64
import hashlib
import io
import json
import math
import random
import re
import unittest

from test_visual import DAY, END, HOUR, MODELS, FiguresCase, event, history, silent
from workflow_auditor import visual
from workflow_auditor.cli import main
from workflow_auditor.present import hours, recorded_words
from workflow_auditor.query import MIXED_TIMES, RECORDED_FIGURES, Selection, compare_periods, report
from workflow_auditor.visual import _thin
from workflow_auditor.visual_page import document


def timed(key, start, end, at=None, **kw):
    return event(key, end if at is None else at, activity_start=start, activity_end=end, activity_basis='native', **kw)


def recorded_history(seed):
    """The runs of history(), most with times: some worked, slept or ran a tool past a midnight, or the logs date them long after."""
    pick, events = random.Random(seed), []
    for e in history(days=58, seed=seed):
        chance = pick.random()
        if chance > .9 or pick.random() > .6:
            events += [e] if chance > .9 else []  # Without times; and fewer in all, to be quick.
            continue
        start = e.at - pick.choice((0, 5.25, 400, 3000))
        end = max(start, e.at + pick.choice((-2000, 0, 0, 90.5, 600, 7000)))
        more = {name: end + pick.choice((40, 900, 9 * HOUR)) for name in ('shell_until', 'unclear_until') if pick.random() < .2}
        repo = pick.choice(('alpha', 'delta')) if pick.random() < .1 else e.repo
        events.append(replace(e, activity_start=start, activity_end=end, activity_basis='native', repo=repo, **more))
    for n in range(pick.choice((0, 3))):  # Totals: alone, across a midnight, with their own times, or of a run that is also told in detail.
        start, twin = END - pick.randrange(2, 56 * 24) * HOUR, pick.choice(events)
        own = pick.choice(({}, dict(agent=f'own-{n}', activity_start=start + 60, activity_end=start + 2000, activity_basis='own')))
        events.append(silent(f'total-{n}', start, start + pick.choice((1, 30)) * HOUR, **own, **pick.choice((
            {}, dict(run=twin.run, provider=twin.provider, model=twin.model)))))
    return events


def long_run(agents, answers, days=5, seed=1):
    """One run of days with many short answers, whose times are as odd as those of a log: half of the agents work now and then,
    and half without rest until they have given theirs."""
    pick, events = random.Random(seed), []
    for a in range(agents):
        at = END - days * DAY + pick.random() * DAY * (days - 1) * (a % 2)
        for n in range(answers):
            at += pick.random() * (2 * days * DAY / answers * .95 if a % 2 == 0 else 60)
            events.append(timed(f'{a}-{n}', round(at, 3), round(at + pick.uniform(1, 40), 3), agent=f'a{a}', parent='a0' if a else None))
    return [e for e in events if e.activity_end < END]


class RecordedCase(FiguresCase):
    method = 'recorded'

    def figures(self, **kw):
        """The page, once its timelines are compared with the times they draw."""
        data = super().figures(**kw)
        if data.get('activity') == 'recorded':
            with mock.patch.object(visual, '_bars', lambda active, after, *_: [[after(low), after(high)] for low, high in active]), mock.patch.object(visual, '_curve', lambda once, *_: once):
                full = super().figures(**kw)
            for period, whole in zip(data['periods'], full['periods']):
                for view, exact in zip(period['views'], whole['views']):
                    for run, times in zip(view['largest'], exact['largest']):
                        super().check_drawing(times)
                        self.compare_drawing(run, times)
            self.assertEqual(self.printed(data), self.printed(full))
        return data

    def printed(self, value):
        """All but the drawings."""
        if isinstance(value, dict):
            return {k: self.printed(v) for k, v in value.items() if k not in ('iv', 'once')}
        return [self.printed(v) for v in value] if isinstance(value, list) else value

    def check_drawing(self, run):
        """Done in figures(), since the drawing alone does not add up to the hours."""

    def compare_drawing(self, run, exact):
        length, edges = sum(b - a for a, b in run['spans']), {x for span in run['spans'] for x in span}
        step = max(1, math.ceil(length / 2000))
        for agent, times in zip(run['agents'], exact['agents']):
            bars = agent['iv']
            held = [[x for x in times['iv'] if low <= x[0] and x[1] <= high] for low, high in bars]
            self.assertEqual(sum(held, []), times['iv'])
            self.assertTrue(all(b[0][0] - a[-1][1] > step - 1e-5 for a, b in zip(held, held[1:])))
            for (low, high), inside in zip(bars, held):  # No bar is a second longer than what it joins.
                self.assertTrue(inside[0][0] - low < 1 and high - inside[-1][1] < 1, (low, high, inside))
                self.assertTrue(all(b[0] - a[1] < step + 1e-5 for a, b in zip(inside, inside[1:])))
        curve, steps = run['once'], exact['once'] + [[math.inf, 0]]
        self.assertEqual((max(n for _, n in curve), curve[0][0], curve[-1]), (run['peak'], 0, [run['spans'][-1][1], 0]))
        for (low, n), (high, _) in zip(curve, curve[1:]):
            self.assertEqual(n, max((working for (x, working), (end, _) in zip(steps, steps[1:]) if x < high and end > low), default=0), (low, high))
        self.assertTrue(all(x in edges or x % step == 0 for x, _ in curve))

    def compare_view(self, view, provider, providers, names, since, until, n, tz):
        super().compare_view(view, provider, providers, names, since, until, n, tz)
        chosen = Selection(since.timestamp(), until.timestamp(), providers=(provider,) if provider else (), activity='recorded')
        summary = report(self.store, chosen)['summary']
        found, blocks = summary['activity'], report(self.store, replace(chosen, activity='buckets'))['summary']['activity']
        what, how = view['notes'][-1]
        told = recorded_words([summary])
        earlier = f"10-minute blocks): {hours(blocks['known_agent_hours'])} {'known ' if blocks['agent_hours'] is None else ''}agent-hours. The work"
        self.assertEqual(earlier in how, found['recorded_events'] > 0, how)
        back = timedelta(days=n)
        two = compare_periods(self.store, replace(chosen, since=(since - back).timestamp(), until=(until - back).timestamp()), chosen)
        warned = [action for _, action in view['notes'] if action == MIXED_TIMES]
        self.assertEqual(warned, [two['activity_warning']] if two['activity_warning'] and not view['change']['why'] else [])
        said = {name: re.search(pattern, how) for name, pattern in (
            ('blocks', r'(All|[\d.,<]+) of these (known )?hours are estimates, from the 10-minute blocks of ([\d,]+ events?) without times'),
            ('shell', r'([\d.,<]+) (known )?h waiting in the shell'), ('unclear', r'([\d.,<]+) (known )?h unclear'))}
        for name, pattern, key in (('blocks', r'(All|[\d.,<]+) of these (known )?agent-hours are estimated: ([\d,]+ events?)', 'bucketed_events'),
                                   ('shell', r'([\d.,<]+) (known )?h waiting in the shell', 'shell_wait_agent_hours'),
                                   ('unclear', r'([\d.,<]+) (known )?h unclear', 'unclear_agent_hours')):
            expected = re.search(pattern, ' '.join(told))
            self.assertEqual((bool(said[name]), bool(expected)), (bool(found[key]),) * 2, how)
            if expected:
                self.assertEqual(said[name].groups(), expected.groups(), how)
        self.assertEqual(what, 'Hours come from the times in the logs.')
        self.assertLess(len(how.split()), 85)

    def week(self, **kw):
        return self.compare(until=END, **kw)['periods'][0]['views'][0]


class SameFiguresTests(RecordedCase):
    def test_random_histories(self):
        """Fault: a figure of the page is not the one of report, series or runs: joining answers changes hours, or a day, a period or
        the days before lose the work of an answer dated outside them, or count its tokens and its run."""
        for seed, dates in enumerate(({}, {'until': END - 7 * HOUR - 437}, {'tz': 'Australia/Lord_Howe'}, {'tz': 'Asia/Kathmandu', 'until': END - 5 * HOUR}, {}, {})):
            with self.subTest(seed=seed):
                self.put(recorded_history(seed))
                self.compare(**dates)

    def test_answers_that_follow_each_other_are_one_stretch(self):
        """Fault: every answer is counted again for each figure, which costs time; or a pause between two is work."""
        at = END - 10 * HOUR
        self.put([timed(f'{n:03}', at + n * 30, at + n * 30 + 30) for n in range(200)] + [timed('later', at + 6060, at + 6120)])
        self.assertEqual(len(_thin(self.events, Selection(END - DAY, END, activity='recorded'), [END - DAY])), 2)
        run = self.week()['largest'][0]
        self.assertEqual(run['agents'][0]['iv'], [[0, 6000], [6060, 6120]])
        self.assertEqual((run['once'], run['h']), ([[0, 1], [6000, 0], [6060, 1], [6120, 0]], [6060 / HOUR, '']))

    def test_waits_that_start_inside_other_work(self):
        """Fault: what joins answers takes a wait that ends before the work for work, or loses the longest one."""
        at = END - 10 * HOUR
        self.put([timed('a', at, at + 100, shell_until=at + 4000.0), timed('b', at + 50, at + 900, shell_until=at + 1000.0, unclear_until=at + 5000.0),
                  timed('c', at + 3000, at + 3000, unclear_until=at + 3100.0), event('d', at + 7300)])
        found = report(self.store, Selection(activity='recorded'))['summary']['activity']
        self.assertEqual([round(found[k] * HOUR) for k in RECORDED_FIGURES if k != 'bucketed_events'], [900, 600, 3100, 1000])
        self.assertIn('0.9 h waiting in the shell', self.week()['notes'][-1][1])


class ShapeTests(RecordedCase):
    def test_three_agents_for_one_hour(self):
        """The agent-hour contract; and a parent that only waits for them adds nothing."""
        at = END - 5 * HOUR - 17
        self.put([timed('p', at - 60, at, agent='p')] + [timed(f'{a}{i}', at + i * 600, at + i * 600 + 600, agent=a, parent='p') for a in 'abc' for i in range(6)])
        run = self.week()['largest'][0]
        self.assertEqual((run['h'], run['peak'], run['once']), ([3 + 1 / 60, ''], 3, [[0, 1], [60, 3], [3660, 0]]))

    def test_a_run_whose_answer_is_dated_after_the_dates(self):
        """Fault: its hours are lost; its tokens, cost or run count twice; its cost is "Unknown"; or nothing says why it has a row and no agent."""
        self.put([event('a', END - DAY), timed('b', END - 1000, END + 100, at=END + 50, run='late', agent='late', repo='beta')])
        view = self.week()
        self.assertEqual((view['status'], view['events'], view['runs'], view['input']), ('ready', 1, [1, ''], [1000, '']))
        run = view['largest'][0]
        self.assertEqual((run['h'], run['n'], [(c['min'], c['s']) for c in run['cost']]), ([1000 / HOUR, ''], 0, [(0, '')]))
        self.assertEqual((len(run['agents']), run['apart']), (1, [1, 0]))
        first = END - 7 * DAY  # One that only waits inside the dates has no row to explain.
        self.put([timed('a', END - 900, END - 800), timed('b', first - 90, first - 50, agent='early', shell_until=first + 50.0)])
        self.assertEqual(self.week()['largest'][0]['apart'], [0, 0])

    def test_a_withheld_run_gives_no_hour_from_outside(self):
        """Fault: a run told as a total and in detail is withheld, but its answer dated after the dates still counts."""
        self.put([event('a', END - DAY, run='x', agent='x'), silent('sum', END - 2 * DAY, END - HOUR, run='run'), timed('b', END - 9000, END - 8000),
                  timed('c', END - 1000, END + 100, repo='beta')])
        view = self.week()
        self.assertEqual(view['h'], [1 / 6, '~'])
        self.assertEqual([g['h'] for g in view['repos']['list']], [[1 / 6, '~'], [None, '?']])

    def test_a_run_withheld_on_one_day_only(self):
        """Fault: answers are joined across a midnight, so the day that also has the run's total counts them."""
        self.put([timed('a', END - 30 * HOUR, END - 29 * HOUR), timed('b', END - 5 * HOUR, END - 4 * HOUR), silent('sum', END - 6 * HOUR, END - HOUR, run='run')])
        self.assertEqual([d['h'] for d in self.week()['days'][-2:]], [[1, ''], [None, '?']])

    def test_an_agent_that_only_slept(self):
        """Fault: the page draws it with "hours unknown", or gives its repository a day of 0 h."""
        at = END - 2 * DAY + 5 * HOUR
        self.put([timed('a', at, at + 60), timed('b', at, at, agent='child', parent='root', repo='beta', shell_until=at + 900.0)])
        view = self.week()
        self.assertEqual((len(view['largest'][0]['agents']), view['largest'][0]['n'], view['largest'][0]['apart'], view['runs_without_hours']), (1, 2, [0, 1], 0))
        self.assertEqual([(g['h'], len(g['d'])) for g in view['repos']['list']], [([1 / 60, ''], 1), ([0, ''], 0)])

    def test_a_run_is_named_after_the_repository_with_most_work(self):
        """Fault: many short pieces of work count more than one long one."""
        at = END - 10 * HOUR
        self.put([timed('long', at, at + 5000)] + [timed(f's{n}', at + 6000 + n * 100, at + 6010 + n * 100, repo='beta', role='scout') for n in range(9)])
        data = self.figures(until=END)
        run = data['periods'][0]['views'][0]['largest'][0]
        self.assertEqual([data['repos'][i]['name'] for i in run['repos']], ['alpha', 'beta'])
        self.assertEqual(data['roles'][run['agents'][0]['r']], {'standard': 'lead'})

    def test_joined_answers_keep_what_the_page_needs(self):
        """Fault: a repository whose answers have no length disappears; a tool loses its client, and its name; an agent loses its parent, and its place;
        a pause under a second is joined to the work; or a time has digits that no log has."""
        at = END - 10 * HOUR + .1
        self.put([timed('child', at, at + 1.1, agent='child', parent='root'), timed('lead', at + 9, at + 10, role='reviewer'),
                  timed('again', at + 10.7, at + 11.4, role='reviewer'), timed('none', at + 20, at + 20, repo='beta')])
        data = self.figures()
        view = data['periods'][0]['views'][0]
        run = view['largest'][0]
        self.assertEqual([data['repos'][g['i']]['name'] for g in view['repos']['list']], ['alpha', 'beta'])
        self.assertEqual([tool['name'] for tool in data['tools']], ['Claude Code'])
        self.assertEqual([data['roles'][agent['r']] for agent in run['agents']], [{'standard': 'reviewer'}, {'standard': 'lead'}])
        self.assertAlmostEqual(run['h'][0] * HOUR, 1.1 + 1 + .7, 5)
        self.assertEqual(run['spans'], [[0, 11.4]])

    def test_the_local_times_of_a_run_across_a_clock_change(self):
        """Fault: a run that does not start on a block has its clock changed up to ten minutes late."""
        start = datetime(2026, 11, 1, 4, 3, 7, tzinfo=timezone.utc).timestamp()  # New York leaves summer time at 06:00 UTC.
        self.put([timed('a', start, start + 3 * HOUR)])
        run = self.figures(tz='America/New_York')['periods'][0]['views'][0]['largest'][0]
        self.assertEqual(run['tz'], [[0, -4 * HOUR], [2 * HOUR - 187, -5 * HOUR]])


class DrawingTests(RecordedCase):
    """The timeline of a run of days with thousands of short answers. figures() compares each with the times that it draws."""

    def test_the_file_is_at_most_twice_as_large(self):
        """Fault: the page holds each answer of a long run."""
        self.put(long_run(30, 300))
        recorded, blocks = (len(json.dumps(FiguresCase.figures(self, method=method))) for method in ('recorded', 'buckets'))
        self.assertLess(recorded, 2 * blocks)

    def test_the_curve_and_the_printed_hours(self):
        """Fault: the curve misses a peak of a few seconds, or a figure is counted from the bars of the drawing."""
        at = END - 3 * DAY
        self.put(long_run(6, 150, days=6) + [timed(f'p{n}', at + n / 4, at + 6, agent=f'p{n}') for n in range(9)])
        run = self.week()['largest'][0]
        self.assertGreaterEqual(run['peak'], 9)
        self.assertLess(len(run['once']), 2100)
        self.assertGreater(sum(b - a for agent in run['agents'] for a, b in agent['iv']) / HOUR, run['h'][0] + .1)

    def test_a_long_pause_and_answers_under_a_second(self):
        """Fault: a bar or a step of the curve is rounded into the pause, where the page would draw it in the next stretch; or it is lost."""
        at = END - 2 * DAY + .7
        self.put([timed('a', at, at + .2), timed('b', at + 100.3, at + 100.6), timed('c', at + 3 * HOUR + .5, at + 3 * HOUR + .9, agent='b', parent='root')])
        run = self.week()['largest'][0]
        self.assertEqual([agent['iv'] for agent in run['agents']], [[[0, 1], [100, 100.6]], [[10800.5, 10800.9]]])
        self.assertEqual(run['once'], [[0, 1], [1, 0], [100, 1], [100.6, 0], [10800.5, 1], [10800.9, 0]])


class WordTests(RecordedCase):
    def test_the_note_of_the_hours(self):
        """Fault: its heading contradicts its text, it is long, or it counts the events without times of a withheld run."""
        at = END - 10 * HOUR
        self.put([timed('a', at, at + 60, shell_until=at + 7260.0), event('b', at + 9000), event('c', at + 9001),
                  event('d', at + 20, run='x', agent='x'), silent('sum', at, at + HOUR, run='x')])
        data = self.figures()
        self.assertEqual(data['periods'][0]['views'][0]['notes'][-1], ['Hours come from the times in the logs.',
                         'They count answers and the tools they call, each tool for 10 minutes at most, and no time between turns. 0.2 of these known hours '
                         'are estimates, from the 10-minute blocks of 2 events without times. Not counted: 2.0 known h waiting in the shell. '
                         'By the earlier method (10-minute blocks): 0.3 known agent-hours. The work did not change, the method did.'])
        page = document(data)
        script = page.split('<script>')[-1].split('</script>')[0]
        self.assertIn("'sha256-" + base64.b64encode(hashlib.sha256(script.encode()).digest()).decode() + "'", page)

    def test_the_default_and_the_blocks(self):
        """Fault: the default is not `recorded`, the file with blocks says a method, or recorded times move a figure of the blocks."""
        events = recorded_history(3)
        plain = [replace(e, activity_start=None, activity_end=None, activity_basis=None, shell_until=None, unclear_until=None) for e in events]
        folder, pages = Path(self.tmp.name), []
        for name, rows, options in (('a', events, ('--activity', 'buckets')), ('b', plain, ('--activity', 'buckets')), ('c', events, ()), ('d', events, ('--activity', 'recorded'))):
            self.put(rows)
            with redirect_stdout(io.StringIO()):
                self.assertEqual(main(['html', '--db', str(folder / 'audit.sqlite'), '--output', str(folder / name), *options]), 0)
            pages.append((folder / name).read_bytes())
        self.assertEqual(pages[0], pages[1])
        self.assertEqual(pages[2], pages[3])
        self.assertNotIn(b'"activity":', pages[0])
        self.assertIn(b'"activity":"recorded"', pages[3])
        with redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
            main(['html', '--output', str(folder / 'e'), '--activity', 'observed'])


if __name__ == '__main__':
    unittest.main()
