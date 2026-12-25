"""The card of the weekly limits in the visual report. Every name and number is invented."""
from contextlib import closing, redirect_stderr, redirect_stdout
from datetime import datetime
from unittest import mock
import io
import json
import sqlite3

from test_quota import HOUR, RESETS, START
from test_quota_shares import SharesCase
from test_visual_page import Parts
from workflow_auditor import cli, visual

FIVE = dict(minutes=300, resets=START + 103 * HOUR)


def shown(moment):
    """2026-12-27T02:00:00Z as the page writes it, to the minute."""
    at = datetime.fromisoformat(moment)
    return f"{at:%a, %b} {at.day}, {at:%H:%M}"


class CardTests(SharesCase):
    def setUp(self):
        super().setUp()
        self.session("a", "shop-api", (-5, None, 700_000), (20, 10, 1_000_000), (40, 30, 1_400_000))
        self.session("b", "billing", (70, 30, 1_000_000), (99, 66, 1_900_000))
        self.ingest()

    def html(self, *argv, hours=100, tz="UTC"):
        out, err, path = io.StringIO(), io.StringIO(), self.root / "page.html"
        with redirect_stdout(out), redirect_stderr(err), mock.patch.object(cli.time, "time", lambda: START + hours * HOUR):
            self.assertEqual(cli.main(["html", "--db", str(self.db), "--output", str(path), "--tz", tz, *argv]), 0, err.getvalue())
        self.page = Parts(path.read_text())
        return json.loads(self.page.texts["scriptdata"]), err.getvalue()

    def card(self, *argv, **options):
        data, err = self.html(*argv, **options)
        self.assertEqual(err, "")
        return data["limits"]

    def claude(self, *readings, hours=100, **note):
        """The card's limit for these `(hours, used)` of Claude Code."""
        self.notes.write_text("")
        for at, used in readings:
            self.note(at, used, **note)
        return self.card(hours=hours)["week"][0]

    def test_the_figures_are_those_of_quota(self):
        """Fault: the card works out a percentage, a pace, a date or a share of its own, or for another moment."""
        self.claude_use("e", "shop-api", (60, 5000))
        self.claude_use("f", "docs", (30, 2000))
        self.ingest()
        for at, used in ((74, 40), (98, 47)):
            self.note(at, used)
        self.note(99.75, 24, **FIVE)
        self.note(30, 9, "z.ai", how="typed")
        data = self.html()[0]
        week, found = data["limits"]["week"], self.found("--db", self.db)[0]
        self.assertEqual([l["line"] for l in data["limits"]["lines"]], ["5-hour limit: 24% used, resets Thu, Dec 24, 09:00."])
        found = [l for l in found if l["window_minutes"] != 300]
        self.assertEqual([l["name"] for l in week], ["Claude Code", "Codex", "GLM"])
        for card, limit in zip(week, found, strict=True):
            self.assertEqual((card["used"], round(card["gone"], 1)), (limit["reading"]["used_percent"], limit["elapsed_percent_at_reading"]))
            self.assertIn(f"{abs(limit['points_over_even_pace']):.0f} points {'above' if limit['points_over_even_pace'] > 0 else 'below'}", card["state"])
            facts = {label: "".join(text) for label, *text in card["facts"]}
            self.assertEqual(facts["Resets"], shown(limit["resets"]))
            for label, key in (("This week’s pace", "window_average"), ("Last 24 hours’ pace", "last_24_hours")):
                date = (limit["runs_out"] or {}).get(key)
                self.assertEqual("Runs out" in facts.get(label, ""), bool(date))
                if date:  # To the nearest hour.
                    said = datetime.strptime(facts[label] + " 2026", "Runs out %a, %b %d, %H:%M %Y")
                    self.assertLessEqual(abs((said - datetime.fromisoformat(date).replace(tzinfo=None)).total_seconds()), HOUR / 2)
        shares = [{(data["repos"][i]["name"] if i is not None else None): round(share, 4) for i, share in tool["by"]} for tool in data["limits"]["shares"]]
        self.assertEqual(shares, [{row["name"]: row["share"] for row in limit["used_by"]["repo"]} for limit in found if "used_by" in limit][:2])
        self.assertEqual(sorted(map(len, shares)), [2, 2])

    def test_each_state(self):
        """Fault: a state looks like another one, gives a date it must not give, or keeps silent about why there is none."""
        def said(limit):
            return limit["kind"], limit["due"], limit["state"], [label for label, *_ in limit["facts"]], limit["lines"]
        dates, early = ["Resets", "This week’s pace", "Last 24 hours’ pace", "Read"], ["Too early for a run-out date: it takes 10% used and 24 hours of the week."]
        self.assertEqual(said(self.claude((70, 38), (99, 40))), ("below", None, "19 points below an even pace", dates, []))
        self.assertEqual(said(self.claude((75, 50), (99, 80))), ("above", "runs out Thu, Dec 24", "21 points above an even pace", dates, []))  # The first of two.
        self.assertEqual(said(self.claude((99, 100))), ("up", "used up until Sun, Dec 27", "Used up", ["Resets", "Read"], []))
        self.assertEqual(said(self.claude((40, 30))), ("old", "runs out Fri, Dec 25", "Old reading, 6 points above then", dates, []))
        self.assertEqual(said(self.claude((40, 60)))[:2], ("old", "may be used up by now"))
        self.assertEqual(said(self.claude((10, 4))), ("old", None, "Old reading, on an even pace then", ["Resets", "Read"], early))
        self.assertEqual(said(self.claude((60, 50), (99, 20))), ("below", None, "39 points below an even pace", ["Resets", "Read"], [
            "The percentage fell Thu, Dec 24, 05:00: a reset given early, or another account with the same reset, or an old value from an idle session; so no run-out date."]))
        ended = self.claude((99, 80), hours=170)
        self.assertEqual((ended["used"], *said(ended)[:3]), (None, "reset", None, "Not known since the reset"))
        self.assertIn(["Last reading", "80%, before the reset"], ended["facts"])

    def test_credits_and_another_window(self):
        """Fault: the open card leaves out the credits, or that the log shows a second window."""
        with closing(sqlite3.connect(self.db)) as db, db:
            source = db.execute("SELECT id FROM sources").fetchone()[0]
            db.executemany("INSERT INTO quota VALUES (?,?,?,'codex',10080,?,?,?)", [
                (source, 90, START + 50 * HOUR, 30, RESETS, "40"), (source, 91, START + 99 * HOUR, 66, RESETS, "32.5"),
                (source, 92, START + 90 * HOUR, 28, RESETS + 30 * HOUR, None)])
        self.assertEqual(self.card()["week"][0]["lines"], ["Credits: balance 32.5, read 60 min before this report; at least 7.5 spent this week.",
                                                           "Also seen: 28%, resets Mon, Dec 28, 08:00; another account, or a limit that was reset early."])

    def test_the_icon_and_the_warning_rest_on_one_threshold(self):
        """Fault: 4.9998 points warn or are called 5, the two disagree, or the open card hides the date."""
        for hours, used, kind, due, state in ((84, 55, "above", "runs out Sat, Dec 26", "5 points above an even pace"),
                                              (84 + 1 / HOUR, 55, "even", None, "On an even pace, 4 points above"),
                                              (84, 45, "below", None, "5 points below an even pace"),
                                              (84 - 1 / HOUR, 45, "even", None, "On an even pace, 4 points below")):
            limit = self.claude((hours, used), hours=85)
            self.assertEqual((limit["kind"], limit["due"], limit["state"], "Runs out " in limit["facts"][1]), (kind, due, state, used > 50))

    def test_it_is_all_only_at_100(self):
        """Fault: 99.6% used looks used up, or a week with an hour left looks over."""
        limit = self.claude((167.5, 99.6), hours=167.6)
        self.assertEqual((limit["used"], limit["kind"], limit["week"]), (99, "even", "99% of the week gone"))
        self.assertEqual(self.claude((99, 100))["used"], 100)

    def test_what_used_them(self):
        """Fault: two columns with one heading, a heading that hides its start, a column of another tool, or a rest or a
        model without a price that is left out."""
        for n, repo in enumerate(("docs", "search", "mobile", "tools")):
            self.session(f"r{n}", repo, (80, None, 90_000 + n * 10_000))
        self.session("x", "docs", (81, None, 5_000), model="gpt-invented")
        self.claude_use("e", "shop-api", (60, 5000), (95, 700))
        self.ingest()
        self.note(97, 47)
        for hours, used in ((60, 30), (90, 12), (98, 15)):
            self.note(hours, used, limit="Fable")
        for options, name in (((), "Fable"), (("--hide-names",), "Limit 1")):
            data = self.html(*options)[0]
            shares = data["limits"]["shares"]
            self.assertEqual([(l["name"], l["since"], "label" in l and data["limits"]["names"][l["label"]]["name"]) for l in shares], [
                ("Claude Code", "", False), ("Claude Code", ", since Wed, Dec 23, 20:00", name), ("Codex", "", False)])
            self.assertEqual([data["tools"][l["tool"]]["name"] for l in shares], ["Claude Code", "Claude Code", "Codex"])
        used = next(l for l in self.found("--db", self.db)[0] if l["provider"] == "openai")["used_by"]["repo"]
        *first, (nobody, others) = shares[-1]["by"]
        self.assertEqual((nobody, len(first) < len(used)), (None, True))
        self.assertAlmostEqual(others, sum(row["share"] for row in used[len(first):]), 3)
        self.assertEqual(shares[-1]["notes"], ["1 event has no list price (gpt-invented)."])

    def test_only_a_page_of_today(self):
        """Fault: a page of the past shows today's limits, or one that ends later than now has none."""
        for until, there in (("2026-12-24T05:59:59Z", False), ("2026-12-24T06:00:00Z", False), ("2026-12-24T06:00:01Z", True)):
            self.assertEqual("limits" in self.html("--until", until)[0], there, until)

    def test_without_a_weekly_limit_the_page_is_as_before(self):
        """Fault: an empty card or its tab, a warning, or another figure moved."""
        with_card = self.html()[0]
        with closing(sqlite3.connect(self.db)) as db, db:
            db.execute("DELETE FROM quota")
        self.note(98, 24, **FIVE)
        data, err = self.html()
        self.assertEqual(err, "")
        del with_card["limits"]
        self.assertEqual(data, with_card)

    def test_it_never_stops_the_page(self):
        """Fault: damaged notes, a database without the table or an odd reading ends `html`, or nothing says so."""
        self.note(98, 47)
        with open(self.notes, "a") as file:
            file.write("{damaged\n")
        data, err = self.html()
        self.assertEqual((len(data["limits"]["week"]), err.count("\n")), (2, 1))
        self.assertIn("Skipped 1 damaged row", err)
        self.notes.unlink()
        for fault in ("UPDATE quota SET used = 9e999", "UPDATE quota SET resets_at = 9e15",
                      "UPDATE quota SET resets_at = 253402300799", "ALTER TABLE quota RENAME TO other"):
            with closing(sqlite3.connect(self.db)) as db, db:
                db.execute(fault)
            data, err = self.html(tz="Pacific/Kiritimati")  # Where the last second of UTC has no date.
            self.assertEqual(("limits" in data, err.count("\n")), (False, 1), (fault, err))

    def test_a_fault_of_the_program_is_not_a_reading(self):
        """Fault: what works out the shares fails, and the page only says that a reading is wrong."""
        with mock.patch.object(visual, "shares_of", side_effect=TypeError), self.assertRaisesRegex(AssertionError, "2 != 0 .*TypeError"):
            self.html()  # The command says it and ends with 2.

    def test_names(self):
        """Fault: the name of a limit becomes markup, or --hide-names keeps it or drops the card."""
        self.html()
        tags, hostile = self.page.tags, "</script><img src=x onerror=alert(1)>"
        with closing(sqlite3.connect(self.db)) as db, db:
            db.execute("UPDATE quota SET limit_id = ?", (hostile,))
        card = self.card()
        self.assertEqual((self.page.tags, card["names"][card["week"][0]["label"]]["name"]), (tags, hostile))
        card = self.card("--hide-names")
        self.assertEqual((len(card["week"]), card["names"][0]["name"]), (1, "Limit 1"))
        self.assertNotIn("onerror", (self.root / "page.html").read_text())

    def test_the_zone_of_the_page(self):
        """Fault: the card gives its times in another zone than the page."""
        self.assertEqual([self.card(tz=tz)["week"][0]["facts"][0][1] for tz in ("UTC", "America/New_York")], ["Sun, Dec 27, 02:00", "Sat, Dec 26, 21:00"])
