"""`outcomes`: what each merged change took. Every name, date and figure is invented, and each repository is made for its test."""
from pathlib import Path
from unittest import mock
import json
import os
import re
import subprocess

from test_folder import FolderCase
from workflow_auditor import outcomes
from workflow_auditor.model import Event, Tokens, timestamp
from workflow_auditor.store import Store

DOCS = Path(__file__).resolve().parent.parent / 'docs' / 'commands.md'
DATES = ('--since', '2026-12-01', '--until', '2026-12-08')
BOOK = {'models': {'plain': {'unit': 'USD_list', 'tiers': [{'input': 1, 'read': 1, 'output': 1, 'write_5m': 1, 'write_1h': 2}]}}}
TREE = '4b825dc642cb6eb9a060e54bf8d69288fbee4904'  # Without files.


class OutcomesCase(FolderCase):
    def setUp(self):
        super().setUp()
        for name in [name for name in os.environ if name.startswith('GIT_')]:
            os.environ.pop(name)  # FolderCase puts the environment back.
        self.db, self.app, self.work = self.root / 'a.sqlite', self.repository('example-app'), []

    def repository(self, name, branch='main'):
        folder = self.home / name
        subprocess.run(['git', 'init', '-q', '-b', branch, str(folder)], check=True)
        self.git('hash-object', '-t', 'tree', '-w', '/dev/null', folder=folder)
        self.commit('Start', '2026-11-01', folder=folder)
        return folder

    def git(self, *args, folder=None, at='2026-12-01', words=None):
        date = f'{at}T12:00:00Z' if len(at) == 10 else at
        who = {f'GIT_{role}_{key}': value for role in ('AUTHOR', 'COMMITTER') for key, value in (('NAME', 'a'), ('EMAIL', 'a@example.com'), ('DATE', date))}
        return subprocess.run(['git', '-C', str(folder or self.app), *args], input=words, env={**os.environ, **who}, check=True, capture_output=True).stdout.decode().strip()

    def commit(self, message, at, merge=False, folder=None):
        """A commit on the current branch; `merge` gives it a second parent, that branch or a new commit."""
        words = message if isinstance(message, bytes) else message.encode()
        head = self.git('for-each-ref', '--format=%(objectname)', self.git('symbolic-ref', 'HEAD', folder=folder), folder=folder)
        parents = ['-p', head] * bool(head)
        if merge:
            parents += ['-p', merge if isinstance(merge, str) else self.git('commit-tree', TREE, *parents, folder=folder, at=at, words=b'Work')]
        self.git('update-ref', 'HEAD', self.git('commit-tree', TREE, *parents, folder=folder, at=at, words=words), folder=folder)

    def merge(self, message, at, **more):
        self.commit(message, at, True, **more)

    def agent(self, name, mark=None, hours=1.0, start='2026-12-02T08:00:00Z', low=0, high=0, repo=None, **more):
        """An agent that worked so many hours, for a list price between two amounts."""
        begin, agent, unsure = timestamp(start), f'claude:s:{name}', round((high - low) * 10**6)
        times = dict(activity_start=begin, activity_end=begin + hours * 3600, activity_basis='native') if hours else {}
        event = Event(**{**dict(key=f'{name}{start}', client='claude_code', provider='acme', provider_basis='fixture', model='plain', repo=repo or str(self.app), run='s',
                                agent=agent, parent=None if name == 'main' else 'claude:s:main', role='lead', role_basis='fixture', time_kind='point',
                                at=begin + hours * 3600, tokens=Tokens(unsure, 0, unsure, round(low * 10**6) - unsure)), **times, **more})
        self.work.append((event, {agent: mark.split()} if mark else {}))

    def fill(self, prices=BOOK, details=(), **config):
        self.db.unlink(missing_ok=True)
        store = Store(self.db)
        store.put_config({'sources': [{'name': 's', 'kind': 'claude'}], 'prices': prices, **config}, {'state': 'complete'})
        for n, (event, marks) in enumerate(self.work):
            store.replace_source(str(n), 's', f'/{n}', 'ab' * 32, [event], {'kind': 'claude', 'marks': marks, **dict(details).get(n, {})})
        store.close()

    def asked(self, *more, git=('example-app',), dates=DATES):
        """The JSON and the text, in one line for each paragraph."""
        argv = ['outcomes', '--db', self.db, *dates, *(x for name in git for x in ('--git', self.home / name)), *more]
        with mock.patch.dict(os.environ, {'COLUMNS': '1000'}):
            return json.loads(self.ok(*argv, '--format', 'json')[0]), self.ok(*argv)[0]

    def merged(self, *more, **asked):
        """The day of the merge of each change."""
        return {row['change']: row['merged_at'] and row['merged_at'][:10] for row in self.asked(*more, **asked)[0]['changes']}


class FigureTests(OutcomesCase):
    def sample(self):
        for name, mark, hours, low, high in (
                ('main', None, 3, 14, 16), ('p', 'plan feature/login', .4, 18.4, 21), ('w', 'write feature/login', 1.6, 0, 0), ('r1', 'review feature/login', .6, 0, 0),
                ('r2', 'review feature/login', .6, 0, 0), ('f', 'fix feature/login', 1, 0, 0), ('w2', 'write feature/export', 1.6, 9.1, 10.3),
                ('r3', 'review feature/export', .9, 0, 0), ('w3', 'write fixes/dates', .5, 2.6, 2.9), ('r4', 'review fixes/dates', .3, 0, 0),
                ('w4', 'write feature/search', 1.5, 5, 5.6), ('u', None, 2, 4, 4.4)):
            self.agent(name, mark, hours, low=low, high=high)
        self.fill()
        for name, at in (('feature/login', '2026-12-03'), ('feature/export', '2026-12-05'), ('fixes/dates', '2026-12-06')):
            self.merge(f'Merge {name}: words', at)

    def test_the_example_of_the_documents(self):
        """Fault: a figure of the approved sample changes, or the documents show another output."""
        self.sample()
        shown = re.search(r'```text\n(.*?)```', DOCS.read_text(encoding='utf-8').split('## What each merged change took\n')[1], re.S).group(1)
        with mock.patch.dict(os.environ, {'COLUMNS': '100'}):
            self.assertEqual(self.ok('outcomes', '--db', self.db, '--git', self.app, *DATES)[0], shown)
        result = self.asked()[0]
        period, per = result['period'], result['per_merged_change']
        self.assertEqual([round(period[f'{key}hours'], 6) for key in ('merged_', 'no_merge_seen_', 'orchestrate_', 'unmarked_', 'agent_')], [7.5, 1.5, 3, 2, 14])
        self.assertEqual((round(per['own_hours'], 6), per['own_is_lower_bound'], round(per['all_in_hours'], 2)), (2.5, True, 4.67))
        self.assertEqual(result['git'], [{'repo': str(self.app), 'into': 'main', 'head': self.git('rev-parse', 'HEAD'), 'shallow': False, 'merges_read': 3}])
        self.assertFalse(any('agent_hours' in line for line in period['lines'].values()), 'one place for each figure')
        self.assertIsNone(re.search('efficien|wasted|rejected', shown))

    def test_the_figures_are_those_of_report(self):
        """Fault: a second way to count: two reviewers at once are one hour, a parent that waits adds hours, or a model without a price costs 0."""
        self.agent('main', hours=.25)
        self.agent('main', hours=.25, start='2026-12-02T12:00:00Z')  # It waited for more than three hours.
        for name in 'ab':
            self.agent(name, 'review one', 1, low=1, high=2)
        self.agent('c', 'write one', .5, model='odd')
        self.agent('d', 'write two', 1, model='odd', start='2026-11-30T23:30:00Z', tokens=Tokens(1000, 0, 0, 500))  # Over the edge.
        self.agent('e', hours=0)  # Without recorded times: a block.
        self.agent('g', hours=1, start='2026-12-07T23:30:00Z')  # It ends after the dates.
        self.fill()
        self.merge('Merge one', '2026-12-03')
        result, text = self.asked()
        report = json.loads(self.ok('report', '--db', self.db, '--since', '2026-12-01T00:00:00Z', '--until', '2026-12-08T00:00:00Z', '--group-by', 'change,stage', '--format', 'json')[0])
        hours = {tuple(g['group'].values()): g['activity']['known_agent_hours'] for g in report['groups']}
        row, two = result['changes']
        self.assertEqual((row['stages'], row['agent_hours']), ({'plan': None, 'write': hours['one', 'write'], 'review': hours['one', 'review'], 'fix': None}, 2.5))
        self.assertEqual((hours['one', 'review'], result['period']['orchestrate_hours'], result['period']['unmarked_hours']), (2, .5, hours['unmarked', 'unmarked']))
        self.assertEqual((result['period']['agent_hours'], result['status']), (report['summary']['activity']['agent_hours'], report['status']))
        self.assertEqual([(q['known_min'], q['known_max'], q['complete']) for q in result['period']['lines']['total']['list_estimates']],
                         [(q['known_min'], q['known_max'], q['complete_for_selection']) for q in report['summary']['list_estimates']])
        self.assertEqual((two['list_estimates'], two['known_tokens'], two['known_agent_hours'], two['known_hours_in_dates']), ([], 1500, 1, hours['two', 'write']))
        for words in ('2.00–4.00+', '1.5K tokens', 'no list price (odd)', 'At least: part of this row', '0.2 h in these dates are estimated from blocks'):
            self.assertIn(words, text)

    def test_without_git_what_was_merged_is_not_known(self):
        """Fault: nothing merged is said, or 0, when no repository was read; or the text does not say how to add one."""
        self.sample()
        result, text = self.asked(git=())
        self.assertEqual({(row['merged_at'], row['merge'], row['merged_again_at']) for row in result['changes']}, {(None, 'merges_not_read', None)})
        self.assertEqual([result['period'][key] for key in ('merged', 'merged_hours', 'merged_other_dates_hours', 'no_merge_seen_hours')], [None] * 4)
        self.assertEqual(result['per_merged_change'], {'own_hours': None, 'own_is_lower_bound': None, 'all_in_hours': None})
        self.assertIn('Add --git FOLDER', text)
        self.assertRegex(text, r'\nChanges \(4\) +9\.0 ')
        self.assertNotIn('Per merged change', text)

    def test_partial_withholds_totals_and_shows_what_is_known(self):
        """Fault: a total or a division is given with incomplete logs, also when only the dates of a row's other work are incomplete; or a problem
        of dates that no row needs withholds everything."""
        self.agent('a', 'write one', 1, start='2026-11-20T08:00:00Z')
        self.agent('b', 'fix one', 2)
        self.merge('Merge one', '2026-12-03')
        for day, partial in (('2026-12-02', True), ('2026-11-25', True), ('2026-11-02', False)):
            at = timestamp(f'{day}T00:00:00Z')
            self.fill(details={0: {'issues': [{'code': 'malformed_json', 'line': 1, 'when': [at, at + 60]}]}})
            result, text = self.asked()
            row, period, per = result['changes'][0], result['period'], result['per_merged_change']
            self.assertEqual((result['status'] == 'partial', row['known_agent_hours'], period['lines']['total']['known_agent_hours']), (partial, 3, 2), day)
            self.assertEqual([x is None for x in (row['agent_hours'], period['agent_hours'], period['merged_hours'], per['own_hours'], per['all_in_hours'])], [partial] * 5, day)
            for words in ('3.0+', 'Status: partial', 'Per merged change: not given, the totals are withheld.', 'coverage.source_issues with report --format json'):
                self.assertEqual(words in text, partial, (day, words))

    def test_a_row_holds_the_work_of_any_date(self):
        """Fault: a row loses work from before the dates, the dates count it, or nobody says that the two differ."""
        self.agent('a', 'write one', 1.5, start='2026-11-20T08:00:00Z', low=3, high=3)
        self.agent('b', 'review one', .5, low=1, high=1)
        self.fill()
        self.merge('Merge one', '2026-12-03')
        result, text = self.asked()
        self.assertEqual((result['changes'][0]['agent_hours'], result['period']['merged_hours'], result['per_merged_change']['own_hours']), (2, .5, 2))
        self.assertIn('1.5 h are not in these dates', text)
        self.assertNotIn('not in these dates', self.asked(dates=())[1])
        self.assertNotIn('at least', text)
        self.agent('u', start='2026-11-20T08:00:00Z')
        self.fill()
        self.assertIn('(at least: some work of other dates is unmarked)', self.asked()[1])

    def test_the_lines_add_up_to_the_total(self):
        """Fault: a merge outside the dates leaves its work in no line, or an hour that labels put in two changes counts twice."""
        self.agent('main', hours=1)
        for name, mark in (('a', 'write one'), ('b', 'write two'), ('c', 'write three'), ('d', 'plan four')):
            self.agent(name, mark, 1)
        for minute in (1, 5):
            self.agent('e', None, 0, f'2026-12-02T08:0{minute}:00Z')  # One block of ten minutes.
        self.fill()
        self.merge('Merge one', '2026-12-03')
        self.merge('Merge two', '2026-12-09')
        labels = self.root / 'labels.json'
        labels.write_text(json.dumps({'schema': 'workflow_auditor.labels.v1', 'labels': [
            {'name': f'[fix {name}]', 'since': f'2026-12-02T08:0{a}:00Z', 'until': f'2026-12-02T08:0{b}:00Z', 'agents': ['claude:s:e']} for name, a, b in (('one', 0, 4), ('three', 4, 9))]}))
        result, text = self.asked('--labels', labels)
        lines = result['period']['lines']
        self.assertAlmostEqual(sum(one['known_agent_hours'] for line, one in lines.items() if line != 'total'), lines['total']['known_agent_hours'])
        self.assertAlmostEqual(lines['total']['known_agent_hours'], 5 + 1 / 6)
        self.assertIn('share some hours', text)
        self.assertRegex(text, r'\nChanges merged in other dates \(1\) +1\.0 .* two\nChanges with no merge seen \(1\) +2\.0 .* three; only planned or reviewed: four\n')

    def test_a_branch_only_planned_or_reviewed_is_no_change(self):
        """Fault: its merge gives a row and divides the hours, or it is told as a branch with no merge."""
        self.agent('a', 'write one', 3)
        self.agent('b', 'review two', 1)
        self.fill()
        self.merge('Merge one', '2026-12-03')
        self.merge('Merge two', '2026-12-04')
        result, text = self.asked()
        self.assertEqual({row['change']: row['merge'] for row in result['changes']}, {'one': 'merged', 'two': 'merged_only_planned_or_reviewed'})
        self.assertEqual((result['period']['merged'], result['per_merged_change']['own_hours'], result['per_merged_change']['all_in_hours']), (1, 3, 4))
        self.assertRegex(text, r'\nMerged, only planned or reviewed \(1\) +1\.0 .* two\n')
        self.assertNotRegex(text, r'\ntwo |no merge seen')

    def test_agents_that_only_take_a_mark_are_no_more_reviews(self):
        """Fault: a helper of a reviewer counts as a second review, or one that only met a limit does."""
        self.agent('a', 'review one')
        self.agent('h', parent='claude:s:a')
        self.agent('z', 'review one', model='<synthetic>')
        self.agent('f', 'fix one')
        self.fill()
        [row] = self.asked()[0]['changes']
        self.assertEqual((row['review_runs'], row['fix_runs'], row['stages']['review']), (1, 1, 2))


class MergeTests(OutcomesCase):
    def test_which_merge_names_a_branch(self):
        """Fault: a branch takes the merge of one with a longer name, of `main` into it, or of a common word beside it; or a usual wording is missed."""
        for subject, expected in (
                ('Merge feature/a: words', True), ("Merge branch 'feature/a'", True), ("Merge branch 'feature/a' into main", True), ('Join of feature/a, by hand.', True),
                ('Merge pull request #7 from owner/feature/a', True), ("Merge remote-tracking branch 'origin/feature/a' into main", True), ('merge: feature/a, the form', True),
                ('Merge feature/b: it goes on from feature/a', False),
                ('Merge pull request #7 in APP/web from feature/b to main: after feature/a', False), ('merge: feature/b, after feature/a', False), ('merge: main into feature/a, for the form', False),
                ('Merge feature/a-2', False), ('Merge feature/a.b', False), ('Merge x/feature/a', False), ('Merge feature/a/b', False), ('Merge feature/a+b', False),
                ('Merge feature/añb', False), ('Merge Feature/a', False), ('Merge main into feature/a', False), ("Merge branch 'main' into feature/a", False),
                ('Merge main into the feature/a branch', False), ('Merge pull request #7 from feature/a', False)):
            self.assertEqual('feature/a' in outcomes.named(subject, 'main'), expected, subject)
        for subject, expected in (('Merge feature/a: better docs', False), ('Merge feature/a, better docs', False), ('merge: feature/a, docs', False), ("Merge branch 'docs'", True),
                                  ('Merge docs: words', True), ("Merge branch 'docs' of host:owner/x", True), ("Merge branches 'feature/a' and 'docs'", True),
                                  ('Merge pull request #7 in APP/web from docs to main', True), ('Merge pull request #7 in APP/docs from feature/a to main', False)):
            self.assertEqual('docs' in outcomes.named(subject, 'main'), expected, subject)
        self.assertEqual(outcomes.named('Merge feature/a and feature/b: words', 'main'), {'feature/a', 'feature/b'})
        self.assertNotIn('main', outcomes.named('Merge main into feature/a', 'main'))

    def test_the_date_of_the_merge(self):
        """Fault: `main` into a branch, a commit that is no merge, a new branch or an older one of the same name counts as merged; a line `Change:` does not;
        or the date of a second merge moves a change to another period."""
        for name in ('one', 'two', 'squashed', 'talked', 'new', 'old', 'inside'):
            self.agent(name, f'write feature/{name}')
        self.fill()
        self.git('branch', 'feature/new')
        self.merge('Merge feature/old', '2026-11-05')
        for day in ('2026-12-03', '2026-12-09'):
            self.merge('Merge feature/one', day)
        self.merge('Merge main into feature/two', '2026-12-03')
        self.commit('Search (#4)\n\nWords.\n\nChange: feature/squashed\n', '2026-12-04')
        self.commit('Work on feature/talked\n\nNo Change: feature/talked', '2026-12-04')
        self.merge('Merge of another\n\nIt goes after feature/talked.', '2026-12-05')
        self.assertEqual(self.merged(), {'feature/one': '2026-12-03', 'feature/squashed': '2026-12-04', **dict.fromkeys(f'feature/{name}' for name in ('two', 'talked', 'new', 'old', 'inside'))})
        result, text = self.asked()
        self.assertIn('Merged more than once: feature/one (first Dec 03, last Dec 09). All the work of a change is in the row of its first merge.', text)
        self.assertIn('2 other merges in these dates are tied to no work counted here', text)
        self.assertEqual(result['period']['merged'], 2)
        result, text = self.asked(dates=('--since', '2026-12-08', '--until', '2026-12-10'))
        self.assertEqual((result['period']['merged'], result['changes'][0]['merge'], result['changes'][0]['merged_again_at']), (0, 'merged_other_dates', '2026-12-09T12:00:00Z'))
        self.assertIn('Merged more than once: feature/one (first Dec 03, last Dec 09)', text)
        self.assertIn('No merged change is counted in these dates', text)
        text = self.asked(dates=('--since', '2027-12-08', '--until', '2027-12-10'))[1]
        self.assertNotIn('feature/one', text)
        self.merge('Merge feature/one', '2027-12-09')
        self.assertIn('feature/one (first Dec 03 2026, last Dec 09 2027)', self.asked(dates=('--since', '2027-12-08', '--until', '2027-12-10'))[1])
        self.agent('later', 'fix feature/one', start='2027-12-08T08:00:00Z')
        self.fill()
        self.git('reset', '-q', '--hard', 'HEAD~1')
        self.assertIn('feature/one (first Dec 03 2026, last Dec 09 2026)', self.asked(dates=('--since', '2027-12-08', '--until', '2027-12-10'))[1])

    def test_a_merge_before_the_first_marked_work(self):
        """Fault: it is told as no merge, or as one of a branch without marked work; or that work is tied to it."""
        self.agent('a', 'fix one', start='2026-12-04T08:00:00Z')
        self.fill()
        self.merge('Merge one', '2026-12-03')
        for until, hours in (('2026-12-08', 1), ('2026-12-04', 0)):
            result, text = self.asked(dates=('--since', '2026-12-01', '--until', until))
            [row], period = result['changes'], result['period']
            self.assertEqual((row['merge'], row['merged_at'], row['merged_before_its_work_at']), ('merged_before_its_work', None, '2026-12-03T12:00:00Z'))
            self.assertEqual((period['merged'], period['merged_before_its_work_hours'], period['merges_not_tied']), (0, hours, 0))
            self.assertRegex(text, r'\nMerged before its first marked work \(1\) +%d\.0 .* one\n' % hours)
            self.assertIn('Merged before its first marked work, so not tied to it: one (Dec 03).', text)
            self.assertNotIn('no merge seen', text)

    def test_clocks_that_differ(self):
        """Fault: a wrong clock hides the main branch, so that a branch takes the date of its merge into another one."""
        self.agent('a', 'write one', start='2026-12-01T08:00:00Z')
        self.fill()
        self.git('checkout', '-q', '-b', 'side')
        self.merge("Merge branch 'one' into side", '2026-12-02')
        self.git('checkout', '-q', 'main')
        self.merge('Merge one', '2026-12-06')
        self.git('checkout', '-q', '-b', 'late')
        self.commit('Work', '2026-12-07')
        self.git('checkout', '-q', 'main')
        self.commit('A clock that is behind', '2026-11-15')
        self.commit('Merge side', '2026-12-07', 'side')
        self.commit('Merge late', '2026-12-07', 'late')
        self.assertEqual(self.merged(), {'one': '2026-12-06'})

    def test_a_shallow_clone_is_said(self):
        """Fault: the merges that a shallow clone lacks pass for merges that did not happen, also in its worktree."""
        self.agent('a', 'write one')
        self.fill()
        self.merge('Merge one', '2026-12-03')
        subprocess.run(['git', 'clone', '-q', '--depth', '1', f'file://{self.app}', str(self.home / 'clone')], check=True)
        self.git('worktree', 'add', '-q', '-b', 'tree', str(self.home / 'tree'), folder=self.home / 'clone')
        for folder, shallow in (('clone', True), ('tree', True), ('example-app', False)):
            result, text = self.asked(git=[folder])
            self.assertEqual((result['git'][0]['shallow'], 'is a shallow clone: some merges cannot be seen' in text), (shallow, shallow), folder)

    def test_a_branch_that_came_inside_another(self):
        """Fault: the date is that of the merge into another branch, not of the one into `main`; or a branch that came only so counts as not merged."""
        for name in ('one', 'two'):
            self.agent(name, f'write feature/{name}')
        self.fill()
        self.git('checkout', '-q', '-b', 'side')
        self.merge("Merge branch 'feature/one' into side", '2026-12-02')
        self.merge("Merge branch 'feature/two' into side", '2026-12-03')
        self.git('checkout', '-q', 'main')
        self.commit('Merge side', '2026-12-04', 'side')
        self.merge('Merge feature/one', '2026-12-05')
        self.assertEqual(self.merged(), {'feature/one': '2026-12-05', 'feature/two': '2026-12-03'})
        result, text = self.asked()
        self.assertNotIn('more than once', text)
        self.assertIn('1 other merge in these dates is tied to no work counted here', text)

    def test_the_main_branch(self):
        """Fault: `master` is not found, a repository without either passes for one without merges, or --into is read as an option or left out."""
        old = self.repository('old', 'master')
        self.agent('a', 'write one', repo=str(old))
        self.fill()
        self.merge('Merge one', '2026-12-03', folder=old)
        self.assertEqual(self.merged(git=['old']), {'one': '2026-12-03'})
        self.git('update-ref', 'refs/remotes/origin/main', 'HEAD', folder=old)
        self.assertEqual(self.asked('--into', 'origin/main', git=['old'])[0]['git'][0]['into'], 'origin/main')
        self.git('branch', '-m', 'trunk', folder=old)
        ask = ('outcomes', '--db', self.db, '--git', old)
        self.assertIn('no branch main or master: name the main one with --into', self.refused(*ask))
        self.assertIn('has no branch --all', self.refused(*ask, '--into=--all'))
        for no_name in ('trunk^', 'trunk..trunk'):
            self.assertIn('takes the name of a branch', self.refused(*ask, '--into', no_name))
        self.assertEqual(self.merged('--into', 'trunk', git=['old']), {'one': '2026-12-03'})
        self.assertIn('--into goes with --git', self.refused('outcomes', '--db', self.db, '--into', 'trunk'))

    def test_a_subject_can_hold_anything(self):
        """Fault: a subject reaches the output, or its bytes end the reading: codes of a terminal, no text, a false header of a commit."""
        self.agent('a', 'write one')
        self.fill()
        self.merge('Merge x', '2026-12-02')
        for words in (b'\x1b[31mSECRET \xff\xfe\ncommit ' + b'0' * 40 + b'\r\n', b'Merge x\n\0' + b'1' * 40 + b' 1796200000 2 3\nMerge one\n'):
            raw = subprocess.run(['git', '-C', str(self.app), 'cat-file', 'commit', 'HEAD'], check=True, capture_output=True).stdout.partition(b'\n\n')[0]
            made = subprocess.run(['git', '-C', str(self.app), 'hash-object', '-t', 'commit', '-w', '--stdin', '--literally'], input=raw + b'\n\n' + words, check=True, capture_output=True)
            self.git('update-ref', 'HEAD', made.stdout.decode().strip())
            self.assertEqual(self.merged(), {'one': None})
        self.merge('Merge one \x1b]0;SECRET\x07', '2026-12-03')
        result, text = self.asked()
        self.assertEqual(result['changes'][0]['merged_at'], '2026-12-03T12:00:00Z')
        self.assertIsNone(re.search('SECRET|\x1b|\\\\u001b', text + json.dumps(result)))


class RepositoryTests(OutcomesCase):
    def test_nothing_of_the_repository_runs_or_changes(self):
        """Fault: a program that the repository's settings name runs, a file of it changes, or a variable of the shell leads git to another one."""
        self.agent('a', 'write one')
        self.fill()
        self.merge('Merge one', '2026-12-03')
        signed = self.git('cat-file', 'commit', 'HEAD').replace('\n\n', '\ngpgsig -----BEGIN PGP SIGNATURE-----\n x\n -----END PGP SIGNATURE-----\n\n', 1)
        self.git('update-ref', 'HEAD', self.git('hash-object', '-t', 'commit', '-w', '--stdin', words=signed.encode()))
        ran, program = self.root / 'ran', self.root / 'program'
        program.write_text(f'#!/bin/sh\necho "$0 $*" >> {ran}\n')
        program.chmod(0o755)
        for key in ('gpg.program', 'core.fsmonitor', 'core.pager', 'pager.rev-list', 'core.sshCommand', 'core.editor', 'diff.external', 'credential.helper'):
            self.git('config', key, str(program))
        for key, value in (('log.showSignature', 'true'), ('alias.rev-list', f'!{program}'), ('core.hooksPath', str(self.root)), ('remote.origin.url', 'ssh://example.invalid/x'),
                           ('remote.origin.promisor', 'true'), ('i18n.logOutputEncoding', 'UTF-16')):
            self.git('config', key, value)
        self.git('log', '-1')
        self.assertTrue(ran.exists(), 'the trap works')
        ran.unlink()
        files = lambda: {path: (path.stat().st_mtime_ns, path.read_bytes() if path.is_file() else None) for path in sorted(self.app.rglob('*'))}
        before, other = files(), self.repository('other')
        with mock.patch.dict(os.environ, {'GIT_DIR': str(other / '.git'), 'GIT_TRACE': str(ran), 'GIT_PAGER': str(program), 'GIT_CONFIG_PARAMETERS': "'core.bare'='x'"}):
            self.assertEqual(self.merged(), {'one': '2026-12-03'})
        self.assertEqual((ran.exists(), files() == before), (False, True))

    def test_what_git_refuses_is_said(self):
        """Fault: a folder of another owner is read by going around git's check, or a wrong folder passes for a repository without merges."""
        self.fill()
        ask = lambda folder: self.refused('outcomes', '--db', self.db, '--git', folder)
        start = subprocess.Popen
        with mock.patch.object(subprocess, 'Popen', lambda *args, **more: start(*args, **{**more, 'env': {**more['env'], 'GIT_TEST_ASSUME_DIFFERENT_OWNER': '1'}})):
            self.assertIn('dubious ownership', ask(self.app))
        self.assertIn('No Git repository at', ask(self.root / 'none'))
        (self.app / 'inner' / '.git').mkdir(parents=True)  # Its merges are not those of the repository around it.
        self.assertIn('not a git repository', ask(self.app / 'inner'))
        with mock.patch.dict(os.environ, {'PATH': str(self.root)}):
            self.assertIn('not installed', ask(self.app))

    def ingest(self, *logs, **config):
        """Real logs, of an agent for each (folder, change)."""
        for n, (folder, change) in enumerate(logs):
            path = self.home / f'logs/{n}/subagents/agent-a{n}.jsonl'
            path.parent.mkdir(parents=True)
            path.write_text(json.dumps({'type': 'assistant', 'sessionId': str(n), 'agentId': f'a{n}', 'cwd': str(folder), 'timestamp': '2026-12-02T10:00:00Z',
                                        'message': {'id': f'm{n}', 'model': 'plain', 'usage': {'input_tokens': 1, 'output_tokens': 1}}}) + '\n')
            path.with_suffix('.meta.json').write_text(json.dumps({'agentType': 'scout', 'description': f'[write {change}]'}))
        self.config = self.root / 'sources.json'
        self.config.write_text(json.dumps({'sources': [{'name': 's', 'kind': 'claude', 'roots': [str(self.home / 'logs')]}], 'prices': BOOK, **config}))
        self.ok('ingest', '--config', self.config, '--db', self.db)

    def test_the_folder_is_matched_as_report_names_it(self):
        """Fault: work in a worktree, also a deleted one, in a folder below or under an alias is not of its repository; a --repo that names a worktree gives nothing in silence."""
        tree, gone, link = self.home / 'trees/two', self.home / 'trees/gone', self.home / 'link'
        for folder in (tree, gone):
            self.git('worktree', 'add', '-q', '-b', folder.name, str(folder))
        (self.app / 'part').mkdir()
        link.symlink_to(self.app)
        logs = [(self.app, 'one'), (tree, 'two'), (gone, 'gone'), (self.app / 'part', 'part')]
        for name in ('one', 'two', 'gone', 'part'):
            self.merge(f'Merge {name}', '2026-12-03')
        self.ingest(*logs)
        self.git('worktree', 'remove', str(gone))
        everything = dict.fromkeys(('one', 'two', 'gone', 'part'), '2026-12-03')
        for folder in ('example-app', 'trees/two', 'link', 'example-app/part'):
            self.assertEqual(self.merged(git=[folder]), everything, folder)
        self.assertIn('counts as', self.ok('outcomes', '--db', self.db, '--repo', tree)[1])
        self.assertEqual(len(self.asked(git=['example-app', 'trees/two', 'link'])[0]['git']), 1)
        for aliases in ({str(self.app): 'app'}, {str(self.app): 'app', str(gone): 'elsewhere', str(self.app / 'part'): 'piece'}):
            config = json.loads(self.config.read_text())
            self.config.write_text(json.dumps({**config, 'repo_aliases': aliases}))
            self.ok('ingest', '--config', self.config, '--db', self.db)
            self.assertEqual(self.merged(), everything)
        self.assertEqual(self.asked()[0]['git'][0]['other_names'], ['elsewhere', 'piece'])

    def test_a_branch_of_another_repository(self):
        """Fault: one name of a branch in two repositories takes the merge of the other, or work of a repository without --git is in the totals; or nobody says so."""
        other = self.repository('other')
        self.agent('a', 'write one', 1)
        self.agent('b', 'write one', 2, repo=str(other))
        self.agent('c', 'write far', 2, repo=str(other))
        self.fill()
        self.merge('Merge one', '2026-12-03')
        self.merge('Merge far', '2026-12-04')
        self.agent('u', None, 4, repo=str(other))
        self.fill()
        result, text = self.asked()
        self.assertEqual([(row['repo'], row['change'], row['merge']) for row in result['changes']], [(str(self.app), 'one', 'merged')])
        self.assertEqual(result['per_merged_change'], {'own_hours': 1, 'own_is_lower_bound': False, 'all_in_hours': 1})
        self.assertIn('\nOnly work of example-app; other work: report --group-by repo\n', text)
        self.assertIn('1 other merge in these dates is tied to no work counted here', text)
        report = json.loads(self.ok('report', '--db', self.db, '--repo', self.app, '--since', '2026-12-01T00:00:00Z', '--until', '2026-12-08T00:00:00Z', '--format', 'json')[0])
        self.assertEqual((result['period']['agent_hours'], result['period']['events']), (report['summary']['activity']['agent_hours'], report['summary']['events']))
        both = self.asked('--repo', other, git=['example-app', 'other'])[0]
        self.assertEqual((both['repos'], both['period']['agent_hours'], both['period']['merges_not_tied']), ([str(other)], 8, 0))
        result, text = self.asked('--repo', other)
        self.assertEqual((result['period']['events'], '--repo names none of the repositories of --git' in text), (0, True))
        self.merge('Merge one', '2026-12-05', folder=other)
        text = self.asked(git=['example-app', 'other'])[1]
        self.assertRegex(text, r'\nexample-app +one +Dec 03 +1\.0 .*\nother +one +Dec 05 +2\.0 ')
        empty = self.repository('empty')
        self.assertIn(f'No logged work is of {empty}, whose work is named empty: its merges are tied to nothing', self.asked(git=['empty'])[1])

    def test_one_change_under_two_names(self):
        """Fault: an alias of a worktree divides a change in two, each with a part of its hours."""
        self.agent('a', 'write one', 1, repo='app')
        self.agent('b', 'review one', 2, repo='app-tree')
        self.fill(repo_aliases={str(self.app): 'app'}, details={1: {'receipt': {'attribution': [
            {'inputs': {'cwd': str(self.home / 'tree'), 'fallback': str(self.app)}, 'result': {'repo': 'app-tree'}}]}}})
        self.merge('Merge one', '2026-12-03')
        result, text = self.asked()
        self.assertEqual([(row['repo'], row['agent_hours'], row['stages']['review']) for row in result['changes']], [('app', 3, 2)])
        self.assertEqual((result['period']['merged'], result['per_merged_change']['own_hours']), (1, 3))
        self.assertIn('Only work of app, app-tree;', text)
        self.assertEqual(self.asked('--repo', 'app')[0]['changes'][0]['agent_hours'], 1)


class CommandTests(OutcomesCase):
    def test_the_dates_of_the_zone_and_the_words_when_nothing_is_there(self):
        """Fault: a day begins in UTC whatever --tz says, a time is refused, or a new user sees no word about marks."""
        self.agent('u', None, 1, '2026-12-01T01:00:00Z')
        self.fill()
        hours = lambda *dates: self.asked(dates=dates, git=())[0]['period']['agent_hours']
        self.assertEqual([hours('--since', '2026-12-01', *zone) for zone in ((), ('--tz=-03:00',))], [1, 0])
        self.assertEqual(hours('--since', '2026-12-01T01:30:00Z', '--until', '2026-12-02'), .5)
        self.assertIn('must include timezone', self.refused('outcomes', '--db', self.db, '--since', '2026-12-01T01:30:00'))
        self.assertIn('[write feature/login]', self.ok('outcomes', '--db', self.db)[1])
        self.agent('a', 'write one')
        self.fill()
        self.assertEqual(self.ok('outcomes', '--db', self.db)[1], '')
