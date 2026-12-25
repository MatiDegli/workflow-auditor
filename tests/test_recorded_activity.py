"""`--activity recorded`: the hours from the times in the logs, what they leave out and what is still estimated."""
from contextlib import closing, redirect_stdout
from dataclasses import replace
from datetime import datetime
from zoneinfo import ZoneInfo
import io
import json
import unittest
from unittest import mock

from test_native_activity import CASES, TESTS, ZERO, Log, NativeCase, asked, steady
from test_schema_three import POINT
from test_windowed_load import WindowedCase
from workflow_auditor.cli import main, markdown
from workflow_auditor.model import Tokens
from workflow_auditor.present import text_compare, text_report, text_series
from workflow_auditor.query import RECORDED_FIGURES, Selection, compare_periods, reaches, report, run_ranking, series
from workflow_auditor.store import Store

FIGURES = ("agent_hours", "shell_wait_agent_hours", "unclear_agent_hours")
MIDNIGHT = 840  # The minute, from ZERO.


def burst():
    log = Log()
    for n in range(12):
        log.user(n * 10).say(n * 10 + 1 / 12)
    return log


MORE = {  # More cases worked by hand: the logs, then the minutes active, waiting in the shell and unclear.
    "an approval after 3 h, then 1 min of tool": ([asked("", 181)], (12, 0, 171)),
    "5 s of work every 10 min, for 2 h": ([burst()], (1, 0, 0)),
    "sleep 3, then tests of 8 min": ([asked("sleep 3; " + TESTS, 8)], (2, 8, 0)),
    "a tool of 1 h across midnight, cut after it": ([Log().user(834).say(835, ("Bash", 1)).result(895, 1).say(896)], (12, 0, 50)),
    "a sleep of 1 h across midnight": ([Log().user(819).say(820, ("Bash", 1, "sleep 3600")).result(880, 1).say(881)], (2, 60, 0)),
}


def native(key, start, end, at=None, agent="s1:main", **more):
    return replace(POINT, key=key, agent=agent, at=float(start if at is None else at), activity_start=float(start), activity_end=float(end),
                   activity_basis="native", **more)


def minutes(activity):
    return tuple(round(activity[name] * 60, 6) for name in FIGURES)


class TableTests(NativeCase):
    def figures(self, since=None, until=None):
        with closing(Store(self.db, readonly=True)) as store:
            return report(store, Selection(since, until, activity="recorded"))["summary"]["activity"]

    def test_each_case_whole_and_in_two_periods(self):
        """Fault: a wait, idle time or a tool's rest is active; overlaps of an agent add up; or a period loses the work of an answer dated in the other."""
        for name, (files, expected) in {**CASES, **MORE}.items():
            logs = [log if isinstance(log, list) else [log] for log in files]
            self.read({f"{'agent-' if log[0].agent else ''}{n}.jsonl": [row for one in log for row in one.rows] for n, log in enumerate(logs)})
            with self.subTest(name):
                whole = self.figures()
                self.assertEqual(minutes(whole), expected)
                self.assertEqual((whole["bucketed_events"], whole["bucketed_agent_hours"], whole["estimated"]), (0, 0, False))
                for cut in (.5, 5, 10.5, 21, 61, MIDNIGHT, MIDNIGHT + 5):
                    two = [minutes(self.figures(*dates)) for dates in ((None, ZERO + cut * 60), (ZERO + cut * 60, None))]
                    for a, b, total in zip(*two, expected):
                        self.assertAlmostEqual(a + b, total, 5, (name, cut))

    def test_three_agents(self):
        """Fault: three agents that work for one hour do not make three agent-hours in one hour of the clock."""
        self.read({f"agent-{x}.jsonl": steady(x, 0, 60).rows for x in "ABC"})
        found = self.figures()
        self.assertEqual([found[k] for k in ("agent_hours", "recorded_agent_hours", "project_active_hours", "parallelism", "agents_with_activity")], [3, 3, 1, 3, 3])
        self.assertEqual((found["method"], found["bucket_seconds"]), ("native_intervals_v1", 600))

    def test_a_database_whose_logs_are_gone(self):
        """Fault: old rows count nothing, or count without a word that they are estimated; or the database is changed."""
        self.read({"s.jsonl": asked(TESTS, 30).rows, "agent-A.jsonl": steady("A", 0, 30).rows})
        with closing(Store(self.db)) as store, store.db:
            for name in ("active_from", "active_to", "shell_to"):
                store.db.execute(f"ALTER TABLE observations DROP COLUMN {name}")
            store.db.execute("UPDATE observations SET more=NULL")
        before = self.db.read_bytes()
        with closing(Store(self.db, readonly=True)) as store:
            blocks, result = (report(store, Selection(activity=a)) for a in ("buckets", "recorded"))
        found = result["summary"]["activity"]
        self.assertEqual([found[name] for name in RECORDED_FIGURES], [0, blocks["summary"]["activity"]["agent_hours"], 17, 0, 0])
        self.assertEqual((found["agent_hours"], found["estimated"]), (found["bucketed_agent_hours"], True))
        self.assertIn("All of these agent-hours are estimated: 17 events without recorded times", " ".join(text_report(result).split()))
        self.assertEqual(self.db.read_bytes(), before)


class FigureTests(WindowedCase):
    def ask(self, *events, since=None, until=None, **more):
        self.last = self.store(claude=(events, {}))
        return report(self.last, Selection(since, until, activity="recorded", **more))

    def test_each_moment_is_in_one_figure(self):
        """Fault: a moment counts twice, as active and asleep or by its times and by a block; sleep is time of the project; or the size of the blocks is not the one asked for."""
        events = [native("a", 300, 900, shell_until=2000.0, unclear_until=2500.0), native("b", 1900, 2100), replace(POINT, key="c", at=700.0),
                  replace(POINT, key="d", at=2450.0), replace(POINT, key="e", agent="s1:other", at=2450.0)]
        found = self.ask(*events)["summary"]["activity"]
        self.assertEqual([round(found[k] * 3600, 6) for k in ("agent_hours", *RECORDED_FIGURES[:2], *RECORDED_FIGURES[3:])], [2300, 800, 1500, 700, 300])
        self.assertEqual((found["bucketed_events"], round(found["project_active_hours"] * 3600, 6), found["agents_with_activity"]), (3, 1700, 2))
        with closing(Store(":memory:")) as store:
            store.put_config({"sources": [{"name": "x", "kind": "claude"}]}, {"state": "complete"})
            store.replace_source("x", "x", "/x", "d" * 64, [replace(POINT, at=700.0)], {"kind": "claude"})
            result = report(store, Selection(activity="recorded", bucket_seconds=90))
        self.assertEqual(result["summary"]["activity"]["agent_hours"], 90 / 3600)
        self.assertIn("the 90-second block", " ".join(text_report(result).split()))

    def test_an_hour_of_an_answer_dated_outside(self):
        """Fault: such an answer gives nothing, or more than its hours: a token, an event, a run; or its group has no row, and the rows do not add up."""
        asleep = native("before", 500, 600, agent="s2:main", run="s2", repo="other", shell_until=1500.0)
        after = native("after", 1900, 2100, at=2050, agent="s3:main", run="s3", repo="other")
        result = self.ask(native("in", 1000, 1360), asleep, after, native("far", 100, 1000, agent="s4:main"), native("empty", 1500, 1500, at=2500, repo="none"),
                          since=1000, until=2000, group_by=("repo",))
        summary, groups = result["summary"], result["groups"]
        self.assertEqual((summary["events"], summary["runs"], summary["agents"], summary["tokens"]["input_total"], result["status"]), (1, 1, 1, 10, "ready_with_missing_metrics"))
        self.assertEqual(result["coverage"]["omitted"], {"outside_window": 4, "unknown_time": 0, "aggregate_crosses_boundary": 0, "filters": 0})
        self.assertEqual([(g["group"]["repo"], g["events"], round(g["activity"]["agent_hours"] * 3600), round(g["activity"]["shell_wait_agent_hours"] * 3600))
                          for g in groups], [("other", 0, 100, 500), ("r", 1, 360, 0)])
        self.assertTrue(result["group_activity_totals_are_additive"])
        self.assertIn("other", text_report(result))
        ranked = run_ranking(self.last, Selection(1000, 2000, activity="recorded"))
        self.assertEqual((ranked["runs"], ranked["runs_without_priced_events"], ranked["activity"]), (1, 1, summary["activity"]))
        filtered = report(self.last, Selection(1000, 2000, repos=("r",), activity="recorded"))["summary"]["activity"]
        self.assertEqual((filtered["agent_hours"], filtered["shell_wait_agent_hours"]), (.1, 0))

    def test_an_answer_dated_at_the_end_of_a_period(self):
        """Fault: a period takes an answer dated exactly at its end for its own, and loses the work done before that end."""
        result = series(self.store(claude=([native("a", 3000, 3600), native("b", 7000, 7300, at=7200)], {})), Selection(0, 10800, activity="recorded"), "1h", None)
        self.assertEqual([(p["summary"]["events"], round(p["summary"]["activity"]["agent_hours"] * 3600)) for p in result["periods"]], [(1, 600), (0, 200), (1, 100)])

    def test_an_agent_that_only_slept_and_a_total_without_times(self):
        """Fault: an agent that only slept or ran a slow tool counts as active, or a total counts as an event with a block."""
        asleep = [native("a", 100, 900, shell_until=1500.0), native("b", 100, 900, agent="s2:main", unclear_until=1500.0)]
        total = replace(POINT, key="sum", agent="s3:main", run="s3", time_kind="aggregate", at=1200.0, start=1100.0, end=1300.0)
        found = self.ask(*asleep, native("c", 1100, 1460, agent="s4:main"), total, since=1000, until=2000)["summary"]["activity"]
        self.assertEqual((found["agents_with_activity"], found["bucketed_events"], found["estimated"]), (1, 0, False))
        self.assertEqual([round(found[k] * 3600) for k in ("known_agent_hours", *RECORDED_FIGURES[3:])], [360, 500, 500])

    def test_a_long_sleep_does_not_slow_the_other_periods(self):
        """Fault: one sleep of days makes each later period look again at every answer since; or the sleep is lost in some."""
        events = [native(f"a{n}", n * 600, n * 600 + 60) for n in range(1000)]
        chosen, looked = Selection(0, 600000, activity="recorded"), []
        for more in ((), (native("long", 0, 60, agent="s1:other", shell_until=600000.0),)):
            store = self.store(claude=([*events, *more], {}))
            with mock.patch("workflow_auditor.query.reaches", side_effect=reaches) as calls:
                result = series(store, chosen, "1h", None)
            looked.append(calls.call_count)
        self.assertLess(looked[1], looked[0] + 200)  # Each of the 167 periods looks at the sleep.
        self.assertEqual({round(p["summary"]["activity"]["shell_wait_agent_hours"], 9) for p in result["periods"][1:-1]}, {1})

    def test_intervals_given_by_a_source(self):
        """Fault: `own` intervals are not recorded times, one across the edge is lost, or a total without any leaves the hours complete."""
        def own(key, low, high, **more):
            return replace(POINT, key=key, activity_start=low, activity_end=high, activity_basis="own", **more)
        total = dict(time_kind="aggregate", at=None)
        events = [own("in", 1000., 1360., at=1100.), own("edge", 900., 1080., at=950., agent="b"), own("crosses", 1900., 2200., start=1900., end=2200., agent="c", **total)]
        found = self.ask(*events, since=1000, until=2000)["summary"]["activity"]
        self.assertEqual([round(found[k] * 3600, 6) for k in ("agent_hours", "recorded_agent_hours")], [540, 540])
        for lacking in (replace(POINT, start=1200., end=1300., **total), replace(POINT, start=1900., end=2300., **total), replace(POINT, agent=None, at=1100.)):
            found = self.ask(*events, replace(lacking, key="none", run="s9"), since=1000, until=2000)["summary"]["activity"]
            self.assertEqual((found["agent_hours"], round(found["known_agent_hours"] * 3600, 6), len(found["agents_or_aggregates_missing_activity"])), (None, 540, 1))
        parent = own("p", 0., 9000., at=1100.)
        self.assertEqual(self.ask(replace(parent, activity_basis="parent_inclusive"))["summary"]["activity"]["bucketed_events"], 1)

    def test_a_withheld_run_gives_no_hour_from_outside(self):
        """Fault: a run seen as a total and in detail is withheld, but its answers dated outside still count; or the total is shown without it."""
        run = [native("in", 1100, 1200), replace(POINT, key="sum", time_kind="aggregate", at=None, start=1000., end=1500.), native("before", 900, 1300)]
        result = self.ask(*run, native("other", 1100, 1460, run="s2", agent="s2:main"), since=1000, until=2000, group_by=("run",))
        found = result["summary"]["activity"]
        self.assertEqual((result["status"], found["known_agent_hours"], found["agent_hours"], len(result["groups"])), ("partial", .1, None, 1))

    def test_a_session_with_zero_hours(self):
        """Fault: an answer with no length is taken for missing times or gets a block, or a rate divides by zero."""
        store = self.store(claude=([native("a", 1500, 1500)], {}))
        book = {"models": {"m": {"unit": "u", "tiers": [{"input": 1, "read": 1, "output": 1}]}}}
        chosen = Selection(1000, 2000, activity="recorded")
        result = report(store, chosen, book)
        summary, found = result["summary"], result["summary"]["activity"]
        self.assertEqual((result["status"], found["agent_hours"], found["parallelism"], found["agents_or_aggregates_missing_activity"]), ("ready", 0, None, []))
        self.assertEqual([summary["input_tokens_per_agent_hour"], summary["list_estimates"][0]["per_agent_hour_min"]], [None, None])
        self.assertIn("0.0 agent-hours", text_report(result))
        self.assertIn("Agent-hours: 0.000000", markdown(result))
        both = compare_periods(store, chosen, replace(chosen, since=1200), book)
        self.assertIsNone(both["changes"]["list_cost_per_agent_hour:u"]["change_percent_of_minima"])
        self.assertIn("Agent-hours", text_compare(both))

    def test_days_add_up_across_midnight_and_a_change_of_the_clock(self):
        """Fault: work, sleep or an unclear rest across midnight is lost, counted in both days or cut at UTC midnight; or a day has 24 hours when it has 25."""
        for zone, first, last in (("America/New_York", (2026, 10, 30), (2026, 11, 4)), ("Europe/Madrid", (2026, 3, 27), (2026, 3, 31)), ("UTC", (2026, 12, 1), (2026, 12, 5))):
            low, high = (datetime(*day, tzinfo=ZoneInfo(zone)).timestamp() for day in (first, last))
            events, step = [], 5 * 3600 + 700
            for n in range(int((high - low) // step) + 2):
                start = low - 2000 + n * step
                events += [native(f"a{n}", start, start + 2500, agent=f"s1:{n % 3}", shell_until=start + 2 * step), native(f"c{n}", start, start + 900, at=start + 7000),
                           native(f"b{n}", start + 50, start + 650, agent=f"s1:{n % 3}", unclear_until=start + 3 * step), replace(POINT, key=f"d{n}", at=start + 4000)]
            store = self.store(claude=(events, {}))
            chosen = Selection(low, high, activity="recorded", group_by=("agent",))
            whole = report(store, chosen)
            for every in ("day", "6h"):
                with self.subTest(zone=zone, every=every):
                    result = series(store, chosen, every, zone)
                    days = [p["summary"]["activity"] for p in result["periods"]]
                    for name in (*FIGURES, *RECORDED_FIGURES):
                        self.assertGreater(whole["summary"]["activity"][name], 0)
                        self.assertAlmostEqual(sum(day[name] for day in days), whole["summary"]["activity"][name], 9, name)
                    for group in whole["groups"]:
                        found = [g["activity"] for p in result["periods"] for g in p["groups"] if g["group"] == group["group"]]
                        self.assertAlmostEqual(sum(g["unclear_agent_hours"] for g in found), group["activity"]["unclear_agent_hours"], 9)
                    for period, day in zip(result["periods"], days):  # Each is the report of its dates.
                        dates = (datetime.fromisoformat(period[k]).timestamp() for k in ("start_utc", "end_utc"))
                        self.assertEqual(report(store, Selection(*dates, activity="recorded"))["summary"]["activity"], day)
                    self.assertEqual(result.crossing, set())  # Only totals are withheld at an edge.


class WordTests(WindowedCase):
    def setUp(self):
        super().setUp()
        self.events = [native("a", 1000, 1720, shell_until=5320.0), native("b", 6000, 6600, unclear_until=8400.0), replace(POINT, key="c", at=9100.0),
                       replace(POINT, key="cost", at=9100.0, tokens=Tokens(9, 0, 0, 9))]
        self.store(claude=(self.events, {})).close()

    def output(self, *args):
        with redirect_stdout(io.StringIO()) as out:
            self.assertEqual(main([*args, "--db", str(self.db)]), 0)
        return out.getvalue()

    def test_what_a_reader_is_told(self):
        """Fault: an output shows recorded hours without what they hold, what they leave out or what is estimated, or calls them exact."""
        dates = ("--since", "1970-01-01T00:00:00Z", "--until", "1970-01-01T04:00:00Z")
        two = ("--before-start", dates[1], "--before-end", dates[3], "--after-start", dates[1], "--after-end", dates[3])
        for command in (("report",), ("series", "--every", "1h", *dates), ("compare", *two), ("runs",)):
            for form in ("markdown",) if command == ("runs",) else ("markdown", "text"):
                with self.subTest(command=command[0], form=form):
                    text = " ".join(self.output(*command, "--activity", "recorded", "--format", form).split())
                    hour = (lambda n: f"{n:.6f}") if form == "markdown" else (lambda n: f"{n:.1f}")
                    for words in ("are not counted. A tool counts for 10 minutes at most", f"{hour(1 / 6)} of these agent-hours are estimated: 2 events without recorded times",
                                  f"Not in the agent-hours: {hour(1)} h waiting in the shell", f"; {hour(.5)} h unclear"):
                        self.assertEqual(text.count(words), 2 if command[0] == "compare" else 1, words)
                    self.assertNotRegex(text.lower(), r"\bexact(ly)? (hours|agent)|measured")
                    plain = self.output(*command, "--activity", "buckets", "--format", form)
                    self.assertNotRegex(plain, "recorded times|in the shell|unclear|earlier method|same kind")
        json_report = json.loads(self.output("report", "--activity", "recorded"))
        self.assertIn("A tool counts for 10 minutes at most", json_report["notes"][-1])

    def test_only_what_there_is(self):
        """Fault: a report tells of an estimate, a wait or an unclear rest that it does not have."""
        result = report(self.store(claude=(self.events[:1], {})), Selection(until=1500, activity="recorded"))
        self.assertNotIn("estimated:", text_report(result))
        self.assertNotIn("Not in the agent-hours", text_report(result))
        result = series(self.store(claude=(self.events[:1], {})), Selection(0, 7200, activity="recorded"), "1h", None)
        self.assertIn("1.0 h waiting in the shell", " ".join(text_series(result).split()))
        self.assertNotIn("unclear", text_series(result))

    def test_a_row_with_no_event(self):
        """Fault: a row shows hours or a wait with 0 events and no reason; or the reason is there without such a row, or for a total that crosses the edge."""
        worked, slept = native("w", 5400, 9600), native("s", 5000, 5100, agent="s2:main", repo="backup", shell_until=9000.0)
        inside, reason = native("in", 7300, 7400, repo="site"), "holds answers dated outside the dates of the row"
        crosses = replace(POINT, key="t", agent="s3:main", run="s3", time_kind="aggregate", at=None, start=7000.0, end=9000.0, activity_start=7000.0, activity_end=9000.0, activity_basis="own")
        chosen = Selection(7200, 10800, activity="recorded")
        for events, expected in (((worked, inside), True), ((slept, inside), True), ((inside,), False), ((inside, native("in 2", 7300, 7400, at=6000, repo="site")), False), ((inside, crosses), False), ((crosses,), False)):
            store = self.store(claude=(events, {}))
            whole = report(store, chosen)
            for form in (text_report, markdown):
                self.assertEqual(" ".join(form(whole).split()).count(reason), expected, (events, form))
            self.assertEqual(" ".join(text_compare(compare_periods(store, chosen, chosen)).split()).count(reason), 2 * expected)
            for keys in ((), ("repo",)):
                periods = series(store, replace(chosen, group_by=keys), "1h", None)
                for form in (text_series, markdown):
                    self.assertEqual(" ".join(form(periods).split()).count(reason), expected and bool(keys), (events, keys, form))
            self.assertNotIn(reason, text_report(report(store, replace(chosen, activity="buckets"))))
        alone = series(self.store(claude=((slept,), {})), replace(chosen, group_by=()), "1h", None)
        for form in (text_series, markdown):
            self.assertIn(reason, " ".join(form(alone).split()))

    def test_a_withheld_total_marks_every_figure(self):
        """Fault: the hours are only the known part, but the wait, the unclear rest or the estimate beside them read as whole; or whole figures read as a part."""
        nobody = replace(POINT, key="nobody", agent=None, at=1200.0)
        for more, known in (((), ""), ((nobody,), "known ")):
            store = self.store(claude=((*self.events, *more), {}))
            chosen = Selection(0, 14400, activity="recorded")
            for result, form, digits in ((report(store, chosen), text_report, 1), (report(store, chosen), markdown, 6), (series(store, chosen, "1h", None), text_series, 1)):
                text = " ".join(form(result).split())
                for words in (f"{1 / 6:.{digits}f} of these {known}agent-hours", f"{1:.{digits}f} {known}h waiting", f"{.5:.{digits}f} {known}h unclear"):
                    self.assertIn(words, text)

    def test_other_methods_and_every_command(self):
        """Fault: the default changes, another method gets the new figures, or a command refuses the option."""
        self.assertEqual(Selection().activity, "recorded")
        for method in ("buckets", "observed", "recorded"):
            text = self.output("report", "--activity", method)
            self.assertEqual([name in text for name in (*RECORDED_FIGURES, "native_intervals_v1")], [method == "recorded"] * 6)
        week = ("--since", "1970-01-01T00:00:00Z", "--until", "1970-01-01T03:00:00Z")
        two = ("--before-start", week[1], "--before-end", week[3], "--after-start", week[1], "--after-end", week[3])
        for command in (("report",), ("context",), ("categories",), ("runs",), ("series", "--every", "1h", *week), ("compare", *two)):
            default, chosen, blocks = (self.output(*command, "--format", "json", *more) for more in ((), ("--activity", "recorded"), ("--activity", "buckets")))
            self.assertEqual(default, chosen, command)
            self.assertEqual(default == blocks, command[0] in ("context", "categories"), command)  # These two show no hours.
        book = self.root / "book.json"
        book.write_text('{"models": {"m": {"unit": "u", "tiers": [{"input": 1, "read": 1, "output": 1}]}}}')
        for method, names in (("buckets", 0), ("recorded", 5)):
            top = json.loads(self.output("runs", "--activity", method, "--prices", str(book)))["rankings"][0]["top"][0]
            self.assertEqual(len(set(RECORDED_FIGURES) & set(top)), names)


if __name__ == "__main__":
    unittest.main()
