"""What used a weekly limit: the shares that `quota` adds. Every name and number is invented."""
from contextlib import closing, redirect_stdout
from pathlib import Path
from threading import Event, Timer, enumerate as threads
from unittest import mock
import io
import json
import os
import shutil
import sqlite3
import time
import unittest

from test_quota import HOUR, RESETS, START, WEEK, NotedCase
from workflow_auditor import cli, quota

REPO = Path(__file__).resolve().parent.parent
BOOK = json.loads((REPO / "workflow_auditor/prices/prices-20261223.json").read_text())
NAMES = ("shop-api", "billing", "docs", "search", "mobile", "tools")


class SharesCase(NotedCase):
    def setUp(self):
        super().setUp()
        self.claude_logs = self.root / "claude"
        self.config.update(prices=BOOK, repo_aliases={f"/work/{name}": name for name in NAMES},
                           agent_roles={"codex:b": "implementer", "codex:c": "reviewer"})

    def session(self, name, repo, *uses, model="gpt-6.2-sol", resets=RESETS, **meta):
        """A Codex session; of each use the hours, the percentage read or None, and the input so far."""
        rows = [{"type": "session_meta", "payload": {"id": name, "cwd": f"/work/{repo}", "model_provider": "openai", **meta}},
                {"type": "turn_context", "payload": {"model": model}}]
        for hours, percent, total in uses:
            limits = {"limit_id": "codex", "primary": {"used_percent": percent, "resets_at": resets, "window_minutes": WEEK}}
            rows.append({"type": "event_msg", "timestamp": quota.plain(START + hours * HOUR, "at"), "payload": {
                "type": "token_count", "rate_limits": limits if percent is not None else None, "info": {"total_token_usage": {
                    "input_tokens": total, "cached_input_tokens": 0, "cache_write_input_tokens": 0,
                    "output_tokens": total // 100, "reasoning_output_tokens": 0}}}})
        (self.logs / f"rollout-{name}.jsonl").write_text("".join(json.dumps(r) + "\n" for r in rows))

    def claude_use(self, name, repo, *uses, model="claude-opus-5-6"):
        """Claude Code responses: of each, the hours and the input. The cache writes have no lifetime: the price is a range."""
        if not self.claude_logs.exists():  # Registered without a log, it would make the reports partial.
            self.claude_logs.mkdir()
            self.config["sources"].append({"name": "claude", "kind": "claude", "roots": [str(self.claude_logs)]})
        rows = [{"type": "assistant", "timestamp": quota.plain(START + hours * HOUR, "at"), "sessionId": name, "cwd": f"/work/{repo}", "requestId": f"{name}{n}",
                 "message": {"id": f"{name}{n}", "model": model, "usage": {"input_tokens": size, "cache_read_input_tokens": 0,
                                                                         "cache_creation_input_tokens": size // 2, "output_tokens": 10}}}
                for n, (hours, size) in enumerate(uses)]
        (self.claude_logs / f"{name}.jsonl").write_text("".join(json.dumps(r) + "\n" for r in rows))

    def shares(self, *argv, **options):
        limits, err = self.found("--db", self.db, *argv, **options)
        return [limit.get("used_by") for limit in limits], err


class SharesTests(SharesCase):
    def test_each_share_is_that_of_the_report(self):
        """Fault: a share differs from `report` for the same dates: a fork counted twice, another provider or
        window mixed in, use before the window or after the reading, or the response of the reading left out."""
        self.session("a", "shop-api", (-5, None, 700_000), (20, 10, 1_000_000), (40, 30, 1_400_000))
        self.session("b", "billing", (70, 30, 1_000_000), (70, 30, 1_400_000), (71, 35, 1_900_000), forked_from_id="a")
        self.session("c", "docs", (80, None, 90_000), (90, 41, 200_000), (91, None, 900_000), model="gpt-6-luna")
        self.session("d", "docs", (50, None, 5_000), model="gpt-invented")
        self.claude_use("e", "shop-api", (-20, 900), (-5, 1000), (60, 5000), (81, 700))
        self.claude_use("f", "billing", (30, 2000), model="claude-sonnet-5-6")
        copy = (self.claude_logs / "e.jsonl").read_text().replace('"sessionId": "e"', '"sessionId": "g"')
        (self.claude_logs / "g.jsonl").write_text(copy)  # A continued session repeats the responses of the first.
        for limit in (None, "fable", "sonnet"):
            self.note(80, 55, limit=limit, resets=RESETS - 10 * HOUR)
        self.ingest()
        inside, real = [], quota.report
        with mock.patch.object(quota, "report", lambda store, chosen: inside.append(store.db.in_transaction) or real(store, chosen)):
            limits, err = self.found("--db", self.db)
        # One report for each provider and window, and one snapshot around them: the events load once.
        self.assertEqual((err, inside), ("", [True, True]))
        self.assertEqual([limit["used_by"] for limit in limits[:2]], [limits[2]["used_by"]] * 2)
        text = self.run_quota("--db", self.db)[1]
        self.assertEqual([text.count(f"  what used {name}, by list price") for name in ("Claude Code", "Codex")], [1, 1])
        for limit in limits[2:]:
            used = limit["used_by"]
            self.assertEqual((used["since"], used["until"]), (limit["starts"], limit["reading"]["at"][:-2] + "1Z"))
            for key in ("repo", "model", "role"):
                with redirect_stdout(io.StringIO()) as out:
                    cli.main(["report", "--db", str(self.db), "--since", used["since"], "--until", used["until"],
                              "--provider", limit["provider"], "--group-by", key, "--format", "json"])
                result = json.loads(out.getvalue())
                [whole] = result["summary"]["list_estimates"]
                expected = sorted(((round(float(price["known_max"]) / float(whole["known_max"]), 4), group["group"][key])
                                   for group in result["groups"] for price in group["list_estimates"]), reverse=True)
                self.assertEqual([(row["share"], row["name"]) for row in used[key]], expected)
                self.assertEqual(result["status"], used["status"])
        self.assertEqual([(m["model"], m["unpriced_events"]) for m in used["unpriced_models"]], [("gpt-invented", 1)])
        # By hand, in millionths of a dollar: 48,400 and 8,100.
        self.assertEqual(limits[2]["used_by"]["repo"][0], {"name": "shop-api", "share": 0.8566})
        # By hand: a 1.4M in the window less the 0.7M before it, b 0.5M, c 0.2M of a cheap model; output is 1% of it.
        self.assertEqual({row["name"]: row["share"] for row in used["repo"]}, {"shop-api": 0.5785, "billing": 0.4132, "docs": 0.0083})

    def test_where_there_are_none(self):
        """Fault: an error, an empty list, or shares of a window that ended, of hours, or without a logged use."""
        self.note(95, 41)
        self.note(95, 24, minutes=300, resets=START + 101 * HOUR)
        self.note(95, 5, "z.ai")
        for argv in ((), ("--provider", "anthropic")):  # No database.
            self.assertFalse([l for l in self.found(*argv)[0] if "used_by" in l])
        self.session("a", "docs", (50, 40, 1000))
        self.ingest()
        limits, err = self.shares()
        self.assertEqual(([used is not None for used in limits], err), ([False, False, True, False], ""))  # Only Codex has use.
        self.claude_use("e", "docs", (60, 5000))
        self.ingest()
        self.assertEqual([used is not None for used in self.shares()[0]], [True, False, True, False])
        self.assertEqual(self.shares(hours=170), ([None] * 3, ""))  # After the reset.
        self.assertNotIn("used_by", self.run_quota("--live", "--sessions", self.logs, "--format", "json")[1])
        self.assertNotIn("shares", self.run_quota("--db", self.db, "--provider", "z.ai")[1])

    def test_the_names_that_are_shown(self):
        """Fault: a name or the use of no repository is hidden without a word, a path is long or two look the same, a
        control character reaches the terminal, a small share is 0%, or a name that it cannot show is an error."""
        self.config["repo_aliases"].update({"/work/search": "sear\x1bch", "/work/docs": "/srv/one/docs", "/work/mobile": "/srv/two/docs"})
        for number, name in enumerate((*NAMES, "elsewhere")):  # The last one is no known repository.
            self.session(f"s{number}", name, (50 + number, 40, 100_000 * (9 - number)))
        self.session("small", "docs", (50, 40, 2_000), model="gpt-6.1-sol")
        for number in range(5):
            self.session(f"x{number}", "docs", (60, 40, 1_200), model=f"gpt-odd{number}\x1b\u00f1")
        self.ingest()
        text = self.run_quota("--db", self.db)[1]
        self.assertIn("    repository           shop-api 21%   billing 19%   one/docs 17%   sear?ch 14%   unattributed 7%   others 21%\n"
                      "    model                gpt-6.2-sol 100%   gpt-6.1-sol <1%\n    without a price      ", text)
        self.assertRegex(text, r"price      (gpt-odd\d\?\u00f1 \(1 event, 1\.2K tokens\); ){2}gpt-odd\d\?\u00f1 \(1 event, 1\.2K tokens\) and 2 more\n")
        self.assertEqual(len(self.shares()[0][0]["unpriced_models"]), 5)
        with mock.patch.object(cli.time, "time", lambda: START + 100 * HOUR), redirect_stdout(io.TextIOWrapper(io.BytesIO(), "ascii")) as out:
            cli.main(["quota", "--db", str(self.db)])
        out.seek(0)
        self.assertIn("?\\xf1 (1 event", out.read())

    def test_a_window_that_starts_after_its_reading(self):
        """Fault: a reset some seconds or a rounding late, over 7 days after the reading, takes the shares of every limit."""
        self.session("a", "docs", (50, 40, 1000))
        self.claude_use("e", "docs", (50, 5000))
        self.note(70, 0, resets=START + 70 * HOUR + WEEK * 60 + 300, how="typed")
        self.note(70, 1, "openai", "other", resets=START + 70 * HOUR + WEEK * 60 + 5)
        self.ingest()
        limits, err = self.shares()
        self.assertEqual(([bool(used) for used in limits], err), ([False, True, False], ""))

    def test_after_a_fall(self):
        """Fault: use from before the percentage fell passes for what used the new one."""
        self.claude_use("e", "docs", (50, 5000))
        self.note(55, 60)
        self.note(65, 5)
        self.ingest()
        self.assertEqual(self.shares(), ([None], ""))
        self.claude_use("f", "billing", (66, 5000))
        self.note(70, 9)
        self.ingest()
        [used], _ = self.shares()
        self.assertEqual((used["since"], used["repo"]), ("2026-12-22T19:00:00Z", [{"name": "billing", "share": 1.0}]))
        self.assertRegex(self.run_quota("--db", self.db)[1], r"\n  what used Claude Code since \w+ 2\d Dec \d\d:00, by list price \(an estimate")

    def test_what_the_shares_leave_out(self):
        """Fault: shares of a part, or without a total that crosses the start, pass for all; or a book without prices, for no use."""
        self.session("a", "docs", (50, 40, 1000))
        with open(self.logs / "rollout-a.jsonl", "a") as file:
            file.write("{damaged\n")
        totals = self.root / "totals.jsonl"
        totals.write_text(json.dumps({
            "key": "t", "provider": "openai", "provider_basis": "x", "client": "codex", "model": "gpt-6-luna", "repo": "docs", "run": "t",
            "agent": "t", "parent": None, "role": "lead", "role_basis": "x", "time_kind": "aggregate", "start": START - HOUR, "end": START + HOUR,
            "tokens": {"input_total": 100, "cache_read": 0, "cache_write": 0, "output_total": 10}}) + "\n")
        self.config["sources"].append({"name": "totals", "kind": "normalized", "roots": [str(totals)]})
        self.ingest()
        self.assertEqual(self.shares()[0][0]["status"], "partial")
        self.assertRegex(self.run_quota("--db", self.db)[1], r"\n    partial              1 record in 1 file could not be read .*, so some use may "
                         r"be missing.*\.\n    partial              1 aggregate crosses a date boundary and is withheld\.\n")
        self.config["sources"].pop()
        self.session("a", "docs", (50, 40, 1000))
        for prices, words in (({}, "1 event has no list price."),
                              ({"models": {**BOOK["models"], "gpt-6-luna": BOOK["models"]["claude-opus-5-6"]}}, "more than one unit")):
            self.config["prices"] = prices
            self.ingest()
            [used], _ = self.shares()
            self.assertEqual((used["repo"], words in used["notes"][0]), ([], True))
            self.assertIn("    not in the shares    ", self.run_quota("--db", self.db)[1])
            self.session("b", "docs", (51, 40, 1000), model="gpt-6-luna")

    def test_a_report_that_takes_long(self):
        """Fault: a long wait has no word, or a short one has it."""
        self.session("a", "docs", (50, 40, 1000))
        self.ingest()
        self.assertEqual(self.shares()[1], "")
        self.assertFalse([t for t in threads() if isinstance(t, Timer) and not t.finished.is_set()])
        said, real = Event(), quota.report
        with mock.patch.multiple(quota, PATIENCE=0, report=lambda *args: said.wait(30) and real(*args)), mock.patch.object(quota, "say", side_effect=lambda words: said.set()) as say:
            self.shares()
        say.assert_called_once_with("Reading the logged use, to show what used each weekly limit.")

    def test_a_damaged_or_older_database(self):
        """Fault: the limits, or the shares of the other provider, are lost with those that cannot be read."""
        self.session("a", "docs", (50, 40, 1000))
        self.claude_use("e", "docs", (60, 5000))
        self.note(95, 41)
        self.ingest()
        changes = (("UPDATE metadata SET value=json_replace(value,'$.prices.models.\"claude-opus-5-6\"',json('{}')) WHERE key='config'", "tiers", True),
                   ("UPDATE scopes SET data='{}'", "are required", False),
                   ("UPDATE scopes SET data='[]'", "not a mapping", False), ("DROP TABLE scopes", "no such table", False))
        for change, words, codex in changes:
            with closing(sqlite3.connect(self.db)) as db, db:
                db.execute(change)
            limits, err = self.shares()
            self.assertEqual([bool(used) for used in limits], [False, codex])
            self.assertRegex(err, f"What used Claude Code is not shown: .*{words}")
        with closing(sqlite3.connect(self.db)) as db, db:
            db.execute("UPDATE metadata SET value='2' WHERE key='schema_version'")
        shutil.copy(self.db, self.root / "home/history.sqlite")
        limits, err = self.found("--provider", "anthropic")
        self.assertEqual((len(limits), "What used the limits is not shown: An earlier version" in err), (1, True))

    def test_the_example_of_the_documentation(self):
        """Fault: the output changed and docs/commands.md shows the old one."""
        self.addCleanup(time.tzset)
        self.enterContext(mock.patch.dict(os.environ, TZ="UTC"))
        time.tzset()
        later = START + 199 * HOUR
        self.session("a", "shop-api", (60, None, 900_000), (81, 31, 2_100_000), resets=later)
        self.session("b", "shop-api", (84, None, 1_500_000), (90, 40, 4_300_000), resets=later)
        self.session("c", "billing", (105, 57, 2_600_000), resets=later)  # Thursday 24, 11:00.
        self.session("d", "elsewhere", (100, None, 800_000), resets=later, model="gpt-6.1-sol")
        self.claude_use("e", "shop-api", (20, 410_000), (90, 380_000))
        self.claude_use("f", "docs", (95, 260_000), model="claude-sonnet-5-6")
        self.ingest()
        for hours, percent in ((81.75, 54), (105.75, 63)):
            self.note(hours, percent, resets=START + 156 * HOUR)
        self.note(105.75, 24, minutes=300, resets=START + 108 * HOUR)
        section = (REPO / "docs/commands.md").read_text(encoding="utf-8").split("## How much of a limit is used")[1]
        self.assertEqual(self.run_quota("--db", self.db, hours=106)[:2], (0, section.split("```text\n")[1].split("```")[0]))


if __name__ == "__main__":
    unittest.main()
