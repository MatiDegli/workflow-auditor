"""Recorded times by default, beside the hours of the method that was the default before, and the warning on periods of different kinds.
When the earlier figure goes, so do FigureTests and the lines about it in WordTests."""
from contextlib import closing, redirect_stdout
from dataclasses import replace
from types import SimpleNamespace
from unittest import mock
import hashlib
import io
import json
import unittest

import random_history
from test_recorded_activity import native
from test_schema_three import POINT
from test_windowed_load import WindowedCase
import workflow_auditor as tree
import workflow_auditor.visual  # noqa: F401  (random_history asks for it)
from workflow_auditor import quota, query
from workflow_auditor.cli import main, markdown
from workflow_auditor.present import text_compare, text_report, text_series
from workflow_auditor.query import EARLIER, MIXED_TIMES, Selection, compare_periods, report, run_ranking, series
from workflow_auditor.store import Store
from workflow_auditor.visual import figures

DAY, END = 86400, 100 * 86400
GIVEN = "By the earlier method (10-minute blocks): "


def by(method):
    """The package, with one method for every question of random_history."""
    return SimpleNamespace(**{**vars(tree), "query": SimpleNamespace(**{**vars(query), "Selection": lambda *a: Selection(*a[:9], method)})})


def pairs(value, blocks, path=()):
    """Each object of the earlier method in a result: where it is, itself, and the agent-hours at the same place of the result with blocks."""
    if isinstance(value, dict):
        for key, inside in value.items():
            if key == EARLIER:
                yield path, inside, blocks.get("activity")
            elif key in blocks:
                yield from pairs(inside, blocks[key], (*path, key))
    elif isinstance(value, list):
        for a, b in zip(value, blocks):
            yield from pairs(a, b, path)


def words(text):
    return " ".join(text.split())


class FigureTests(WindowedCase):
    def test_random_histories(self):
        """Fault: the earlier figure is not that of `--activity buckets`: it counts an answer dated outside the dates, forgets a total that
        crosses them, ignores a withheld one or the filters; or a group has it, or a place that should have it does not."""
        places = {"report": [("summary",)], "labels": [("summary",)], "one label": [("summary",)], "acknowledgments": [("summary",)],
                  "compare": [("before", "summary"), ("after", "summary")]}
        met = {"whole": 0, "withheld": 0, "less than recorded": 0, "crossing": 0}
        for seed in range(60):
            with closing(Store(":memory:")) as store:
                random_history.build(store, tree, seed)
                for (name, dates, ask), (_, _, blocks) in zip(*(random_history.questions(by(method), seed, 2) for method in ("recorded", "buckets"))):
                    got, was = (random_history.answer(f, store) for f in (ask, blocks))
                    if name.startswith("html") or not got.startswith("{"):
                        self.assertEqual(got, was)  # An error, or the page, which names its own method.
                        continue
                    got, was = json.loads(got), json.loads(was)
                    found = list(pairs(got, was))
                    self.assertEqual([p for p, *_ in found], places.get(name) or ([()] if name == "runs" and "activity" in got else
                                     [("periods", "summary")] * len(got.get("periods", ()))), (seed, name))
                    self.assertEqual(json.dumps(got).count(EARLIER), len(found), (seed, name))
                    for path, earlier, activity in found:
                        if name == "runs":  # With blocks its hours are not shown, so they are those of a report.
                            continue
                        for key in ("agent_hours", "known_agent_hours", "method", "bucket_seconds"):
                            self.assertEqual(earlier[key], activity[key], (seed, name, path, dates))
                        met["whole" if earlier["agent_hours"] else "withheld"] += 1
                        met["less than recorded"] += earlier["known_agent_hours"] < (got["summary"]["activity"]["known_agent_hours"] if name == "report" else 0)
                        met["crossing"] += name == "report" and bool(got["coverage"]["omitted"]["aggregate_crosses_boundary"])
        self.assertTrue(all(met.values()), met)

    def test_dates_that_cut_an_answer_or_a_total(self):
        """Fault: an answer dated just after the dates, in the block that they cut, adds that block; or a total that crosses them is forgotten."""
        inside, after = native("in", 1500, 1510), native("after", 1900, 2010, at=2010, agent="s2:main", run="s2")
        crosses = replace(POINT, key="t", agent=None, run="s3", time_kind="aggregate", at=None, start=1500.0, end=3000.0)
        for events, whole in (((inside, after), True), ((inside, after, crosses), False)):
            store = self.store(claude=(events, {}))
            recorded, blocks = (report(store, Selection(1000, 2000, activity=method))["summary"] for method in ("recorded", "buckets"))
            self.assertAlmostEqual(recorded["activity"]["known_agent_hours"], (10 + 100) / 3600)
            self.assertAlmostEqual(blocks["activity"]["known_agent_hours"], 1 / 6)
            self.assertEqual([recorded[EARLIER][key] for key in ("agent_hours", "known_agent_hours")],
                             [blocks["activity"][key] for key in ("agent_hours", "known_agent_hours")])
            self.assertEqual(recorded[EARLIER]["agent_hours"] is not None, whole)

    def test_runs(self):
        """Fault: `runs` gives the earlier hours of one run, or none."""
        store = self.store(claude=([native("a", 1000, 1010), native("b", 5000, 5010, agent="s2:main", run="s2")], {}))
        found = run_ranking(store, Selection())
        self.assertEqual(found[EARLIER], {"method": "occupied_request_buckets_v1", "bucket_seconds": 600, "agent_hours": 1 / 3, "known_agent_hours": 1 / 3})
        self.assertNotIn(EARLIER, run_ranking(store, Selection(activity="buckets")))

    def test_what_a_reader_is_told(self):
        """Fault: a text lacks the earlier hours, gives them for each period of a series, calls a part the whole, or names blocks of another length."""
        nobody = replace(POINT, key="nobody", agent=None, at=1200.0)
        for more, known in (((), ""), ((nobody,), "known ")):
            store = self.store(claude=((native("a", 1000, 1010), native("b", 5000, 5010), *more), {}))
            chosen = Selection(0, 7200)
            for result, form, times in ((report(store, chosen), text_report, 1), (series(store, chosen, "1h", None), text_series, 1),
                                        (compare_periods(store, chosen, chosen), text_compare, 2), (report(store, chosen), markdown, 1),
                                        (series(store, chosen, "1h", None), markdown, 1), (compare_periods(store, chosen, chosen), markdown, 2),
                                        (run_ranking(store, chosen), markdown, 1)):
                hours = "0.333333" if form is markdown else "0.3"
                self.assertEqual(words(form(result)).count(f"{GIVEN}{hours} {known}agent-hours. The work did not change, the method did."), times, form)
        self.assertIn("(15-minute blocks): 0.5 known agent-hours", words(text_report(report(store, replace(chosen, bucket_seconds=900)))))


class WarningTests(WindowedCase):
    def periods(self, *, timed, blocks, before=(3600, 0)):
        """Two weeks that end at END, each with this many seconds of recorded times and of blocks."""
        events = []
        for start, (seconds, estimated) in ((END - 14 * DAY, before), (END - 7 * DAY, (timed, blocks))):
            events += [native(f"t{start}", start + 1000, start + 1000 + seconds)] if seconds else []
            events += [replace(POINT, key=f"b{start}-{n}", at=float(start + 60000 + n * 600)) for n in range(estimated // 600)]
        return self.store(claude=(events, {}))

    def warned(self, store, method="recorded"):
        """Whether compare, series and the page of the week each warn, in their data and in their words."""
        weeks = [Selection(END - n * DAY, END - (n - 7) * DAY, activity=method) for n in (14, 7)]
        two = compare_periods(store, *weeks)
        line = series(store, replace(weeks[0], until=END), "week", None)
        page = figures(store, until=END, now=END, method=method)["periods"][0]["views"][0]
        self.assertEqual(page["change"]["why"], "")
        answers = [two.get("activity_warning"), line.get("activity_warning")]
        for result, forms in ((two, (text_compare, markdown)), (line, (text_series, markdown))):
            answers += [MIXED_TIMES if MIXED_TIMES in words(form(result)) else None for form in forms]
        answers += [next((action for _, action in page["notes"] if action == MIXED_TIMES), None)]
        self.assertEqual(len(set(answers)), 1, answers)
        return answers[0] is not None

    def test_the_limit(self):
        """Fault: the warning is there at 5%, is missing above it or for the period before, or comes where all is estimated."""
        for expected, case in ((False, dict(timed=11400, blocks=600)), (True, dict(timed=11399, blocks=600)), (False, dict(timed=3600, blocks=0)),
                               (True, dict(timed=3600, blocks=0, before=(3600, 600))), (True, dict(timed=0, blocks=1200)),
                               (False, dict(timed=0, blocks=1200, before=(0, 600)))):
            with self.subTest(**case):
                self.assertEqual(self.warned(self.periods(**case)), expected)

    def test_an_answer_that_took_no_time(self):
        """Fault: one recorded answer of 0 seconds makes two weeks of only estimated hours differ."""
        store = self.periods(timed=0, blocks=1200, before=(0, 1200))
        self.assertFalse(self.warned(store))
        moment = END - 7 * DAY + 1000.0
        more = [replace(POINT, key=f"b{n}", at=END - n * DAY + 60000.0) for n in (14, 7)] + [native("none", moment, moment)]
        store = self.store(claude=(more, {}))
        self.assertEqual(report(store, Selection())["summary"]["activity"]["recorded_events"], 1)
        self.assertFalse(self.warned(store))

    def test_a_period_alone(self):
        """Fault: a series of one period, partly estimated, says that "these periods" differ."""
        store = self.periods(timed=3600, blocks=1200)
        for days, warned in ((1, None), (2, MIXED_TIMES)):
            found = series(store, Selection(END - 7 * DAY, END - (7 - days) * DAY), "day", None)
            self.assertEqual([len(found["periods"]), found["activity_warning"]], [days, warned])

    def test_not_with_blocks(self):
        """Fault: the advice, once followed, comes again; or a comparison by blocks has a new field."""
        store = self.periods(timed=0, blocks=1200)
        self.assertFalse(self.warned(store, "buckets"))
        self.assertNotIn("activity_warning", series(store, Selection(0, DAY, activity="buckets"), "day", None))


class DefaultTests(WindowedCase):
    def output(self, *args):
        with redirect_stdout(io.StringIO()) as out:
            self.assertEqual(main([*args, "--db", str(self.db)]), 0)
        return out.getvalue()

    def test_a_database_without_times(self):
        """Fault: the default needs times that a database of an earlier version lacks, changes its hours, writes to it, or compares two equal figures."""
        self.store(claude=([replace(POINT, key=str(at), at=float(at)) for at in (100, 4000, 4500)], {})).close()
        before = hashlib.sha256(self.db.read_bytes()).digest()
        self.db.chmod(0o400)
        dates = ("--since", "1970-01-01T00:00:00Z", "--until", "1970-01-01T02:00:00Z")
        two = ("--before-start", dates[1], "--before-end", dates[3], "--after-start", dates[1], "--after-end", dates[3])
        for command in (("report",), ("series", "--every", "1h", *dates), ("compare", *two), ("runs",), ("context",), ("categories",)):
            for form in ("json", "markdown"):
                text = self.output(*command, "--format", form)
                self.assertNotIn(GIVEN, text, command)
                self.assertNotIn(MIXED_TIMES, text, command)
        with closing(Store(self.db, readonly=True)) as store:
            recorded, blocks = (report(store, Selection(activity=method))["summary"] for method in ("recorded", "buckets"))
            self.assertEqual([recorded["activity"]["agent_hours"], recorded[EARLIER]["agent_hours"]], [blocks["activity"]["agent_hours"]] * 2)
            self.assertNotIn(GIVEN, json.dumps(figures(store, until=DAY, now=DAY)))
        self.assertEqual(hashlib.sha256(self.db.read_bytes()).digest(), before)

    def test_the_page(self):
        """Fault: the page, asked for without a method, still counts blocks."""
        store = self.store(claude=([native("a", 1000, 1010)], {}))
        page, recorded, blocks = (figures(store, until=DAY, now=DAY, **method) for method in ({}, {"method": "recorded"}, {"method": "buckets"}))
        self.assertEqual(page, recorded)
        self.assertNotEqual(page, blocks)

    def test_quota_does_not_pay(self):
        """Fault: the shares of a limit count recorded hours, which they do not show, or change with them."""
        store = self.store(claude=([native("a", 1000, 1010), replace(POINT, key="b", at=1500.0)], {}))
        with mock.patch.object(query, "recorded_activity", side_effect=AssertionError):
            self.assertIsNotNone(quota.used_by(store, "anthropic", 0, 2000))
            self.assertEqual(query.reporter(store, 0, 2000, ("repo",))("anthropic", 0, 2000)[0]["summary"]["events"], 2)


if __name__ == "__main__":
    unittest.main()
