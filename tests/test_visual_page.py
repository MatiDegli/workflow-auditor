"""The visual report as a file: what it holds, what it must not hold, and what it refuses to replace."""
from contextlib import redirect_stderr, redirect_stdout
from html.parser import HTMLParser
from pathlib import Path
import base64
import hashlib
import io
import json
import os
import re
import shutil
import subprocess
import tempfile
import unittest
from unittest import mock

from test_visual import DAY, END, HOUR, FiguresCase, event, silent
from workflow_auditor.acknowledgments import SCHEMA
from workflow_auditor.cli import main, price_book_in_force
from workflow_auditor.labels import Label, Labels, Rule
from workflow_auditor.visual import TOOLS
from workflow_auditor.visual_page import MARK, PAGE, check_output, document, write

ROOT = Path(__file__).resolve().parents[1]
HOSTILE = ('</script><img src=x onerror=alert(1)>', '"\'`&<b>quotes</b>', '\u202egnp.exe\u2066', 'long' * 200, '   ', '',
           '{{SCRIPT}}{{DATA}}', '<!-- <script>', 'line\nbreak\x00\x1b[31m', '\u2028\u2029', '\ud83d\ude00 שלום')


class Parts(HTMLParser):
    """The elements a browser would see, and the text of each script and style."""

    def __init__(self, page):
        super().__init__(convert_charrefs=True)
        self.tags, self.texts, self.inside = [], {}, None
        self.feed(page)

    def handle_starttag(self, tag, attrs):
        self.tags.append((tag, dict(attrs)))
        self.inside = tag + (dict(attrs).get('id') or '') if tag in ('script', 'style') else None

    def handle_endtag(self, tag):
        self.inside = None

    def handle_data(self, data):
        if self.inside:
            self.texts[self.inside] = self.texts.get(self.inside, '') + data


class PageCase(FiguresCase):
    def page(self, **kw):
        text = document(self.figures(**kw))
        return text, Parts(text)

    def named(self):
        """One run for each hostile name, used as repository, role and label."""
        self.put([event(f'k{i}', END - HOUR - i * 1200, repo=name or 'unattributed', role=name or 'unknown', run=f'run-id-{i}',
                        agent=f'agent-id-{i}') for i, name in enumerate(HOSTILE)])
        return Labels('synthetic', tuple(Label(name, (Rule(END - DAY, END, runs=(f'run-id-{i}',)),))
                                         for i, name in enumerate(HOSTILE) if name.strip()))


class ContentTests(PageCase):
    def test_nothing_comes_from_outside(self):
        self.put([event('a', END - HOUR)])
        text, parts = self.page()
        policy = next(a['content'] for t, a in parts.tags if a.get('http-equiv') == 'Content-Security-Policy')
        self.assertTrue(policy.startswith("default-src 'none'; "))
        self.assertNotIn('unsafe', policy)
        self.assertNotIn('http', policy)
        for element, directive in (('style', 'style-src'), ('script', 'script-src')):  # The policy allows these two and no other.
            digest = base64.b64encode(hashlib.sha256(parts.texts[element].encode()).digest()).decode()
            self.assertIn(f"{directive} 'sha256-{digest}'", policy)
        for tag, attributes in parts.tags:
            self.assertFalse({'src', 'style', 'srcset', 'action', 'onclick'} & set(attributes), tag)
            self.assertNotIn(tag, ('link', 'img', 'iframe', 'object', 'base', 'form'))
            self.assertTrue(attributes.get('href', '#').startswith('#'), attributes)
        code = parts.texts['style'] + parts.texts['script']
        self.assertEqual({u[:22] for u in re.findall(r'url\(([^)]*)\)', code)}, {'data:font/woff2;base64'})
        self.assertEqual(set(re.findall(r'https?://[^\s"\')]+', code)),  # Two names, not requests: a namespace and a license.
                         {'http://www.w3.org/2000/svg', 'https://scripts.sil.org/OFL'})
        self.assertIsNone(re.search(r'\b(fetch|XMLHttpRequest|WebSocket|import|eval|innerHTML|insertAdjacentHTML|localStorage)\b', parts.texts['script']))

    def test_hostile_names_stay_data(self):
        """Fault: a name closes the script element, or fills a place of the template."""
        clean = Parts(document(self.figures())).tags
        labels = self.named()
        text, parts = self.page(labels=labels)
        self.assertEqual(parts.tags, clean)
        raw = parts.texts['scriptdata']
        self.assertIsNone(re.search(r'[<>&\u2028\u2029]', raw))
        data = json.loads(raw)
        names = [x['name'] for kind in ('repos', 'roles', 'labels') for x in data[kind] if 'name' in x]
        self.assertIn('</script><img src=x onerror=alert(1)>', names)
        self.assertIn('{{SCRIPT}}{{DATA}}', names)
        self.assertIn('(blank)', names)
        self.assertTrue(all(0 < len(n) <= 130 for n in names))
        self.assertIsNone(re.search(r'[\u202a-\u202e\u2066-\u2069\x00-\x1f\x7f]', ''.join(names)))
        self.assertIn({'standard': 'unattributed'}, data['repos'])

    def test_no_identifier_and_no_path(self):
        """Fault: a repository known by its folder, or the id of a run or an agent, reaches the file."""
        self.put([event('key-1', END - HOUR, repo='/srv/private-place/tool', run='run-id', agent='agent-id'),
                  event('key-2', END - HOUR, repo='/srv/second-place/tool', run='run-id', agent='child-id', parent='agent-id'),
                  event('key-3', END - HOUR, repo='C:\\Work\\third-place\\app', run='run-id', agent='agent-id'),
                  silent('total-id', END - 2 * DAY, END - DAY)],
                 [{'code': 'invalid_json', 'line': 3, 'when': [END - DAY, END - HOUR]}])
        text, parts = self.page()
        for secret in ('key-', 'run-id', 'agent-id', 'child-id', 'total-id', 'private-place', 'second-place', 'third-place', '/fixture',
                       'history.jsonl', self.tmp.name):
            self.assertNotIn(secret, text)
        self.assertEqual({x['name'] for x in json.loads(parts.texts['scriptdata'])['repos']}, {'tool', 'tool (2)', 'app', 'alpha'})

    def test_hide_names_leaves_them_out(self):
        self.put([event('a', END - HOUR, repo='secret-repo', role='secret-role'), event('b', END - HOUR, repo='secret-repo', role='reviewer'),
                  event('c', END - DAY, repo='unattributed', run='other')])
        labels = Labels('synthetic', (Label('secret-task', (Rule(END - DAY, END, runs=('run',)),)),))
        self.assertEqual(self.page(labels=labels)[0].count('secret-'), 3)
        text, parts = self.page(labels=labels, hide_names=True)
        self.assertNotIn('secret-', text)
        data = json.loads(parts.texts['scriptdata'])
        self.assertTrue(data['hidden'])
        self.assertEqual((data['repos'], data['labels']), ([{'name': 'Repository 1'}, {'standard': 'unattributed'}], [{'name': 'Task 1'}]))
        self.assertIn({'standard': 'reviewer'}, data['roles'])

    def test_a_model_or_a_provider_that_is_a_path(self):
        """Fault: the folder of a local model, or of the program that runs it, reaches the file; or org/model loses its org."""
        paths = ('/home/user/private/a.gguf', 'C:\\private\\b.gguf', '~/private/c.gguf', '~user/private/d', './private/e', '../private/f',
                 'private/g.gguf', 'file:///private/h', '$HOME/private/i', 'private\\j', 'models/private/k', '%USERPROFILE%/private/l', 'private/m.bin',
                 '%PRIVATE%/n', 'private@host:private/o')
        self.put([event(f'{i}', END - HOUR - i * 600, path, model=path) for i, path in enumerate(paths)]
                 + [event('org', END - HOUR, 'acme', model='zai-org/glm-5')])
        for hide in (False, True):
            data = self.figures(hide_names=hide)
            self.assertNotIn('private', json.dumps(data).lower())
            self.assertEqual({m['name'] for m in data['models']}, {'a.gguf', 'b.gguf', 'c.gguf', 'd', 'e', 'f', 'g.gguf', 'h', 'i', 'j', 'k', 'l', 'm.bin', 'n', 'o', 'zai-org/glm-5'})

    def test_hidden_names_say_nothing(self):
        """Fault: a private provider keeps its name, or equal repositories are numbered in the order of their names."""
        self.put([event('a', END - HOUR, 'acme'), event('b', END - HOUR, 'openrouter', agent='x')])
        self.assertEqual([t['name'] for t in self.figures(hide_names=True)['tools']], ['Tool 1', 'openrouter'])
        self.assertEqual({t['name'] for t in self.figures()['tools']}, {'acme', 'openrouter'})
        orders = set()
        for turn in range(6):
            names = [f'{(i + turn) % 6}-repo' for i in range(6)]
            self.put([event(f'k{i}', END - HOUR - i * 1200, repo=name, run=f'r{i}', agent=f'a{i}', role=name) for i, name in enumerate(names)])
            view = self.figures()
            for kind in ('repos', 'roles'):
                orders.add(tuple(names.index(x['name']) for x in view[kind]))
        self.assertEqual(len(orders), 1, orders)  # The same whatever the names are.

    def test_the_colour_of_a_tool_is_only_a_colour(self):
        """Fault: a control takes the class of a tool's colour, and its style reaches the bars of that tool."""
        style, body = (Path(PAGE, f).read_text(encoding='utf-8') for f in ('page.css', 'page.html'))
        for colour in {tool[3] for tool in TOOLS.values()} | {'other', 'rest'}:
            self.assertEqual(re.findall(rf'(\S*)\.{colour}\b', style), ['i'], colour)
            self.assertNotRegex(body, rf'class="[^"]*\b{colour}\b')

    def test_the_font_is_the_one_described(self):
        font = (PAGE / 'inter' / 'inter.woff2').read_bytes()
        self.assertIn(hashlib.sha256(font).hexdigest(), (PAGE / 'inter' / 'SOURCE.md').read_text())
        self.assertIn('SIL OPEN FONT LICENSE', (PAGE / 'inter' / 'OFL.txt').read_text())


@unittest.skipUnless(shutil.which('node'), 'node is not here to run the page\'s words')
class WordsTests(unittest.TestCase):
    """The words of a figure, by the page's own functions."""

    def say(self, *expressions, method='buckets'):
        words = (PAGE / 'page.js').read_text(encoding='utf-8').partition('/* ---- words ---- */')[2].partition('/* ---- names ---- */')[0]
        code = f'const view = {{ status: "ready" }}, DATA = {{ activity: "{method}" }};{words}\nconsole.log(JSON.stringify([{",".join(expressions)}]));'
        done = subprocess.run(['node', '-e', code], capture_output=True, text=True, encoding='utf-8', check=True)
        return [x.replace('\u2009', ' ') if isinstance(x, str) else x for x in json.loads(done.stdout)]

    def test_a_bound_is_never_above_what_is_known(self):
        self.assertEqual(self.say('bare([25.5, "+"])', 'worded([4.17, "+"])', 'worded([1234.7, "~"])', 'bare([9.97, "+"])', 'worded([.07, "+"])',
                                  'duration([1.999, "+"])', 'duration([127.9, "~"])', 'big([1999999, "+"])',
                                  'cost({unit: "USD", min: 5.678, max: 5.678, s: "+"})', 'cost({unit: "credits", min: 321.9, max: 321.9, s: "~"})'),
                         ['≥ 25', 'at least 4.1', '1,234 known', '≥ 9.9', 'more than 0', '≥ 1 h 59 min', '127 h', '1.9M', '$5.67', '321 credits'])
        self.assertEqual(self.say('bare([25.5, ""])', 'worded([4.17, ""])', 'duration([1.999, ""])', 'big([1999999, ""])',
                                  'cost({unit: "USD", min: 5.678, max: 5.678, s: ""})', 'worded([.3, "+"])', 'percent(.9999)'),
                         ['26', '4.2', '2 h', '2.0M', '$5.68', 'at least 0.3', '>99%'])

    def test_a_small_amount_is_not_zero(self):
        small = [f'duration([.006, "{state}"])' for state in ('', '~', '+')]
        costs = [f'cost({{unit: "{unit}", min: .001, max: .001, s: "{state}"}})' for unit, state in (('USD', ''), ('USD', '+'), ('credits', '+'))]
        self.assertEqual(self.say(*small, *costs, 'short([null, "?"], " h")', 'short([2, ""], " h")'),
                         ['<1 min', '<1 min', '> 0 min', '<$0.01', '> $0', '> 0 credits', 'unknown', '2.0 h'])

    def test_the_comparison_says_what_it_rests_on(self):
        said = self.say(*(f'compared({{why: "{why}", percent: {percent}}}, 2, "D").trim()' for why, percent in
                          (('none', 0), ('unknown', 0), ('start', 0), ('', 12.4), ('', -3), ('', .2))))
        self.assertEqual(said, ['No activity was recorded in D.', 'There is no comparison with D, because one of the two totals is not known.',
                                'There is no comparison with D, because the history of a tool starts after they do.',
                                'That is 12% more than was recorded in D.', 'That is 3% less than was recorded in D.', 'That is the same as was recorded in D.'])

    def test_only_an_empty_period_has_no_activity(self):
        said = self.say(*(f'opening({h}, "7 days").join("").trim()' for h in ('[0, ""]', '[0, "~"]', '[null, "?"]', '[2, ""]')),
                        *(f'noRuns({runs})' for runs in ('[0, ""]', '[0, "~"]', '[null, "?"]')),
                        'cost({unit: null, s: "?"})', 'cost({unit: "", min: 0, max: 0, s: ""})')
        self.assertEqual(said, ['No activity in 7 days.', 'No known activity in 7 days.', 'Hours unknown for these 7 days.', '2.0 agent-hours in 7 days.',
                                'No runs in these dates.', 'No known runs in these dates.',
                                'No run in these dates has known hours, so none can be drawn.', 'No price', '0'])

    def test_the_words_of_recorded_hours(self):
        """Fault: a page of recorded hours speaks of blocks, or calls hours unknown that are known to be 0."""
        asked = ('meanwhile', 'opening([0, "~"], "7 days").join("")', 'compared({why: "none"}, 2, "D").trim()', 'noRuns([2, ""], 0)',
                 'noRuns([2, ""], 1)', 'noRuns([2, "~"], 0)', 'noRuns([0, ""], 0)')
        self.assertEqual(self.say(*asked, method='recorded'),
                         ['at the same time', 'No known active time in 7 days.', 'No active time was recorded in D.',
                          'No run in these dates has active time, so none can be drawn.', *['No run in these dates has known active time, so none can be drawn.'] * 2,
                          'No runs in these dates.'])
        self.assertEqual(self.say('meanwhile', 'noRuns([2, ""], 0)', 'noRuns([2, ""], 1)'),
                         ['within the same ten minutes', 'No run in these dates has activity, so none can be drawn.',
                          'No run in these dates has known hours, so none can be drawn.'])

    def test_a_moment_of_the_timeline_is_its_ten_minutes(self):
        """Fault: "0 agents working" while one works: in a block that --until cuts, or in an answer that ends before the middle."""
        cut, short = '[[0, 1], [600, 2], [786, 0]]', '[[0, 1], [90, 0], [700, 1], [790, 3], [800, 0]]'
        asked = [f'atWork({once}, {low}, {low + 600})' for once in (cut, short) for low in (0, 600, 1200)]
        self.assertEqual(self.say(*asked), ['1 agent working', '2 agents working', '0 agents working', '1 agent working', '3 agents working', '0 agents working'])
        self.assertEqual(self.say(*asked[3:], method='recorded'), ['up to 1 agent', 'up to 3 agents', '0 agents working'])
        self.assertEqual(self.say(*(f'during([[0, 90], [600, 786]], {low}, {low + 600})' for low in (0, 600, 1200))), [True, True, False])

    def test_why_agents_are_not_as_many_as_rows(self):
        self.assertEqual(self.say('agentsLabel()', 'agentsLabel([0, 0])', 'agentsLabel([1, 0])', 'agentsLabel([2, 3])'),
                         ['Agents', 'Agents', 'Agents, without 1 dated outside', 'Agents, without 2 dated outside, 3 never active'])


class CommandTests(PageCase):
    def run_cli(self, *argv):
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            code = main(['html', *map(str, argv)])
        return code, out.getvalue(), err.getvalue()

    def setUp(self):
        super().setUp()
        self.put([event('a', END - HOUR)])
        self.folder = Path(self.tmp.name)
        self.db, self.target = self.folder / 'audit.sqlite', self.folder / 'report.html'

    def test_the_last_line_is_the_file(self):
        code, out, err = self.run_cli('--db', self.db, '--output', self.target, '--until', '2026-12-22T00:00:00+00:00')
        self.assertEqual((code, err), (0, ''))
        self.assertEqual(out.splitlines()[-1], str(self.target.resolve()))
        self.assertTrue(self.target.read_text().startswith(MARK))
        self.assertEqual([p.name for p in self.folder.iterdir() if 'report' in p.name], ['report.html'])

    def test_its_own_report_is_replaced(self):
        write(self.target, MARK + 'old')
        self.assertEqual(self.run_cli('--db', self.db, '--output', self.target)[0], 0)
        self.assertNotIn('old', self.target.read_text()[:len(MARK) + 5])

    def test_anything_else_is_kept(self):
        """Fault: a mistyped --output destroys a file, the database included."""
        self.target.write_text('<!DOCTYPE html>\n<p>mine</p>')
        before = self.db.read_bytes()
        link, ours = self.folder / 'link.html', self.folder / 'ours.html'
        write(self.folder / 'earlier.html', MARK + 'old')
        os.symlink(self.target, link)
        os.symlink(self.folder / 'earlier.html', ours)
        for place in (self.target, self.db, self.folder, link, ours, self.folder / 'missing' / 'report.html'):
            with self.subTest(place=place.name):
                code, out, err = self.run_cli('--db', self.db, '--output', place)
                self.assertEqual((code, out), (2, ''))
                self.assertIn('--output', json.loads(err)['message'])
        self.assertEqual((self.target.read_text(), self.db.read_bytes()), ('<!DOCTYPE html>\n<p>mine</p>', before))

    def test_a_failed_write_leaves_the_old_file(self):
        write(self.target, MARK + 'old')
        with self.assertRaises(UnicodeEncodeError):
            write(self.target, MARK + '\ud800')
        self.assertEqual(self.target.read_text(), MARK + 'old')
        self.assertEqual([p.name for p in self.folder.iterdir() if '.part' in p.name], [])
        check_output(self.target)

    def test_writing_touches_only_its_own_files(self):
        """Fault: another program's .part file is deleted, or a file that appears while the report is written is replaced."""
        for name in ('report.html.part', '.report.html.part'):
            (self.folder / name).write_text('not ours')
        write(self.target, MARK + 'new')
        self.assertEqual({p.name for p in self.folder.iterdir() if p.read_bytes() == b'not ours'}, {'report.html.part', '.report.html.part'})
        self.target.unlink()

        def appears(*args, **kw):
            self.target.write_text('mine')
            return make(*args, **kw)

        make = tempfile.mkstemp
        with mock.patch('tempfile.mkstemp', appears), self.assertRaisesRegex(ValueError, 'not a visual report'):
            write(self.target, MARK + 'new')
        self.assertEqual(self.target.read_text(), 'mine')
        self.target.unlink()
        with mock.patch('os.replace', side_effect=OSError), self.assertRaises(OSError):
            write(self.target, MARK + 'new')
        self.assertEqual({p.name for p in self.folder.iterdir() if 'report' in p.name}, {'report.html.part', '.report.html.part'})

    @unittest.skipIf(os.name == 'nt', 'permissions of POSIX')
    def test_permissions(self):
        """Fault: a report that names repositories is readable by everyone, or loses the permissions it was given."""
        write(self.target, MARK + 'new')
        self.assertEqual(self.target.stat().st_mode & 0o777, 0o600)
        for mode in (0o600, 0o644):
            self.target.chmod(mode)
            write(self.target, MARK + 'newer')
            self.assertEqual(self.target.stat().st_mode & 0o777, mode)

    def test_an_end_before_the_calendar(self):
        code, out, err = self.run_cli('--db', self.db, '--output', self.target, '--until', '0001-01-05T00:00:00+00:00')
        self.assertEqual((code, out), (2, ''))
        self.assertIn('--until', json.loads(err)['message'])
        self.assertFalse(self.target.exists())

    def test_prices_and_acknowledgments_are_used(self):
        """Fault: an option is read and has no effect."""
        self.store.replace_source('test', 'test', '/fixture/history', 'a' * 64, [event('a', END - HOUR)],
                                  {'issues': [{'code': 'invalid_json', 'line': 3, 'when': [END - DAY, END - HOUR]}]})
        prices, accepted = self.folder / 'prices.json', self.folder / 'accepted.json'
        book = json.loads(price_book_in_force().read_text())
        book['models'] = {'opus': {**next(iter(book['models'].values())), 'tiers': [{'input': 1000, 'read': 1000, 'write_5m': 0, 'write_1h': 0, 'output': 0}]}}
        prices.write_text(json.dumps(book))
        accepted.write_text(json.dumps({'schema': SCHEMA, 'acknowledgments': [
            {'registration': 'test', 'path': '/fixture/history', 'sha256': 'a' * 64, 'code': 'invalid_json', 'line': 3, 'reason': 'synthetic'}]}))

        def shown(*options):
            self.assertEqual(self.run_cli('--db', self.db, '--output', self.target, *options)[2], '')
            view = json.loads(Parts(self.target.read_text()).texts['scriptdata'])['periods'][0]['views'][0]
            return view['status'], view['h'][1], view['costs'][0]['min']

        plain = shown()
        self.assertEqual(plain[:2], ('partial', '~'))
        self.assertEqual(shown('--prices', prices), ('partial', '~', 1))
        self.assertEqual(shown('--acknowledgments', accepted), ('ready', '', plain[2]))
        # A shipped book's name, as `report` takes it.
        self.assertEqual(self.run_cli('--db', self.db, '--output', self.target, '--prices', 'prices-20261022.json')[2], '')
        self.assertEqual(json.loads(Parts(self.target.read_text()).texts['scriptdata'])['prices']['as_of'], '2026-10-22')

    def test_the_synthetic_example(self):
        """The README's example, with its labels."""
        db, labels = self.folder / 'example.sqlite', ROOT / 'examples' / 'history' / 'labels.json'
        config = json.loads((ROOT / 'examples' / 'history' / 'sources.json').read_text())
        config['price_book'] = 'in-force'
        for source in config['sources']:
            source['roots'] = [str(ROOT / root) for root in source['roots']]
        (self.folder / 'sources.json').write_text(json.dumps(config))
        with redirect_stdout(io.StringIO()):
            self.assertEqual(main(['ingest', '--config', str(self.folder / 'sources.json'), '--db', str(db)]), 0)
        code, out, err = self.run_cli('--db', db, '--output', self.target, '--labels', labels, '--hide-names')
        self.assertEqual((code, err), (0, ''))
        text = self.target.read_text()
        self.assertNotIn('example-app', text)
        self.assertNotIn(str(ROOT), text)


if __name__ == '__main__':
    unittest.main()
