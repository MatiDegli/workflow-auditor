from contextlib import redirect_stderr, redirect_stdout
from dataclasses import replace
from io import StringIO
from unittest import mock
import json
import unittest

from workflow_auditor import cli, present as p
from workflow_auditor.labels import Label, Labels, Rule
from workflow_auditor.query import compare_periods, series
from test_crossing_activity import START, point
from test_present import ANSI, BOOK, Stream
import test_present as shared
import test_acknowledgment_report as fixtures


class SeriesCompareTests(unittest.TestCase):
    setUp, put, parsed = shared.PresentTests.setUp, shared.PresentTests.put, shared.PresentTests.parsed

    def output(self, command, *extra, tty=False, encoding="utf-8", env=None, result=None):
        out, err = Stream(), StringIO(); out.encoding = encoding
        args = ["--every", "1h", *fixtures.WINDOW] if command == "series" else [
            "--before-start", "2026-10-20T10:00:00Z", "--before-end", "2026-10-20T11:00:00Z",
            "--after-start", "2026-10-20T11:00:00Z", "--after-end", "2026-10-20T12:00:00Z"]
        function = "series" if command == "series" else "compare_periods"
        with redirect_stdout(out), redirect_stderr(err), mock.patch.object(out, "isatty", return_value=tty), \
             mock.patch.dict(cli.os.environ, {"COLUMNS": "80", "TERM": "xterm", "NO_COLOR": "", **(env or {})}), \
             mock.patch.object(cli, function, **({"return_value": result} if result is not None else {"wraps": getattr(cli, function)})):
            code = cli.main([command, "--db", str(self.root/"audit.sqlite"), "--activity", "observed", *args, *extra])
        self.assertEqual((code, err.getvalue()), (0, ""))
        return out.getvalue()

    def trend(self, **kw):
        return series(self.store, replace(self.selection, group_by=(), **kw), "1h", "UTC")

    def comparison(self):
        return compare_periods(self.store, self.selection, replace(self.selection, since=START+3600, until=START+7200))

    def test_auto(self):
        """Fault: series/compare auto ignores terminal/output or changes explicit JSON bytes."""
        for command, title in (("series", "Workflow audit by"), ("compare", "Period comparison")):
            expected = self.output(command, "--format", "json", tty=True)
            self.assertEqual(self.output(command), expected)
            self.assertEqual(self.output(command, "--format", "auto"), expected)
            self.assertIn(title, self.output(command, tty=True))
            target = self.root/"out"
            self.assertEqual(self.output(command, "--output", str(target), tty=True), "")
            self.assertEqual(target.read_text(), expected)

    def test_color(self):
        """Fault: series/compare color ignores NO_COLOR, dumb, pipe or output, or alters text."""
        for command in ("series", "compare"):
            plain = self.output(command, "--format", "text")
            colored = self.output(command, "--format", "text", tty=True)
            self.assertIn("\x1b[", colored); self.assertEqual(ANSI.sub("", colored), plain)
            self.assertNotIn("\x1b", plain)
            for env in ({"NO_COLOR": "1"}, {"TERM": "dumb"}):
                self.assertEqual(self.output(command, "--format", "text", tty=True, env=env), plain)
            target = self.root/"out"
            self.output(command, "--format", "text", "--output", str(target), tty=True, encoding="ascii")
            self.assertEqual(target.read_text(encoding="utf-8"), plain)

    def test_ascii(self):
        """Fault: non-UTF-8 series/compare receive Unicode or conversion happens after layout."""
        self.put([point(repo="long-synthetic-café…repository")], issues=())
        for command in ("series", "compare"):
            text = self.output(command, "--format", "text", "--group-by", "repo", encoding="cp1252")
            self.assertTrue(text.isascii()); self.assertIn("->", text)
        grid = p.table(["Period", "Name…", "N"], [["Tue Oct 20", "a…", "1"], ["", "plain", "1"]], [False, False, True], 80, unicode=False)
        self.assertEqual(grid[1].index("1"), grid[2].index("1")); self.assertIn("Name...", grid[0])

    def test_order_markers(self):
        """Fault: series sorts by spend, marks unmatched acks, always clips, or invents totals."""
        self.put([point(), point("later", at=START+3700, tokens=replace(point().tokens, input_total=900))])
        self.parsed([self.entry, {**self.entry, "sha256": "0"*64}])
        args = ["--format", "text", "--until", "2026-10-20T12:30:00Z", "--acknowledgments", str(self.ack)]
        text = self.output("series", *args)
        rows = [x for x in text.splitlines() if x.startswith("Tue Oct")]
        self.assertEqual([x.split()[3] for x in rows], ["10:00", "11:00", "12:00*"])
        self.assertTrue(all("ready (ack)" in x for x in rows)); self.assertNotIn("Total", text)
        self.assertIn("For totals over the range: report with the same --since and --until.", text)
        self.parsed([{**self.entry, "sha256": "0"*64}])
        text = self.output("series", "--format", "text", "--acknowledgments", str(self.ack))
        self.assertNotIn("(ack)", text); self.assertNotIn("*", text); self.assertIn("partial", text)
        self.assertNotIn("Released totals", text)

    def test_grouped(self):
        """Fault: grouped series repeats periods, loses groups, short names, daily dates or empty periods."""
        self.put([point("a", repo="/synthetic/one/app"), point("b", repo="/synthetic/two/app")], issues=())
        text = self.output("series", "--format", "text", "--group-by", "repo", "--until", "2026-10-20T12:00:00Z", env={"COLUMNS": "200"})
        self.assertEqual(text.count("Tue Oct 20 10:00"), 1)
        self.assertIn("one/app", text); self.assertIn("two/app", text); self.assertNotIn("/synthetic", text)
        self.assertIn("Tue Oct 20 11:00", text)
        daily = self.output("series", "--format", "text", "--every", "day")
        self.assertRegex(daily, r"Tue Oct 20\*\s+ready")
        self.put([point(model="unknown")], issues=())
        self.assertIn("missing metrics", self.output("series", "--format", "text"))

    def test_withheld_change(self):
        """Fault: compare releases withheld values/changes, miscomputes percentages, divides by zero or shares footer state."""
        self.put([point(), point("b", at=START+3700, activity_start=START+3600, activity_end=START+7200,
                                 tokens=replace(point().tokens, input_total=200, output_total=0))], issues=())
        text = self.output("compare", "--format", "text")
        self.assertRegex(text, r"Input\s+100\s+200\s+100\.0")
        self.assertRegex(text, r"Output\s+20\s+0\s+-100\.0")
        r = self.comparison(); r["before"]["summary"]["tokens"]["output_total"] = 0
        text = self.output("compare", "--format", "text", result=r)
        self.assertRegex(text, r"Output\s+0\s+0\s+—")
        self.store.set_import_state("in_progress")
        text = self.output("compare", "--format", "text")
        for metric in ("Agent-hours", "Input", "Output", "List USD", "USD/agent-h"):
            self.assertRegex(text, metric + r"\s+—\s+—\s+—")
        self.assertIn("Activity-normalized consumption; outcome efficiency requires", text)
        self.assertEqual(text.count("Notes       Group activity totals additive:"), 2)

    def test_units(self):
        """Fault: series/compare combine units, reorder USD or give a multi-unit summary rate."""
        book = json.loads(json.dumps(BOOK)); book["models"]["credits"] = {**book["models"]["test"], "unit": "OpenAI_credits_list_estimate"}
        self.store.put_config({"sources": [{"name": "test"}], "prices": book})
        self.put([point("a"), point("b", model="credits", tokens=replace(point().tokens, input_total=200))], issues=())
        for command in ("series", "compare"):
            text = self.output(command, "--format", "text")
            self.assertIn("List USD", text); self.assertIn("List credits", text)
            self.assertLess(text.index("List USD"), text.index("List credits"))
            self.assertIn("1.00+", text); self.assertIn("2.00+", text); self.assertNotIn("3.00", text)
            main_table = text.split("Prices", 1)[0].split("Activity-normalized", 1)[0]
            self.assertNotIn("/agent-h", main_table)

    def test_safety(self):
        """Fault: series/compare echo controls, bidi characters or acknowledgment reasons."""
        unsafe = "bad\x00\t\n\r\x1b\x7f\x80\x9f\u200e\u202e\u2066"
        self.put([point(repo="/synthetic/"+unsafe, model=unsafe)], issues=())
        labels = Labels("synthetic", (Label(unsafe, (Rule(START, START+3600),)),))
        r = series(self.store, replace(self.selection, labels=labels, group_by=("repo", "model", "label")), "1h", "UTC", acknowledgments=self.parsed([{**self.entry, "path": "/synthetic/"+unsafe, "registration": unsafe}]))
        c = self.comparison(); c["after"] = c["before"]
        c["before"]["groups"][0]["group"]["label"] = unsafe
        c["before"]["coverage"]["acknowledgments"] = r["coverage"]["acknowledgments"]
        for command, result in (("series", r), ("compare", c)):
            text = self.output(command, "--format", "text", result=result, env={"COLUMNS": "2000"})
            self.assertGreaterEqual(text.count(p.clean(unsafe)), 5)
            self.assertIsNone(p.CONTROL.search(text.replace("\n", "")))
            self.assertNotIn(fixtures.MARKER, text); self.assertNotIn("reason", text)

    def test_series_parity(self):
        """Fault: series loses crossing warnings, retention counts, or acknowledgment disclosure."""
        self.put(); r = series(self.store, replace(self.selection, group_by=()), "1h", "UTC", acknowledgments=self.parsed([self.entry, {**self.entry, "sha256": "0"*64}, {**self.entry, "code": "json_record_not_object"}]))
        cov = r["coverage"]; cov["omitted"]["aggregate_crosses_boundary"] = 1
        cov.update(rotated_sources=dict(files=11, primary_files=12, observations=13, attribution_mismatches=14, adapter_version_mismatches=15, unverified_receipts=16),
                   retained_history_excluded=[dict(observations=17)]*18, inactive_registrations=[dict(captured_files=19, observations=20)]*21)
        text = self.output("series", "--format", "text", result=r, env={"COLUMNS": "2000"})
        for fact in ("11 files (12 primary); 13 stored observations", "14 retained attribution mismatches", "15 retained adapter-version mismatches", "16 retained unverified receipts", "18 captured files; 306 stored observations", "21; 399 captured files; 420 stored observations", "matched 1; lapsed 1; unmatched 1", "matched; invalid_json; 2; test; fixture.jsonl", "never prorated", "Released totals use unchanged recorded amounts."):
            self.assertIn(fact, text)
        self.assertNotIn(fixtures.MARKER, text)

    def test_compare_parity(self):
        """Fault: compare drops side coverage, group rates or known amounts when totals are withheld."""
        self.put(); r = self.comparison(); side = r["before"]; cov = side["coverage"]
        side["summary"].update(unpriced_events=11, zero_usage_events=12)
        cov.update(unavailable_primary_sources=13, conflicts=[{}]*14, copied_responses_reattributed=15, speed_geo_mismatches=[{}]*16,
                   labels=dict(unlabeled_events=17, overlapping_events=18), omitted=dict(outside_window=19, unknown_time=20, aggregate_crosses_boundary=21, filters=22))
        text = self.output("compare", "--format", "text", result=r, env={"COLUMNS": "2000"})
        for fact in ("11 unpriced events", "12 zero-usage events", "13 unavailable primary sources", "14 conflicts", "15 copied responses", "16 copies disagreeing", "17 unlabeled events", "18 matched more than one label", "19 events outside", "20 with unknown time", "21 crossing aggregates", "22 filtered out", "repo=repo", "USD/agent-h", "known agent-hours", "never prorated"):
            self.assertIn(fact, text)
        r["after"]["summary"]["tokens"]["input_total"] = 200
        text = self.output("compare", "--format", "text", result=r)
        self.assertRegex(text, r"Input\s+—\s+200\s+—")
