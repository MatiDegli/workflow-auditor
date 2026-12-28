from contextlib import redirect_stderr, redirect_stdout
from copy import deepcopy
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

    def comparison(self, **kw):
        selection = replace(self.selection, **kw)
        return compare_periods(self.store, selection, replace(selection, since=START+3600, until=START+7200))

    def test_auto(self):
        """Fault: series/compare auto ignores terminal/output or changes explicit JSON bytes."""
        for command, title in (("series", "Tokens and hours by"), ("compare", "Period comparison")):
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
        """Fault: compare releases withheld rates/changes, hides known subtotals, miscomputes percentages, divides by zero or shares footer state."""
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
        self.assertRegex(text, r"Agent-hours\s+1.0\s+1.0\s+—")
        self.assertRegex(text, r"Input\s+100\s+200\s+—")
        self.assertRegex(text, r"List USD\s+1.00\+\s+2.00\+\s+—")
        self.assertRegex(text, r"USD/agent-h\s+—\s+—\s+—")
        r = self.comparison(); r["after"] = deepcopy(r["before"])
        r["before"]["summary"]["list_estimates"][0].update(per_agent_hour_min="99", per_agent_hour_max="99")
        r["after"]["status"] = "ready"
        r["after"]["summary"]["activity"]["agent_hours"] = 1
        r["after"]["summary"]["list_estimates"][0].update(per_agent_hour_min="1", per_agent_hour_max="1")
        for side in (r["before"], r["after"]):
            side["coverage"]["labels"] = dict(unlabeled_events=1, overlapping_events=0)
        for partial_before in (True, False):
            text = self.output("compare", "--format", "text", result=r)
            main = text.split("Activity-normalized", 1)[0]
            self.assertTrue(all(x.split()[-1] == "—" for x in main.splitlines() if x.startswith(("Events ", "Agent-hours ", "Input ", "Output ", "List ", "USD/agent-h "))))
            self.assertRegex(main, r"USD/agent-h\s+—\s+1.00\s+—" if partial_before else r"USD/agent-h\s+1.00\s+—\s+—")
            self.assertIn("Activity-normalized consumption; outcome efficiency requires", text)
            self.assertEqual(text.count("Notes       Labels:"), 2)
            r["before"], r["after"] = r["after"], r["before"]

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
        for fact in ("11 unpriced events", "12 zero-usage events", "13 unavailable primary sources", "14 conflicts", "15 copied responses", "16 copies disagreeing", "17 unlabeled events", "18 matched more than one label", "19 events outside", "20 with unknown time", "21 crossing aggregates", "22 filtered out", "Repository", "repo", "USD/agent-h", "known agent-hours", "never prorated"):
            self.assertIn(fact, text)
        r["after"]["summary"]["known_token_subtotals"]["input_total"] = 200
        text = self.output("compare", "--format", "text", result=r)
        self.assertRegex(text, r"Input\s+100\s+200\s+—")

    def test_partial_series_subtotals(self):
        """Fault: partial series hides known tokens or uses withheld complete agent-hours."""
        self.put(); r = self.trend()
        r["periods"][0]["summary"]["known_token_subtotals"].update(input_total=321, output_total=45)
        r["periods"][0]["summary"]["activity"]["known_agent_hours"] = 2.5
        text = self.output("series", "--format", "text", result=r)
        self.assertRegex(text, r"partial\s+1\s+2.5\s+321\s+45\s+1.00\+")

    def test_ack_legend(self):
        """Fault: the period acknowledgment legend is missing or appears without a marked period."""
        self.put(); r = series(self.store, replace(self.selection, group_by=()), "1h", "UTC", acknowledgments=self.parsed())
        legend = "(ack) Source issues acknowledged in the period; unknown usage may be missing."
        self.assertIn(legend, p.text_series(r))
        r["periods"][0]["acknowledgments"]["source_issue_counts"]["acknowledged"] = 0
        self.assertNotIn(legend, p.text_series(r))

    def test_first_price_legend(self):
        """Fault: series skips the first price column when deciding whether to print the plus legend."""
        r = self.trend(); row = r["periods"][0]["summary"]; q = row["list_estimates"][0]
        row["list_estimates"] += [{**q, "unit": "OpenAI_credits_list_estimate"}]
        q["complete_for_selection"] = False
        text = p.text_series(r)
        self.assertIn("1.00+", text); self.assertIn("+ At least:", text)
        q["complete_for_selection"] = True
        self.assertNotIn("+ At least:", p.text_series(r))

    def test_partial_ack_sentence(self):
        """Fault: an acknowledgment claims released totals when every period remains partial."""
        self.put(); self.store.set_import_state("in_progress")
        r = series(self.store, replace(self.selection, group_by=()), "1h", "UTC", acknowledgments=self.parsed())
        self.assertTrue(all(x["status"] == "partial" for x in r["periods"]))
        text = p.text_series(r, 200)
        self.assertIn("Source issues acknowledged: 1; unknown usage may be missing.", text)
        self.assertNotIn("Released totals use unchanged recorded amounts.", text)

    def test_zone(self):
        """Fault: series replaces the requested zone with UTC."""
        r = series(self.store, replace(self.selection, group_by=()), "1h", "America/New_York")
        self.assertIn("Zone        America/New_York", self.output("series", "--format", "text", result=r))

    def test_compare_plus_legend(self):
        """Fault: compare ignores a plus in either side's summary or prints the legend unconditionally."""
        r = self.comparison(); r["after"] = deepcopy(r["before"])
        for marked in ("before", "after", None):
            for name in ("before", "after"):
                r[name]["summary"]["list_estimates"][0]["complete_for_selection"] = name != marked
            main = p.text_compare(r).split("\nBefore\n", 1)[0]
            self.assertEqual("+ At least:" in main, marked is not None)

    def test_compare_zero_usage(self):
        """Fault: a zero-usage compare side's List cell is withheld instead of showing zero."""
        self.put([point(tokens=replace(point().tokens, input_total=0, cache_read=0, output_total=0)),
                  point("later", at=START+3700, activity_start=START+3600, activity_end=START+7200)], issues=())
        r = self.comparison()
        self.assertRegex(p.text_compare(r), r"List USD\s+0\s+1.00\s+—")
        r["after"] = deepcopy(r["before"])
        self.assertRegex(p.text_compare(r), r"List estimate\s+0\s+0\s+—")

    def test_compare_status(self):
        """Fault: either compare side uses a raw status instead of explaining partial subtotals."""
        r = self.comparison()
        for name in ("before", "after"):
            r[name]["status"] = "partial"
            text = p.text_compare(r).split("\nMetric", 1)[0]
            header = text.split("Before      ", 1)[1].split("After       ")
            self.assertIn("Status      partial: complete totals withheld, known subtotals shown", header[name == "after"])
            r[name]["status"] = "ready"

    def test_compare_group_tables(self):
        """Fault: compare loses sorted group tables, summary Totals or the nonadditive legend, or keeps prose rows."""
        events = [point("small", provider="small"), point("large", provider="large", tokens=replace(point().tokens, input_total=300)), point("unknown", provider="unpriced", model="unknown")]
        self.put(events + [replace(e, key=e.key+"-later", at=START+3700, activity_start=START+3600, activity_end=START+7200) for e in events], issues=())
        r = self.comparison(group_by=("provider",))
        for side in (r["before"], r["after"]):
            side["groups"] = sorted(side["groups"], key=lambda g: g["group"]["provider"], reverse=True)
        text = self.output("compare", "--format", "text", result=r, env={"COLUMNS": "200"})
        for section in (text.split("\nBefore\n")[1].split("\nAfter\n")[0], text.split("\nAfter\n")[1]):
            self.assertIn("Provider", section); self.assertIn("USD/agent-h", section)
            self.assertEqual([x.split()[0] for x in section.splitlines() if x.startswith(("large ", "small ", "unpriced "))], ["large", "small", "unpriced"])
            self.assertRegex(section, r"Total\s+3\s+1.0\*")
            self.assertIn("* Agents work across groups, so the total is not the column's sum.", section)
            self.assertIn("unpriced", section)
            self.assertTrue(next(x for x in section.splitlines() if x.startswith("large ")).endswith("3.00"))
        self.assertFalse(any(x.startswith(("Group ", "Rate ")) for x in text.splitlines()))
        self.assertNotIn("Group activity totals additive", text)

    def test_series_footer_layout(self):
        """Fault: series merges footer blocks, mislabels acknowledgment Notes, or omits issue counts/none."""
        self.put(); r = series(self.store, replace(self.selection, group_by=()), "1h", "UTC", acknowledgments=self.parsed())
        cov = r["coverage"]; cov["omitted"]["aggregate_crosses_boundary"] = 1
        cov.update(conflicts=[{}]*2, unavailable_primary_sources=3, speed_geo_mismatches=[{}]*4,
                   rotated_sources=dict(attribution_mismatches=5, adapter_version_mismatches=6, unverified_receipts=7))
        text = p.text_series(r, 2000)
        self.assertIn("\n\nPrices", text); self.assertIn("\n\nFor totals over the range:", text)
        self.assertIn("For totals over the range: report with the same --since and --until.\nExact values and provenance: --format json", text)
        self.assertNotIn("\n\n\n", text)
        self.assertIn("Notes       Source issues acknowledged: 1; unknown usage may be missing.", text)
        self.assertIn("\n            Crossing aggregates are withheld", text)
        self.assertEqual(sum(x.startswith("Notes") for x in text.splitlines()), 1)
        self.assertIn("Issues      3 unavailable primary sources; 1 source issue (1 acknowledged); 2 conflicts; 4 copies disagreeing on speed or geo (unpriced); 5 retained attribution mismatches; 6 retained adapter-version mismatches; 7 retained unverified receipts", text)
        clean = p.text_series(self.trend(), 2000)
        self.assertIn("\n\nPrices", clean); self.assertIn("Issues      1 source issue", clean)
        self.put(issues=()); clean = p.text_series(self.trend(), 2000)
        self.assertIn("\n\nPrices", clean); self.assertIn("Issues      none", clean)
        self.assertNotIn("\n\n\n", clean)

    def test_change_inexact_cells(self):
        """Fault: ready or missing-metrics compare computes Change from +, ranges, unknown, unpriced or tiny cells on either side."""
        for status in ("ready", "ready_with_missing_metrics"):
            for side in ("before", "after"):
                for kind in ("plus", "range", "unknown", "unpriced", "tiny", "rate-range"):
                    with self.subTest(status=status, side=side, kind=kind):
                        r = self.comparison(); r["after"] = deepcopy(r["before"])
                        r[side]["status"] = status
                        row = r[side]["summary"]; q = row["list_estimates"][0]
                        if kind == "plus": q["complete_for_selection"] = False
                        if kind == "range": q.update(known_min="1", known_max="3")
                        if kind == "tiny": q.update(known_min=".001", known_max=".001")
                        if kind == "rate-range": q.update(per_agent_hour_min="1", per_agent_hour_max="3")
                        if kind in ("unknown", "unpriced"):
                            row.update(list_estimates=[], unpriced_events=int(kind == "unpriced"))
                        label = "USD/agent-h" if kind == "rate-range" else "List USD"
                        main = p.text_compare(r).split("\nBefore\n", 1)[0]
                        self.assertEqual(next(x for x in main.splitlines() if x.startswith(label+" ")).split()[-1], "—")

    def test_change_exact_values(self):
        """Fault: Change uses rounded List, rate, hours or compact token cells."""
        r = self.comparison(); r["after"] = deepcopy(r["before"])
        for side, input_total, hours, amount, rate in (("before", 1049, .149, ".014", "1.049"),
                                                      ("after", 1050, .150, ".015", "1.050")):
            row = r[side]["summary"]
            row["list_estimates"][0].update(known_min=amount, known_max=amount,
                                            per_agent_hour_min=rate, per_agent_hour_max=rate)
            row["activity"]["agent_hours"] = hours
            row["tokens"]["input_total"] = input_total
        text = p.text_compare(r)
        for label, expected in (("Input", "1.0K 1.1K 0.1"), ("Agent-hours", "0.1 0.2 0.7"),
                                ("List USD", "0.01 0.02 7.1"), ("USD/agent-h", "1.05 1.05 0.1")):
            with self.subTest(label=label):
                row = next(line for line in text.splitlines() if line.startswith(label + " "))
                self.assertEqual(row[len(label):].split(), expected.split())
        r["before"]["summary"]["tokens"]["input_total"] = 1240000
        r["after"]["summary"]["tokens"]["input_total"] = 1160000
        self.assertRegex(p.text_compare(r), r"(?m)^Input\s+1\.2M\s+1\.2M\s+-6\.5$")

    def test_change_collapsed_range(self):
        """Fault: Change treats a List or rate range rounded to one cell value as exact."""
        for side in ("before", "after"):
            for label, field in (("List USD", "known"), ("USD/agent-h", "per_agent_hour")):
                with self.subTest(side=side, label=label):
                    r = self.comparison(); r["after"] = deepcopy(r["before"])
                    for name in ("before", "after"):
                        q = r[name]["summary"]["list_estimates"][0]
                        q[field + "_min"] = "1.001"
                        q[field + "_max"] = "1.004" if name == side else "1.001"
                    self.assertRegex(p.text_compare(r), rf"(?m)^{label}\s+1\.00\s+1\.00\s+—$")

    def test_change_negative_zero(self):
        """Fault: a tiny decrease in events displays negative zero."""
        r = self.comparison(); r["after"] = deepcopy(r["before"])
        r["before"]["summary"]["events"] = 100001
        r["after"]["summary"]["events"] = 100000
        self.assertRegex(p.text_compare(r), r"(?m)^Events\s+100,001\s+100,000\s+0\.0$")

    def test_change_zero_usage(self):
        """Fault: a zero baseline gives a percentage or zero usage after a priced period gives no percentage."""
        self.put([point(), point("later", at=START+3700,
                                 tokens=replace(point().tokens, input_total=0, cache_read=0, output_total=0))], issues=())
        r = self.comparison()
        self.assertRegex(p.text_compare(r), r"(?m)^List USD\s+1\.00\s+0\s+-100\.0$")
        r["before"], r["after"] = r["after"], r["before"]
        self.assertRegex(p.text_compare(r), r"(?m)^List USD\s+0\s+1\.00\s+—$")

    def test_multi_unit_change(self):
        """Fault: a ready two-unit pair computes List Change from lower bounds."""
        book = deepcopy(BOOK); book["models"]["credits"] = {**book["models"]["test"], "unit": "OpenAI_credits_list_estimate"}
        self.store.put_config({"sources": [{"name": "test"}], "prices": book})
        events = [point(), point("credits", model="credits")]
        self.put(events + [replace(e, key=e.key+"-later", at=START+3700) for e in events], issues=())
        r = self.comparison()
        self.assertEqual([r[k]["status"] for k in ("before", "after")], ["ready", "ready"])
        for unit in ("USD", "credits"):
            self.assertRegex(p.text_compare(r), "List " + unit + r"\s+1.00\+\s+1.00\+\s+—")

    def test_unit_legend(self):
        """Fault: series or compare calls other-unit usage unpriced, or changes the one-unit legend."""
        for command, r, render in (("series", self.trend(), p.text_series), ("compare", self.comparison(), p.text_compare)):
            row = r["periods"][0]["summary"] if command == "series" else r["before"]["summary"]
            q = row["list_estimates"][0]; q["complete_for_selection"] = False
            self.assertIn("+ At least: part of this row's usage is unpriced or unknown.", render(r, 200).split("\nBefore\n", 1)[0])
            row["list_estimates"].append({**q, "unit": "OpenAI_credits_list_estimate"})
            self.assertIn("+ At least: part of this row's usage is unpriced, unknown or priced in another unit.", render(r, 200).split("\nBefore\n", 1)[0])

    def test_empty_period(self):
        """Fault: an empty series period shows unknown prices or invents group values."""
        for grouped in (False, True):
            selection = replace(self.selection, until=START+7200, group_by=("repo", "provider") if grouped else ())
            r = series(self.store, selection, "1h", "UTC")
            for units in (1, 2):
                if units == 2:
                    q = r["periods"][0]["summary"]["list_estimates"][0]
                    r["periods"][0]["summary"]["list_estimates"].append({**q, "unit": "OpenAI_credits_list_estimate"})
                row = next(x for x in p.text_series(r, 200).splitlines() if x.startswith("Tue Oct 20 11:00"))
                self.assertEqual(row.split(), ["Tue", "Oct", "20", "11:00", "ready", "0", "0.0", "0", "0"] + ["0"]*units)

    def test_repeated_hour(self):
        """Fault: repeated New York hours have indistinguishable labels or ordinary hours gain offsets."""
        from datetime import datetime
        for day, repeat in ((1, True), (2, False)):
            start = datetime.fromisoformat(f"2026-11-{day:02}T04:00:00+00:00").timestamp()
            r = series(self.store, replace(self.selection, since=start, until=start+4*3600, group_by=()), "1h", "America/New_York")
            text = p.text_series(r, 80)
            if repeat:
                for offset in ("-04:00", "-05:00"):
                    self.assertIn("Sun Nov 01 01:00 " + offset, text)
            else:
                self.assertNotIn("-04:00", text); self.assertNotIn("-05:00", text)

    def test_none_group(self):
        """Fault: None group values vanish or leak Python None in series or compare tables."""
        self.put([point(agent=None)], issues=())
        r = series(self.store, replace(self.selection, group_by=("agent",)), "1h", "UTC")
        self.assertRegex(p.text_series(r), r"missing metrics\s+—\s+1\s+")
        text = p.text_compare(self.comparison(group_by=("agent",)))
        self.assertTrue(any(x.startswith("— ") for x in text.splitlines())); self.assertNotIn("None", text)

    def test_no_grouping(self):
        """Fault: report or compare fails without a grouping, or shows the one group beside the equal total."""
        r = self.comparison(group_by=())
        for text, totals in ((p.text_compare(r), 2), (p.text_report(r["before"]), 1)):
            rows = text.splitlines()
            heads = [i for i, row in enumerate(rows) if row.startswith("Group ")]
            self.assertEqual(len(heads), totals)
            for i in heads:
                self.assertRegex(rows[i+1], "^─+$"); self.assertRegex(rows[i+2], r"^Total\s+\d")

    def test_partial_note(self):
        """Fault: series omits the partial-period note or prints it without a partial period."""
        r = self.trend(); note = "Partial periods show known subtotals."
        self.assertNotIn(note, p.text_series(r))
        r["periods"][0]["status"] = "partial"
        self.assertIn(note, p.text_series(r))

    def test_period_crossing_note(self):
        """Fault: series ignores crossing aggregates contained in the range but crossing a period."""
        r = self.trend()
        self.assertEqual(r["coverage"]["omitted"]["aggregate_crosses_boundary"], 0)
        self.assertNotIn("never prorated", p.text_series(r))
        r["periods"][0]["omitted"]["aggregate_crosses_boundary"] = 1
        self.assertEqual(r["coverage"]["omitted"]["aggregate_crosses_boundary"], 0)
        self.assertIn("never prorated", p.text_series(r, 200))
