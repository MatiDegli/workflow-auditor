"""With dates, a report reads the events that can change it and counts the others: every byte must be that of reading all."""
from collections import Counter
from contextlib import closing
from dataclasses import replace
from unittest import mock
import json
import unittest

import random_history
from test_schema_three import CODEX, POINT, LayoutCase
import workflow_auditor.visual  # noqa: F401  (with it, the package has every module that random_history asks for)
from workflow_auditor.labels import SCHEMA, parse_labels
from workflow_auditor.model import Event, Tokens
from workflow_auditor.query import Selection, compare_periods, report, run_ranking, series
from workflow_auditor.store import Store
from workflow_auditor.visual import figures

READ_ALL = Store.events
WEEK = Selection(1000, 2000)


def whole():
    """Every event read, whatever the dates: what the reports did before."""
    return mock.patch.object(Store, "events", lambda store, *dates: READ_ALL(store))


class WindowedCase(LayoutCase):
    def store(self, **files):
        """A database with these files; the registration of each is its name, and its kind the name without digits."""
        store = Store(self.db)
        self.addCleanup(store.close)
        kinds = {name: name.rstrip("0123456789") for name in files}
        store.put_config({"sources": [{"name": name, "kind": kind} for name, kind in kinds.items()]}, {"state": "complete"})
        for name, (events, detail) in files.items():
            store.replace_source(name, name, f"/{name}", "d" * 64, events, {"kind": kinds[name], **detail})
        return store

    def same(self, store, selection=WEEK):
        """The report, once it is that of reading everything. It is made last: store.rest is its own."""
        with whole():
            expected = json.dumps(report(store, selection))
        result = report(store, selection)
        self.assertEqual(json.dumps(result), expected)
        return result


class EqualTests(WindowedCase):
    def test_random_histories(self):
        """Fault: an event that a report does not read would have changed it, in any command."""
        import workflow_auditor as tree
        met, windowed = Counter(), 0
        for seed in range(70):
            with closing(Store(":memory:")) as store:
                random_history.build(store, tree, seed)
                for name, dates, ask in random_history.questions(tree, seed, 2):
                    store.rest = Counter()
                    got = random_history.answer(ask, store)
                    windowed += bool(store.rest)
                    with whole():
                        self.assertEqual(got, random_history.answer(ask, store), (seed, name, dates))
                    if name == "report" and got.startswith("{"):
                        met.update(random_history.kinds(store, got))
        self.assertGreater(windowed, 300)  # Else both sides read everything and prove nothing.
        missing = {"copied_responses_reattributed", "copied_codex_history", "continued_codex_sessions", "counter_base_missing", "fork_parent_missing",
                   "agent_parent_conflict", "hierarchy_cycle", "attribution_conflict", "stored once per run", "aggregate with a time", "native times",
                   "left as a payload", "outside_window", "filters", "source_issues_outside_selection"} - set(met)
        self.assertEqual(missing, set())

    def test_a_response_kept_once_per_run_and_its_copy(self):
        """Fault: only the stored keys are compared, "k:s1" and "k:s2" with "k": the copy that owns the response, before the dates, is not read."""
        inside = [replace(POINT, run=run, agent=f"{run}:main", at=1500.0) for run in ("s1", "s2")]
        store = self.store(claude=(inside, {}), claude2=([replace(POINT, run="s0", agent="s0:main", at=500.0)], {}))
        self.assertEqual([key for key, in store.db.execute("SELECT event_key FROM observations ORDER BY 1")], ["k", "k:s1", "k:s2"])
        self.same(store)
        self.assertEqual(store.rest, Counter())

    def test_huge_copied_counts(self):
        """Fault: the input of copies that are only counted is added where numbers have 64 bits, as SQLite's sum() does."""
        whose = [replace(CODEX, key=f"c:s1:{n}", at=100.0 + n) for n in range(3)]
        copied = [replace(e, key=f"c:s2:{n}", run="s2", agent="s2:main", origin_keys=(e.key,), tokens=Tokens(2**62, 0, 0, 0)) for n, e in enumerate(whose)]
        store = self.store(codex=(whose, {}), codex2=([*copied, replace(CODEX, key="c:s2:9", run="s2", agent="s2:main", at=1500.0)],
                                                           {"codex_copy": {"parent": "s1", "meta_line": 1}}))
        self.assertEqual(self.same(store)["coverage"]["copied_codex_history"], {"files": 1, "events": 3, "input_tokens": 3 * 2**62})
        self.assertEqual(sum(store.rest.values()), 3)

    def test_two_dates_in_one_snapshot(self):
        """Fault: a second report in the same snapshot gets the events that were read for the dates of the first."""
        store = self.store(claude=([replace(POINT, key=str(at), at=float(at)) for at in (1500, 2500, 3500)], {}))
        with store.read_snapshot():
            days = [[e.at for e in store.events(*dates)[0]] for dates in ((1000, 2000), (2000, 3000), (None, None), (1000, 2000))]
        self.assertEqual(days, [[1500.0], [2500.0], [1500.0, 2500.0, 3500.0], [1500.0]])


class ReadTests(WindowedCase):
    def reads(self, store, ask):
        """How many rows became events."""
        with mock.patch.object(Event, "from_data", side_effect=Event.from_data) as made:
            ask(store)
        return made.call_count

    def test_only_what_the_dates_need(self):
        """Fault: a report with dates makes an event of each row again, or one that needs every event (no dates, a label, the page) does not."""
        store = self.store(claude=([replace(POINT, key=str(at), at=float(at)) for at in range(0, 5000, 100)], {}))
        rule = {"name": "one", "since": "1970-01-01T00:00:00Z", "until": "1970-01-02T00:00:00Z", "models": ["m"]}
        labels = parse_labels({"schema": SCHEMA, "labels": [rule]}, "0" * 64)
        for ask, expected in ((lambda s: report(s, WEEK), 10), (lambda s: run_ranking(s, WEEK), 10), (lambda s: series(s, WEEK, "1min", None), 10),
                              (lambda s: compare_periods(s, WEEK, replace(WEEK, since=3000, until=3500)), 15),
                              (lambda s: report(s, Selection(since=4000)), 10), (lambda s: report(s, Selection(until=1000)), 10),
                              (lambda s: report(s, replace(WEEK, labels=labels)), 10), (lambda s: report(s, replace(WEEK, labels=labels, label="one")), 50),
                              (lambda s: report(s, Selection()), 50), (lambda s: figures(s, now=5000.0), 50)):
            self.assertEqual(self.reads(store, ask), expected)

    def test_native_times_that_reach_the_dates(self):
        """Fault: an event dated outside, whose agent or its shell worked inside, is only counted: its hours would be lost."""
        def at(key, moment, start, end, shell=None):
            return replace(POINT, key=key, at=moment, activity_start=start, activity_end=end, activity_basis="native", shell_until=shell)
        store = self.store(claude=([at("ends after", 2010.0, 1500.0, 2100.0), at("begins before", 900.0, 800.0, 1100.0), at("sleeps", 910.0, 800.0, 950.0, 1200.0),
                                    at("before", 500.0, 400.0, 1000.0), at("after", 2500.0, 2000.0, 2600.0), at("inside", 1500.0, 1400.0, 1600.0)], {}))
        self.assertEqual({e.key for e in store.events(1000, 2000)[0]}, {"ends after", "begins before", "sleeps", "inside"})
        self.same(store)

    def test_a_damaged_row_outside_the_dates(self):
        """Fault: it stops the reports that do not need it, or a report that covers it says nothing."""
        store = self.store(claude=([replace(POINT, key=str(at), at=float(at)) for at in (500, 1500)], {}))
        healthy = json.dumps(report(store, WEEK))
        with store.db:
            store.db.execute("UPDATE observations SET cache_read=-1 WHERE event_key='500'")
        self.assertEqual(json.dumps(report(store, WEEK)), healthy)
        for ask in (lambda: report(store, Selection()), lambda: report(store, Selection(until=1000)), lambda: figures(store, now=5000.0)):
            with self.assertRaises(ValueError):
                ask()
        for more in ("null", "7", "[]"):  # JSON, but not of a row: the error is one that the commands turn into a message, or none.
            with store.db:
                store.db.execute("UPDATE observations SET cache_read=0,more=? WHERE event_key='500'", (more,))
            try:
                report(store, WEEK)
            except (ValueError, TypeError):
                self.assertNotEqual(more, "[]")

    def test_a_damaged_row_of_a_file_that_is_not_counted(self):
        """Fault: finding the keys that rows share reads the rows of files that no report counts, and stops at one of them."""
        store = self.store(claude=([replace(POINT, key=str(at), at=float(at)) for at in (500, 1500)], {}))
        store.replace_source("other", "claude", "/other", "d" * 64, [replace(POINT, key="other")], {"kind": "claude"}, False)
        with store.db:
            store.db.execute("UPDATE observations SET more='{' WHERE event_key='other'")
        self.same(store)

    def test_a_row_of_an_earlier_version(self):
        """Fault: a row that a conversion left as it was holds a key that is not known unread, and another file's copy of it is taken for a lone row."""
        store = self.store(claude=([replace(POINT, key=key, at=at) for key, at in (("k", 500.0), ("alone", 600.0), ("k:s2", 1500.0))], {}))
        payload = json.dumps(replace(POINT, at=1500.0, tokens=Tokens(99, 0, 0, 0)).data(), indent=1)
        with store.db:
            store.db.execute("UPDATE observations SET scope=NULL,at=NULL,more=? WHERE event_key='k:s2'", (payload,))
        self.assertEqual(self.same(store)["coverage"]["conflicts"][0]["event"], "k")
        self.assertEqual(self.reads(store, lambda s: report(s, WEEK)), 3)
