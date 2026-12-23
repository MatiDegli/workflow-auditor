"""The selection decides which source issues withhold totals. All fixtures are synthetic."""
from contextlib import redirect_stderr, redirect_stdout
from dataclasses import replace
from io import StringIO
import hashlib
import json
import unittest

from workflow_auditor.acknowledgments import SCHEMA, parse_acknowledgments
from workflow_auditor.cli import main
from workflow_auditor.model import issue_touches
from workflow_auditor.query import (Selection, category_breakdown, context_sizes, report, run_ranking, series)
from test_crossing_activity import START, point
from test_issue_dating import (M, T, Logs, context, counter, empty, item, meta, response, tool_result, window)
import test_acknowledgment_report as base

END = START + 3600
WINDOW = Selection(since=START, until=END, activity="observed")
BEFORE = [None, START - 1]  # Wholly before the selection.
AFTER = [END, None]  # Wholly after it.


def bad(line, when=None):
    return {"code": "invalid_json", "line": line, **({} if when is None else {"when": when})}


class Bounds(unittest.TestCase):
    def test_each_bound(self):
        """since is inclusive and until exclusive, as for events; high and low are inclusive."""
        for when, expected in (
                (None, True), ([None, None], True),
                ([0, 99], False), ([0, 100], True), ([0, 101], True),
                ([199, 300], True), ([200, 300], False), ([201, 300], False),
                ([None, 99], False), ([None, 100], True), ([199, None], True), ([200, None], False),
                ([0, 300], True), ([150, 160], True)):
            with self.subTest(when=when):
                issue = {} if when is None else {"when": when}
                self.assertEqual(issue_touches(issue, 100, 200, False), expected)

    def test_open_selection_sides(self):
        self.assertTrue(issue_touches({"when": [0, 1]}, None, 200, False))
        self.assertFalse(issue_touches({"when": [200, 201]}, None, 200, False))
        self.assertTrue(issue_touches({"when": [900, 901]}, 100, None, False))
        self.assertFalse(issue_touches({"when": [0, 99]}, 100, None, False))
        self.assertTrue(issue_touches({"when": [0, 1]}, None, None, False))

    def test_descendants_excuse_nothing(self):
        self.assertTrue(issue_touches({"when": [0, 1]}, 100, 200, True))


class Reports(base.AcknowledgmentReportTests.__base__):
    setUp = base.AcknowledgmentReportTests.setUp
    put = base.AcknowledgmentReportTests.put
    parsed = base.AcknowledgmentReportTests.parsed

    def entries(self, *lines):
        return [{**self.entry, "line": line} for line in lines]

    def output(self, command="report", *extra):
        out, err = StringIO(), StringIO()
        args = [command, "--db", str(self.root/"audit.sqlite"), "--since", "2026-10-20T10:00:00Z",
                "--until", "2026-10-20T11:00:00Z", "--activity", "observed", *extra]
        with redirect_stdout(out), redirect_stderr(err):
            code = main(args)
        self.assertEqual((code, err.getvalue()), (0, ""))
        return out.getvalue()

    def test_report_uses_the_dates(self):
        for when, ready in ((BEFORE, True), (AFTER, True), ([None, START], False), ([END - 1, None], False),
                            (None, False)):
            with self.subTest(when=when):
                self.put(issues=[bad(2, when)])
                result = report(self.store, WINDOW)
                self.assertEqual(result["status"], "ready" if ready else "partial")
                self.assertEqual(result["summary"]["tokens"]["input_total"], 100 if ready else None)
                self.assertEqual(result["coverage"]["source_issues"],
                                 [{"source": str(self.root/"fixture.jsonl"), **bad(2, when)}])
                self.assertEqual(result["coverage"].get("source_issues_outside_selection"), 1 if ready else None)

    def test_filters_excuse_nothing_and_descendants_keep_everything(self):
        self.put([point()], issues=[bad(2)])
        for selection in (replace(WINDOW, repos=("other",)), replace(WINDOW, models=("other",)),
                          replace(WINDOW, providers=("other",)), replace(WINDOW, roles=("other",)),
                          replace(WINDOW, agents=("other",))):
            with self.subTest(selection=selection):
                self.assertEqual(report(self.store, selection)["status"], "partial")
        self.put([point()], issues=[bad(2, BEFORE)])
        self.assertEqual(report(self.store, replace(WINDOW, agents=("root",)))["status"], "ready")
        result = report(self.store, replace(WINDOW, agents=("root",), descendants=True))
        self.assertEqual(result["status"], "partial")
        self.assertNotIn("source_issues_outside_selection", result["coverage"])

    def test_other_blockers_stay_global(self):
        self.put(issues=[bad(2, BEFORE)])
        self.store.set_import_state("in_progress")
        self.assertEqual(report(self.store, WINDOW)["status"], "partial")

    def test_runs_context_and_categories_follow(self):
        self.put(issues=[bad(2, BEFORE)])
        self.assertEqual(run_ranking(self.store, WINDOW)["status"], "ready")
        self.assertEqual(context_sizes(self.store, WINDOW)["status"], "ready")
        self.assertEqual(category_breakdown(self.store, WINDOW)["status"], "ready")

    def test_acknowledgment_counts(self):
        self.put(issues=[bad(2, BEFORE), bad(3, [START, START]), bad(4, [START, START]), bad(5, AFTER)])
        result = report(self.store, WINDOW, acknowledgments=self.parsed(self.entries(2, 3)))
        ack = result["coverage"]["acknowledgments"]
        self.assertEqual(ack["source_issue_counts"], dict(total=4, acknowledged=1, effective_blockers=1))
        self.assertEqual(result["coverage"]["source_issues_outside_selection"], 2)
        self.assertEqual(ack["entries"], dict(matched=2, lapsed=0, unmatched=0))
        self.assertTrue(ack["unknown_usage_accepted"])
        self.assertEqual([d["disposition"] for d in ack["dispositions"]], ["matched", "matched"])
        result = report(self.store, WINDOW, acknowledgments=self.parsed(self.entries(2)))
        ack = result["coverage"]["acknowledgments"]
        self.assertEqual(ack["source_issue_counts"], dict(total=4, acknowledged=0, effective_blockers=2))
        self.assertFalse(ack["unknown_usage_accepted"])
        self.assertEqual(ack["entries"]["matched"], 1)

    def test_text_and_markdown_with_the_acknowledged_issue_outside(self):
        self.put(issues=[bad(2, BEFORE)])
        self.parsed(self.entries(2))
        extra = ["--acknowledgments", str(self.ack)]
        text = self.output("report", "--format", "text", *extra)
        self.assertIn("1 source issue (1 outside the dates)", text)
        for claim in ("Source issues acknowledged", "Released totals", "(ack)", "may be missing"):
            self.assertNotIn(claim, text)
        self.assertIn("matched 1", text)
        page = self.output("report", "--format", "markdown", *extra)
        self.assertIn("source issues: 1 (1 outside the dates);", page)
        self.assertIn("No acknowledged source issue is inside the dates.", page)
        self.assertNotIn("Source issues acknowledged:", page)
        self.assertNotIn("Released totals", page)
        for kind in ("text", "markdown"):
            out = self.output("series", "--every", "1h", "--format", kind, *extra)
            self.assertNotIn("(ack)", out)
            self.assertNotIn("(source issues acknowledged)", out)
            self.assertNotIn("Source issues acknowledged", out)
            self.assertNotIn("Released totals", out)
        self.assertIn("1 source issue (1 outside the dates)", self.output("series", "--every", "1h", "--format", "text"))

    def test_text_counts_both(self):
        self.put(issues=[bad(2, BEFORE), bad(3)])
        self.parsed(self.entries(3))
        text = self.output("report", "--format", "text", "--acknowledgments", str(self.ack))
        self.assertIn("2 source issues (1 acknowledged, 1 outside the dates)", text)
        self.assertIn("Source issues acknowledged: 1;", text)
        self.assertIn("Released totals", text)

    def test_copies_are_not_claimed_for_a_fork_outside(self):
        fork = {"code": "fork_parent_missing", "line": 9, "when": BEFORE}
        self.put(issues=[fork, bad(2)])
        entries = [{**self.entry, "code": "fork_parent_missing", "line": 9}, *self.entries(2)]
        self.parsed(entries)
        for kind in ("text", "markdown"):
            out = self.output("report", "--format", kind, "--acknowledgments", str(self.ack))
            self.assertIn("Source issues acknowledged: 1;", out)
            self.assertNotIn("counted more than once", out)

    def test_series_judges_each_period(self):
        self.put([point(), point("b", at=END+100, activity_start=END, activity_end=END+3600)],
                 issues=[bad(2, [START, START + 1])])
        selection = replace(WINDOW, until=END+3600)
        first, second = series(self.store, selection, "1h", "UTC")["periods"]
        self.assertEqual((first["status"], second["status"]), ("partial", "ready"))
        self.assertNotIn("source_issues_outside_selection", first)
        self.assertEqual(second["source_issues_outside_selection"], 1)
        result = series(self.store, selection, "1h", "UTC", acknowledgments=self.parsed(self.entries(2)))
        self.assertNotIn("source_issues_outside_selection", result["coverage"])
        self.assertEqual([p["acknowledgments"]["source_issue_counts"]["acknowledged"] for p in result["periods"]], [1, 0])
        out = self.output("series", "--every", "1h", "--until", "2026-10-20T12:00:00Z", "--format", "text",
                          "--acknowledgments", str(self.ack))
        rows = [line for line in out.splitlines() if line.startswith("Tue Oct 20")]
        self.assertIn("ready (ack)", rows[0])
        self.assertNotIn("(ack)", rows[1])
        page = self.output("series", "--every", "1h", "--until", "2026-10-20T12:00:00Z", "--format", "markdown",
                           "--acknowledgments", str(self.ack))
        self.assertEqual(page.count("(source issues acknowledged)"), 1)

    def test_no_release_claimed_when_only_untouched_periods_are_ready(self):
        self.put([point(), point("b", at=END+100, activity_start=END, activity_end=END+3600)],
                 issues=[bad(2, [START, START + 1]), bad(3, [START, START + 1])])
        self.parsed(self.entries(2))
        for kind in ("text", "markdown"):
            out = self.output("series", "--every", "1h", "--until", "2026-10-20T12:00:00Z", "--format", kind,
                              "--acknowledgments", str(self.ack))
            self.assertIn("Source issues acknowledged", out)
            self.assertNotIn("Released totals", out)


class WrongFigures(Logs):
    """Where a lost record makes figures wrong, the report over those dates is partial (plan, section 6).
    Where a date outside every window exists, a report there is released: the dates decide."""

    def check(self, kind, files, low, high, outside=10 ** 7, **filters):
        for name, rows in files.items():
            self.write(name, rows)
        store = self.store(kind)
        inside = report(store, Selection(since=T + low, until=T + high, **filters))
        self.assertEqual(inside["status"], "partial")
        self.assertIsNone(inside["summary"]["tokens"]["input_total"])
        if outside is None:  # No window has an end: no date is outside.
            self.assertIn([None, None], [i.get("when") for i in inside["coverage"]["source_issues"]])
            return
        outside = report(store, Selection(since=T + outside, until=T + outside + 1, **filters))
        self.assertNotEqual(outside["status"], "partial")
        self.assertEqual(outside["coverage"]["source_issues_outside_selection"],
                         len(outside["coverage"]["source_issues"]))

    def test_usage_before_a_missing_base(self):
        self.check("codex", {"a.jsonl": [meta(), context(1000), counter(5000, 500, last=100),
                                         counter(9000, 600, last=100)]}, 0, 2000)

    def test_usage_before_a_missing_parent(self):
        self.check("codex", {"c.jsonl": [meta("c", "gone"), context(1000), counter(5000, 100), counter(9000, 200)]},
                   2000, 6000)

    def test_a_counter_lost_in_a_forks_parent(self):
        self.check("codex", {"p.jsonl": [meta("p"), context(1), counter(2000, 100), "{bad", counter(4000, 300)],
                             "c.jsonl": [meta("c", "p"), context(100000), counter(100001, 200), counter(100002, 400)]},
                   100000, 100010, outside=-10000)  # The window has no end.

    def test_the_only_new_response_of_a_resumed_session(self):
        lost = response("m3", 9000, "d")
        lost["message"]["usage"]["output_tokens"] = -1
        self.check("claude", {"c.jsonl": [response("m1", 1000), response("m2", 2000)],
                              "d.jsonl": [response("m1", 1000, "d"), response("m2", 2000, "d"), lost]}, 8900, 9100)

    def test_the_last_block_after_a_tool_result(self):
        self.check("claude", {"c.jsonl": [response("m1", 1000), response("m2", 2000, output=3), tool_result(2100),
                                          "{bad"]}, 2150, 2200)

    def test_a_late_counter(self):
        late = counter(2000, 300, 200)
        late["payload"]["info"]["total_token_usage"]["input_tokens"] = -1
        self.check("codex", {"a.jsonl": [meta(), context(1000), counter(9000, 100, 100), late,
                                         counter(12000, 500, 200)]}, 8999, 12001)

    def test_a_lost_turn_context_under_a_filter(self):
        self.check("codex", {"a.jsonl": [meta(), context(1), counter(1000, 100), "{bad", counter(9000, 300)]},
                   8900, 9100, models=("gpt-other",))

    def test_a_lost_session_meta_under_a_filter(self):
        self.check("codex", {"a.jsonl": ["{bad", context(1000), counter(9000, 100)]},
                   8900, 9100, outside=None, repos=("other",))

    def test_info_null_after_output(self):
        self.check("codex", {"a.jsonl": [meta(), context(1000), counter(2000, 100), item(9000), empty(9001)]},
                   8900, 9100)


if __name__ == "__main__":
    unittest.main()
