"""The records that Claude Code writes itself, with the model name `<synthetic>`: events at cost 0, in which no model worked."""
from contextlib import redirect_stdout
from dataclasses import replace
from pathlib import Path
import io
import json
import random
import unittest

from test_visual import DAY, END, HOUR, FiguresCase, event, history, silent
from test_visual_recorded import RecordedCase, recorded_history, timed
from workflow_auditor.cli import main
from workflow_auditor.model import Tokens
from workflow_auditor.query import EARLIER, NO_MODEL, Selection, compare_periods, report, run_ranking, series

METHODS = ('recorded', 'buckets', 'observed')
ZERO = Tokens(0, 0, 0, 0)
START = END - DAY


def own(e):
    """As a record of Claude Code itself, with the times it had."""
    return replace(e, model=NO_MODEL, tokens=ZERO)


def work():
    """Two agents of one run, one with an hour of its own times; every event is one of a real model."""
    return [timed('a', START + HOUR, START + 2 * HOUR), timed('b', START + 5 * HOUR, START + 5 * HOUR + 90, agent='child', parent='root', role='reviewer'),
            event('c', START + 8 * HOUR, activity_start=START + 8 * HOUR, activity_end=START + 9 * HOUR, activity_basis='own')]


def records():
    """One of each kind of time that an event can have, away from the work of work()."""
    at = START + 12 * HOUR
    return [own(e) for e in (
        timed('hour', at, at + HOUR), timed('waits', at + 2 * HOUR, at + 2 * HOUR + 60, shell_until=at + 3 * HOUR, unclear_until=at + 4 * HOUR),
        event('given', at + 5 * HOUR, activity_start=at + 5 * HOUR, activity_end=at + 6 * HOUR, activity_basis='own'),
        event('no times', at + 7 * HOUR, agent='only', run='only'), event('no agent', at + 8 * HOUR, agent=None, run='nobody'),
        silent('total', at, at + HOUR))]


def crossing():
    """Dated outside the last day, or a total that crosses its start, with times inside."""
    return [own(e) for e in (timed('early', START - 60, START + 600, at=START - 30, repo='beta'), timed('late', END - 600, END + 60, repo='beta'),
                             silent('across', START - HOUR, START + HOUR))]


class ReportTests(FiguresCase):
    def ask(self, method, **more):
        return report(self.store, Selection(START, END, activity=method, **more))

    def both(self, extra, ask):
        """The answer without these records, and with them."""
        found = []
        for events in (work(), work() + extra):
            self.put(events)
            found.append(ask())
        return found

    def test_no_method_gives_them_hours_or_misses_them(self):
        """Fault: such a record has an hour, a block, a wait or an unclear time by one of the methods; it is missing activity, which
        turns the hours into null; or it is an event without times, which turns them into an estimate."""
        for method in METHODS:
            for kept in ([e] for e in records()) if method == 'recorded' else [records()]:
                with self.subTest(method=method, key=kept[0].key):
                    plain, more = self.both(kept, lambda: self.ask(method, group_by=('model',)))
                    if method != 'observed':  # By that one, two answers of work() have no evidence.
                        self.assertIsNotNone(more['summary']['activity']['agent_hours'])
                    self.assertEqual(more['summary']['activity'], plain['summary']['activity'])
                    self.assertEqual(more['summary'].get(EARLIER), plain['summary'].get(EARLIER))
                    self.assertEqual((more['status'], more['group_activity_totals_are_additive']), (plain['status'], plain['group_activity_totals_are_additive']))
                    self.assertEqual(more['summary']['list_estimates'][0]['per_agent_hour_min'], plain['summary']['list_estimates'][0]['per_agent_hour_min'])
                    row = next(g for g in more['groups'] if g['group']['model'] == NO_MODEL)
                    self.assertEqual((more['summary']['events'], more['summary']['zero_usage_events'], row['events']), (3 + len(kept), len(kept), len(kept)))
                    self.assertEqual((row['activity']['agent_hours'], row['activity']['agents_with_activity'], row['unpriced_events']), (0, 0, 0))

    def test_across_the_edge_of_the_dates(self):
        """Fault: a record dated outside gives the hours that it has inside, or a row of its own; or one inside takes hours outside."""
        for method in METHODS:
            with self.subTest(method=method):
                plain, more = self.both(crossing(), lambda: self.ask(method, group_by=('repo',)))
                self.assertEqual(more['summary']['activity'], plain['summary']['activity'])
                self.assertEqual([g['group']['repo'] for g in more['groups']], ['alpha'])

    def test_periods_and_runs(self):
        """Fault: the hours of a series, of a comparison or of a run still have them, or a comparison warns of mixed times."""
        def ask():
            days = Selection(END - 2 * DAY, END, group_by=('provider',))
            two = compare_periods(self.store, replace(days, until=START), replace(days, since=START))
            return ([p['summary']['activity'] for p in series(self.store, days, '6h', None)['periods']], two['activity_warning'],
                    two['changes']['output_tokens_per_agent_hour'], [r['agent_hours'] for r in run_ranking(self.store, days)['rankings'][0]['top']])

        plain, more = self.both(records() + crossing()[:2], ask)
        self.assertEqual(more, plain)

    def test_a_real_model_without_tokens_keeps_its_hours(self):
        """Fault: the rule goes by the tokens and not by the name."""
        at = START + HOUR
        for method, hours in zip(METHODS, (1, 1 / 6, 1)):
            for model in ('sol', 'free'):
                self.put([event('a', at, 'openai', model=model, tokens=ZERO, activity_start=at, activity_end=at + HOUR, activity_basis='own')])
                found = self.ask(method)['summary']
                self.assertEqual((found['activity']['agent_hours'], found['zero_usage_events']), (hours, 1), (method, model))

    def test_a_history_of_them_alone(self):
        """Fault: no hours at all divide by zero, or a command writes a number that is none."""
        self.put([e for e in records() if e.key != 'total'])
        dates = ('--since', '2026-12-21T00:00:00Z', '--until', '2026-12-22T00:00:00Z')
        halves = ('--before-start', dates[1], '--before-end', '2026-12-21T12:00:00Z', '--after-start', '2026-12-21T12:00:00Z', '--after-end', dates[3])
        for command, *options in (('report', *dates), ('series', '--every', '6h', *dates), ('compare', *halves), ('runs', *dates), ('categories', *dates), ('context', *dates)):
            for method in METHODS:
                for form in ('markdown', 'json') + ('text',) * (command in ('report', 'series', 'compare')):
                    out = io.StringIO()
                    with self.subTest(command=command, method=method, form=form), redirect_stdout(out):
                        main([command, '--db', str(Path(self.tmp.name) / 'audit.sqlite'), '--activity', method, '--format', form, *options])
                        self.assertNotRegex(out.getvalue(), r'(?i)\bnan\b|\binfinity\b|are estimated')
                        self.assertEqual(json.loads(out.getvalue()).get('status', 'ready') if form == 'json' else 'ready', 'ready')


class PageTests(RecordedCase):
    def mixed(self, events, seed):
        pick = random.Random(seed)
        return [own(e) if pick.random() < .2 else e for e in events] + records() + crossing()

    def test_the_page_and_the_json(self):
        """Fault: a figure, a day, a share or a run of the page counts such records and `report` does not, or the reverse."""
        for self.method, make in (('recorded', recorded_history), ('buckets', lambda seed: history(seed=seed))):
            for seed, dates in enumerate(({}, {'until': END - 7 * HOUR - 437, 'tz': 'Asia/Kathmandu'})):
                self.put(self.mixed(make(seed), seed))
                self.compare(**dates)

    def compare_view(self, *args):
        (RecordedCase if self.method == 'recorded' else FiguresCase).compare_view(self, *args)

    def test_a_run_and_an_agent_of_them_alone(self):
        """Fault: the page draws an agent that never worked with "hours unknown", does not say why the run has fewer rows than
        agents, names the run after a repository without work, or gives that repository a day of 0 h."""
        at = END - 5 * HOUR
        others = [own(event(f'n{n}', at + n * 700, agent='idle', parent='root', repo='beta', role='scout')) for n in range(9)]
        for self.method in ('recorded', 'buckets'):
            with self.subTest(method=self.method):
                self.put([*others, own(event('x', at, run='x')), timed('a', at, at + 60)])
                data = self.figures()
                view = data['periods'][0]['views'][0]
                run, = view['largest']
                self.assertEqual((len(run['agents']), run['n'], run['apart'], view['runs'], view['runs_without_hours']), (1, 2, [0, 1], [2, ''], 0))
                self.assertEqual([data['repos'][i]['name'] for i in run['repos']], ['alpha', 'beta'])
                self.assertEqual([(g['h'][1], len(g['d'])) for g in view['repos']['list']], [('', 1), ('', 0)])
                self.assertEqual([(data['models'][g['i']]['name'], bool(g['h'][0])) for g in view['models']['list']], [('opus', True), (NO_MODEL, False)])
                self.put(others)
                view = self.figures()['periods'][0]['views'][0]
                self.assertEqual((view['h'], view['parallel'], view['largest'], view['runs'], view['runs_without_hours'], view['status']),
                                 ([0, ''], None, [], [1, ''], 0, 'ready'))

    def test_they_make_no_tool(self):
        """Fault: these records, which have no provider, give the page an "Unknown tool" without hours; without it, an agent that has
        more of them than answers stops the page; or an answer that names no tool loses its own."""
        nobody = [replace(own(event(f'n{n}', END - 3 * HOUR + 700 * n)), provider='unknown') for n in range(5)]
        answers = [timed('a', END - HOUR, END - HOUR + 60), timed('b', END - HOUR, END - HOUR + 60, provider='openai', agent='other', run='other')]
        nameless = event('x', END - HOUR, 'unknown', model='unknown', agent='third', run='third')
        for self.method in ('recorded', 'buckets'):
            for events, tools in ((nobody + answers, 2), (nobody + answers[:1], 1), ([*nobody, *answers, nameless], 3), (nobody, 1)):
                with self.subTest(method=self.method, tools=tools, events=len(events)):
                    self.put(events)
                    data = self.figures()
                    view = data['periods'][0]['views'][0]
                    self.assertEqual((len(data['tools']), view['events']), (tools, len(events)))
                    self.assertEqual(any(t['name'] == 'Unknown tool' for t in data['tools']), nameless in events or events is nobody)
                    self.assertEqual([len(run['agents']) for run in view['largest']], [1] * (len(events) - 5))

    def test_an_agent_with_its_answers_dated_outside(self):
        """Fault: an agent has only such a record inside the dates, and an answer dated outside that works inside: the page stops."""
        since = END - 7 * DAY
        self.put([replace(own(event('n', since + 900)), provider='unknown'), timed('a', since - 60, since + 600, at=since - 30),
                  timed('b', END - HOUR, END - HOUR + 60, agent='other')])
        for self.method in ('recorded', 'buckets'):
            with self.subTest(method=self.method):
                data = self.figures()
                run, = data['periods'][0]['views'][0]['largest']
                self.assertEqual({data['tools'][a['t']]['name'] for a in run['agents']}, {data['tools'][0]['name']})
                self.assertEqual(len(run['agents']), 2 if self.method == 'recorded' else 1)

    def test_an_agent_dated_outside_is_not_apart_by_blocks(self):
        """Fault: by blocks, where an answer dated outside gives no hours, the page tells of agents with answers outside the dates."""
        self.method = 'buckets'
        self.put([event('a', END - HOUR), own(event('n', END - HOUR, agent='idle')), silent('sum', START - 7 * DAY, START + HOUR, agent='early', model='sonnet', run='run')])
        run, = self.figures()['periods'][0]['views'][0]['largest']
        self.assertEqual(run['apart'], [0, 1])

    def test_a_withheld_run_of_them_alone(self):
        """Fault: a run told as a total and in detail has unknown hours, though no model worked in it."""
        self.put([timed('a', START, START + HOUR), own(event('b', START, run='x')), own(silent('sum', START, START + HOUR, run='x'))])
        view = self.figures()['periods'][0]['views'][0]
        self.assertEqual((view['h'], view['runs_without_hours']), ([1, '~'], 0))


if __name__ == '__main__':
    unittest.main()
