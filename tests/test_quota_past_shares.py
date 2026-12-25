"""What used a past week: the shares that `quota --past` adds. Every name and number is invented."""
from contextlib import closing, redirect_stdout
from decimal import Decimal
from threading import Event, Timer, enumerate as threads
from unittest import mock
import io
import json
import re
import sqlite3

from test_quota import HOUR, RESETS, START
from test_quota_shares import NAMES, SharesCase
from workflow_auditor import cli, quota, quota_past
from workflow_auditor.model import timestamp
from workflow_auditor.store import Store

ONE, TWO = {"creator_account_id": "a-id"}, {"creator_account_id": "b-id"}
SECOND = 1 / HOUR


class PastSharesTests(SharesCase):
    def past(self, *argv, hours=169):
        """The windows, and what stderr says."""
        code, out, err = self.run_quota("--past", "--db", self.db, *argv, "--format", "json", hours=hours)
        self.assertEqual(code, 0, err)
        return json.loads(out)["windows"], err

    def words(self, *argv, hours=169):
        code, out, err = self.run_quota("--past", "--db", self.db, *argv, hours=hours)
        self.assertEqual((code, err), (0, ""))
        self.assertLessEqual(max(map(len, out.splitlines())), 80, out)
        return out

    def report(self, provider, since, until, key):
        """`{account: {name: list price}}`, by the command that the output names."""
        with redirect_stdout(io.StringIO()) as out:
            cli.main(["report", "--db", str(self.db), "--since", since, "--until", until, "--provider", provider,
                      "--group-by", f"account,{key}", "--format", "json"])
        found = {}
        for group in json.loads(out.getvalue())["groups"]:
            for price in group["list_estimates"]:
                found.setdefault(group["group"]["account"], {})[group["group"][key]] = Decimal(price["known_max"])
        return found

    def names(self, window, key="repo"):
        return {row["name"]: row["share"] for row in window["used_by"][key]} if "used_by" in window else None

    def total(self, start, end, run="t"):
        """A total from another tool, which names no account."""
        path = self.root / "totals.jsonl"
        path.write_text(json.dumps({
            "key": "t", "provider": "openai", "provider_basis": "x", "client": "codex", "model": "gpt-6.2-sol", "repo": "docs", "run": run,
            "agent": "t", "parent": None, "role": "lead", "role_basis": "x", "time_kind": "aggregate", "start": START + start * HOUR,
            "end": START + end * HOUR, "tokens": {"input_total": 5_000, "cache_read": 0, "cache_write": 0, "output_total": 50}}) + "\n")
        if self.config["sources"][-1]["name"] != "totals":
            self.config["sources"].append({"name": "totals", "kind": "normalized", "roots": [str(path)]})

    def two_accounts(self):
        """Account 1 had the week before START, and account 2 the one after it, in which account 1 worked too."""
        self.session("a", "shop-api", (-1, None, 30_000), (0, 5, 50_000), (50, 40, 70_000), (50 + SECOND, None, 80_000), (168, None, 180_000), **TWO)
        self.session("b", "docs", (30, 10, 100_000), **TWO)
        self.session("c", "billing", (-100, 30, 70_000), (-60, None, 90_000), (0, None, 150_000), (60, None, 400_000), resets=START, **ONE)

    def test_each_share_is_that_of_the_report(self):
        """Fault: use at an edge is counted twice or lost, also when the reading is from before the start, since the reset moved a
        little; the use of another account is counted; or a share differs from that of `report` for the same dates and account.
        By hand, account 2: a 20 + 20 + 10 thousand, b 100; after the reading, 10."""
        self.two_accounts()
        self.claude_use("e", "shop-api", (-0.01, 900), (0, 3000), (60, 5000), (61, 2000), (168, 700))
        self.claude_use("f", "docs", (30, 2000), model="claude-sonnet-5-6")
        self.note(-0.02, 40)
        self.ingest()
        found, err = self.past()
        self.assertEqual((err, [w["account"] for w in found]), ("", [None, 1, 2]))
        self.assertEqual([self.names(w) for w in found[1:]], [{"billing": 1}, {"docs": 0.6667, "shop-api": 0.3333}])
        self.assertEqual([w["logged_after_reading"] for w in found], [1, 0.2222, 0.0667])
        for window in found:
            dates, name = (window["starts"], window["resets"]), f"Codex, account {window['account']}" if window["account"] else "not recorded"
            self.assertEqual((window["used_by"]["since"], window["used_by"]["until"], window["used_by"]["accounts_note"]), (*dates, None))
            for key in ("repo", "model", "role"):
                costs = self.report(window["provider"], *dates, key)[name]
                self.assertEqual(self.names(window, key), {n: round(float(cost / sum(costs.values())), 4) for n, cost in costs.items()})
            after = max(dates[0], quota.plain(timestamp(window["reading"]["at"]) + 1, "at")), dates[1]
            whole, late = (sum(self.report(window["provider"], *those, "repo")[name].values()) for those in (dates, after))
            self.assertEqual(window["logged_after_reading"], round(float(late / whole), 4))
        words = self.words()
        for part in ("    last read            5 days before the reset\n                         7% of account 2's logged use came after it\n",
                     "\n    account 2's logged use, by list price (an estimate)\n      repository         docs 67%   shop-api 33%\n",
                     "of the logged use came after it\n    what used Claude Code, by list price (an estimate, of the logged use)\n",
                     "\nThe shares cover only the logs read here.\n"):
            self.assertIn(part, words)
        self.assertNotIn("Any other: ", words)  # Each window has its own.

    def test_the_windows_that_have_shares(self):
        """Fault: a window in which another began has shares, whatever the account, one that is not the newest or ended over 28 days
        ago has, or a limit of one model shows the use of all; or the output does not tell how to get those of another week."""
        for number in range(3):  # They end at 0, 1 and 2 weeks before RESETS.
            self.session(f"w{number}", NAMES[number], (50 - 168 * number, 40, 10_000 * (number + 1)), resets=RESETS - 168 * number * HOUR, **ONE)
        self.claude_use("e", "docs", (50, 5000))
        self.note(60, 40, limit="sonnet", resets=RESETS - HOUR)
        self.ingest()
        hint = "\nAny other: `report --provider P --group-by repo --since S --until U`; --format\njson has them as provider, starts and resets.\n"
        self.assertEqual([self.names(w) for w in self.past()[0]], [None, {"shop-api": 1}, None, None])
        self.assertIn(hint, self.words())
        for hours, shares in ((168 + 28 * 24, True), (168 + 28 * 24 + SECOND, False)):
            self.assertEqual("used_by" in self.past(hours=hours)[0][1], shares)
        self.session("early", "docs", (61, 3, 5_000), resets=RESETS + 60 * HOUR, **TWO)
        self.session("again", "shop-api", (70, 45, 5_000), **ONE)
        self.ingest()
        self.assertEqual([(w["limit"], w["left_percent_at_most"], self.names(w)) for w in self.past()[0]],
                         [("sonnet", 60, None), ("codex", 55, None), ("codex", 60, {"billing": 1}), ("codex", 60, None)])
        self.assertIn(hint.replace("by repo", "by account,repo").replace("; --format\njson", ";\n--format json"), self.words())

    def test_use_with_no_account(self):
        """Fault: use that may be of this account is left out without a word, or it says that none came later; or the use of a
        known account passes for that of a window that names none, also when no reading tells of one."""
        for second, shares in (({}, {"shop-api": 0.5, "docs": 0.5}), (TWO, None)):
            self.session("a", "shop-api", (50, 40, 10_000), **ONE)
            self.session("d", "docs", (60, None, 10_000), **second)
            self.ingest()
            self.assertEqual(self.names(self.past()[0][0]), shares)
        self.two_accounts()
        self.session("d", "search", (-50, None, 40_000), (70, None, 80_000))
        self.ingest()
        found, _ = self.past()
        self.assertEqual([(self.names(w), w["logged_after_reading"], w["used_by"]["accounts_note"][:42]) for w in found],
                         [(shares, None, "Use with no account recorded is left out: ") for shares in ({"billing": 1}, {"docs": 0.6667, "shop-api": 0.3333})])
        words = self.words()
        self.assertIn("\n      accounts           Use with no account recorded is left out: some of it\n", words)
        self.assertNotIn("came after it", words)
        for later, shares in (((), {"docs": 1}), ((-320, None, 20_000), None)):  # Account 1 works in a week that names no account.
            self.session("c", "billing", *filter(None, (later,)), (-100, 30, 70_000), resets=START, **ONE)
            self.session("old", "docs", (-300, 30, 10_000), resets=START - 168 * HOUR)
            self.ingest()
            self.assertEqual([self.names(w) for w in self.past()[0]][2], shares)

    def test_two_accounts_of_claude_code(self):
        """Fault: the shares of two accounts pass for those of one, or those of one lose them."""
        self.claude_use("e", "shop-api", (10, 5000))
        self.claude_use("f", "docs", (20, 5000))
        self.session("a", "docs", (60, 40, 10_000))  # Without a log its source would make the report partial.
        self.note(60, 40)
        for second, note, after in (("x", None, 0), ("y", "Of 2 accounts together: the readings of Claude Code name none.", None)):
            for name, account in (("e", "x"), ("f", second)):
                path = self.claude_logs / f"{name}.jsonl"
                path.write_text(json.dumps({"type": "session-owner", "accountUuid": account}) + "\n" + path.read_text().splitlines()[-1] + "\n")
            self.ingest()
            window = self.past()[0][0]
            self.assertEqual((len(self.names(window)), window["used_by"]["accounts_note"], window["logged_after_reading"]), (2, note, after))
        self.assertIn("\n      accounts           Of 2 accounts together: the readings of Claude Code\n                         name none.\n", self.words())

    def test_the_use_after_the_reading(self):
        """Fault: a part of the use passes for all of it, when a price or a record is missing or a total crosses the reading; a
        reading after the reset gives an error; a small part passes for none; or the notes of what is missing fill the text."""
        def after(*uses, **options):
            self.session("a", "docs", *uses, **options)
            self.ingest()
            [window], _ = self.past()
            return window["logged_after_reading"], re.findall("([<>]?[0-9]+%|none) of the logged use came after it", self.words())
        self.assertEqual(after((60, 40, 10_000)), (0, ["none"]))
        self.assertEqual(after((60, 40, 99_900), (61, None, 100_000)), (0.001, ["<1%"]))
        self.assertEqual(after((60, 40, 100), (61, None, 100_000)), (0.999, [">99%"]))
        self.assertEqual(after((60, 40, 10_000), (169, 40, 20_000)), (0, []))
        self.assertEqual(after((60, None, 10_000), (168 - SECOND, 40, 20_000)), (0, []))
        self.session("b", "docs", (50, None, 5_000), model="gpt-invented")
        self.assertEqual(after((60, 40, 10_000), (61, None, 20_000)), (None, []))
        self.assertIn("without a price    gpt-invented (1 event", self.words())
        self.session("b", "docs", (50, None, 5_000))
        with open(self.logs / "rollout-b.jsonl", "a") as file:
            file.write("{damaged\n")
        self.assertEqual(after((60, 40, 10_000), (61, None, 20_000)), (None, []))
        self.assertRegex(self.words(), r"100%\n      partial            some records could not be read or counted; `report`\n {25}says which\n\w")
        self.assertIn("1 record in 1 file could not be read", self.past()[0][0]["used_by"]["notes"][0])
        self.session("b", "docs", (50, None, 5_000))
        for start, end, expected in ((-1, 1, None), (59, 62, None), (61, 62, 0.5), (167, 170, None)):
            self.total(start, end)
            self.assertEqual(after((60, 40, 10_000), (61, None, 20_000))[0], expected, (start, end))

    def test_a_total_beside_the_requests(self):
        """Fault: the shares of an account are whole where `report` withholds a run, since the total of that run names no account."""
        self.two_accounts()
        self.total(10, 20, run="b")
        self.ingest()
        found, _ = self.past()
        self.assertEqual([(w["used_by"]["status"], self.names(w)) for w in found], [("ready", {"billing": 1}), ("partial", {"shop-api": 1})])
        self.assertIn("both a run total and request records", found[1]["used_by"]["notes"][0])

    def test_labels(self):
        """Fault: a labels file moves the other shares, its own differ from the use, use of no label hides among the others, a long
        name goes past 80 columns or parts from its share, or a file that is wrong, or without --past, is silent."""
        other = {"docs": "a-very-long-name-of-a-repository-" * 3, "billing": "new-" * 9 + "one"}
        self.config["repo_aliases"].update({f"/work/{name}": long for name, long in other.items()})
        for number, name in enumerate(NAMES):
            self.session(name, name, (50 + number, 40, 10_000 * (9 - number)))
        self.ingest()
        path = self.root / "labels.json"
        path.write_text(json.dumps({"schema": "workflow_auditor.labels.v1", "labels": [
            {"since": "2026-12-01T00:00:00Z", "until": "2027-01-31T00:00:00Z", "name": f"task {name}", "repos": [other.get(name, name)]} for name in NAMES[:5]]}))
        [plain], [window] = self.past()[0], self.past("--labels", path)[0]
        shares = [row["share"] for row in window["used_by"].pop("label")]
        self.assertEqual((window, shares), (plain, [row["share"] for row in plain["used_by"]["repo"]]))
        words = self.words("--labels", path)
        self.assertIn("\n      label              task shop-api 23%   task billing 21%   task docs 18%\n"
                      "                         task search 15%   unlabeled 10%   others 13%\n", words)
        self.assertIn("shop-api 23%\n" + " " * 25 + other["billing"] + " 21%", words)
        self.assertIn(other["docs"] + " 18%", re.sub(r"\n {2,}", "", words))
        for argv, said in ((("--past", "--labels", self.logs), str(self.logs)), (("--labels", path), "--labels goes with --past"),
                           (("--live", "--labels", path), "--labels goes with --past")):
            code, out, err = self.run_quota(*argv, *(() if "--live" in argv else ("--db", self.db)))
            self.assertEqual((code, out, said in err), (2, "", True), argv)

    def test_one_load_and_what_cannot_be_read(self):
        """Fault: each window loads the database again, or all of it; a long load has no word; a price that cannot be read takes the
        windows or the shares of the other provider; or the shares are of a later state of the database than the windows."""
        self.two_accounts()
        self.claude_use("e", "docs", (60, 5000))
        self.note(60, 40)
        self.ingest()
        loads, real, said, add = [], Store.events, Event(), quota_past.add_shares

        def later(*args):
            with closing(sqlite3.connect(self.db, timeout=0)) as db, self.assertRaisesRegex(sqlite3.OperationalError, "locked"):
                db.execute("DELETE FROM observations")
                db.commit()
            add(*args)
        with mock.patch.object(Store, "events", lambda *args: said.wait(30) and loads.append(args[1:]) or real(*args)), mock.patch.object(quota, "PATIENCE", 0), \
                mock.patch.object(quota_past, "add_shares", later), mock.patch.object(quota, "say", side_effect=lambda words: said.set()) as say:
            self.assertEqual(["used_by" in w for w in self.past()[0]], [True] * 3)
        self.assertEqual(loads, [(START - 168 * HOUR, RESETS)])
        say.assert_called_once_with("Reading the logged use, to show what used each weekly limit.")
        for change, shares in (("UPDATE metadata SET value=json_replace(value,'$.prices.models.\"claude-opus-5-6\"',json('{}')) WHERE key='config'", 2),
                               ("UPDATE scopes SET data='{}'", 0)):
            with closing(sqlite3.connect(self.db)) as db, db:
                db.execute(change)
            found, err = self.past()
            self.assertEqual((len(found), sum("used_by" in w for w in found), "What used Claude Code is not shown: " in err), (3, shares, True))

    def test_no_use_and_no_database(self):
        """Fault: an error, or empty shares, without a logged use or a database; or a hint that needs one."""
        self.note(60, 40)
        code, out, _ = self.run_quota("--past", hours=169)
        self.assertEqual((code, "40% used" in out, "Any other" in out, "The shares" in out), (0, True, False, False))
        self.session("a", "docs", (50, 40, 1000))
        self.ingest()
        self.assertEqual(["used_by" in w for w in self.past()[0]], [False, True])
        self.assertFalse([t for t in threads() if isinstance(t, Timer) and not t.finished.is_set()])  # Of the word about a long load.
