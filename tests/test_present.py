from contextlib import redirect_stderr, redirect_stdout
from dataclasses import replace
from decimal import Decimal
from io import StringIO
from unittest import mock
import json
import re
import unittest

from workflow_auditor import cli, present as p
from workflow_auditor.query import report
import test_acknowledgment_report as fixtures
from test_crossing_activity import point

ANSI = re.compile(r"\x1b\[[0-9;]*m")
BOOK = {"as_of": "2026-10-22", "models": {"test": {"unit": "USD_list", "tiers": [{"input": 10000, "read": 10000, "output": 0}]}}}


class Stream(StringIO):
    encoding = "utf-8"


class PresentTests(unittest.TestCase):
    put, parsed = fixtures.AcknowledgmentReportTests.put, fixtures.AcknowledgmentReportTests.parsed

    def setUp(self):
        fixtures.AcknowledgmentReportTests.setUp(self)
        self.store.put_config({"sources": [{"name": "test"}], "prices": BOOK})
        self.put(issues=())

    def view(self, **kw):
        return report(self.store, replace(self.selection, **kw))

    def output(self, *extra, tty=False, encoding="utf-8", env=None, result=None):
        out, err = Stream(), StringIO(); out.encoding = encoding
        with redirect_stdout(out), redirect_stderr(err), mock.patch.object(out, "isatty", return_value=tty), \
             mock.patch.dict(cli.os.environ, {"COLUMNS": "100", "TERM": "xterm", "NO_COLOR": "", **(env or {})}), \
             mock.patch.object(cli, "report", **({"return_value": result} if result is not None else {"wraps": cli.report})):
            code = cli.main(["report", "--db", str(self.root/"audit.sqlite"), "--activity", "observed", *extra])
        self.assertEqual((code, err.getvalue()), (0, ""))
        return out.getvalue()

    def test_auto(self):
        """Fault: auto ignores isatty/output or explicit JSON changes historical bytes."""
        expected = json.dumps(report(self.store, replace(self.selection, since=None, until=None)), indent=2, ensure_ascii=False, allow_nan=False)+"\n"
        self.assertEqual(self.output(), expected)
        self.assertEqual(self.output("--format", "json", tty=True), expected)
        self.assertIn("Tokens and hours", self.output(tty=True))
        target = self.root/"out"
        self.assertEqual(self.output("--output", str(target), tty=True), "")
        self.assertEqual(target.read_text(), expected)

    def test_color(self):
        """Fault: color ignores NO_COLOR, TERM, pipe or file, or changes visible text."""
        plain = self.output("--format", "text")
        colored = self.output("--format", "text", tty=True)
        self.assertIn("\x1b[", colored); self.assertEqual(ANSI.sub("", colored), plain)
        args = (["Name", "N"], [["a", "12+"], ["b", "12"]], [False, True], 40)
        self.assertEqual([ANSI.sub("", x) for x in p.table(*args, color=True)], p.table(*args))
        for env in ({"NO_COLOR": "1"}, {"TERM": "dumb"}):
            self.assertEqual(self.output("--format", "text", tty=True, env=env), plain)
        target = self.root/"out"
        self.output("--format", "text", "--output", str(target), tty=True, encoding="ascii")
        self.assertEqual(target.read_text(encoding="utf-8"), plain)
        self.put([point("a", repo="one"), point("b", repo="two")], issues=())
        self.assertEqual(ANSI.sub("", self.output("--format", "text", tty=True)), self.output("--format", "text"))

    def test_characters(self):
        """Fault: non-UTF-8 streams receive Unicode glyphs or names they cannot encode."""
        self.put([point(repo="café")], issues=())
        text = self.output("--format", "text", encoding="cp1252")
        self.assertTrue(text.isascii()); self.assertIn("caf?", text)
        self.assertEqual(p.ascii_text("─…→—–█▏"), "-...->--##")

    def test_safety(self):
        """Fault: repository, model, agent, label or acknowledgment bypasses sanitizing."""
        unsafe = "bad" + "".join(map(chr, [0, 9, 10, 13, 27, 127, 128, 159, 0x200e, 0x200f, 0x061c, 0x2028, 0x2029, *range(0x202a, 0x202f), *range(0x2066, 0x206a)]))
        self.put([point(repo="/synthetic/"+unsafe, model=unsafe, agent=unsafe)], issues=())
        r = self.view(group_by=("repo", "model", "agent")); r["groups"][0]["group"]["label"] = unsafe
        r["coverage"]["acknowledgments"] = report(self.store, self.selection, acknowledgments=self.parsed([{**self.entry, "path": "/synthetic/"+unsafe, "registration": unsafe}]))["coverage"]["acknowledgments"]
        text = self.output("--format", "text", result=r, env={"COLUMNS": "2000"})
        self.assertEqual(text.count(p.clean(unsafe)), 7)
        self.assertNotIn(fixtures.MARKER, text)
        self.assertIsNone(p.CONTROL.search(text.replace("\n", "")))
        self.assertEqual(p.clean(unsafe), "bad" + "?"*(len(unsafe)-3))

    def test_names(self):
        """Fault: colliding basenames merge visually or configured aliases are shortened."""
        self.put([point("a", repo="/synthetic/one/app"), point("b", repo="/synthetic/two/app"), point("c", repo="team/alias")], issues=())
        text = self.output("--format", "text", "--group-by", "repo")
        for name in ("one/app", "two/app", "team/alias"):
            self.assertIn(name, text)
        self.assertNotIn("/synthetic", text)
        self.assertNotIn("/synthetic", self.output("--format", "text", "--repo", "/synthetic/one/app"))
        self.put([point(agent=None)], issues=())
        self.assertNotIn("None", self.output("--format", "text", "--group-by", "agent"))

    def test_width(self):
        """Fault: Numbers never shrink: an overflowing table cuts labels to eight cells and keeps long numbers."""
        self.put([point(repo="a-very-long-synthetic-repository")], issues=())
        text = self.output("--format", "text", "--group-by", "repo", env={"COLUMNS": "40"})
        self.assertIn("a-very-…", text); self.assertIn("1.00", text)
        lines = p.table(["Label", "Amount"], [["long-synthetic-label", "123,456,789.01"]], [False, True], 10)
        self.assertIn("123,456,789.01", lines[1]); self.assertEqual(lines[1].split("  ")[0], "long-sy…")
        self.assertGreater(len(next(x for x in text.splitlines() if x.startswith("Total"))), 40)

    def test_numbers(self):
        """Fault: compact boundaries, tiny positives, Share bars or equal ranges mislead."""
        for value, expected in ((0, "0"), (999, "999"), (1000, "1.0K"), (999999, "1000.0K"), (10**6, "1.0M"), (10**9, "1.00B"), (None, "—")):
            self.assertEqual(p.tokens(value), expected)
        for value, h, m in ((0, "0.0", "0.00"), (.004, "<0.1", "<0.01"), (.005, "<0.1", "0.01"), (.05, "0.1", "0.05"), (1, "1.0", "1.00")):
            self.assertEqual((p.hours(value), p.money(value)), (h, m))
        self.assertEqual(p.span("1.001", "1.004"), "1.00")
        self.assertEqual(p.span("0", "0.004"), "<0.01")
        self.assertEqual(p.span("1", "2"), "1.00–2.00")
        self.assertEqual(p.count(1234), "1,234")
        for v, expected in (("0", "0.0%"), (".049", "<0.1%"), (".05", "0.1%"), ("100", "100.0%")):
            self.assertTrue(p.share(Decimal(v), Decimal(100), Decimal(100)).strip().startswith(expected))
        self.assertIn("████████", p.share(Decimal(1), Decimal(1), Decimal(1)))
        r = self.view()
        for row in [r["summary"], *r["groups"]]:
            row["list_estimates"][0].update(known_min="0", known_max="0")
        total = next(x for x in self.output("--format", "text", result=r).splitlines() if x.startswith("Total"))
        self.assertNotIn("%", total); self.assertIn("—", total)

    def test_markers(self):
        """Fault: star always appears, plus never appears, or marker digits lose alignment."""
        ready = self.output("--format", "text")
        self.assertNotIn("*", ready); self.assertNotIn("+", ready)
        self.put([point("a", repo="first"), point("b", repo="second"), point("c", repo="unknown", model="unpriced")], issues=())
        text = self.output("--format", "text", "--group-by", "repo")
        self.assertIn("1.0*", text); self.assertIn("2.00+", text); self.assertNotIn("1.00+", text)
        grid = p.table(["Name", "N"], [["a", "12+"], ["b", "12"], ["c", "12*"]], [False, True], 40)
        self.assertEqual([x.index("12") for x in grid[1:]], [6, 6, 6])

    def test_status(self):
        """Fault: partial hides known subtotals, releases rates, or uses the long acknowledgment."""
        self.put(); self.parsed([self.entry, {**self.entry, "sha256": "0"*64}, {**self.entry, "code": "json_record_not_object"}])
        self.store.set_import_state("in_progress")
        text = self.output("--format", "text", "--acknowledgments", str(self.ack))
        self.assertIn("partial: complete totals withheld", text); self.assertIn("1.00+", text)
        self.assertIn("1.0 known agent-hours; the total is withheld", text)
        self.assertIn("Source issues acknowledged: 1; unknown usage may be missing.", text)
        self.assertIn("matched 1; lapsed 1; unmatched 1", text)
        self.assertNotIn("Released totals", text)
        total = next(x for x in text.splitlines() if x.startswith("Total"))
        self.assertTrue(total.endswith("—")); self.assertIn("100", total); self.assertIn("20", total)
        self.put([point(model="missing")], issues=())
        missing = self.output("--format", "text")
        self.assertIn("ready, some metrics missing", missing); self.assertIn("unpriced", missing)
        self.put([point(tokens=replace(point().tokens, input_total=0, cache_read=0, output_total=0))], issues=())
        self.assertIn("0", next(x for x in self.output("--format", "text").splitlines() if x.startswith("Total")))

    def test_units(self):
        """Fault: Units order: mixed units are reordered, summed, merged, or given Share/rates."""
        book = json.loads(json.dumps(BOOK)); book["models"]["credits"] = {**book["models"]["test"], "unit": "OpenAI_credits_list_estimate"}
        self.store.put_config({"sources": [{"name": "test"}], "prices": book})
        self.put([point("a"), point("b", model="credits", tokens=replace(point().tokens, input_total=200))], issues=())
        text = self.output("--format", "text")
        self.assertLess(text.index("List USD"), text.index("List credits"))
        self.assertEqual(text.count("List USD"), 1); self.assertEqual(text.count("List credits"), 1)
        self.assertNotIn("Share", text); self.assertNotIn("/agent-h", text)
        total = next(x for x in text.splitlines() if x.startswith("Total"))
        self.assertIn("1.00+", total); self.assertIn("2.00+", total); self.assertNotIn("3.00", total)

    def test_sorting(self):
        """Fault: unpriced rows rank as cheap, or USD/credits/events/label precedence changes."""
        r = self.view(group_by=("repo",)); base = r["groups"][0]
        rows = []
        for name, usd, credit, events, unpriced in (("usd", "1", None, 1, 0), ("usd-more", "2", None, 1, 0), ("usd-credit", "1", "1", 1, 0),
                                                 ("credits", None, "9", 2, 0), ("credits-more", None, "10", 1, 0), ("absent-b", None, None, 4, 0),
                                                 ("absent-a", None, None, 4, 0), ("smaller", None, None, 3, 0), ("unpriced", None, None, 99, 1)):
            q = [{**base["list_estimates"][0], "unit": u, "known_min": v, "known_max": v} for u, v in (("USD_list", usd), ("OpenAI_credits_list_estimate", credit)) if v]
            rows.append({**base, "group": {"repo": name}, "list_estimates": q, "events": events, "unpriced_events": unpriced})
        r["groups"] = rows[::-1]; r["summary"]["list_estimates"] += [{**base["list_estimates"][0], "unit": "OpenAI_credits_list_estimate"}]
        text = self.output("--format", "text", result=r, env={"COLUMNS": "2000"})
        expected = ["usd-more", "usd-credit", "usd", "credits-more", "credits", "absent-a", "absent-b", "smaller", "unpriced"]
        self.assertEqual([line.split()[0] for line in text.splitlines() if line.split() and line.split()[0] in expected], expected)

    def test_parity(self):
        """Fault: any non-zero coverage fact, history count or crossing warning is dropped."""
        r = self.view(); cov = r["coverage"]
        r["summary"]["unpriced_events"] = 11; r["summary"]["zero_usage_events"] = 12
        r["summary"]["activity"]["agents_or_aggregates_missing_activity"] = ["synthetic"]*13
        cov.update(unavailable_primary_sources=14, source_issues=[{}]*15, conflicts=[{}]*16, copied_responses_reattributed=17, speed_geo_mismatches=[{}]*18,
                   labels=dict(unlabeled_events=19, overlapping_events=20), omitted=dict(outside_window=21, unknown_time=22, aggregate_crosses_boundary=23, filters=24),
                   rotated_sources=dict(files=25, primary_files=26, observations=27, attribution_mismatches=28, adapter_version_mismatches=29, unverified_receipts=30),
                   retained_history_excluded=[dict(observations=31)]*32, inactive_registrations=[dict(captured_files=33, observations=34)]*35)
        self.parsed(); cov["acknowledgments"] = report(self.store, self.selection, acknowledgments=self.parsed())["coverage"]["acknowledgments"]
        text = self.output("--format", "text", result=r, env={"COLUMNS": "2000"})
        for fact in ("11 unpriced events", "12 zero-usage events priced at 0", "13 agents or aggregates without activity evidence", "14 unavailable primary sources", "15 source issues", "16 conflicts", "17 copied responses reattributed", "18 copies disagreeing on speed or geo", "19 unlabeled events", "20 matched more than one label", "21 events outside the window", "22 with unknown time", "23 crossing aggregates withheld", "24 filtered out", "25 files (26 primary); 27 stored observations", "28 retained attribution mismatches", "29 retained adapter-version mismatches", "30 retained unverified receipts", "32 captured files; 992 stored observations", "35; 1,155 captured files; 1,190 stored observations"):
            self.assertIn(fact, text)
        for phrase in ("never prorated", "stored observations", "Acknowledgments", "unmatched 1", "observed_own_intervals_v1"):
            self.assertIn(phrase, text)
        self.assertNotIn("reason", text); self.assertNotIn(fixtures.MARKER, text)

    def test_ascii_layout(self):
        """Fault: ASCII conversion after layout shifts cut rows or rounds bars up."""
        self.put([point(repo="a-very-long-synthetic-repository")], issues=())
        text = self.output("--format", "text", "--group-by", "repo", encoding="ascii", env={"COLUMNS": "60"})
        rows = [x for x in text.splitlines() if x.startswith(("a-ver", "Total"))]
        self.assertIn("a-ver...", rows[0]); self.assertEqual([x.index("1") for x in rows], [rows[0].index("1")]*2)
        self.assertIn("-"*len(rows[1]), text)
        grid = p.table(["Name…", "N"], [["a…", "1"], ["plain", "1"]], [False, True], 60, total=["Total", "2"], unicode=False)
        self.assertEqual(grid[1].index("1"), grid[2].index("1")); self.assertTrue("\n".join(grid).isascii())
        for eighths in (1, 3, 4, 9, 12, 63, 64):
            self.assertEqual(p.share(Decimal(eighths), Decimal(64), Decimal(64), False).count("#"), (eighths+4)//8)
        r = self.view(); r["price_basis"]["as_of"] = "date…→"*4
        self.assertTrue(all(len(x) <= 60 for x in p.text_report(r, 60, unicode=False).splitlines() if x.startswith(("Prices", "            "))))

    def test_display_cells(self):
        """Fault: wide, combining or format characters break column sizing, padding or cutting."""
        self.assertEqual(p.display_width("界cafe\u0301\u200d"), 6)
        for width in (60, 10):
            grid = p.table(["Name", "N"], [["界"*10, "1"], ["cafe\u0301", "1"], ["x\u200d", "1"]], [False, True], width, ["Total", "1"])
            measured = [len(x)+x.count("界")-x.count("\u0301")-x.count("\u200d") for x in grid]
            self.assertEqual(measured, [23 if width == 60 else 11]*len(grid))
            if width == 10:
                self.assertEqual(grid[1].split()[0], "界界界…")

    def test_blocks(self):
        """Fault: footer values, Notes continuations or acknowledgment entries start in the wrong column."""
        self.put(); r = report(self.store, self.selection, acknowledgments=self.parsed())
        r["coverage"].update(labels=dict(unlabeled_events=1, overlapping_events=0))
        r["coverage"]["omitted"]["outside_window"] = 1; r["summary"]["zero_usage_events"] = 1
        lines = p.text_report(r, 60).splitlines()
        for label in ("Window", "Status", "Activity", "Prices", "Not counted", "Issues", "Notes"):
            line = next(x for x in lines if x.startswith(label))
            self.assertEqual(len(line)-len(line[len(label):].lstrip()), 12)
        self.assertEqual(sum(x.startswith("Notes") for x in lines), 1)
        self.assertTrue(next(x for x in lines if "Labels:" in x).startswith(" "*12+"Labels:"))
        start = next(i for i, x in enumerate(lines) if x.startswith("Acknowledgments"))
        self.assertTrue(lines[start].startswith("Acknowledgments  matched"))
        self.assertTrue(all(x.startswith(" "*17) for x in lines[start+1:] if x and not x.startswith("Exact")))
        self.assertTrue(any(x.startswith(" "*12+"observed_own") for x in lines))

    def test_footnotes(self):
        """Fault: footnotes lack exact text, conditional markers, blank separators or two-space wrapping."""
        star = "* Agents work across groups, so the total is not the column's sum."
        plus = "+ At least: part of this row's usage is unpriced or unknown."
        for additive, complete in ((True, True), (False, True), (True, False), (False, False)):
            r = self.view(); r["group_activity_totals_are_additive"] = additive
            for row in [r["summary"], *r["groups"]]:
                row["list_estimates"][0]["complete_for_selection"] = complete
            text = p.text_report(r, 200); self.assertNotIn("\n\n\n", text)
            table = text.split("Total", 1)[1].split("\n", 1)[0]
            for marker, note, on in (("*", star, not additive), ("+", plus, not complete)):
                self.assertEqual(marker in table, on); self.assertEqual(note in text, on)
            if not additive or not complete:
                self.assertIn("\n\n"+(star if not additive else plus), text); self.assertIn("\n\nActivity", text)
        narrow = p.text_report(r, 40)
        self.assertIn("\n  total is not the column's sum.", narrow)
        self.assertIn("\n  unpriced or unknown.", narrow)

    def test_release_filters(self):
        """Fault: the full ready acknowledgment sentence or explicit provider filter disappears."""
        self.put(); self.parsed()
        text = self.output("--format", "text", "--acknowledgments", str(self.ack), "--provider", "test", env={"COLUMNS": "200"})
        self.assertIn("Released totals use unchanged recorded amounts.", text)
        self.assertIn("Issues      1 source issue (1 acknowledged)", text)
        self.assertIn("Filters     provider test", text); self.assertNotIn("Filters", self.output("--format", "text"))

    def test_share_summary_partial(self):
        """Fault: Share loses its scale, Total sums rows, or partial rows use complete hours."""
        self.put([point("a", repo="larger", tokens=replace(point().tokens, input_total=300)), point("b", repo="smaller")], issues=())
        r = self.view(group_by=("repo",)); r["groups"][0]["events"] = 999
        text = p.text_report(r, 200); lines = text.splitlines()
        self.assertIn("75.0% ████████", next(x for x in lines if x.startswith("larger")))
        self.assertIn("25.0% ██▋ ", next(x for x in lines if x.startswith("smaller")))
        self.assertEqual(next(x for x in lines if x.startswith("Total")).split()[1], "2")
        r["status"] = "partial"
        for row in r["groups"]:
            row["activity"].update(agent_hours=99, known_agent_hours=2.5)
        self.assertTrue(all("2.5" in x and "99.0" not in x for x in p.text_report(r, 200).splitlines() if x.startswith(("larger", "smaller"))))

    def test_edges(self):
        """Fault: seconds vanish, empty groups invent a key, None crashes, or unit headers leak controls."""
        self.assertEqual(p.short_names([None, 3]), {})
        r = self.view(); r["selection"].update(since_utc="2026-10-23T01:00:59Z", until_exclusive_utc="2026-10-23T02:00:00Z")
        text = p.text_report(r, 200)
        self.assertIn("Fri Oct 23 2026 01:00:59 UTC", text); self.assertIn("Fri Oct 23 2026 02:00 UTC", text)
        for row in [r["summary"], *r["groups"]]:
            row["list_estimates"][0]["unit"] = "unsafe\x1bunit"
        r["groups"][0]["group"] = {"repo": None}
        text = p.text_report(r, 200)
        self.assertIn("List unsafe?unit", text); self.assertNotIn("\x1b", text)
        self.assertTrue(any(x.startswith("— ") for x in text.splitlines()))
        r["groups"] = []
        self.assertIn("Group ", p.text_report(r)); self.assertNotIn("Repository", p.text_report(r))

    def test_singular(self):
        """Fault: one event, issue or retained-history count keeps a plural noun."""
        for plural, singular in (("events outside the window", "event outside the window"), ("unpriced events (tokens kept)", "unpriced event (tokens kept)"), ("agents or aggregates without activity evidence", "agent or aggregate without activity evidence"), ("unavailable primary sources", "unavailable primary source"), ("source issues", "source issue"), ("conflicts", "conflict"), ("copies disagreeing on speed or geo (unpriced)", "copy disagreeing on speed or geo (unpriced)"), ("retained attribution mismatches", "retained attribution mismatch"), ("retained adapter-version mismatches", "retained adapter-version mismatch"), ("retained unverified receipts", "retained unverified receipt"), ("zero-usage events priced at 0", "zero-usage event priced at 0"), ("copied responses reattributed", "copied response reattributed"), ("unlabeled events", "unlabeled event"), ("files", "file"), ("captured files", "captured file"), ("stored observations", "stored observation")):
            for n in (0, 1, 2):
                self.assertEqual(p.counted(n, plural), f"{n} {singular if n == 1 else plural}")

        r = self.view(); cov = r["coverage"]
        r["summary"].update(unpriced_events=1, zero_usage_events=1)
        r["summary"]["activity"]["agents_or_aggregates_missing_activity"] = ["synthetic"]
        cov.update(unavailable_primary_sources=1, source_issues=[{}], conflicts=[{}], copied_responses_reattributed=1, speed_geo_mismatches=[{}],
                   labels=dict(unlabeled_events=1, overlapping_events=1), omitted=dict(outside_window=1, unknown_time=1, aggregate_crosses_boundary=1, filters=1),
                   rotated_sources=dict(files=1, primary_files=1, observations=1, attribution_mismatches=1, adapter_version_mismatches=1, unverified_receipts=1),
                   retained_history_excluded=[dict(observations=1)], inactive_registrations=[dict(captured_files=1, observations=1)])
        text = p.text_report(r, 2000)
        for phrase in ("1 event outside the window", "1 crossing aggregate withheld", "1 unpriced event (tokens kept)", "1 agent or aggregate without activity evidence", "1 unavailable primary source", "1 source issue", "1 conflict", "1 copy disagreeing", "1 retained attribution mismatch", "1 retained adapter-version mismatch", "1 retained unverified receipt", "1 zero-usage event priced at 0", "1 copied response reattributed", "1 unlabeled event", "1 file (1 primary); 1 stored observation", "1 captured file; 1 stored observation"):
            self.assertRegex(text, re.escape(phrase)+r"(?!\w)")
        self.assertIn("Membership exclusions: 1 captured file; 1 stored observation", text)
        self.assertIn("Inactive registrations: 1; 1 captured file; 1 stored observation", text)

    def test_output_encoding(self):
        """Fault: an --output path depends on the locale rather than explicit UTF-8."""
        target = self.root/"out"
        commands = (["report"], ["series", "--every", "day", *fixtures.WINDOW], ["compare", "--before-start", "2026-10-20T10:00:00Z", "--before-end", "2026-10-20T11:00:00Z", "--after-start", "2026-10-20T11:00:00Z", "--after-end", "2026-10-20T12:00:00Z"], ["init-config"])
        for args in commands:
            with mock.patch.object(cli.Path, "write_text", autospec=True) as write, mock.patch.object(cli, "initial_config", return_value=({}, [], [])), redirect_stdout(StringIO()):
                self.assertEqual(cli.main([*args, "--db", str(self.root/"audit.sqlite"), "--output", str(target)] if args[0] != "init-config" else [*args, "--output", str(target)]), 0)
            self.assertEqual(write.call_args.kwargs.get("encoding"), "utf-8", args[0])

    def test_unit_legend(self):
        """Fault: report calls other-unit usage unpriced, or changes the one-unit legend."""
        r = self.view(); q = r["summary"]["list_estimates"][0]; q["complete_for_selection"] = False
        self.assertIn("+ At least: part of this row's usage is unpriced or unknown.", p.text_report(r, 200))
        r["summary"]["list_estimates"].append({**q, "unit": "OpenAI_credits_list_estimate"})
        self.assertIn("+ At least: part of this row's usage is unpriced, unknown or priced in another unit.", p.text_report(r, 200))

    def test_empty_total(self):
        """Fault: report's empty selection Total shows an unknown price instead of zero."""
        self.put([], issues=())
        self.assertRegex(p.text_report(self.view()), r"Total\s+0\s+0.0\s+0\s+0\s+0\n")

    def test_price_as_of_safety(self):
        """Fault: blocks lets unvalidated price-book as_of controls and bidi reach any text renderer."""
        from workflow_auditor.query import compare_periods, series
        unsafe = "date\x00\x1b\x7f\x80\x9f\u200e\u202e\u2066"
        book = {**BOOK, "as_of": unsafe}
        self.store.put_config({"sources": [{"name": "test"}], "prices": book})
        results = ((p.text_report, self.view()), (p.text_series, series(self.store, self.selection, "1h", "UTC")),
                   (p.text_compare, compare_periods(self.store, self.selection, self.selection)))
        for render, result in results:
            for unicode in (True, False):
                text = render(result, 200, unicode=unicode)
                self.assertIn("as of date" + "?"*(len(unsafe)-4), text)
                self.assertIsNone(p.CONTROL.search(text.replace("\n", "")))
