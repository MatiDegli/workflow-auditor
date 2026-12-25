"""The words under a status. All fixtures are synthetic."""
from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
from pathlib import Path
from unittest import mock
import ast
import json
import unittest

from workflow_auditor import acknowledgments, cli, status_words as words
from workflow_auditor.model import INFORMATIONAL
from test_crossing_activity import START, aggregate, point
import test_acknowledgment_report as base

PACKAGE = Path(words.__file__).parent
WINDOW = ["--since", "2026-10-20T10:00:00Z", "--until", "2026-10-20T11:00:00Z"]


def raised_codes():
    """Every issue code written in the source: {"code": ...}, `code = ...`, issues.append("..."),
    failed_source's code, and the problems retention reports for a saved snapshot."""
    found = set()

    def strings(node):
        if isinstance(node, ast.IfExp):
            return strings(node.body) + strings(node.orelse)
        if isinstance(node, ast.BoolOp):
            return [s for value in node.values for s in strings(value)]
        if isinstance(node, ast.BinOp):
            return strings(node.left)
        return [node.value] if isinstance(node, ast.Constant) and isinstance(node.value, str) else []

    for path in PACKAGE.glob("*.py"):
        if path.name in ("status_words.py", "present.py"):  # present.py's `code` is a colour.
            continue
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            values = []
            if isinstance(node, ast.Dict):
                values = [v for k, v in zip(node.keys, node.values) if isinstance(k, ast.Constant) and k.value == "code"]
            elif isinstance(node, ast.Assign) and any(getattr(t, "id", "") == "code" for t in node.targets):
                values = [node.value]
            elif isinstance(node, ast.Call) and getattr(node.func, "attr", "") == "append" \
                    and getattr(node.func.value, "id", "") == "issues":
                values = node.args
            elif isinstance(node, ast.Call) and getattr(node.func, "attr", "") == "failed_source":
                values = node.args[3:4]
            elif isinstance(node, ast.FunctionDef) and node.name in ("receipt_matches", "snapshot_problem"):
                for r in (n.value for n in ast.walk(node) if isinstance(n, ast.Return) and n.value):
                    values += [r.elts[1]] if isinstance(r, ast.Tuple) else [r]
            found.update(s.split(":")[0] for value in values for s in strings(value))
    return found


class Table(unittest.TestCase):
    def test_every_code_in_the_source_has_an_entry(self):
        found = raised_codes()
        # One of each way of raising, so the scan cannot silently go blind.
        for code in ("invalid_json", "identity_conflict", "registered_root_missing", "source_import_failed",
                     "no_matching_files", "count_mismatch", "unreplayable_input", "fork_parent_missing",
                     "hierarchy_cycle", "known_path_stat_failed", "zstd_unavailable"):
            self.assertIn(code, found)
        found -= INFORMATIONAL  # Notes on how copies merged: never a source issue or a conflict.
        self.assertEqual(found - set(words.CODES), set())
        self.assertEqual(set(words.CODES) - found, set())
        self.assertEqual(set(words.CODES.values()) - set(words.CAUSES), set())

    def test_only_what_an_acknowledgment_accepts_suggests_one(self):
        self.assertEqual({c for c, g in words.CODES.items() if words.CAUSES[g][3]}, set(acknowledgments.CODES))


def coverage(*issues, **extra):
    return {"source_issues": list(issues), "conflicts": [], "unavailable_primary_sources": 0,
            "import_state": {"state": "complete"}, "aggregate_detail_overlaps": [], "hierarchy_issues": [],
            "omitted": {"unknown_time": 0}, **extra}


def selection(since=None, until=None, descendants=False):
    return {"since_utc_epoch": since, "until_exclusive_utc_epoch": until, "include_descendants": descendants}


def issue(code, line=1, source="/secret/path/a.jsonl", **extra):
    return {"code": code, "line": line, "source": source, **extra}


# What one and three of each cause print: every word here was read by eye.
README = ' (README, "Acknowledging a source issue").'
SENTENCES = {
    "ingest": (
        'The last ingest did not finish, so figures may be wrong either way. Run ingest again.',
        'The last ingest did not finish, so figures may be wrong either way. Run ingest again.'),
    "unavailable": (
        '1 source could not be read at the last ingest, so real use may be higher. Check that the registered '
        'folders and files are there and readable, then ingest again.',
        '2 sources could not be read at the last ingest, so real use may be higher. Check that the '
        'registered folders and files are there and readable, then ingest again.'),
    "empty": (
        'No file of 1 source matched at the last ingest, so real use may be higher. Add the files, or '
        'correct or remove the source, then ingest again.',
        'No file of 3 sources matched at the last ingest, so real use may be higher. Add the files, or '
        'correct or remove the source, then ingest again.'),
    "zstd": (
        '1 compressed rollout was not read (no zstd), so real use may be higher. Ingest with Python 3.14, or '
        'exclude *.zst.',
        '3 compressed rollouts were not read (no zstd), so real use may be higher. Ingest with Python 3.14, '
        'or exclude *.zst.'),
    "newer_zst": (
        '1 file has a newer compressed form that was not read (no zstd), so real use may be higher. Ingest '
        'with Python 3.14, or exclude *.zst.',
        '2 files have a newer compressed form that was not read (no zstd), so real use may be higher. Ingest '
        'with Python 3.14, or exclude *.zst.'),
    "bad_zst": (
        'The compressed form of 1 file could not be read, so real use may be higher. Repair or remove the '
        'damaged .zst, then ingest again.',
        'The compressed form of 2 files could not be read, so real use may be higher. Repair or remove the '
        'damaged .zst, then ingest again.'),
    "retained": (
        'The saved figures of 1 file that was not read again cannot be verified, so they may be wrong either '
        'way. Restore the original file, or undo the change of configuration, then ingest again.',
        'The saved figures of 2 files that were not read again cannot be verified, so they may be wrong '
        'either way. Restore the original files, or undo the change of configuration, then ingest again.'),
    "kind": (
        '1 file does not match the kind of source it is registered as, so real use may be higher. Correct '
        'the kind, roots or pattern of the source, then ingest again.',
        '2 files do not match the kind of source they are registered as, so real use may be higher. Correct '
        'the kind, roots or pattern of the source, then ingest again.'),
    "unfinished": (
        '1 stream log has no final usage, so real use may be higher. If a run was still going, ingest again '
        'after it ends; this cannot be acknowledged.',
        '2 stream logs have no final usage, so real use may be higher. If a run was still going, ingest '
        'again after it ends; this cannot be acknowledged.'),
    "conflict": (
        '1 record disagrees between copies, so figures may be wrong either way. This cannot be acknowledged.',
        '3 records disagree between copies, so figures may be wrong either way. This cannot be acknowledged.'),
    "overlap": (
        '1 run has both a run total and request records, which are both withheld, so real use may be higher. '
        'If two sources hold them, set "accounting_role": "corroborating" on one, then ingest again.',
        '3 runs have both a run total and request records, which are both withheld, so real use may be '
        'higher. If two sources hold them, set "accounting_role": "corroborating" on one, then ingest again.'),
    "no_time": (
        '1 event has no time and cannot be placed within the dates, so real use may be higher. Run report '
        'without --since and --until to include it.',
        '3 events have no time and cannot be placed within the dates, so real use may be higher. Run report '
        'without --since and --until to include them.'),
    "tree": (
        'The agent tree is inconsistent for 1 agent, so --descendants may include or miss agents. Run '
        'without --descendants.',
        'The agent tree is inconsistent for 3 agents, so --descendants may include or miss agents. Run '
        'without --descendants.'),
    "reset": (
        'A token counter went backwards at 1 place in 1 file, so use may be missing or counted twice. This '
        'cannot be acknowledged.',
        'A token counter went backwards at 3 places in 2 files, so use may be missing or counted twice. This '
        'cannot be acknowledged.'),
    "fork": (
        "1 forked session has no parent log, so copied usage may be counted twice and the parent's use may "
        "be missing. If you still have the parent's log, add it to the sources and ingest again. Or "
        'acknowledge it to release the totals' + README,
        "2 forked sessions have no parent log, so copied usage may be counted twice and the parent's use may "
        "be missing. If you still have the parent's log, add it to the sources and ingest again. Or "
        'acknowledge them to release the totals' + README),
    "base": (
        '1 continued session has no earlier log, so real use may be higher. If you still have the earlier '
        'log, add it to the sources and ingest again. Or acknowledge it to release the totals' + README,
        '2 continued sessions have no earlier log, so real use may be higher. If you still have the earlier '
        'log, add it to the sources and ingest again. Or acknowledge them to release the totals' + README),
    "unreadable": (
        '1 record in 1 file could not be read, so some use may be missing, dated later or counted under another model. '
        'Nothing to fix; acknowledge it to release the totals' + README,
        '3 records in 2 files could not be read, so some use may be missing, dated later or counted under another model. '
        'Nothing to fix; acknowledge them to release the totals' + README),
    "identity": (
        '1 record in 1 file could not be counted for want of an identifier or counter, so some use may be '
        'missing or dated later than it happened. Nothing to fix; acknowledge it to release the totals' + README,
        '3 records in 2 files could not be counted for want of an identifier or counter, so some use may be '
        'missing or dated later than it happened. Nothing to fix; acknowledge them to release the totals' + README),
    "other": (
        '1 issue of another kind was found, so figures may be wrong. See coverage.source_issues with '
        '--format json.',
        '3 issues of another kind were found, so figures may be wrong. See coverage.source_issues with '
        '--format json.'),
}


class Causes(unittest.TestCase):
    def one(self, cov, sel=None, **kw):
        result = words.causes(cov, sel or selection(), **kw)
        self.assertEqual(len(result), 1, result)
        return " ".join(result[0])

    def test_each_code_alone(self):
        for code, group in words.CODES.items():
            with self.subTest(code=code):
                cov = coverage(issue(code, files=2, event="e"),
                               hierarchy_issues=[{"code": code, "agent": "secret-agent"}] if group == "tree" else [])
                if group == "tree":
                    cov["source_issues"] = []
                text = self.one(cov, selection(descendants=group == "tree"))
                self.assertIn(", so " + words.CAUSES[group][1], text)
                self.assertNotIn("secret", text)
                self.assertNotIn("|", text)
                self.assertNotIn("(s)", text)
                self.assertEqual("acknowledge" in text.lower().replace("cannot be acknowledged", ""),
                                 code in acknowledgments.CODES)

    def test_an_unknown_code_still_gets_a_sentence(self):
        self.assertIn("1 issue of another kind was found", self.one(coverage(issue("brand_new"))))

    def test_blockers_that_are_not_source_issues(self):
        cases = (({"import_state": {"state": "running"}}, "did not finish"),
                 ({"unavailable_primary_sources": 2}, "2 sources could not be read"),
                 ({"conflicts": [{"code": "attribution_conflict", "event": "e"}]}, "1 record disagrees"),
                 ({"aggregate_detail_overlaps": [["p", "secret-run", "m"]]}, "1 run has both"),
                 ({"omitted": {"unknown_time": 3}}, "3 events have no time and cannot be placed within the dates"))
        for extra, expected in cases:
            with self.subTest(expected=expected):
                text = self.one(coverage(**extra))
                self.assertIn(expected, text)
                self.assertNotIn("secret", text)
        tree = [{"code": "hierarchy_cycle", "agent": "a"}]
        self.assertIn("The totals are withheld.", self.one(coverage(hierarchy_issues=tree)))  # Not asked for.

    def test_dates_and_open_sides(self):
        hour = 3600
        first, last = -62135596800, 253402300799  # The first and last seconds a date can print.
        for windows, expected, zone in (
                ([[START + 30, START + 90]], "Oct 20 2026 10:00 to Oct 20 2026 10:02", "UTC"),
                ([[START + hour, START + 2 * hour], [START, START + 60]],
                 "Oct 20 2026 10:00 to Oct 20 2026 12:00", "UTC"),
                ([[START, START]], "at Oct 20 2026 10:00", "UTC"),
                ([[START, START]], "at Oct 20 2026 07:00", "-03:00"),
                ([[None, START], [START, START + 60]], "up to Oct 20 2026 10:01", "UTC"),
                ([[START, None], [START + hour, START + hour]], "since Oct 20 2026 10:00", "UTC"),
                ([[None, START], [START, None]], "", "UTC"),
                ([[START, START], None], "", "UTC"),
                ([[first - 1, START]], "up to Oct 20 2026 10:00", "UTC"),
                ([[START, last + 1]], "since Oct 20 2026 10:00", "UTC"),
                ([[first, START]], "up to Oct 20 2026 07:00", "-03:00"),  # Year 0 once moved.
                ([[first, first + 60]], "Jan 01 0001 00:00 to Jan 01 0001 00:01", "UTC"),
                ([[-1e30, 1e30]], "", "UTC")):
            with self.subTest(windows=windows, zone=zone):
                issues = [issue("invalid_json", n, **({"when": w} if w else {})) for n, w in enumerate(windows)]
                text = self.one(coverage(*issues), zone_name=zone)
                self.assertIn(f"read ({expected} {zone}), so" if expected else "read, so", text)

    def test_other_dates_are_named_only_for_a_dated_cause_that_stays(self):
        dated, open_ = {"when": [START, START]}, {"when": [None, None]}
        for extra, lines, descendants, expected in (
                (dated, (1,), False, "Reports of other dates are not affected by it."),
                (dated, (1, 2), False, "Reports of other dates are not affected by them."),
                (dated, (1,), True, ""), (open_, (1,), False, "")):
            with self.subTest(lines=lines, descendants=descendants, extra=extra):
                found = words.causes(coverage(*(issue("counter_reset_unresolved", n, **extra) for n in lines)),
                                     selection(descendants=descendants))
                self.assertEqual("Reports of other" in found[0][1], bool(expected))
                self.assertIn(expected, found[0][1])
                self.assertFalse(found[0][1].startswith(" "))

    def test_unread_rows_are_counted_once(self):
        rows = [issue("zstd_unavailable", source="", files=3), issue("no_matching_files", source=""),
                issue("no_matching_files", source=""), issue("source_import_failed:OSError", source="/a"),
                issue("count_mismatch", source="/b"), issue("count_mismatch", source="/b")]
        for total, expected in ((6, "1 source could not"), (8, "3 sources could not")):
            found = " ".join(sentence for sentence, _ in words.causes(
                coverage(*rows, unavailable_primary_sources=total), selection()))
            self.assertIn(expected, found)
            self.assertIn("No file of 2 sources matched", found)
        self.assertIn("3 compressed rollouts were not read",
                      " ".join(s for s, _ in words.causes(coverage(*rows), selection())))
        # Nothing of a source that was not read, or does not verify, can be acknowledged.
        for code in ("count_mismatch", "no_matching_files", "source_import_failed:OSError"):
            found = words.causes(coverage(issue("invalid_json"), issue(code)), selection())
            self.assertNotIn("acknowledge", found[-1][1])

    def test_stored_and_live_conflicts_and_overlapping_runs(self):
        cov = coverage(issue("identity_conflict", event="a"), conflicts=[{"code": "attribution_conflict", "event": "b"}],
                       aggregate_detail_overlaps=[["p", "r", "m1"], ["p", "r", "m2"], ["q", "r", "m1"]])
        found = " ".join(sentence for sentence, _ in words.causes(cov, selection()))
        self.assertIn("2 records disagree", found)
        self.assertIn("2 runs have both", found)

    def test_every_sentence(self):
        def many(code, **extra):
            return [issue(code, n, f"/{n % 2}", event=n, **extra) for n in range(3)]
        shown = []
        for group, (one, several) in SENTENCES.items():
            code = next((c for c, g in words.CODES.items() if g == group), "new")
            built = []
            for n, issues in ((1, [issue(code, event=0, files=1)]), (3, many(code, files=1))):
                extra = {"ingest": {"import_state": {"state": "running"}},
                         "overlap": {"aggregate_detail_overlaps": [["p", i, "m"] for i in range(n)]},
                         "no_time": {"omitted": {"unknown_time": n}},
                         "tree": {"hierarchy_issues": [{"code": code, "agent": i} for i in range(n)]}}.get(group)
                built.append(extra or {"source_issues": issues})
            for cov, expected in zip(built, (one, several)):
                with self.subTest(group=group, expected=expected):
                    self.assertEqual(self.one(coverage(**cov), selection(descendants=group == "tree")), expected)
            shown.append(built[0])
        # All together, in the table's order.
        cov = coverage()
        for extra in shown:
            cov = {**cov, **extra, "source_issues": cov["source_issues"] + extra.get("source_issues", [])}
        found = words.causes(cov, selection(descendants=True))
        self.assertEqual([s for s, _ in found], [SENTENCES[g][0][:len(s)] for g, (s, _) in zip(words.CAUSES, found)])
        self.assertEqual(len(found), len(words.CAUSES))

    def test_counts_outside_and_the_action_wording(self):
        inside = [issue("invalid_json", 1), issue("invalid_json", 2), issue("invalid_json", 2, "/b")]
        outside = issue("invalid_json", 9, "/c", when=[START - 100, START - 50])
        text = self.one(coverage(*inside, outside), selection(START, START + 3600))
        self.assertIn("3 records in 2 files could not be read", text)
        self.assertIn('Nothing to fix; acknowledge them to release the totals (README, "Acknowledging', text)
        mixed = words.causes(coverage(issue("invalid_json"), issue("counter_reset_unresolved", when=[START, START])),
                             selection())
        self.assertIn("Reports of other dates are not affected by it.", mixed[0][1])
        self.assertIn('Nothing to fix; it can be acknowledged (README, "Acknowledging a source issue"), but that '
                      'alone does not release the totals.', mixed[1][1])
        fork = words.causes(coverage(issue("fork_parent_missing"), issue("counter_reset_unresolved")), selection())
        self.assertIn("ingest again. It can be acknowledged (README", fork[1][1])
        # An acknowledgment cannot match a source that was not read.
        bad = words.causes(coverage(issue("invalid_json"), issue("source_import_failed:OSError")), selection())
        self.assertNotIn("acknowledge", bad[1][1])

    def test_acknowledged_issues_are_no_cause(self):
        ack = {"dispositions": [{"disposition": "matched", "source_issue_index": 0},
                                {"disposition": "lapsed"}]}
        text = self.one(coverage(issue("fork_parent_missing"), issue("invalid_json"), acknowledgments=ack))
        self.assertIn("could not be read", text)

    def test_more_than_three(self):
        codes = ("invalid_json", "missing_response_identity", "counter_base_missing", "fork_parent_missing",
                 "attribution_conflict")
        result = {"status": "partial", "selection": selection(), "summary": {},
                  "coverage": coverage(*(issue(c, event="e") for c in codes))}
        lines = words.explain(result)
        self.assertEqual(len(lines), 4)
        self.assertIn("disagrees", lines[0][0])
        self.assertEqual(lines[3], ("and 2 more; --format json lists every issue.", ""))


class Commands(unittest.TestCase):
    put, parsed = base.AcknowledgmentReportTests.put, base.AcknowledgmentReportTests.parsed

    def setUp(self):
        base.AcknowledgmentReportTests.setUp(self)

    def output(self, command, *extra, columns="100"):
        out, err = StringIO(), StringIO()
        more = ["--every", "1h"] if command == "series" else []
        args = [command, "--db", str(self.root/"audit.sqlite"), *WINDOW, "--activity", "observed", *more, *extra]
        with redirect_stdout(out), redirect_stderr(err), mock.patch.dict(cli.os.environ, {"COLUMNS": columns}):
            code = cli.main(args)
        self.assertEqual((code, err.getvalue()), (0, ""))
        return out.getvalue()

    def test_report_and_series(self):
        for command in ("report", "series"):
            text = self.output(command, "--format", "text")
            self.assertIn("could not be read, so some use may be missing, dated later or counted under another model.",
                          " ".join(text.split()))
            self.assertNotIn(str(self.root), text)
            page = self.output(command, "--format", "markdown")
            self.assertIn("\n- 1 record in 1 file could not be read, so", page)
            self.assertEqual(page.count("could not be read"), 1)
        self.assertIn("partial: complete totals withheld, known subtotals shown, in 1 of 1 period",
                      " ".join(self.output("series", "--format", "text").split()))
        self.assertIn("Status: partial, in 1 of 1 period.", self.output("series", "--format", "markdown"))
        compare = [x for side, hour in (("before", 10), ("after", 11)) for x in
                   (f"--{side}-start", f"2026-10-20T{hour}:00:00Z", f"--{side}-end", f"2026-10-20T{hour + 1}:00:00Z")]
        self.assertNotIn("could not be read", self.output("compare", "--format", "markdown", *compare))

    def test_series_names_the_causes_once_and_the_outside_quietly(self):
        hours = [point(), point("b", at=START + 3700, activity_start=START + 3600, activity_end=START + 7200)]
        self.put(hours, [{"code": "invalid_json", "line": 2},
                         {"code": "invalid_json", "line": 3, "when": [START - 99, START - 9]}])
        until = ["--until", "2026-10-20T12:00:00Z"]
        for kind in ("text", "markdown"):
            out = " ".join(self.output("series", *until, "--format", kind).split())
            self.assertIn("in 2 of 2 periods", out)
            self.assertEqual(out.count("could not be read"), 1)
            self.assertEqual(out.count("outside the dates"), 1)

    def series_words(self, events, issues=(), *extra):
        self.put(events, list(issues))
        out = self.output("series", "--until", "2026-10-20T12:00:00Z", "--format", "markdown", *extra)
        return " ".join(out.split())

    def test_series_counts_what_its_periods_withhold(self):
        hour = lambda n: START + n * 3600
        detail = lambda key, at: point(key, run="r", at=at, activity_start=at, activity_end=at + 60)
        # An aggregate in one hour and a request in the next overlap over the range, in no period.
        apart = [aggregate(run="r", start=hour(0), end=hour(0) + 60), detail("p", hour(1))]
        self.assertNotIn("run total", self.series_words(apart, [{"code": "invalid_json", "line": 2}]))
        together = [aggregate(run="r", start=hour(0), end=hour(0) + 60), detail("p", hour(0))]
        self.assertIn("1 run has both a run total", self.series_words(together))
        # Both cross the hour inside the range, which the range as a whole does not withhold.
        across = [aggregate(k, run=k, start=hour(0) + 3000, end=hour(1) + 60) for k in ("a", "b")]
        self.assertIn("2 aggregates cross a date boundary", self.series_words(across))

    def test_series_releases_not_every_total_and_keeps_the_outside_line(self):
        hours = [point(), point("b", at=START + 3700, activity_start=START + 3600, activity_end=START + 7200)]
        gap = {"code": "invalid_json", "line": 2, "when": [START, START]}
        reset = {"code": "counter_reset_unresolved", "line": 3, "when": [START + 3700, START + 3700]}
        self.assertIn("can be acknowledged (README, \"Acknowledging a source issue\"), but that alone does not "
                      "release every total.", self.series_words(hours, [gap, reset]))
        page = self.series_words(hours, [{**gap, "when": [START - 99, START - 9]}])
        self.assertIn("Source issues outside the dates: 1.", page)
        self.assertNotIn("Status:", page)

    def test_series_takes_the_worst_status_and_its_own_zone(self):
        later = point("b", model="nobody", at=START + 3700, activity_start=START + 3600, activity_end=START + 7200)
        page = self.series_words([point(), later], [{"code": "invalid_json", "line": 2, "when": [START, START]}],
                                 "--tz=-03:00")
        self.assertIn("Status: partial, in 1 of 2 periods.", page)
        self.assertIn("(at Oct 20 2026 07:00 -03:00)", page)

    def test_extreme_dates_print_wherever_json_does(self):
        self.put(issues=[{"code": "invalid_json", "line": 2, "when": [-1e14, START]}])
        for command in ("report", "series"):
            for kind in ("json", "text", "markdown"):
                self.output(command, "--format", kind)

    def test_given_options(self):
        args = cli.argparse.Namespace(db=Path("d"), since="s", until=None, repo=["r"], descendants=True, prices=Path("p"),
                                      activity="observed", bucket_seconds=300)
        self.assertEqual(cli.given_options(args), ("--db", "--since", "--repo", "--descendants", "--prices",
                                                   "--activity", "--bucket-seconds"))
        for method, named in (("buckets", ("--activity buckets",)), ("recorded", ())):
            self.assertEqual(cli.given_options(cli.argparse.Namespace(db=None, activity=method, bucket_seconds=600)), named)
        args.db = None  # Left to the default: the sentence must not tell the person to give it.
        self.assertNotIn("--db", cli.given_options(args))

    def test_ready_says_nothing(self):
        self.put(issues=())
        for kind in ("text", "markdown"):
            out = self.output("report", "--format", kind)
            self.assertNotIn(", so ", out)
        self.assertNotIn("Status", self.output("series", "--format", "text").split("Period")[0])

    def test_missing_metrics_are_named(self):
        self.put([point(model="nobody_knows"), aggregate()], ())
        for command in ("report", "series"):
            text = " ".join(self.output(command, "--format", "text").split())
            self.assertIn("1 event has no list price (nobody_knows).", text)
            page = self.output(command, "--format", "markdown")
            self.assertIn("- 1 event has no list price (nobody\\_knows).", page)
        lines = words.missing({"coverage": {"omitted": {"aggregate_crosses_boundary": 2}, "unpriced_models":
                                            [{"model": m, "unpriced_events": 1} for m in "abcde"]},
                               "summary": {"unpriced_events": 5,
                                           "activity": {"agents_or_aggregates_missing_activity": ["x"]}}})
        self.assertEqual(lines, ["5 events have no list price (a, b, c and 2 more).",
                                 "1 agent or aggregate has no activity evidence, so agent-hours are blank.",
                                 "2 aggregates cross a date boundary and are withheld."])

    def test_narrow(self):
        text = self.output("report", "--format", "text", columns="40")
        block = text.split("Status")[1].split("\n\n")[0]
        self.assertTrue(all(len(line) <= 40 for line in block.splitlines()[1:]), block)
        self.assertIn('issue").', " ".join(block.split()))

    def test_runs_context_and_categories_point_to_report(self):
        for command in ("runs", "context", "categories"):
            page = self.output(command, "--format", "markdown", "--repo", "/secret/repo")
            self.assertIn("run report with the same --db, --since, --until, --repo, --activity options.", page)
            self.assertNotIn("secret", page)
            self.put(issues=())
            self.assertNotIn("run report", self.output(command, "--format", "markdown"))
            self.put()

    def test_json_never_reads_the_words(self):
        boom = mock.Mock(side_effect=AssertionError("words in JSON"))
        for command in ("report", "series", "runs", "context", "categories"):
            expected = self.output(command, "--format", "json")
            with mock.patch.object(words, "causes", boom), mock.patch.object(cli, "explain", boom):
                self.assertEqual(self.output(command, "--format", "json"), expected)
            self.assertNotIn("could not be read", expected)


if __name__ == "__main__":
    unittest.main()
