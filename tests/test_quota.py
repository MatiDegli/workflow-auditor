"""The `quota` command: the limits worked out from readings, by hand, and what it reads them from."""
from contextlib import closing, redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock
import io
import json
import os
import sqlite3
import time
import unittest

from test_unchanged_files import UnchangedCase
from workflow_auditor import cli, quota
from workflow_auditor.query import Selection, report
from workflow_auditor.quota import limits, over, plain, text
from workflow_auditor.quota_notes import KEYS
from workflow_auditor.store import Store

REPO = Path(__file__).resolve().parent.parent
HOUR, WEEK = 3600, 10080
START = 1_797_732_000  # 2026-12-20T02:00:00Z
RESETS = START + 7 * 24 * HOUR


def row(hours, used, resets=RESETS, minutes=WEEK, balance=None, session="a", limit="codex", provider="openai"):
    return START + hours * HOUR, provider, limit, minutes, used, resets, balance, f"codex_log:{session}"


def one(*rows, at=100):
    found = limits(rows, START + at * HOUR)
    assert len(found) == 1, found
    return found[0]


def used(limit):
    return limit["reading"]["used_percent"]


class LimitTests(unittest.TestCase):
    def test_one_limit_worked_by_hand(self):
        """Fault: a pace, a date or a form that differs from the one worked by hand. 66% after 94 h 50 min, 56.4%
        of the week, reaches 100% after 143 h 41 min; from 64% a day before, 2 points a day last."""
        now = START + 95 * HOUR + 2400
        found = limits([row(94 + 5 / 6 - 24, 64), row(94 + 5 / 6, 66, balance="7")], now)
        self.assertEqual(plain(found), [{
            "provider": "openai", "limit": "codex", "window_minutes": WEEK, "starts": "2026-12-20T02:00:00Z", "resets": "2026-12-27T02:00:00Z",
            "state": "current", "reading": {"at": "2026-12-24T00:50:00Z", "used_percent": 66.0, "source": "codex_log"},
            "elapsed_percent_at_reading": 56.4, "elapsed_percent_now": 56.9, "points_over_even_pace": 9.6, "fell_at": None,
            "runs_out": {"window_average": "2026-12-26T01:41:12Z", "last_24_hours": None, "no_date": {"last_24_hours": "lasts"}},
            "credits": {"balance": "7", "at": "2026-12-24T00:50:00Z", "topped_up_at": None, "at_least_spent": None}, "other_windows": []}])
        zone = os.environ.get("TZ")
        self.addCleanup(lambda: (os.environ.pop("TZ") if zone is None else os.environ.update(TZ=zone), time.tzset()))
        os.environ["TZ"] = "<-03>3"
        time.tzset()
        self.assertEqual(text(found, now).splitlines(), [
            "Codex, weekly limit      66% used, 56% of the week gone: 10 points above an even pace",
            "  read 50 min ago        window Sat 19 Dec 23:00 to Sat 26 Dec 23:00",
            "  runs out               at this week's average, about Fri 25 Dec 23:00, 24 h before the reset;",
            "                         at the pace of the last 24 hours, it lasts",
            "  credits                balance 7, read 50 min ago",
            "A percentage covers the whole account, other machines and chat included."])

    def test_the_last_24_hours(self):
        """Fault: a gap in the readings counts as use of the last day. At 72 h, 60%; at 48 h, 36%, between two readings:
        24 points a day, so the 40 left end at 112 h; the average, at 120 h."""
        near = {"window_average": START + 120 * HOUR, "last_24_hours": START + 112 * HOUR, "no_date": {}}
        self.assertEqual(one(row(47, 35), row(49, 37), row(72, 60), at=72)["runs_out"], near)
        self.assertEqual(one(row(48, 36), row(50, 50), row(72, 60), at=72)["runs_out"], near)
        self.assertEqual(one(row(40, 36), row(48, 35), row(72, 60), at=72)["runs_out"], near)  # 35 came late: 36 it was.
        for few in ([], [row(47, 34), row(49, 38)]):  # 4 points apart: which part was of the last day is not known.
            found = one(*few, row(72, 60), at=72)
            self.assertEqual(found["runs_out"], {**near, "last_24_hours": None, "no_date": {"last_24_hours": "too_few_readings"}})
            self.assertIn("last 24 hours, too few readings", text([found], START + 72 * HOUR))
        self.assertEqual(one(row(47, 34), row(49, 37), row(72, 60), at=72)["runs_out"]["no_date"], {})
        found = one(row(100, 50), row(130, 50), at=130)  # Nothing used in 24 hours.
        self.assertEqual(found["runs_out"]["no_date"], {"window_average": "lasts", "last_24_hours": "lasts"})
        self.assertIn("it lasts at either pace", text([found], START + 130 * HOUR))

    def test_a_date_that_has_passed(self):
        """Fault: a run-out date before now, from an old reading."""
        for at, date in ((119.9, START + 120 * HOUR), (120, None)):
            found = one(row(48, 36), row(72, 60), at=at)
            self.assertEqual((found["runs_out"]["window_average"], found["runs_out"]["no_date"].get("last_24_hours")), (date, "already_used_up"))
        self.assertIn("average, already used up;", text([found], START + 120 * HOUR))

    def test_no_date_too_early(self):
        """Fault: a date from too little use or time, or for a window of hours."""
        for early in (row(72, 9), row(23, 50), row(72, 50, minutes=300, resets=START + 73 * HOUR)):
            self.assertIsNone(one(early, at=72)["runs_out"])
        self.assertIsNotNone(one(row(24, 10))["runs_out"])

    def test_the_jitter_of_the_reset(self):
        """Fault: a reset that moves some seconds splits the window, and its highest value is lost."""
        found = one(row(50, 41, RESETS + 6), row(51, 40), row(52, 40, RESETS + 3))
        self.assertEqual((used(found), found["other_windows"], found["fell_at"]), (41, [], None))

    def test_a_new_window_before_the_old_one_ends(self):
        """Fault: two windows are added or mixed, or the other one is hidden. One at 0% slides: it is not another."""
        found = one(row(50, 28), *(row(60 + i, 0, RESETS + (60 + i) * HOUR) for i in range(3)), row(70, 5, RESETS + 65 * HOUR))
        self.assertEqual((used(found), found["other_windows"]), (5, [{"used_percent": 28, "at": START + 50 * HOUR, "source": "codex_log", "resets": RESETS,
                                                                       "elapsed_percent_now": 100 * 100 / 168}]))
        for margin, words in ((-32, "over"), (-31, "not over")):  # 28% used, 59.5% gone: 31.5 below.
            self.assertIn(f"early; now 59.5% of it gone, {words} the margin of {margin}", text([found], START + 100 * HOUR, margin))
        late = one(row(50, 95), row(51, 94), row(60, 1, RESETS + 60 * HOUR))
        self.assertEqual((late["other_windows"][0]["used_percent"], over([late], 2)), (95, True))
        self.assertIn("also seen", text([found], START + 100 * HOUR))
        after = one(row(50, 95), row(60, 1, RESETS + 60 * HOUR), at=168)  # The other one has ended.
        self.assertEqual((after["other_windows"], over([after], 2)), ([], False))

    def test_a_late_reading_and_a_fall(self):
        """Fault: a parallel session one point late lowers the use, or a fall keeps the old percentage and gives a date."""
        self.assertEqual([used(one(row(50, 40), row(51, last)))for last in (39, 38, 37)], [40, 40, 37])
        found = one(row(50, 80), row(60, 20), row(61, 21))
        self.assertEqual((used(found), found["fell_at"], found["runs_out"]), (21, START + 60 * HOUR, None))
        self.assertIn("no run-out date", text([found], START + 100 * HOUR))

    def test_nothing_used_and_all_used(self):
        """Fault: 0% passes for no reading, or 100% and above get a date."""
        self.assertEqual((used(one(row(50, 0))), one(row(50, 0))["state"]), (0, "current"))
        for top in (100, 104):
            found = one(row(50, top))
            self.assertEqual((found["state"], found["runs_out"]), ("used_up", None))
            self.assertIn(f"{top}% used: used up; resets", text([found], START + 60 * HOUR))
        self.assertEqual([over([one(row(50, used), at=84)], 2) for used in (52, 53)], [False, True])  # Half gone: 52 is on the margin.
        found = one(row(50, 100), at=166)  # 98.8% gone.
        self.assertEqual((over([found], 2), "used up, so over any margin" in text([found], START + 166 * HOUR, 2)), (True, True))


    def test_each_limit_and_length_apart(self):
        """Fault: two limits, two lengths or two providers share a window; the gate looks at one of them alone or at hours."""
        found = limits([row(50, 10), row(50, 95, limit="codex_other"), row(50, 99, START + 101 * HOUR, 300),
                        row(50, 81, provider="anthropic", limit=None)], START + 100 * HOUR)
        self.assertEqual([(l["provider"], l["limit"], l["window_minutes"], used(l)) for l in found],
                         [("anthropic", None, WEEK, 81), ("openai", "codex", WEEK, 10), ("openai", "codex", 300, 99), ("openai", "codex_other", WEEK, 95)])
        self.assertEqual([over(part, 2) for part in (found[1:], found[1:3])], [True, False])
        month = limits([row(50, 95), row(50, 3, START + 720 * HOUR, 43200)], START + 60 * HOUR)
        self.assertEqual([l["window_minutes"] for l in month], [43200, WEEK])
        self.assertTrue(over(month, 2))
        self.assertIn("Codex, 30 days ", text(month, START + 60 * HOUR))

    def test_an_old_reading_says_its_age_first(self):
        """Fault: a percentage typed days ago reads as that of now. A tenth of the week is 16.8 h."""
        for at, first in ((66.8, "Codex, weekly limit      40% used, 30%"), (66.9, "Codex, weekly limit      40% used 17 h ago, 30%"), (98, "Codex, weekly limit      40% used 2 days ago, 30%")):
            self.assertTrue(text([one(row(50, 40), at=at)], START + at * HOUR).startswith(first), at)

    def test_readings_noted_by_hand_or_by_the_status_line(self):
        """Fault: a late value of an idle Claude session passes for a reset; or a typed Codex reading makes a second limit."""
        claude = [row(50 + i, u, provider="anthropic", limit=None) for i, u in enumerate((60, 40, 61, 20, 21))]
        self.assertEqual([(used(l), l["fell_at"]) for l in (one(*claude[:3]), one(*claude))], [(61, None), (21, START + 53 * HOUR)])
        self.assertEqual(one(row(50, 60), row(51, 40), row(52, 61))["fell_at"], START + 51 * HOUR)
        for back, use, fell in ((75, 58, None), (75, 57, START + 51 * HOUR), (75.1, 58, START + 51 * HOUR)):  # Within 24 h and 2 points.
            found = one(*(row(h, u, provider="anthropic") for h, u in ((50, 60), (51, 40), (back, use))))
            self.assertEqual(found["fell_at"], fell, (back, use))
        self.assertEqual(one(row(50, 40), row(60, 45, limit=None))["limit"], "codex")

    def test_a_percentage_typed_wrong(self):
        """Fault: it takes the run-out date away until the reset; or the cure hides a true fall."""
        def typed(hours, percent):
            return row(hours, percent, session="typed")[:7] + ("typed",)
        cases = (((row(50, 60), typed(51, 90), row(52, 61)), 61, False), ((row(50, 60), typed(51, 6), row(52, 61)), 61, False),
                 ((typed(50, 60), typed(51, 90), typed(51.1, 61)), 61, False), ((typed(50, 6), typed(50.1, 60)), 60, False),
                 ((row(50, 60), typed(51, 90), row(75.1, 61)), 61, True),  # More than a day later nothing shows it wrong.
                 ((row(50, 60), typed(51, 5), row(52, 6)), 6, True), ((row(50, 80), typed(51, 20)), 20, True),
                 ((row(50, 60), typed(51, 62), row(52, 63)), 63, False), ((row(50, 60), row(51, 90), row(52, 61)), 61, True))
        for rows, percent, fell in cases:
            found = one(*rows)
            self.assertEqual((used(found), found["fell_at"] is not None), (percent, fell), rows)
        self.assertIn("or a percentage typed wrong", text([one(row(50, 80), typed(51, 20))], START + 100 * HOUR))
        idle = [row(h, u, provider="anthropic", limit=None)[:7] + ("status_line",) for h, u in ((50, 70), (51, 40))]
        self.assertIn("or an old value from an idle session", text([one(*idle)], START + 100 * HOUR))

    def test_after_the_reset(self):
        """Fault: an old percentage is shown as current, closes the gate, or a window that is not fixed moves forward."""
        found = one(row(160, 110), at=168)
        self.assertEqual((found["state"], found["resets"], found["elapsed_percent_now"], over([found], 2)), ("reset", RESETS, None, False))
        words = text([found], START + 168 * HOUR, 2)
        self.assertIn("used since: unknown", words)
        self.assertIn("has ended, so it closes nothing", words)
        week = 168 * HOUR
        for hours, weeks in ((167, 0), (168, 1), (335, 1)):  # The Claude week: 168 h.
            found = one(row(160, 81, provider="anthropic"), at=hours)
            self.assertEqual((found["starts"], found["resets"], found["points_over_even_pace"] is None), (START + weeks * week, RESETS + weeks * week, weeks > 0))
        self.assertEqual((found["state"], found["elapsed_percent_now"]), ("reset", 100 * 167 / 168))
        for provider in ("openai", "anthropic"):  # One window later, it tells nothing.
            self.assertEqual([len(limits([row(160, 81, provider=provider)], START + h * HOUR)) for h in (335, 336)], [1, 0])
        self.assertEqual(one(row(4, 81, START + 5 * HOUR, 300, provider="anthropic"), at=9)["resets"], START + 5 * HOUR)

    def test_a_reading_of_the_future(self):
        """Fault: a wrong clock hides the true reading."""
        self.assertEqual((used(one(row(50, 40), row(101, 90))), limits([row(101, 90)], START)), (40, []))

    def test_credits(self):
        """Fault: the falls of two sessions count one spending twice, or a top-up passes for none."""
        both = [row(50 + i, 100, balance=b, session=s) for i, (b, s) in enumerate((
            ("9.50", "a"), ("9.50", "b"), ("7.25", "a"), ("8", "b"), ("7.25", "b")))]
        self.assertEqual(one(*both)["credits"], {"balance": "7.25", "at": START + 54 * HOUR, "topped_up_at": None, "at_least_spent": "2.25"})
        found = one(*both, row(55, 100, balance="8", session="b"))["credits"]
        self.assertEqual((found["topped_up_at"], found["at_least_spent"]), (START + 55 * HOUR, None))
        self.assertIsNone(one(row(50, 100))["credits"])
        self.assertIsNone(one(*both, row(55, 90, balance="7"))["credits"]["at_least_spent"])  # A fall: perhaps another account.
        words = text([one(*both)], START + 56 * HOUR), text([one(*both, row(55, 100, balance="8", session="b"))], START + 56 * HOUR)
        self.assertIn("balance 7.25, read 2 h ago; at least 2.25 spent this week", words[0])
        self.assertRegex(words[1], r"balance 8, read 60 min ago; topped up \w+ \d+ Dec")
        self.assertNotIn("spent", words[1])


class QuotaCase(UnchangedCase):
    def setUp(self):
        super().setUp()
        self.source["kind"] = "codex"
        self.enterContext(mock.patch.dict(os.environ, {"HOME": str(self.root), "WORKFLOW_AUDITOR_HOME": str(self.root / "home")}))

    def run_quota(self, *argv, hours=100):
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err), mock.patch.object(cli.time, "time", lambda: START + hours * HOUR):
            return cli.main(["quota", *map(str, argv)]), out.getvalue(), err.getvalue()

    def rollout(self, name, *readings, written=0, limit=None, minutes=WEEK, resets=RESETS, counters=True, **meta):
        """`(hours, used)` of each reading; `written` is the file's own time, in hours."""
        rows = [{"type": "session_meta", "payload": {"id": name, **meta}}]
        for number, (hours, percent) in enumerate(readings, 1):
            rows.append({"type": "event_msg", "timestamp": plain(START + hours * HOUR, "at"), "payload": {
                "type": "token_count", "info": {"total_token_usage": {"input_tokens": number, "output_tokens": 1}} if counters else None,
                "rate_limits": {"limit_id": limit, "secondary": None, "primary": {"used_percent": percent, "resets_at": resets, "window_minutes": minutes}}}})
        path = self.logs / f"rollout-{name}.jsonl"
        path.write_text("".join(json.dumps(r) + "\n" for r in rows))
        os.utime(path, (START + written * HOUR,) * 2)

    def seen(self, *argv, **options):
        code, out, _ = self.run_quota(*argv, "--format", "json", **options)
        return code, [(used(l), l["reading"]["at"]) for l in json.loads(out)["limits"]]


class CommandTests(QuotaCase):
    def test_the_copied_readings_of_a_fork(self):
        """Fault: a fork's old percentages, dated at its start, look new; or its own, a minute later, are dropped."""
        self.rollout("a", (50, 40), (60, 20), written=60)
        copied = [(70, 40), (70 + 60 / HOUR, 41)]
        self.rollout("b", *copied, forked_from_id="a", written=70)
        self.ingest()
        expected = 0, [(20, "2026-12-22T14:00:00Z")]
        self.assertEqual([self.seen("--db", self.db), self.seen("--live", "--sessions", self.logs)], [expected] * 2)
        self.rollout("b", *copied, (70 + 61 / HOUR, 21), forked_from_id="a", written=71)
        self.ingest()
        self.assertEqual([self.seen(*way)[1][0][0] for way in (("--db", self.db), ("--live", "--sessions", self.logs))], [21] * 2)

    def test_a_fork_without_usage(self):
        """Fault: a fork whose readings have no counter is not known as one, or the mark changes a report."""
        self.rollout("a", (50, 40), (60, 20), written=60)
        self.rollout("b", (70, 40), forked_from_id="a", counters=False)
        self.rollout("c", (59, 19), forked_from_id="c", counters=False)
        self.rollout("d", (71, 40), forked_from_id="a")  # With usage, `parent` marks it.
        self.ingest()
        self.assertEqual(self.seen("--db", self.db), (0, [(20, "2026-12-22T14:00:00Z")]))
        with closing(sqlite3.connect(self.db)) as db, db:
            with closing(Store(self.db, readonly=True)) as store:
                marked = json.dumps(report(store, Selection()))
                self.assertEqual([s["path"][-7:] for s in store.sources() if "fork" in s.get("codex_copy", {})], ["b.jsonl"])
            db.execute("UPDATE sources SET detail=json_remove(detail,'$.codex_copy.fork')")
        with closing(Store(self.db, readonly=True)) as store:
            self.assertEqual(json.dumps(report(store, Selection())), marked)

    def test_sources_that_the_reports_leave_out(self):
        """Fault: a file or a folder that the person took out still says how much is used, or the highest value is not read."""
        self.rollout("a", (50, 41), (60, 40))
        (self.root / "empty").mkdir()
        for change, expected in (({}, [(41, "2026-12-22T14:00:00Z")]), ({"exclude": ["*"]}, []), ({"exclude": []}, [(41, "2026-12-22T14:00:00Z")]),
                                 ({"name": "other", "roots": [str(self.root / "empty")]}, [])):
            self.source.update(change)
            self.ingest()
            self.assertEqual(self.seen("--db", self.db), (0, expected), change)

    def test_databases_without_readings(self):
        """Fault: a traceback, a write, or silence, with an empty, an earlier, a read-only or a damaged table."""
        self.rollout("a")
        self.ingest()
        code, out, _ = self.run_quota("--db", self.db)
        self.assertEqual((code, "No reading" in out, "ingest" in out), (0, True, True))
        self.rollout("a", (50, 40), (101, 90))
        self.ingest()
        self.assertEqual([self.seen("--db", self.db, *p)[1][:1] for p in ((), ("--provider", "openai"), ("--provider", "anthropic"))],
                         [[(40, "2026-12-22T04:00:00Z")]] * 2 + [[]])  # The one at 101 h is of the future.
        self.assertIn("limit of anthropic", self.run_quota("--db", self.db, "--provider", "anthropic")[1])
        for change, words in (("DROP TABLE quota", "holds no readings"), ("CREATE TABLE quota (source_id TEXT)", "Cannot read")):
            os.chmod(self.db, 0o600)
            with closing(sqlite3.connect(self.db)) as db:
                db.execute(change)
            os.chmod(self.db, 0o400)
            before = self.db.read_bytes()
            code, out, err = self.run_quota("--db", self.db)
            self.assertEqual((code, out, words in json.loads(err)["message"]), (2, "", True))
            self.assertEqual((self.db.read_bytes(), [p.name for p in self.root.glob("a.sqlite*")]), (before, ["a.sqlite"]))

    def test_live_reads_back_to_the_newest_reading(self):
        """Fault: a session that just started hides the reading, a late one in the newest file wins, or all files are read."""
        self.rollout("old", (10, 90), written=10)
        self.rollout("busy", (80, 60), written=80)
        self.rollout("late", (79, 20), written=90)
        self.rollout("new", written=95)
        with mock.patch.object(Path, "open", autospec=True, side_effect=Path.open) as opened:
            self.assertEqual(self.seen("--live", "--sessions", self.logs), (0, [(60, "2026-12-23T10:00:00Z")]))
        self.assertEqual([c.args[0].stem for c in opened.call_args_list], ["rollout-new", "rollout-late", "rollout-busy"])

    def test_live_looks_for_the_weekly_limit_of_codex(self):
        """Fault: a session on another limit, or that tells only of hours, hides a week that is used up."""
        live = ("--live", "--sessions", self.logs, "--margin", 2)
        self.rollout("other", (95, 3), written=95, limit="codex_other")
        self.rollout("hours", (94, 3), written=94, minutes=300, resets=START + 97 * HOUR)
        self.assertEqual(self.run_quota(*live)[0], 0)
        self.rollout("week", (80, 90), written=80, resets=RESETS + 2 * HOUR)
        self.assertEqual(self.run_quota(*live)[0], 1)
        with mock.patch.object(quota, "TRIES", 2):
            self.assertEqual(self.run_quota(*live)[0], 0)
        self.rollout("named", (90, 5), written=90, limit="codex")  # Newer than the week above: that one is not opened.
        self.assertEqual(self.run_quota(*live)[0], 0)
        (self.logs / "rollout-named.jsonl").unlink()
        (self.logs / "rollout-other.jsonl").unlink()
        (self.logs / "rollout-week.jsonl").unlink()
        code, _, err = self.run_quota(*live)
        self.assertEqual((code, "no window of a day or more" in err, self.run_quota(*live[:3])[0]), (2, True, 0))

    def test_live_exit_codes(self):
        """Fault: a gate that closed never opens, or a mistake in the options passes for "within"."""
        live = ("--live", "--sessions", self.logs)
        self.assertEqual(self.run_quota(*live)[0], 2)
        self.rollout("a", (84, 60), written=84)  # 50% gone; at 97 h 26 min, 58%.
        self.assertEqual([self.run_quota(*live, "--margin", 2, hours=h)[0] for h in (84, 97.4, 97.5, 168, 400)], [1, 1, 0, 0, 0])
        self.assertIn("ended long ago", self.run_quota(*live, hours=400)[1])
        self.assertNotIn("runs", "".join(self.run_quota(*live, "--format", f)[1] for f in ("text", "json")))
        with open(self.logs / "rollout-a.jsonl", "a") as file:
            file.write('{"payload": {"rate_limits": ' + "[" * 200_000 + "\n")
        self.assertEqual(self.run_quota(*live, "--margin", 2, hours=84)[0], 1)
        self.assertIn("no folder of Codex sessions", self.run_quota("--live", "--sessions", self.root / "none")[2])
        self.assertEqual(self.run_quota(*live, hours=84)[0], 0)
        for wrong in (("--margin", 2), ("--sessions", self.logs), (*live, "--margin", "nan"), (*live, "--db", self.db), (*live, "--provider", "anthropic")):
            self.assertEqual(self.run_quota(*wrong)[0], 2, wrong)


class NotedTests(QuotaCase):
    """What `note-quota` wrote, beside the database or without it."""
    def setUp(self):
        super().setUp()
        self.notes = self.root / "home/quota.jsonl"
        self.notes.parent.mkdir()

    def note(self, hours, used, provider="anthropic", limit=None, minutes=WEEK, resets=RESETS, how="status_line"):
        with open(self.notes, "a") as file:
            file.write(json.dumps(dict(zip(KEYS, (START + hours * HOUR, provider, limit, minutes, used, resets, how)))) + "\n")

    def found(self, *argv, **options):
        """With exit 0 and only JSON on stdout: the limits, and what stderr says."""
        code, out, err = self.run_quota(*argv, "--format", "json", **options)
        self.assertEqual(code, 0, err)
        return json.loads(out)["limits"], err

    def codex(self, *readings):
        self.rollout("a", *readings)
        self.ingest()

    def test_beside_the_database(self):
        """Fault: --db hides the person's notes, a limit loses its source, or a path or a session is printed."""
        self.codex((90, 60))
        self.note(95, 24, minutes=300, resets=START + 101 * HOUR)
        self.note(95, 41)
        self.note(80, 12, limit="Fable", how="typed")
        self.note(80, 5, "z.ai", how="typed")
        every = [("anthropic", None, WEEK, "status_line"), ("anthropic", None, 300, "status_line"), ("anthropic", "Fable", WEEK, "typed"),
                 ("openai", "codex", WEEK, "codex_log"), ("z.ai", None, WEEK, "typed")]
        for provider in (None, "anthropic", "openai", "z.ai"):
            known, err = self.found("--db", self.db, *(("--provider", provider) if provider else ()))
            self.assertEqual([(l["provider"], l["limit"], l["window_minutes"], l["reading"]["source"]) for l in known],
                             [e for e in every if provider in (None, e[0])])
            self.assertEqual(err, "")
        for form in ("text", "json"):
            code, out, err = self.run_quota("--db", self.db, "--format", form)
            self.assertEqual((code, err, str(self.root) in out, "rollout-" in out), (0, "", False, False))
        with redirect_stderr(io.StringIO()) as err, self.assertRaises(SystemExit):
            cli.main(["quota", "--provider", "claude"])
        self.assertIn("invalid choice", err.getvalue())

    def test_a_typed_reading_and_the_log_of_one_limit(self):
        """Fault: they make two limits, or where they disagree the older one is in force or nothing is said."""
        other = RESETS + 9 * HOUR
        for later, typed, resets, expected in (
                ([], 62, RESETS + 300, (62, "typed", None, [])),
                ([(98, 63)], 62, RESETS + 300, (63, "codex_log", None, [])),
                ([], 30, RESETS, (30, "typed", "2026-12-24T01:00:00Z", [])),  # Newer and lower: a fall, with its date.
                ([(98, 63)], 90, RESETS, (63, "codex_log", None, [])),  # Typed wrong: the log goes on without it.
                ([], 33, other, (33, "typed", None, [(60, "codex_log")])),  # Another reset is another window.
                ([(98, 63)], 33, other, (63, "codex_log", None, [(33, "typed")]))):
            with self.subTest(later=later, typed=typed, resets=resets):
                self.codex((90, 60), *later)
                self.notes.unlink(missing_ok=True)
                with mock.patch.object(cli.time, "time", lambda: START + 95 * HOUR), redirect_stdout(io.StringIO()):
                    cli.main(["note-quota", "--provider", "openai", "--used", str(typed), "--resets", plain(resets, "at")])
                [limit], _ = self.found("--db", self.db)
                self.assertEqual((used(limit), limit["reading"]["source"], limit["fell_at"],
                                  [(o["used_percent"], o["source"]) for o in limit["other_windows"]]), expected)
                self.assertEqual("or a reset typed wrong" in self.run_quota("--db", self.db)[1], resets == other)

    def test_without_a_database(self):
        """Fault: who only typed a reading gets an error; a mistake in --db passes; or nothing says what to run."""
        for provider in ("openai", None):
            code, out, err = self.run_quota(*(("--provider", provider) if provider else ()))
            self.assertEqual((code, out, len(err.splitlines())), (2, "", 1))
            for words in ("No database at", "run init-config, then ingest, first; to record", "note-quota --help"):
                self.assertIn(words, json.loads(err)["message"])
        code, out, err = self.run_quota("--provider", "z.ai")  # Nothing failed: the database has none of z.ai.
        self.assertEqual((code, "current limit of z.ai" in out, "note-quota --help" in out, err), (0, True, True, ""))
        self.note(95, 41)
        self.assertEqual(self.found("--provider", "anthropic")[1], "")
        self.assertTrue(self.found()[1].startswith("Codex's limits are not shown: No database at"))
        out = io.StringIO()
        with mock.patch.object(cli.time, "time", lambda: START + 100 * HOUR), redirect_stdout(out), mock.patch("sys.stderr", None):
            self.assertEqual(cli.main(["quota", "--format", "json"]), 0)
        json.loads(out.getvalue())  # Closed stderr: no words among the JSON.
        self.codex()
        with closing(sqlite3.connect(self.db)) as db:
            db.execute("DROP TABLE quota")
        default = self.root / "home/history.sqlite"
        for argv, words in (((), "No database at"), (("--db", self.db), "holds no readings of the limits"), ((), "Not an SQLite database")):
            known, err = self.found(*argv)
            self.assertEqual(([used(l) for l in known], len(err.splitlines()), words in err), ([41], 1, True), err)
            default.write_text("damaged " * 200)
        for provider in ("openai", "anthropic"):
            code, out, err = self.run_quota("--db", self.root / "none.sqlite", "--provider", provider)
            self.assertEqual((code, out, "does not exist" in err), (2, "", True))

    def test_damaged_and_refused_notes(self):
        """Fault: rows are skipped in silence, or a pipe in the place of the notes hangs or hides Codex's part."""
        self.codex((90, 60))
        self.notes.write_text('{"at": 17\n[]\n')
        for argv in ((), ("--provider", "openai")):
            known, err = self.found("--db", self.db, *argv)
            self.assertEqual(([used(l) for l in known], err), ([60], "Skipped 2 damaged rows of quota.jsonl, which note-quota writes\n"))
        code, out, err = self.run_quota()  # No database, and no row that can be read.
        self.assertEqual((code, out, "No database" in err, "2 damaged rows" in err), (2, "", True, True))
        elsewhere = self.root / "elsewhere"
        elsewhere.write_text("mine\n")
        for make in (os.mkfifo, lambda path: path.symlink_to(elsewhere)):
            self.notes.unlink()
            make(self.notes)
            known, err = self.found("--db", self.db)
            self.assertEqual(([used(l) for l in known], len(err.splitlines()), "is not a regular file" in err), ([60], 1, True), err)
            code, out, err = self.run_quota("--db", self.db, "--provider", "anthropic")
            self.assertEqual((code, out, "is not a regular file" in err), (2, "", True))

    def test_the_time_of_a_note(self):
        """Fault: a note of the future hides the true one, an idle session's old value is a fall, or a week that ended
        long ago comes back as the current one."""
        for hours, percent in ((50, 60), (51, 40), (52, 61), (120, 99)):
            self.note(hours, percent)
        [limit], _ = self.found("--provider", "anthropic")
        self.assertEqual((used(limit), limit["fell_at"], limit["other_windows"]), (61, None, []))
        self.notes.unlink()
        self.note(100, 81)  # Its window ends at 168 h; the next one, at 336 h.
        for hours, resets in ((168, "2027-01-03T02:00:00Z"), (335, "2027-01-03T02:00:00Z"), (100 + 2 * 168, None), (100 + 9 * 168, None)):
            code, out, _ = self.run_quota("--provider", "anthropic", hours=hours)
            self.assertEqual((code, "used since: unknown" in out, "No reading of a current limit" in out), (0, bool(resets), not resets))
            known, _ = self.found("--provider", "anthropic", hours=hours)
            self.assertEqual([(l["state"], l["resets"]) for l in known], [("reset", resets)] if resets else [])

    def test_the_example_of_the_documentation(self):
        """Fault: the output changed and docs/commands.md shows the old one."""
        zone = os.environ.get("TZ")
        self.addCleanup(lambda: (os.environ.pop("TZ") if zone is None else os.environ.update(TZ=zone), time.tzset()))
        os.environ["TZ"] = "UTC"
        time.tzset()
        self.rollout("a", (81, 31), (105, 57), resets=START + 199 * HOUR)  # At 105 h it is Thursday 24, 11:00.
        self.ingest()
        for hours, percent in ((81.75, 54), (105.75, 63)):
            self.note(hours, percent, resets=START + 156 * HOUR)
        self.note(105.75, 24, minutes=300, resets=START + 108 * HOUR)
        section = (REPO / "docs/commands.md").read_text(encoding="utf-8").split("## How much of a limit is used")[1]
        self.assertEqual(self.run_quota("--db", self.db, hours=106)[:2], (0, section.split("```text\n")[1].split("```")[0]))


if __name__ == "__main__":
    unittest.main()
