"""`quota --past`: the weekly windows that ended, worked out by hand. Every number and name is invented."""
from contextlib import closing
from pathlib import Path
import hashlib
import json
import os
import re
import sqlite3
import time
import unittest

from test_quota import HOUR, RESETS, START, WEEK, QuotaCase, row
from workflow_auditor.quota_notes import KEYS
from workflow_auditor.quota import limits, text as quota_text
from workflow_auditor.quota_past import text, windows
from workflow_auditor.quota_readings import QuotaReadings

DOCS = Path(__file__).resolve().parent.parent / "docs" / "commands.md"
LATER = RESETS + 1000 * HOUR


def past(*rows, now=LATER, count=9):
    return windows(rows, now, count)


def one(*rows):
    [found] = past(*rows)
    return found


def figures(window):
    return window["reading"]["used_percent"], window["left_percent_at_most"]


def claude(hours, used, resets=RESETS, source="status_line"):
    return row(hours, used, resets, provider="anthropic", limit=None)[:7] + (source,)


def example():
    """One of each case; that of docs/commands.md."""
    def week(resets, *readings):  # Hours from START; the readings are hours before the reset.
        return [row(resets - before, used, START + resets * HOUR) for before, used in readings]
    return [*week(168, (120, 40), (31, 64)), *week(90, (120, 20), (95, 35)), *week(-52, (100, 50), (40, 90)),
            *week(-500, (150, 60), (50, 100)),
            *(claude(at, used, RESETS - 10 * HOUR) for at, used in ((20, 55), (30, 25), (119, 39), (120, 40)))]


class LocalCase(unittest.TestCase):
    def setUp(self):
        zone = os.environ.get("TZ")
        self.addCleanup(lambda: (os.environ.pop("TZ") if zone is None else os.environ.update(TZ=zone), time.tzset()))
        os.environ["TZ"] = "<-03>3"
        time.tzset()


class WindowTests(LocalCase):
    def test_the_example_of_the_docs(self):
        """Fault: a form that differs from the one worked by hand and shown in the docs, or a line past 80 columns."""
        found = past(*example(), now=RESETS + 24 * HOUR, count=4)
        for window, after, repos, models in ((found[0], 0.0, (("shop-api", 0.77), ("docs", 0.23)), (("claude-opus-5-6", 0.81), ("claude-sonnet-5-6", 0.19))),
                                             (found[1], 0.22, (("shop-api", 0.52), ("billing", 0.3), ("docs", 0.18)), (("gpt-6.2-sol", 1.0),))):
            window.update(logged_after_reading=after, used_by={
                "status": "ready", "unpriced_models": [], "notes": [], "accounts_note": None,
                **{key: [{"name": name, "share": share} for name, share in rows] for key, rows in (("repo", repos), ("model", models))}})
        words = text(found, logged=True)
        self.assertIn(f"```text\n{words}```\n", DOCS.read_text(encoding="utf-8"))
        self.assertLessEqual(max(map(len, words.splitlines())), 80)

    def test_the_widest_lines(self):
        """Fault: a long date or a percentage of three digits goes past 80 columns."""
        end = START - 72 * HOUR  # Days of two digits.
        rows = [claude(-100, 100, end, "typed"), claude(-99, 60, end, "typed"), claude(-85, 104, end + 150 * HOUR), claude(-70, 105, end + 150 * HOUR),
                claude(-60, 106, end, "typed"), claude(-900, 99.7, end - 700 * HOUR)]
        words = text(past(*rows))
        self.assertLessEqual(max(map(len, words.splitlines())), 80, words)
        for part in ("rose after that", "no use read", "99% used: at most 1% was left", "a value typed wrong or an old value from an idle session"):
            self.assertIn(part, words.replace("\n", " "))

    def test_long_names_and_values_that_jumped(self):
        """Fault: a long name of a limit, or a jump to 100%, goes past 80 columns."""
        end, long = START - 72 * HOUR, "_".join(["abcdefghijklmnopqrst123"] * 5)
        rows = [claude(-100, 100, end), claude(-99, 60, end), claude(-98, 100, end), row(-100, 5, end, limit=long)]
        rows += [(*r[:2], "Weekly limit of the largest model we use", *r[3:]) for r in rows[:3]]
        words = text(past(*rows))
        self.assertLessEqual(max(map(len, words.splitlines())), 80, words)
        self.assertIn(long, words.replace("\n  ", ""))
        for part in ("of the largest model we use), weekly windows that ended", "  jumped               to 100% after"):
            self.assertIn(part, words.replace("\n  ", " "))

    def test_never_left_without_at_most(self):
        """Fault: "29% left" passes for a fact; a part of a point is cut off, and "at most" is false; the two
        figures add up to more than 100; or the footer does not tell of a reset after the last reading, or does when none can be."""
        for used, words in ((71, "71% used: at most 29% was left"), (71.6, "71% used: at most 29% was left"), (99, "at most 1% was left"), (99.7, "99% used: at most 1% was left")):
            shown = text([one(row(100, used))])
            self.assertIn(words, shown)
            self.assertNotIn("means", shown)
            self.assertEqual(shown.count("\nIf a reset came early after the last reading, more was left.\n"), 1)
            self.assertEqual(len(re.findall("% was left", shown)), len(re.findall("at most [0-9]+% was left", shown)))
        for rows in ((row(168, 71),), (row(50, 80), row(61, 100, RESETS + 60 * HOUR), row(228, 100, RESETS + 60 * HOUR))):
            self.assertNotIn("more was left", text(past(*rows)))

    def test_jitter_and_nothing_used(self):
        """Fault: a reset that moves some seconds splits a window; one at 0%, which slides, is listed or cuts another short."""
        found = past(row(50, 41, RESETS + 6), row(51, 40, RESETS - 590), row(52, 42), *(row(60 + i, 0, RESETS + (60 + i) * HOUR) for i in range(3)))
        self.assertEqual([(*figures(w), w["resets"], w["other_window_from"]) for w in found], [(42, 58, RESETS, None)])
        self.assertEqual(figures(one(row(50, 60), row(60, 0))), (0, 100))  # It was used, then fell.

    def test_only_weeks_that_ended(self):
        """Fault: the current window, a window of hours or more than N of a limit are listed, or two limits share one."""
        rows = [row(50, 40), row(50, 30, minutes=300, resets=START + 51 * HOUR), row(-50, 20, START), row(-250, 10, START - 200 * HOUR),
                row(-50, 70, START, limit="codex_other"), claude(-50, 80, START)]
        self.assertEqual([w["resets"] for w in past(*rows[:2], now=RESETS - 1)], [])
        self.assertEqual([w["resets"] for w in past(*rows[:2], now=RESETS)], [RESETS])
        self.assertEqual([(w["provider"], w["limit"], figures(w)[0]) for w in past(*rows, count=2)],
                         [("anthropic", None, 80), ("openai", "codex", 40), ("openai", "codex", 20), ("openai", "codex_other", 70)])

    def test_readings_after_the_reset(self):
        """Fault: a late reading gives a negative distance, or its old value passes for a fall and more was left."""
        found = one(row(100, 60), row(150, 71), row(170, 71))
        self.assertEqual((found["hours_unread"], figures(found)), (0, (71, 29)))
        self.assertRegex(text([found]), "last read +until the reset")
        found = one(row(100, 60), row(150, 71), row(170, 60))
        self.assertEqual((found["hours_unread"], figures(found), found["falls"]), (18, (71, 29), []))

    def test_used_up(self):
        """Fault: the time is that of the last reading, or of a meter before a fall."""
        found = one(row(50, 99), row(60, 100), row(70, 100), row(160, 100))
        self.assertEqual((found["used_up_at"], figures(found)), (START + 60 * HOUR, (100, 0)))
        self.assertRegex(text([found]), "100% used: nothing was left\n    used up +by Tue 22 Dec 11:00, 4 days before the reset")
        found = one(row(50, 100), row(60, 20))
        self.assertEqual((found["used_up_at"], figures(found)), (None, (20, 80)))
        found = one(row(100, 90), row(169, 100))
        self.assertEqual((found["used_up_at"], figures(found)), (None, (100, 0)))
        self.assertRegex(text([found]), "used up +first read after the reset\n")

    def test_a_fall(self):
        """Fault: the use before a fall is added, taken for the use of the week, or not said."""
        found = one(row(50, 80), row(60, 20), row(70, 19))
        self.assertEqual((figures(found), found["falls"]), ((20, 80), [{"at": START + 60 * HOUR, "from_percent": 80, "to_percent": 20}]))
        self.assertIn("from 80% to 20% on Tue 22 Dec 11:00", text([found]))
        self.assertIn("not in\nthe percentage.\n", text([found]))
        self.assertNotIn("idle", text([found]))  # Codex writes no old value.

    def test_a_fall_with_no_rise_after_it(self):
        """Fault: an idle session's old value, read last, is stated as the use; or a value that rose since is not."""
        for values, words in (((20, 40, 60, 40), "read 40%: at most 60% was left"), ((60, 40, 39), "read 40%: at most 60% was left"),
                              ((80, 40, 41, 20), "read 20%: at most 80% was left"),
                              ((60, 40, 41), "41% used: at most 59% was left"), ((20, 40), "40% used: at most 60% was left")):
            self.assertIn(f"  {words}\n", text([one(*(claude(50 + i, value) for i, value in enumerate(values)))]), values)

    def test_the_causes_come_from_every_reading(self):
        """Fault: a value typed wrong, or the typed reset of the other window, is not named, since a later reading is not typed."""
        self.assertIn("a value typed wrong or an old", text([one(claude(50, 90, source="typed"), claude(60, 20))]))
        cut = past(claude(50, 90), claude(60, 5, RESETS + 50 * HOUR, "typed"))[1]
        self.assertIn("another account or a value typed wrong: what", text([cut]).replace("\n", " "))

    def test_a_jump_after_a_fall(self):
        """Fault: after 80% fell to 20%, an idle session's 80% makes "at most 20% was left"; or steps of use, a reading above
        both values, a typed one or a lower one after it leave a true figure hidden."""
        for values, to, expected in (((80, 20, 80), 80, (80, None)), ((70, 80, 20, 21, 22, 70), 70, (70, None)), ((80, 20, 40), 40, (40, None)),
                                     ((80, 20, 80, 80), 80, (80, None)), ((80, 20, 40, 20), None, (20, 80)), ((80, 20, 40, 60), 60, (60, None)),
                                     ((80, 20, 80, 21), None, (21, 79)), ((80, 20, 80, 81), None, (81, 19)), ((80, 20, 40, 41), None, (41, 59)),
                                     ((30, 60, 30, 61), None, (61, 39)), ((80, 20, 22, 24), None, (24, 76)), ((20, 40), None, (40, 60)),
                                     ((60, 20, 61, 58, 61), 61, (61, None))):
            found = one(*(claude(50 + 25 * i / 6, value) for i, value in enumerate(values)))
            self.assertEqual((found["jumped_to"], figures(found)), (to, expected), values)
            self.assertEqual(f"read {expected[0]}%: what was left is unknown\n    jumped               to {to}% after a fall" in text([found]), to is not None)
        for last in ((60, 40), (61, 40)):
            self.assertEqual(figures(one(claude(50, 80), claude(51, 20), claude(60, 40), claude(*last, source="typed"))), (40, 60))
        self.assertEqual(figures(one(claude(50, 80), claude(51, 20), claude(60, 40, source="typed"))), (40, 60))
        self.assertEqual(one(*(row(50 + i, value) for i, value in enumerate((80, 50, 20, 50))))["jumped_to"], 50)
        found = one(row(50, 100), row(51, 1), row(52, 100))
        self.assertEqual((found["jumped_to"], found["used_up_at"], figures(found)), (100, None, (100, None)))
        self.assertEqual(one(row(50, 80), row(51, 20), row(52, 79))["jumped_to"], 79)  # The other account, some points lower.
        for values in ((30, 80, 20, 30), (20, 10, 12, 14, 16, 18, 20)):  # Codex: no old values; and steps that use makes.
            found = one(*(row(50 + i, value) for i, value in enumerate(values)))
            self.assertEqual((found["jumped_to"], figures(found)), (None, (values[-1], 100 - values[-1])))

    def test_a_week_thinned_by_the_cut_of_the_notes(self):
        """Fault: of rows a day apart, a rise after a fall passes for a certain figure though it can be an old value, or for
        an old value though the row before it shows that use made it."""
        day = [claude(10, 30), claude(34, 60), claude(35, 2), claude(58, 21), claude(82, 47)]
        self.assertEqual((one(*day)["jumped_to"], figures(one(*day))), (47, (47, None)))
        self.assertEqual(figures(one(*day, claude(81.9, 46))), (47, 53))

    def test_many_falls(self):
        """Fault: values that alternate print a line for each fall, or the JSON holds them all or loses their number."""
        for pairs, times, kept in ((2, "2 times, Tue 22 Dec 00:01 to Tue 22 Dec 00:03", 2), (30, "30 times, Tue 22 Dec 00:01 to Tue 22 Dec 00:59", 20)):
            found = one(*(row(49 + i / 60, (60, 1)[i % 2]) for i in range(2 * pairs)))
            self.assertEqual((found["falls_count"], len(found["falls"])), (pairs, kept))
            self.assertEqual(re.findall("fell +(.+)", text([found])), [times])

    def test_another_window_before_the_reset(self):
        """Fault: a window cut short says what was left; a late session's old value passes for use or for a fall; or
        true use after the other began does not show."""
        other = row(61, 3, START + 60 * HOUR + 168 * HOUR)
        for late, high, rose in (((), 80, False), ((row(70, 80),), 80, False), ((row(70, 60),), 80, False), ((row(60.1, 60),), 80, False),
                                 ((row(60.1, 81),), 81, False), ((row(60.1, 81), row(70, 81)), 81, False),  # At 60.1 h, an answer under way.
                                 ((row(70, 80.4),), 80.4, False), ((row(70, 85), row(71, 70)), 85, True)):
            newer, found = past(row(50, 80), other, *late)
            self.assertEqual((figures(found), found["other_window_from"], found["rose_after_other"], found["falls"]),
                             ((high, None), START + 60 * HOUR, rose, []), late)
            self.assertEqual((figures(newer), newer["other_window_from"], newer["rose_after_other"]), ((3, 97), None, None))
            words = text([found])
            self.assertNotIn("% was left", words)
            self.assertIn(f"read {high:.0f}%; another began 22 Dec 11:00\n" + "    rose after that      so this window was still in use\n" * rose + "Another", words)
        self.assertIsNone(past(other, row(60.1, 80), row(71, 90))[1]["rose_after_other"])  # Nothing to rise from.
        found = past(row(50, 80), other, row(70, 81), row(75, 81))[1]
        self.assertEqual((found["rose_after_other"], found["reading"]["at"]), (True, START + 75 * HOUR))
        for late in ((60,), (80,), (20, 60)):  # After a fall, what was read before it is old too.
            found = past(row(50, 80), row(55, 20), other, *(row(70 + i, value) for i, value in enumerate(late)))[1]
            self.assertEqual((figures(found), found["falls_count"], found["rose_after_other"]), ((20, None), 1, False), late)
        self.assertEqual([w["other_window_from"] for w in past(claude(50, 80), claude(170, 3, RESETS + 168 * HOUR - 60))], [None] * 2)  # The next week.

    def test_the_first_of_the_other_windows(self):
        """Fault: with several, the last one that began is named."""
        found = past(row(50, 80), row(61, 3, RESETS + 60 * HOUR), row(99, 4, RESETS + 98 * HOUR))
        self.assertEqual([w["other_window_from"] for w in found], [None, START + 98 * HOUR, START + 60 * HOUR])

    def test_a_gap(self):
        """Fault: a week without a reading is hidden or invented, or is told of windows that nearly touch."""
        for hours, gap in ((335, False), (336, True)):  # The newer window starts `hours` − 168 after the older one's reset.
            words = text(past(claude(50, 80), claude(hours + 10, 3, RESETS + hours * HOUR - 60)))
            self.assertEqual("no use read: what was left is unknown" in words, gap)
        self.assertEqual(len(past(claude(50, 80), claude(400, 3, RESETS + 336 * HOUR))), 2)


def of(session, *readings, resets=RESETS):
    """`(hours, used)` of a session of that name; its account is the number in ACCOUNTS."""
    return [row(hours, value, resets, session=session) for hours, value in readings]


ACCOUNTS = {"codex_log:one": 1, "codex_log:two": 2, "codex_log:three": 3}


class AccountTests(LocalCase):
    def found(self, *groups, count=9):
        return windows([r for group in groups for r in group], LATER, count, ACCOUNTS)

    def test_the_account_of_a_window(self):
        """Fault: a few readings of a session that went on after a change split a window or take it; readings at 0%, or
        those of a tie, name an account."""
        for groups, expected in (((of("one", (50, 5), (51, 6)), of("two", (52, 7))), 1), ((of("one", (50, 5)), of("two", (52, 7))), None),
                                 ((of("one", (40, 0), (41, 0)), of("two", (52, 1))), 2), ((of("old", (50, 5), (51, 6), (52, 7)), of("two", (53, 8))), 2),
                                 ((of("old", (50, 5)),), None), ((of("one", (50, 5)), of("two", (51, 6)), of("three", (52, 7), (53, 8))), 3)):
            [window] = self.found(*groups)
            self.assertEqual(window["account"], expected)

    def test_what_another_window_says(self):
        """Fault: an early reset passes for another account or the reverse; a window that goes on while another account
        works loses its figure; the account that began it is stated as known; one that was not read again has one; or an unknown account names one cause."""
        first, cut, left = of("one", (50, 80)), RESETS + 60 * HOUR, "% used: at most {}% was left"
        for groups, words, figure, whose in (
                ((of("one", (61, 3), resets=cut),), "read 80%; probably reset 22 Dec 11:00", None, 1),
                ((of("two", (61, 3), resets=cut),), "read 80%; account 2 began 22 Dec 11:00", None, 2),
                ((of("two", (61, 3), resets=cut), of("one", (60.1, 80))), "read 80%; account 2 began 22 Dec 11:00", None, 2),
                ((of("two", (61, 3), resets=cut), of("one", (70, 85))), "85" + left.format(15), 15, 2),
                ((of("two", (61, 3), resets=cut), of("one", (70, 100))), "100% used: nothing was left", 0, 2),
                ((of("two", (61, 3), resets=cut), of("one", (55, 100))), "100% used: nothing was left", 0, 2),
                ((of("two", (61, 3), resets=cut), of("one", (90, 20))), "read 20%: at most 80% was left", 80, 2),  # A fall, as in any other.
                ((of("old", (61, 3), resets=cut),), "read 80%; another began 22 Dec 11:00", None, None),
                ((of("old", (61, 3), resets=cut), of("one", (70, 80))), "read 80%; another began 22 Dec 11:00", None, None),
                ((of("two", (61, 3), resets=cut), of("old", (99, 4), resets=RESETS + 98 * HOUR)), "read 80%; another began 24 Dec 01:00", None, None),
                ((of("old", (61, 3), resets=cut), of("one", (51, 9), (52, 80))), "read 80%; another began 22 Dec 11:00", None, None),
                ((of("two", (61, 3), resets=cut), of("one", (99, 4), resets=RESETS + 98 * HOUR)), "read 80%; probably reset 24 Dec 01:00", None, 1),
                ((of("one", (61, 3), resets=cut), of("one", (70, 85))), "read 85%; another began 22 Dec 11:00\n    rose after that", None, 1)):
            found = self.found(first, *groups)
            window = next(w for w in found if w["resets"] == RESETS)
            self.assertEqual((window["left_percent_at_most"], window["other_window_account"]), (figure, whose), words)
            self.assertIn(words, text(found))
            notes = text([window]).replace("\n", " ")
            self.assertEqual([note in notes for note in ("Probably reset: sessions of the same account began", "Where sessions of another account began", "Another window before")],
                             ["probably reset" in words, "account 2 began" in words, "another began" in words], words)
        found = self.found(of("one", (50, 100)), of("one", (61, 3), resets=cut))
        self.assertIn("read 100%; probably reset 22 Dec 11:00", text(found))
        self.assertLessEqual(max(map(len, text(found).splitlines())), 80)
        found = self.found(of("one", (50, 80), (51, 9), (71, 80)), of("two", (61, 3), resets=cut))
        self.assertIn("read 80%: what was left is unknown\n    jumped", text(found))

    def test_a_block_for_each_account(self):
        """Fault: accounts share a block or its count, a line passes 80 columns, or an account is named where none is
        known or for Claude Code."""
        rows = [*of("two", (50, 100)), *of("one", (50, 100), resets=RESETS + 24 * HOUR), *of("two", (-300, 20), resets=START - 200 * HOUR),
                *of("old", (-500, 30), resets=START - 400 * HOUR), *of("old", (-900, 40), resets=START - 800 * HOUR), claude(50, 7), claude(-900, 7, START - 800 * HOUR)]
        words = text(self.found(rows))
        self.assertLessEqual(max(map(len, words.splitlines())), 80, words)
        self.assertEqual(re.findall("^(.+), weekly", words, re.M), ["Claude Code", "Codex, account 1", "Codex, account 2", "Codex, account not recorded"])
        self.assertEqual((words.count("no use of account 2 read: left unknown"), words.count("no use read: what")), (1, 1))
        self.assertLess(words.index("no use read: what"), words.index("Codex"))
        self.assertEqual([(w["account"], w["limit"]) for w in self.found(rows, count=1)],
                         [(None, None), (1, "codex"), (2, "codex"), (None, "codex")])
        words = text(self.found([r for r in rows if r[7][-3:] == "old"]))
        self.assertEqual((words.count("Codex, weekly windows that ended"), words.count("no use read")), (1, 1))

    def test_two_resets_close_to_each_other(self):
        """Fault: two windows whose resets differ by minutes, read in turns, pass for one that falls; or a reset that
        drifts, moves some seconds, or was typed, makes two."""
        turns = [(45, 4), (3, 420), (45, 0), (3, 415)]
        found = past(*(row(50 + i, value, RESETS + late) for i, (value, late) in enumerate(turns)))
        self.assertEqual([(w["resets"], *figures(w), w["falls_count"], w["other_window_from"]) for w in found],
                         [(RESETS + 415, 3, 97, 0, None), (RESETS, 45, 55, 0, None)])
        for moves in ((0, 420, 0), (0, 420, 420, 0), (0, 100, 200, 300, 400, 500), (0, 6, 0, 6, 0, 6, 0)):
            self.assertEqual(len(past(*(row(50 + i, 5 + i, RESETS + late) for i, late in enumerate(moves)))), 1, moves)
        typed = [row(50 + i, 5 + i, RESETS + (i % 2) * 300)[:7] + (("codex_log:a", "typed")[i % 2],) for i in range(6)]
        self.assertEqual(len(past(*typed)), 1)

    def test_more_than_two_resets_close_to_each_other(self):
        """Fault: of three windows read in turns two pass for one, so an account is hidden; or many never end."""
        for last in (600, 550):  # The widest gap is the second one, then the first.
            turns = [row(50 + i, value + i // 3, RESETS + late, session=session)
                     for i, (session, value, late) in enumerate((("one", 48, 0), ("two", 1, 300), ("three", 70, last)) * 3)]
            self.assertEqual([(w["account"], w["resets"] - RESETS, *figures(w), w["falls_count"]) for w in self.found(turns)],
                             [(1, 0, 50, 50, 0), (2, 300, 3, 97, 0), (3, last, 72, 28, 0)])
        self.assertEqual([(l["account"], l["reading"]["used_percent"]) for l in limits(turns, START + 70 * HOUR, ACCOUNTS)], [(1, 50), (2, 3), (3, 72)])
        self.assertEqual(len(past(*(row(50 + i, 5, RESETS + i % 9 * 61) for i in range(36)))), 9)


class CommandTests(QuotaCase):
    def both(self, second="b-id"):
        """Two accounts with an open window each, and a week before with no account."""
        self.rollout("old", (-50, 30), resets=START)
        self.rollout("a", (50, 40), (51, 90), creator_account_id="a-id")
        self.rollout("b", (60, 1), (99, 20), resets=RESETS + 60 * HOUR, **({"creator_account_id": second} if second else {}))
        self.ingest()

    def quota(self, *argv, hours=100):
        code, out, err = self.run_quota("--db", self.db, *argv, hours=hours)
        self.assertEqual((code, err), (0, ""))
        return json.loads(out) if "json" in argv else out

    def test_a_card_for_each_account(self):
        """Fault: with two accounts one open window hides behind the other, or an ended one gets a card; or with one
        account known, or none, anything changes."""
        self.both()
        words = self.quota()
        self.assertEqual(re.findall("^(Codex.*limit)  ([0-9]+)% used", words, re.M), [("Codex, account 1, weekly limit", "90"), ("Codex, account 2, weekly limit", "20")])
        self.assertEqual((words.count("also seen"), words.count("not recorded")), (0, 0))
        self.assertEqual([(l["account"], l["other_windows"]) for l in self.quota("--format", "json")["limits"]], [(1, []), (2, [])])
        self.assertEqual([l["account"] for l in self.quota("--format", "json", hours=170)["limits"]], [2])
        self.assertEqual(re.findall("^Codex.*ended$", self.quota("--past", hours=170), re.M),
                         [f"Codex, account {name}, weekly windows that ended" for name in ("1", "not recorded")])
        seen = {}
        for second in ("a-id", None):
            self.both(second)
            seen[second] = [self.quota(*form, hours=h) for form in ((), ("--format", "json"), ("--past",), ("--past", "--format", "json")) for h in (100, 170)]
        self.assertEqual(seen["a-id"], seen[None])
        self.assertNotIn("account", seen[None][2]["limits"][0])
        self.assertIn("90%, resets", seen[None][0])
        self.assertNotIn("account 1", str(seen))

    def test_windows_beside_those_of_an_account(self):
        """Fault: a second window of the same account passes for another account, or one of no known account is hidden."""
        self.both()
        self.rollout("c", (98, 5), resets=RESETS + 70 * HOUR, creator_account_id="b-id")
        self.rollout("d", (97, 6), resets=RESETS + 80 * HOUR)
        self.ingest()
        (self.root / "home").mkdir(exist_ok=True)
        (self.root / "home" / "quota.jsonl").write_text(json.dumps(dict(zip(KEYS, (START, "anthropic", None, WEEK, 64, RESETS, "status_line")))) + "\n")
        claude, *found = self.quota("--format", "json")["limits"]
        self.assertNotIn("account", claude)
        self.assertEqual([(l["account"], l["reading"]["used_percent"], [(o["account"], o["used_percent"]) for o in l["other_windows"]]) for l in found],
                         [(1, 90, []), (2, 20, [(2, 5), (None, 6)])])
        words = self.quota()
        self.assertIn("\nClaude Code, weekly limit  ", "\n" + words)
        self.assertRegex(words, "also seen +5%, resets .*; probably reset early: sessions of the same account\n")
        self.assertRegex(words, "also seen +6%, resets .*; another account, or a limit that was reset early\n")

    def test_only_a_hash_of_the_account_is_kept(self):
        """Fault: the id reaches the database, an odd one stops the file, or a fork takes the account of its parent."""
        secret = "not-to-be-stored"
        self.rollout("a", (50, 40), creator_account_id=secret, creator_user_id="user-0123456789abcdef")
        for name, odd in (("b", 5), ("c", [secret]), ("d", ""), ("e", "\ud800")):
            self.rollout(name, (50, 40), creator_account_id=odd)
        parent = json.dumps({"type": "session_meta", "payload": {"id": "a", "creator_account_id": secret}}) + "\n"
        for name, first in (("f", None), ("g", "damaged\n")):  # A fork from before the id was written, and one whose first line is lost.
            self.rollout(name, (50, 40), forked_from_id="a")
            path = self.logs / f"rollout-{name}.jsonl"
            lines = path.read_text().splitlines(keepends=True)
            path.write_text("".join([first or lines[0], parent, *lines[1:]]))
        self.assertEqual(self.ingest()["unavailable_sources"], 0)
        with closing(sqlite3.connect(self.db)) as db:
            kept = dict(db.execute("SELECT substr(path,-7,1),json_extract(detail,'$.account') FROM sources"))
            dump = "\n".join(db.iterdump())
        self.assertRegex(kept["a"], "^[0-9a-f]{12}$")
        self.assertRegex(kept.pop("e"), "^[0-9a-f]{12}$")
        self.assertEqual({k: v for k, v in kept.items() if v}, {"a": kept["a"]})
        self.assertNotIn(secret, dump)
        self.assertNotIn("0123456789abcdef", dump)
        self.assertNotEqual(QuotaReadings.account({"creator_account_id": secret}), hashlib.sha256(secret.encode()).hexdigest()[:12])

    def test_the_shares_are_of_all_accounts(self):
        """Fault: under the name of one account, the shares pass for its own."""
        rows, used = [*of("one", (50, 90)), *of("two", (60, 20), resets=RESETS + 60 * HOUR)], {
            "repo": [{"name": "shop-api", "share": 1}], "model": [], "unpriced_models": [], "status": "ready", "notes": [], "since": START}
        for accounts, expected in ((ACCOUNTS, True), ({}, False)):
            found = [{**limit, "used_by": used} for limit in limits(rows, START + 70 * HOUR, accounts)]
            self.assertEqual("only the logs read here, of all accounts." in quota_text(found, START + 70 * HOUR), expected)

    def test_a_card_without_an_account(self):
        """Fault: the newest window, of no known account, hides that of an account, comes first or is taken for its; or its
        heading speaks of accounts when no window shown has one."""
        rows = [*of("one", (50, 90)), *of("old", (60, 20), resets=RESETS + 60 * HOUR)]
        for at, expected in ((70, [(1, 90), (None, 20)]), (170, [("no key", 20)])):
            found = limits(rows, START + at * HOUR, ACCOUNTS)
            self.assertEqual([(l.get("account", "no key"), l["reading"]["used_percent"]) for l in found], expected)
            self.assertEqual("Codex, account not recorded, weekly limit" in quota_text(found, START + at * HOUR), at == 70)

    def test_the_numbers_of_the_accounts(self):
        """Fault: numbers follow the names of the files, or a copied reading or a file left out decides them."""
        self.rollout("a", (60, 40), creator_account_id="late")
        self.rollout("b", (50, 40), creator_account_id="early", resets=RESETS + HOUR)
        self.rollout("c", (10, 40), creator_account_id="fork", forked_from_id="b", counters=False)
        self.ingest()
        self.assertEqual([(l["account"], l["resets"][8:13]) for l in self.quota("--format", "json")["limits"]], [(1, "27T03"), (2, "27T02")])

    def test_from_the_database_and_the_notes(self):
        """Fault: only the newest window is read, a fork's copied reading counts, or the JSON has other names or forms."""
        self.rollout("a", (-100, 30), resets=START)
        self.rollout("b", (50, 40))
        self.rollout("c", (120, 90), forked_from_id="b", counters=False)
        self.ingest()
        (self.root / "home").mkdir(exist_ok=True)
        (self.root / "home" / "quota.jsonl").write_text(json.dumps(dict(zip(KEYS, (START, "anthropic", None, WEEK, 64.25, RESETS, "status_line")))) + "\n")
        code, out, err = self.run_quota("--past", "--db", self.db, "--format", "json", hours=168)
        found = json.loads(out)
        self.assertEqual((code, err, found["schema"], found["as_of"]), (0, "", "workflow_auditor.quota_past.v1", "2026-12-27T02:00:00Z"))
        self.assertEqual([figures(w) for w in found["windows"]], [(64.2, 35.8), (40, 60), (30, 70)])
        self.assertEqual(found["windows"][1], {
            "provider": "openai", "limit": "codex", "account": None, "window_minutes": WEEK, "starts": "2026-12-20T02:00:00Z", "resets": "2026-12-27T02:00:00Z",
            "reading": {"at": "2026-12-22T04:00:00Z", "used_percent": 40.0, "source": "codex_log"}, "hours_unread": 118.0,
            "left_percent_at_most": 60.0, "used_up_at": None, "falls": [], "falls_count": 0, "jumped_to": None,
            "other_window_from": None, "other_window_account": None, "rose_after_other": None, "sources": ["codex_log"]})
        for argv, count in ((("--past", 1), 1), (("--past", "--provider", "openai"), 2), (("--past", "--provider", "z.ai"), 0)):
            code, out, _ = self.run_quota(*argv, "--db", self.db, hours=168)
            self.assertEqual((code, len(re.findall("Codex, weekly windows", out)), out.count("% was left")), (0, count > 0, count + ("--provider" not in argv)))
        self.assertIn("No reading of a weekly window that ended of z.ai", out)

    def test_the_short_form_of_provider(self):
        """Fault: `--p`, which was short for --provider, is ambiguous since there is --past."""
        self.rollout("a", (50, 40))
        self.ingest()
        for form in (("--p", "openai"), ("--p=openai",)):
            self.assertEqual(self.seen(*form, "--db", self.db)[1], [(40, "2026-12-22T04:00:00Z")])
        self.assertEqual(self.seen("--p", "z.ai", "--db", self.db), (0, []))

    def test_what_is_refused(self):
        """Fault: options that do not go together are dropped in silence, or a wrong number shows nothing."""
        for argv, words in ((("--live",), "--past reads"), (("--margin", 0), "--past reads"), (("--sessions", self.logs), "--past reads"),
                            (("--past", 0), "1 or more"), (("--past", -1), "1 or more")):
            self.ingest()
            code, out, err = self.run_quota("--past", *argv, *(() if "reads" in words else ("--db", self.db)))
            self.assertEqual((code, out, words in json.loads(err)["message"]), (2, "", True), argv)

    def test_an_old_database(self):
        """Fault: a traceback, or silence, without the table of the readings."""
        self.ingest()
        os.chmod(self.db, 0o600)
        with closing(sqlite3.connect(self.db)) as db:
            db.execute("DROP TABLE quota")
        code, out, err = self.run_quota("--past", "--db", self.db)
        self.assertEqual((code, out, "holds no readings" in json.loads(err)["message"]), (2, "", True))


if __name__ == "__main__":
    unittest.main()
