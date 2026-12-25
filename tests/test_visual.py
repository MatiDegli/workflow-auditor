"""The visual report's figures: each one is what report, series or runs say for the same dates and tool."""
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo
import math
import os
import random
import tempfile
import unittest
from unittest import mock

from workflow_auditor.labels import Label, Labels, Rule
from workflow_auditor.model import Event, Tokens
from workflow_auditor.query import Selection, activity, reaches, report, run_ranking, series
from workflow_auditor.status_words import CODES
from workflow_auditor.store import Store
from workflow_auditor.visual import figures

HOUR, DAY = 3600, 86400
END = datetime(2026, 12, 22, tzinfo=timezone.utc).timestamp()  # Synthetic; the last day is December 21.
NOW = END + 5 * HOUR
BOOK = {'as_of': '2026-12-20', 'models': {
    'opus': {'unit': 'USD_list', 'tiers': [{'input': 4, 'read': .4, 'write_5m': 5, 'write_1h': 8, 'output': 20}]},
    'sonnet': {'unit': 'USD_list', 'tiers': [{'input': 2, 'read': .2, 'write_5m': 2.5, 'write_1h': 4, 'output': 10}]},
    'sol': {'unit': 'OpenAI_credits_list_estimate', 'tiers': [{'input': 50, 'read': 5, 'output': 300}]}}}
CLIENTS = {'anthropic': 'claude_code', 'openai': 'codex', 'z.ai': 'claude_code'}
MODELS = {'anthropic': ('opus', 'sonnet'), 'openai': ('sol',)}


def event(key, at, provider='anthropic', **kw):
    model = kw.pop('model', MODELS.get(provider, ('free',))[0])
    fields = dict(key=key, client=CLIENTS.get(provider, 'other'), provider=provider, provider_basis='fixture', model=model, repo='alpha',
                  run='run', agent='root', parent=None, role='lead', role_basis='fixture', time_kind='point', at=at,
                  tokens=Tokens(1000, 900, 0, 50, None, write_5m=0, write_1h=0))
    fields.update(kw)
    return Event(**fields)


def silent(key, start, end, **kw):
    """A run's total with no activity evidence: its hours are unknown."""
    fields = dict(time_kind='aggregate', start=start, end=end, agent=None, run=key, unit='attempt_total')
    fields.update(kw)
    return event(key, None, **fields)


def history(providers=('anthropic', 'openai', 'z.ai'), days=58, seed=5):
    """Runs of up to four agents, some past midnight, over both periods and the days before them."""
    pick, events = random.Random(seed), []
    for d in range(days):
        for k in range(pick.randint(0, 3)):
            start, provider = END - (d + 1) * DAY + pick.randint(0, 143) * 600, pick.choice(providers)
            run, repo = f'run-{d}-{k}', pick.choice(('alpha', 'beta', 'gamma'))
            for a in range(pick.randint(1, 4)):
                used = pick.choice(providers) if pick.random() < .3 else provider
                role = pick.choice(('implementer', 'reviewer', 'unknown', 'tuner')) if a else 'lead'
                for i in range(pick.randint(1, 9)):
                    at = start + a * 600 + i * 420 + pick.randint(0, 300)
                    events.append(event(f'{run}:{a}:{i}', at, used, run=run, repo=repo, role=role, agent=f'{run}:{a}',
                                        parent=f'{run}:0' if a else None, model=pick.choice(MODELS.get(used, ('free',)))))
    return [e for e in events if e.at < END]


class FiguresCase(unittest.TestCase):
    method = 'buckets'

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.enterContext(mock.patch.dict(os.environ, {'WORKFLOW_AUDITOR_HOME': self.tmp.name}))  # Not the person's own readings.
        self.store = Store(Path(self.tmp.name) / 'audit.sqlite')
        self.addCleanup(self.store.close)
        self.store.put_config({'sources': [{'name': 'test'}], 'prices': BOOK})

    def put(self, events, issues=()):
        self.store.replace_source('test', 'test', '/fixture/history', 'synthetic', events, {'issues': list(issues)})
        self.store.set_import_state('complete')
        self.providers, self.events = {e.provider for e in events}, events

    def figures(self, **kw):
        return figures(self.store, **{'now': NOW, 'method': self.method, **kw})

    def same(self, pair, expected, what):
        self.assertEqual(pair[1], expected[1], what)
        if expected[0] is None or pair[0] is None:
            self.assertEqual(pair[0], expected[0], what)
        else:
            self.assertTrue(math.isclose(pair[0], expected[0], rel_tol=1e-9, abs_tol=1e-9), (what, pair, expected))

    @staticmethod
    def expected(measured, trust, name='agent_hours', more=()):
        """`measured`: what report says, or None for a group it does not list. `more`: use it only counts as omitted."""
        if measured is None:
            return [None, '?'] if more else [0, '' if trust else '~']
        if measured[name] is not None:
            return [measured[name], '']
        if not measured['known_' + name] and (measured['agents_or_aggregates_missing_activity'] or more):
            return [None, '?']
        return [measured['known_' + name], '+' if trust else '~']

    def omitted(self, since, until, provider=None):
        """The use a report leaves out of its groups: totals that cross a date, and runs told in two ways, with
        what their answers dated outside worked inside."""
        inside, crossing, outside, kinds = [], [], [], {}
        for e in self.events:
            low, high = (e.at, e.at) if e.time_kind == 'point' else (e.start, e.end)
            if provider not in (None, e.provider):
                continue
            if since <= low and (high < until or e.time_kind != 'point' and high == until):
                inside.append(e)
                kinds.setdefault((e.provider, e.run, e.model), set()).add(e.time_kind)
            elif e.time_kind != 'point' and high > since and low < until:
                crossing.append(e)
            elif reaches(e, Selection(since, until, activity=self.method)):
                outside.append(e)
        return crossing + [e for e in inside + outside if len(kinds.get((e.provider, e.run, e.model), ())) > 1]

    @staticmethod
    def alone(out, since, until, method, trust):
        """The hours of a group that report does not list, since it has only totals that cross a date: it counts
        their own times, if they have any, in its summary only."""
        crossing = [e for e in out if e.time_kind != 'point' and (e.start < since or e.end > until)]
        return activity(crossing, Selection(since, until, activity=method), trust) if crossing else None

    def compare(self, **kw):
        """Every view of the page against report, series and runs, for each period and tool."""
        data = self.figures(**kw)
        zone = ZoneInfo(kw.get('tz') or 'UTC')
        last = datetime.fromisoformat(data['until'])
        until = datetime.fromtimestamp(kw.get('until') or (last + timedelta(days=1)).replace(tzinfo=zone).timestamp(), zone)
        providers = [p for p in ('anthropic', 'openai', 'z.ai', 'acme', 'zeta', 'unknown') if p in self.providers]
        names = {kind: [x.get('standard', x.get('name')) for x in data[kind]] for kind in ('repos', 'roles', 'models')}
        for period in data['periods']:
            n = period['n']
            since = (last - timedelta(days=n - 1)).replace(tzinfo=zone)
            self.assertEqual(period['since'], since.date().isoformat())
            self.assertEqual(len(period['views']), len(providers) + 1 if len(providers) > 1 else 1)
            for view, provider in zip(period['views'], [None, *providers]):
                with self.subTest(period=n, tool=provider):
                    self.compare_view(view, provider, providers, names, since, until, n, kw.get('tz'))
        return data

    def compare_view(self, view, provider, providers, names, since, until, n, tz):
        def selection(since=since, until=until, provider=provider, **kw):
            return Selection(since=since.timestamp(), until=until.timestamp(), providers=(provider,) if provider else (), activity=self.method, **kw)

        whole = report(self.store, selection(group_by=('provider',)))
        summary, trust = whole['summary'], whole['status'] != 'partial'
        dates = since.timestamp(), until.timestamp(), self.method
        out = self.omitted(*dates[:2], provider)
        self.assertEqual((view['status'], view['events']), (whole['status'], summary['events']))
        self.assertEqual(view['runs'][0], summary['runs'] or (None if out else 0))
        self.same(view['h'], self.expected(summary['activity'], trust, more=out), 'agent-hours')
        self.same(view['c'], self.expected(summary['activity'], trust, 'project_active_hours', out), 'on the clock')
        self.assertAlmostEqual(view['parallel'], summary['activity']['parallelism'])
        self.same(view['average']['h'], [view['h'][0] / n if view['h'][0] is not None else None, view['h'][1]], 'average')
        by_provider = {g['group']['provider']: g for g in whole['groups']}
        for i, p in enumerate(providers):
            more = [e for e in out if e.provider == p]
            measured = by_provider[p]['activity'] if p in by_provider else self.alone(more, *dates, trust)
            self.same(view['t'][i], self.expected(measured, trust, more=more), ('hours of', p))
        tokens = summary['tokens']['input_total']
        self.assertEqual(view['input'][0], (summary['known_token_subtotals']['input_total'] or None) if tokens is None else tokens)
        self.assertEqual(view['cached'], summary['cache_read_fraction'])

        for i, p in enumerate(providers):  # Costs: one tool and one unit at a time.
            if provider in (None, p):
                alone = report(self.store, selection(provider=p))
                shown = [c for c in view['costs'] if c['tool'] == i]
                quotes = alone['summary']['list_estimates']
                self.assertEqual(sorted((c['min'], c['max']) for c in shown if c['unit']),
                                 sorted((float(q['known_min']), float(q['known_max'])) for q in quotes))
                if alone['summary']['unpriced_events']:
                    self.assertTrue(all(c['s'] for c in shown) and shown, 'an unpriced event is not said')

        for kind, dimension in (('repos', 'repo'), ('roles', 'role'), ('models', 'model')):
            groups = {g['group'][dimension]: g for g in report(self.store, selection(group_by=(dimension,)))['groups']}
            left = {getattr(e, dimension) for e in out}
            self.assertEqual({names[kind][g['i']] for g in view[kind]['list']}, set(groups) | left)
            for g in view[kind]['list']:
                name = names[kind][g['i']]
                more = [e for e in out if getattr(e, dimension) == name]
                measured = groups[name]['activity'] if name in groups else self.alone(more, *dates, trust)
                self.same(g['h'], self.expected(measured, trust, more=more), (kind, g))
                self.assertEqual(g['s'], g['h'][0] / view['h'][0] if g['h'][0] is not None and view['h'][0] else None)
            added = sum(g['h'][0] or 0 for g in view[kind]['list'])
            self.assertEqual(view[kind]['over'], added > (view['h'][0] or 0) + 1e-9)

        periods = series(self.store, selection(group_by=('repo', 'provider')), 'day', tz)['periods']
        self.assertEqual([d['d'] for d in view['days']], [p['start_local'][:10] for p in periods])
        for i, (day, p) in enumerate(zip(view['days'], periods)):
            ok = p['status'] != 'partial'
            start, end = (datetime.fromisoformat(p[k]).timestamp() for k in ('start_utc', 'end_utc'))
            out = self.omitted(start, end, provider)
            self.same(day['h'], self.expected(p['summary']['activity'], ok, more=out), ('day', day['d']))
            self.same(day['c'], self.expected(p['summary']['activity'], ok, 'project_active_hours', out), ('day clock', day['d']))
            known = {(g['group']['repo'], g['group']['provider']): g['activity'] for g in p['groups']}
            for key in {(e.repo, e.provider) for e in out} - set(known):
                known[key] = self.alone([e for e in out if (e.repo, e.provider) == key], start, end, self.method, ok)
            left = {(e.repo, e.provider) for e in out}
            shown = {names['repos'][repo['i']]: parts for repo in view['repos']['list'] for at, _, parts in repo['d'] if at == i}
            self.assertEqual(set(shown), {repo for (repo, tool), a in known.items() if self.expected(a, ok, more=(repo, tool) in left)[0] != 0})
            for repo, parts in shown.items():
                for part, tool in zip(parts, providers):
                    self.same(part, self.expected(known.get((repo, tool)), ok, more=(repo, tool) in left), ('day of', repo, tool))

        back = timedelta(days=n)
        before = report(self.store, selection(since=since - back, until=until - back))
        was = self.expected(before['summary']['activity'], before['status'] != 'partial',
                            more=self.omitted((since - back).timestamp(), (until - back).timestamp(), provider))
        self.same(view['change']['before'], was, 'the days before')
        first = {p: min(e.at if e.time_kind == 'point' else e.start for e in self.events if e.provider == p)
                 for p in self.providers if provider in (None, p)}
        late = any((since - back).timestamp() + DAY <= at < until.timestamp() for at in first.values())
        self.assertEqual(view['change']['why'], 'none' if was == [0, ''] else 'unknown' if view['h'][1] or was[1] else 'start' if late else '')
        if not view['change']['why']:
            self.same([view['change']['percent'], ''], [(view['h'][0] / was[0] - 1) * 100, ''], 'the change')
        else:
            self.assertIsNone(view['change'].get('percent'))
        self.compare_runs(view, selection, trust)

    def compare_runs(self, view, selection, trust):
        groups = {g['group']['run']: g for g in report(self.store, selection(group_by=('run',)))['groups']}
        ranked = sorted((g for g in groups.values() if g['activity']['known_agent_hours']),
                        key=lambda g: -g['activity']['known_agent_hours'])
        self.assertEqual(len(view['largest']), min(8, len(ranked)))
        self.assertEqual(run_ranking(self.store, selection(group_by=('run',)))['runs'], view['runs'][0] or 0)
        for run, g in zip(view['largest'], ranked):
            self.same(run['h'], self.expected(g['activity'], trust), 'run hours')
            twins = [x for x in ranked if x['activity']['known_agent_hours'] == g['activity']['known_agent_hours']]
            self.assertIn(run['n'], [x['agents'] for x in twins])
            self.assertIn(round(run['c'][0], 6), [round(x['activity']['known_project_active_hours'], 6) for x in twins])
            self.assertIn(sorted((c['min'], c['max']) for c in run['cost'] if c['unit']),
                          [sorted((float(q['known_min']), float(q['known_max'])) for q in x['list_estimates']) for x in twins])
            self.check_drawing(run)

    def check_drawing(self, run):
        """The drawing is the figure: the intervals and the steps both add up to the agent-hours."""
        drawn = sum(b - a for agent in run['agents'] for a, b in agent['iv'])
        self.assertAlmostEqual(drawn / HOUR, run['h'][0])
        steps = run['once'] + [[run['spans'][-1][1], 0]]
        self.assertAlmostEqual(sum(n * (b - a) for (a, n), (b, _) in zip(steps, steps[1:])) / HOUR, run['h'][0])
        self.assertEqual(run['peak'], max(n for _, n in run['once']))


class SameFiguresTests(FiguresCase):
    def test_three_tools(self):
        self.put(history())
        data = self.compare()
        self.assertEqual([(t['name'], t['colour']) for t in data['tools']],
                         [('Claude Code', 'claude'), ('Codex', 'codex'), ('GLM', 'glm')])

    def test_two_tools_and_one(self):
        for providers in (('anthropic', 'openai'), ('openai',)):
            with self.subTest(providers=providers):
                self.put(history(providers, seed=len(providers)))
                self.compare()

    def test_more_tools_than_colours(self):
        self.put(history(('anthropic', 'zeta', 'acme'), seed=9))
        data = self.compare()
        self.assertEqual([(t['name'], t['colour']) for t in data['tools']],
                         [('Claude Code', 'claude'), ('acme', 'other'), ('zeta', 'rest')])

    def test_another_zone_and_a_day_in_progress(self):
        """Fault: days cut in UTC, or the days before end at another time of day."""
        self.put(history(seed=11))
        for zone in ('America/Santiago', 'Australia/Lord_Howe'):
            with self.subTest(zone=zone):
                self.compare(tz=zone, until=END - 7 * HOUR)

    def test_an_end_inside_a_ten_minute_block(self):
        """Fault: one event stands for a block that the days before end in the middle of, and it is on the wrong side."""
        until = END - 7 * HOUR - 437
        edge = [event(f'{key}-{n}', until - n * DAY + side, run=f'edge-{n}', agent=f'edge-{n}')
                for n in (7, 28) for key, side in (('a', 30), ('b', -30))]  # Events are read in the order of their keys.
        self.put(history(seed=13) + edge)
        self.compare(until=until)

    def test_a_clock_change_inside_the_dates(self):
        shift = END - datetime(2026, 11, 10, tzinfo=timezone.utc).timestamp()
        moved = [event(e.key, e.at - shift, e.provider, run=e.run, agent=e.agent, parent=e.parent, role=e.role, repo=e.repo, model=e.model)
                 for e in history(seed=12)]
        self.put(moved)
        self.compare(tz='America/New_York')

    def test_unknown_hours(self):
        """Fault: a run without activity evidence counts as zero, or hides what is known."""
        self.put(history() + [silent('quiet', END - 3 * DAY, END - 3 * DAY + HOUR, provider='z.ai'),
                              silent('old', END - 40 * DAY, END - 40 * DAY + HOUR)])
        view = self.compare()['periods'][0]['views'][0]
        self.assertEqual((view['status'], view['h'][1], view['parallel']), ('ready_with_missing_metrics', '+', None))
        self.assertEqual(view['runs_without_hours'], 1)

    def test_only_unknown_hours(self):
        self.put([silent('quiet', END - 3 * DAY, END - 3 * DAY + HOUR)])
        view = self.compare()['periods'][0]['views'][0]
        self.assertEqual((view['h'], view['c'], view['largest'], view['runs_without_hours']), ([None, '?'], [None, '?'], [], 1))
        self.assertEqual([d['h'] for d in view['days']].count([None, '?']), 1)

    def test_partial(self):
        """Fault: a withheld total is shown as a total."""
        at = END - 10 * DAY
        self.put(history(('anthropic', 'openai')), [{'code': 'invalid_json', 'line': 3, 'when': [at, at + HOUR]}])
        week, month = (p['views'][0] for p in self.compare()['periods'])
        self.assertEqual((week['status'], month['status']), ('ready', 'partial'))
        self.assertEqual({month[k][1] for k in ('h', 'c', 'runs', 'input')} | {c['s'] for c in month['costs'] if c['unit']}, {'~'})
        self.assertEqual(week['change'].get('percent'), None)
        self.assertIn('could not be read', month['notes'][0][0])

    def test_events_without_a_tool(self):
        """Fault: the page shows an "Unknown tool" and never says what it is."""
        self.put([event('a', END - HOUR), event('b', END - HOUR, 'unknown', run='other', agent='x', model='unknown')])
        data = self.compare()
        self.assertEqual(data['tools'][1], {'name': 'Unknown tool', 'colour': 'rest'})
        self.assertIn({'standard': 'unknown'}, data['models'])
        said = [[any('which tool' in what for what, _ in view['notes']) for view in p['views']] for p in data['periods']]
        self.assertEqual(said, [[True, False, True]] * 2)
        self.assertIn(['1 event does not say which tool made it.', 'The page calls it “Unknown tool”. Its hours and tokens count in the totals.'],
                      data['periods'][0]['views'][0]['notes'])

    def test_the_notes_speak_to_a_reader_of_the_page(self):
        """Fault: a note names an option, or a section of the README, that the reader of a page does not have."""
        at = END - 2 * DAY
        for codes in [(code,) for code in CODES] + [('invalid_json', 'counter_reset_unresolved'), ('fork_parent_missing', 'invalid_json', 'other')]:
            with self.subTest(codes=codes):
                self.put([event('a', END - HOUR)], [{'code': code, 'line': i, 'when': [at, at + HOUR]} for i, code in enumerate(codes)])
                notes = self.figures()['periods'][0]['views'][0]['notes']
                self.assertGreater(len(notes), 1)
                for _, action in notes:
                    self.assertNotRegex(action, r'(?i)acknowledg|--since|coverage\.|Nothing to fix;|^ | $')
        self.put([event('a', END - HOUR)], [{'code': 'invalid_json', 'line': 1, 'when': [at, at + HOUR]}])
        self.assertEqual(self.figures()['periods'][0]['views'][0]['notes'][0][1], 'You can accept this gap and get totals; the README shows how.')

    def test_a_total_across_the_first_midnight(self):
        self.put(history() + [silent('cross', END - 7 * DAY - HOUR, END - 7 * DAY + HOUR)])
        week = self.compare()['periods'][0]['views'][0]
        self.assertEqual(week['h'][1], '+')

    def test_use_without_known_hours_is_not_silence(self):
        """Fault: a period, or a tool, whose only use crosses its start or is withheld reads as empty, or as an exact 0."""
        crossing = [silent('cross', END - 8 * DAY, END - 2 * DAY, provider='openai')]
        told_twice = [event('a', END - HOUR, 'openai'), silent('total', END - 2 * HOUR, END - HOUR, provider='openai', run='run')]
        for case, events in (('crossing', crossing), ('told twice', told_twice)):
            with self.subTest(case=case):
                self.put(events)
                view = self.compare(until=END)['periods'][0]['views'][0]
                self.assertEqual([view[k] for k in ('h', 'c', 'runs', 'input')], [[None, '?']] * 4)
                self.assertEqual((view['t'], view['runs_without_hours']), ([[None, '?']], 1))
                self.put(events + [event('b', END - DAY - HOUR, run='other', agent='x')])
                data = self.compare(until=END)
                view = data['periods'][0]['views'][0]
                self.assertEqual([t['name'] for t in data['tools']], ['Claude Code', 'Codex'])
                self.assertEqual((view['t'][1], view['days'][-3 if case == 'crossing' else -1]['t'][1]), ([None, '?'], [None, '?']))
                self.assertIn(view['h'][1], '+~')
                self.assertEqual(view['days'][0]['t'][0], [0, ''])

    def test_a_tool_whose_only_use_crosses_the_first_day(self):
        """Fault: it is not on the page at all."""
        self.put([event('a', END - HOUR), silent('cross', END - 29 * DAY, END - 27 * DAY, provider='openai')])
        self.assertEqual([t['name'] for t in self.compare(until=END)['tools']], ['Claude Code', 'Codex'])

    def test_the_cost_of_a_run_told_twice(self):
        """Fault: a run's cost counts the use that its hours and the report leave out."""
        self.put([event('a', END - HOUR, 'openai'), silent('total', END - 2 * HOUR, END - HOUR, provider='openai', run='run'),
                  event('b', END - HOUR)])
        run = self.compare(until=END)['periods'][0]['views'][0]['largest'][0]
        self.assertEqual([c['unit'] for c in run['cost']], ['USD'])

    def test_the_days_before(self):
        """Fault: missing history reads as growth, or unknown use as no activity."""
        now, long_ago = event('now', END - HOUR), event('old', END - 90 * DAY)
        for case, events, why in (('steady', [now, event('b', END - 10 * DAY), long_ago], ''),
                                  ('starts inside', [now, event('b', END - 10 * DAY)], 'start'),
                                  ('starts on its first day', [now, event('b', END - 14 * DAY + HOUR)], ''),
                                  ('starts inside with a total', [now, silent('b', END - 13 * DAY - HOUR, END - 12 * DAY), event('c', END - 10 * DAY)], 'unknown'),
                                  ('another tool starts inside', [now, event('b', END - 10 * DAY), long_ago, event('c', END - 9 * DAY, 'openai')], 'start'),
                                  ('another tool starts later', [now, event('b', END - 10 * DAY), long_ago, event('c', END - 2 * DAY, 'openai')], 'start'),
                                  ('nothing', [now, long_ago], 'none'),
                                  ('hours unknown', [now, silent('b', END - 10 * DAY, END - 9 * DAY), long_ago], 'unknown')):
            with self.subTest(case=case):
                self.put(events)
                self.assertEqual(self.compare(until=END)['periods'][0]['views'][0]['change']['why'], why)

    def test_a_history_that_starts_with_a_total(self):
        """Fault: a total is not seen as the start of its tool's history."""
        self.put([event('now', END - HOUR), event('b', END - 10 * DAY), silent('old', END - 30 * DAY, END - 29 * DAY)])
        self.assertEqual(self.compare(until=END)['periods'][0]['views'][0]['change']['why'], '')

    def test_a_repository_withheld_in_the_period_and_known_in_a_day(self):
        """Fault: its day has hours, and the page leaves the repository out."""
        self.put([event('a', END - 5 * DAY, repo='beta'), silent('total', END - 3 * DAY, END - 2 * DAY, run='run', repo='beta'),
                  event('b', END - HOUR, run='other', agent='x')])
        view = self.compare()['periods'][0]['views'][0]
        self.assertEqual([g['h'] for g in view['repos']['list']], [[1 / 6, '~'], [None, '?']])
        self.assertEqual([h for _, h, _ in view['repos']['list'][1]['d']], [[1 / 6, ''], [None, '?']])

    def test_a_day_whose_midnight_comes_twice(self):
        """Fault: seven days are eight, and the average is over eight. `series` gives that day in two periods."""
        end = datetime(2026, 10, 28, tzinfo=ZoneInfo('Atlantic/Azores')).timestamp()
        self.put([event(str(i), end - HOUR / 2 - i * HOUR, agent=f'a{i}') for i in range(7 * 24)])
        view = self.figures(tz='Atlantic/Azores', until=end)['periods'][0]['views'][0]
        self.assertEqual([d['d'] for d in view['days']], [f'2026-10-{d}' for d in range(21, 28)])
        self.assertAlmostEqual(sum(d['h'][0] for d in view['days']), view['h'][0])
        self.assertAlmostEqual(view['average']['h'][0], view['h'][0] / 7)
        periods = series(self.store, Selection(since=end - 7 * DAY, until=end), 'day', 'Atlantic/Azores')['periods']
        twice = [p['summary']['activity']['agent_hours'] for p in periods if p['start_local'].startswith('2026-10-25')]
        self.assertEqual(len(twice), 2)
        self.assertAlmostEqual(view['days'][4]['h'][0], sum(twice))

    def test_no_data(self):
        self.put([])
        data = self.compare()
        view = data['periods'][1]['views'][0]
        self.assertEqual((data['tools'], view['h'], view['largest'], view['change']['why']), ([], [0, ''], [], 'none'))


class ShapeTests(FiguresCase):
    def test_three_agents_for_one_hour(self):
        """The agent-hour contract: three agents for one hour make three agent-hours, and one hour passes."""
        self.put([event(f'{a}{i}', END - 5 * HOUR + i * 600, agent=a, parent=None if a == 'a' else 'a')
                  for a in 'abc' for i in range(6)])
        run = self.figures()['periods'][0]['views'][0]['largest'][0]
        self.assertEqual((run['h'], run['c'], run['n'], run['peak'], run['once'], run['spans']),
                         ([3, ''], [1, ''], 3, 3, [[0, 3], [3600, 0]], [[0, 3600]]))
        self.assertEqual([a['iv'] for a in run['agents']], [[[0, 3600]]] * 3)

    def test_a_long_pause_splits_the_clock(self):
        self.put([event('a', END - 12 * HOUR), event('b', END - 11 * HOUR), event('c', END - 3 * HOUR)])
        run = self.figures()['periods'][0]['views'][0]['largest'][0]
        self.assertEqual(run['spans'], [[0, 4200], [32400, 33000]])
        self.assertEqual(run['c'], [.5, ''])

    def test_credits_and_dollars_stay_apart(self):
        self.put([event('a', END - HOUR), event('b', END - HOUR, 'openai', agent='child', parent='root')])
        view = self.figures()['periods'][0]['views'][0]
        self.assertEqual([c['unit'] for c in view['costs']], ['USD', 'credits'])
        self.assertEqual([c['unit'] for c in view['largest'][0]['cost']], ['USD', 'credits'])

    def test_the_state_of_a_cost(self):
        """Fault: a cost with a part that has no price is shown as whole, or usage known to be zero as without a price."""
        zero = Tokens(0, 0, 0, 0, 0, write_5m=0, write_1h=0)
        free = dict(provider='z.ai', run='second', agent='x')
        cases = (([event('a', END - HOUR)], [('USD', '')]),
                 ([event('a', END - HOUR), event('b', END - HOUR, model='new')], [('USD', '+')]),
                 ([event('b', END - HOUR, model='new')], [(None, '?')]),
                 ([event('b', END - HOUR, model='new', tokens=zero)], [('', '')]),
                 ([event('b', END - HOUR, model='new', tokens=zero), silent('cross', END - 9 * DAY, END - DAY)], []),
                 ([event('a', END - HOUR), silent('cross', END - 9 * DAY, END - DAY)], [('USD', '+')]),
                 ([event('a', END - HOUR), event('c', END - HOUR, **free)], [('USD', ''), (None, '?')]))
        for events, expected in cases:
            with self.subTest(expected=expected):
                self.put(events)
                view = self.compare()['periods'][0]['views'][0]
                self.assertEqual([(c['unit'], c['s']) for c in view['costs']], expected)
                if len({e.run for e in events}) == 1:
                    self.assertEqual([(c['unit'], c['s']) for c in view['largest'][0]['cost']], expected)

    def test_hours_and_models_of_each_agent(self):
        """Fault: an agent has the hours of its run, or a guess where part of its work has no activity evidence."""
        self.put([event('a', END - 5 * HOUR), event('b', END - 5 * HOUR + 600, model='sonnet'), event('c', END - 5 * HOUR, agent='x', parent='root'),
                  silent('d', END - 5 * HOUR, END - 4 * HOUR, agent='x', parent='root', run='run', model='haiku')])
        data = self.figures()
        run = data['periods'][0]['views'][0]['largest'][0]
        self.assertEqual([a['h'] for a in run['agents']], [[1 / 3, ''], [1 / 6, '+']])
        self.assertEqual([[data['models'][m]['name'] for m in a['m']] for a in run['agents']], [['opus', 'sonnet'], ['haiku', 'opus']])

    def test_the_local_times_of_a_run_across_a_clock_change(self):
        start = datetime(2026, 11, 1, 4, tzinfo=timezone.utc).timestamp()  # New York leaves summer time at 06:00 UTC.
        self.put([event('a', start), event('b', start + 4 * HOUR)])
        run = self.figures(tz='America/New_York')['periods'][0]['views'][0]['largest'][0]
        self.assertEqual((run['at'], run['tz']), (start, [[0, -4 * HOUR], [2 * HOUR, -5 * HOUR]]))

    def test_each_missing_figure_says_what_to_do(self):
        self.put([event('a', END - HOUR, model='new'), silent('quiet', END - DAY, END - HOUR, model='opus'),
                  silent('cross', END - 9 * DAY, END - DAY, model='opus')])
        actions = {action.split('.')[0] for _, action in self.figures()['periods'][0]['views'][0]['notes']}
        self.assertLessEqual({'Their hours and tokens count', 'They are counted in a report whose dates hold them whole',
                              'The page says “at least” or “unknown” where their hours would be'}, actions)

    def test_labels_name_the_runs(self):
        self.put([event('a', END - HOUR), event('b', END - HOUR, run='other', agent='x')])
        labels = Labels('synthetic', (Label('UI/UX/checkout', (Rule(END - DAY, END, runs=('run',)),)),))
        data = self.figures(labels=labels)
        self.assertEqual(data['labels'], [{'name': 'UI/UX/checkout'}])
        self.assertEqual(sorted(r['labels'] for r in data['periods'][0]['views'][0]['largest']), [[], [0]])

    def test_a_date_in_the_future_does_not_move_the_report(self):
        self.put([event('a', END - HOUR), event('b', END + 90 * DAY)])
        self.assertEqual(self.figures()['until'], '2026-12-22')


if __name__ == '__main__':
    unittest.main()
