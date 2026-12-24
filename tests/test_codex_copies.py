from itertools import count
from datetime import datetime, timezone
from pathlib import Path
import json
import sqlite3
import tempfile
import unittest

from workflow_auditor.acknowledgments import SCHEMA, parse_acknowledgments
from workflow_auditor.adapters import ingest
from workflow_auditor.cli import markdown
from workflow_auditor.model import identifier
from workflow_auditor.present import text_report, text_series
from workflow_auditor.query import Selection, report, series
from workflow_auditor.store import Store

START = 1792490400


def usage(input_total, cache_write=None):
    return {"input_tokens": input_total, "cached_input_tokens": input_total // 10,
            "cache_write_input_tokens": cache_write, "output_tokens": input_total // 100, "reasoning_output_tokens": 0}


def at(second):
    return datetime.fromtimestamp(START + second, timezone.utc).isoformat()


class CodexCopyTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.fresh()

    def fresh(self):
        self.base = Path(tempfile.mkdtemp(dir=self.root))
        self.sources = []
        self.store = Store(self.base / "db.sqlite")
        self.addCleanup(self.store.close)

    def rollout(self, name, sid, totals, forked=None, cache_write=None, first_last=None, second=0, last=True,
                padding=0, reasoning=0):
        """One registered file with cumulative input totals; its first request defaults to the first total."""
        meta = {"id": sid, **({"forked_from_id": forked} if forked else {})}
        filler = [{"type": "other"}] * padding
        rows = [*filler, {"type": "session_meta", "payload": meta}, *filler,
                {"type": "turn_context", "payload": {"model": "gpt-test"}}]
        previous = None
        for index, total in enumerate(totals):
            request = total - previous if previous is not None else first_last if first_last is not None else total
            info = {"total_token_usage": usage(total, cache_write)}
            if last:
                info["last_token_usage"] = usage(request, cache_write) if last is True else last
            for counter in info.values():
                if isinstance(counter, dict) and reasoning is None:
                    counter["reasoning_output_tokens"] = None
            rows.append({"type": "event_msg", "timestamp": at(second + index),
                         "payload": {"type": "token_count", "info": info}})
            previous = total
        folder = self.base / name
        folder.mkdir()
        (folder / "r.jsonl").write_text("".join(json.dumps(row) + "\n" for row in rows))
        self.sources.append({"name": name, "kind": "codex", "roots": [str(folder)]})

    def ingest(self):
        ingest(self.store, {"sources": self.sources})

    def report(self, selection=Selection(), **kwargs):
        return report(self.store, selection, **kwargs)

    def input(self, result):
        return result["summary"]["known_token_subtotals"]["input_total"]

    def codes(self, result):
        return sorted((i["code"], i.get("line")) for i in result["coverage"]["source_issues"])

    def acknowledge(self, code, line):
        source = self.store.sources()[0]
        entry = {**{k: source[k] for k in ("registration", "path", "sha256")}, "code": code, "line": line}
        return parse_acknowledgments(json.dumps({"schema": SCHEMA, "acknowledgments": [entry]}).encode())

    def version(self):
        return self.store.db.execute("SELECT value FROM metadata WHERE key='schema_version'").fetchone()[0]

    def test_01_fork_repeats_parent(self):
        """Fault: copied counters are counted twice."""
        self.rollout("parent", "p", [1000, 2000])
        self.rollout("fork", "f", [1000, 2000, 2500], forked="p")
        self.ingest()
        result = self.report()
        self.assertEqual(self.input(result), 2500)
        self.assertEqual(result["coverage"]["copied_codex_history"], {"files": 1, "events": 2, "input_tokens": 2000})
        self.assertEqual(self.codes(result), [])

    def test_02_null_and_zero_cache_write(self):
        """Fault: a strict comparison counts copies whose null cache write became 0, or the reverse."""
        for parent, fork in ((None, 0), (0, None)):
            with self.subTest(parent=parent, fork=fork):
                self.fresh()
                self.rollout("parent", "p", [1000, 2000], cache_write=parent)
                self.rollout("fork", "f", [1000, 2000], forked="p", cache_write=fork)
                self.ingest()
                self.assertEqual(self.input(self.report()), 2000)

    def test_03_own_counters_around_a_shared_one(self):
        """Fault: dropping everything up to the last shared counter loses the fork's own usage."""
        self.rollout("parent", "p", [1000, 2000, 4000])
        self.rollout("fork", "f", [1000, 2000, 3000, 4000, 4500], forked="p")
        self.ingest()
        self.assertEqual(self.input(self.report()), 4000 + 1000 + 500)

    def test_04_order_of_sources(self):
        """Fault: skipping against the keys read so far depends on which source is read first."""
        self.rollout("parent", "p", [1000, 2000])
        parent_id = identifier("parent", str(self.base / "parent" / "r.jsonl"))
        name = next(n for n in (f"fork{i}" for i in count())
                    if identifier(n, str(self.base / n / "r.jsonl")) < parent_id)
        self.rollout(name, "f", [1000, 2000, 2500], forked="p")
        self.sources.reverse()
        self.ingest()
        self.assertEqual(self.input(self.report()), 2500)

    def test_05_fork_of_a_fork(self):
        """Fault: keys taken only from surviving rows count the last copy once the middle one is dropped."""
        self.rollout("a", "a", [1000, 2000])
        self.rollout("b", "b", [1000, 2000, 3000], forked="a")
        self.rollout("c", "c", [1000, 2000, 3000, 4000], forked="b")
        self.ingest()
        result = self.report()
        self.assertEqual(self.input(result), 4000)
        self.assertEqual(self.codes(result), [])

    def test_06_equal_counters_outside_forks(self):
        """Fault: a session that is not a fork loses a counter another session also has."""
        self.rollout("one", "a", [1000])
        self.rollout("two", "b", [1000])
        self.ingest()
        result = self.report()
        self.assertEqual(self.input(result), 2000)
        self.assertNotIn("copied_codex_history", result["coverage"])

    def test_07_fork_sharing_nothing(self):
        """Fault: a parent that shares no counter is reported missing, or usage is lost."""
        self.rollout("parent", "p", [1000, 2000])
        self.rollout("fork", "f", [700, 900], forked="p")
        self.ingest()
        result = self.report()
        self.assertEqual(self.input(result), 2900)
        self.assertEqual(result["status"], "ready_with_missing_metrics")
        self.assertEqual(self.codes(result), [])
        for key in ("copied_codex_history", "continued_codex_sessions"):
            self.assertNotIn(key, result["coverage"])

    def test_08_parent_ingested_later(self):
        """Fault: the missing-parent issue stays, or the total does not fall, once the parent arrives."""
        self.rollout("fork", "f", [1000, 2000, 2500], forked="p")
        self.ingest()
        result = self.report()
        self.assertEqual((self.input(result), result["status"]), (2500, "partial"))
        self.assertEqual(self.codes(result), [("fork_parent_missing", 1)])
        self.assertEqual(result["coverage"]["conflicts"], [])
        self.rollout("parent", "p", [1000])
        self.ingest()
        result = self.report()
        self.assertEqual(self.input(result), 2500)
        self.assertEqual(self.codes(result), [])
        self.assertEqual(result["coverage"]["copied_codex_history"]["events"], 1)

    def test_09_missing_parent_outside_window_and_acknowledged(self):
        """Fault: the issue withholds a window it cannot affect, releases one it can, or cannot be acknowledged."""
        self.rollout("fork", "f", [1000], forked="p")
        self.ingest()
        later = Selection(since=START + 3600)
        outside = self.report(later)
        self.assertNotEqual(outside["status"], "partial")
        self.assertEqual(self.codes(outside), [("fork_parent_missing", 1)])
        self.assertEqual(outside["coverage"]["source_issues_outside_selection"], 1)
        self.assertEqual(self.report()["status"], "partial")
        result = self.report(acknowledgments=self.acknowledge("fork_parent_missing", 1))
        self.assertNotEqual(result["status"], "partial")
        self.assertEqual(result["coverage"]["acknowledgments"]["entries"]["matched"], 1)

    def test_10_continued_sessions(self):
        """Fault: a continued file is measured from zero, or its missing base goes unreported."""
        for base_present in (True, False):
            with self.subTest(base_present=base_present):
                self.fresh()
                if base_present:
                    self.rollout("first", "s", [1000, 2000], cache_write=0)
                self.rollout("second", "s", [3000, 3500], first_last=1000)
                self.ingest()
                result = self.report()
                self.assertEqual(self.input(result), 3500 if base_present else 1500)
                self.assertEqual(result["coverage"].get("continued_codex_sessions"),
                                 {"files": 1} if base_present else None)
                self.assertEqual(self.codes(result), [] if base_present else [("counter_base_missing", 3)])
        self.fresh()  # A fork continued in a second file, and one that starts from its parent's counter.
        self.rollout("parent", "p", [1000, 2000])
        self.rollout("fork", "f", [1000, 2000, 3000], forked="p")
        self.rollout("fork-second", "f", [4000], forked="p", first_last=1000)
        self.rollout("other-fork", "g", [2600], forked="p", first_last=600)
        self.ingest()
        result = self.report()
        self.assertEqual(self.input(result), 2000 + 1000 + 1000 + 600)
        self.assertEqual(result["coverage"]["continued_codex_sessions"], {"files": 2})
        self.assertEqual(self.codes(result), [])

    def test_11_unusable_last_usage(self):
        """Fault: a missing or malformed request usage crashes, or changes the count."""
        for last in (False, "text", {**usage(100), "output_tokens": None}, {**usage(100), "input_tokens": -1},
                     {**usage(100), "output_tokens": 9999}):
            with self.subTest(last=last):
                self.fresh()
                self.rollout("one", "s", [1000], last=last)
                self.ingest()
                result = self.report()
                self.assertEqual(self.input(result), 1000)
                self.assertEqual(self.codes(result), [])
                self.assertNotIn("continued_codex_sessions", result["coverage"])

    def test_12_window_after_parent(self):
        """Fault: copies stamped when the fork started count in a later window."""
        self.rollout("parent", "p", [1000, 2000])
        self.rollout("fork", "f", [1000, 2000, 2500], forked="p", second=100)
        self.ingest()
        result = self.report(Selection(since=START + 50))
        self.assertEqual((self.input(result), result["summary"]["events"]), (500, 1))
        self.assertEqual(result["summary"]["agents"], 1)

    def test_13_entries_in_every_format(self):
        """Fault: an entry is missing from a format, or shown when empty."""
        phrases = ("Copied Codex history, not counted (whole database): 1",
                   "Continued Codex sessions, counted from their first request (whole database): 1")

        def outputs():
            result = self.report()
            return result, [" ".join(text.split()) for text in (markdown(result), text_report(result, 200))]

        self.rollout("parent", "p", [1000])
        self.ingest()
        result, texts = outputs()
        for text in (json.dumps(result), *texts):
            for word in ("copied_codex", "continued_codex", "Codex history", "Continued Codex"):
                self.assertNotIn(word, text)
        self.rollout("fork", "f", [1000], forked="p")
        self.rollout("second", "p", [1500], first_last=500)
        self.ingest()
        result, texts = outputs()
        self.assertIn("copied_codex_history", result["coverage"])
        self.assertIn("continued_codex_sessions", result["coverage"])
        for text in texts:
            for phrase in phrases:
                self.assertIn(phrase, text)

    def test_14_schema_version(self):
        """Fault: the version rises without a new field, stays 1 with one, or 3 is accepted."""
        self.rollout("parent", "p", [1000])
        self.ingest()
        self.assertEqual(self.version(), "1")
        payload, = self.store.db.execute("SELECT payload FROM observations").fetchone()
        self.assertNotIn("_keys", payload)
        path = self.base / "db.sqlite"
        Store(path, readonly=True).close()
        self.rollout("fork", "f", [1000], forked="p")
        self.ingest()
        self.assertEqual(self.version(), "2")
        reader = Store(path, readonly=True)
        self.addCleanup(reader.close)
        self.assertEqual(self.input(report(reader, Selection())), 1000)
        with self.store.db:
            self.store.db.execute("UPDATE metadata SET value='3' WHERE key='schema_version'")
        with self.assertRaisesRegex(ValueError, "newer version of workflow-auditor wrote this database .schema 3.: upgrade"):
            Store(path, readonly=True)

    def test_15_rotated_file_of_the_earlier_adapter(self):
        """Fault: a rotated file parsed by the earlier adapter, which may hold copies, is trusted."""
        self.rollout("one", "s", [1000])
        self.ingest()
        (self.base / "one" / "r.jsonl").unlink()
        self.ingest()
        self.assertEqual(self.report()["status"], "ready_with_missing_metrics")
        detail = json.loads(self.store.db.execute("SELECT detail FROM sources").fetchone()[0])
        detail["receipt"]["adapter_version"] = 1
        with self.store.db:
            self.store.db.execute("UPDATE sources SET detail=?", (json.dumps(detail),))
        result = self.report()
        self.assertEqual(result["status"], "partial")
        self.assertEqual(result["coverage"]["rotated_sources"]["adapter_version_mismatches"], 1)

    def test_16_zero_request_proves_nothing_about_itself(self):
        """Fault: a first counter with a zero request is its own base, so lost usage is not reported."""
        for registrations in (1, 2):
            with self.subTest(registrations=registrations):
                self.fresh()
                self.rollout("lone", "s", [3000, 3500], first_last=0)
                if registrations == 2:
                    self.sources.append({**self.sources[0], "name": "again"})
                self.ingest()
                result = self.report()
                self.assertEqual(self.codes(result), [("counter_base_missing", 3)] * registrations)
                self.assertNotIn("continued_codex_sessions", result["coverage"])
        self.fresh()  # A total another file holds, emitted again.
        self.rollout("first", "s", [1000, 2000, 3000])
        self.rollout("second", "s", [3000, 3500], first_last=0)
        self.ingest()
        result = self.report()
        self.assertEqual((self.input(result), self.codes(result)), (3500, []))
        self.assertEqual(result["coverage"]["continued_codex_sessions"], {"files": 1})

    def test_17_parent_under_other_sources(self):
        """Fault: a corroborating or retired parent hides copies, or a normalized one still counts as missing."""
        for state in ("corroborating", "retired"):
            with self.subTest(state=state):
                self.fresh()
                self.rollout("parent", "p", [1000])
                if state == "corroborating":
                    self.sources[0]["accounting_role"] = state
                self.rollout("fork", "f", [1000, 1500], forked="p")
                self.ingest()
                if state == "retired":
                    self.sources[0]["exclude"] = ["r.jsonl"]
                    self.ingest()
                result = self.report()
                self.assertEqual(self.input(result), 1500)
                self.assertIn(("fork_parent_missing", 1), self.codes(result))
        self.fresh()
        self.rollout("parent", "p", [1000])
        self.ingest()
        event, = self.store.events()[0]
        self.fresh()
        self.rollout("fork", "f", [1000, 1500], forked="p")
        folder = self.base / "normalized"
        folder.mkdir()
        (folder / "n.jsonl").write_text(json.dumps(event.data()) + "\n")
        self.sources.append({"name": "normalized", "kind": "normalized", "roots": [str(folder)]})
        self.ingest()
        result = self.report()
        self.assertEqual((self.input(result), self.codes(result)), (1500, []))

    def test_18_base_keys_raise_the_version_atomically(self):
        """Fault: base keys alone keep version 1, or rows are committed without the version."""
        self.rollout("second", "s", [3000], first_last=1000)
        with self.store.db:
            self.store.db.execute("CREATE TRIGGER refuse BEFORE UPDATE ON metadata WHEN NEW.key='schema_version' "
                                  "BEGIN SELECT RAISE(ABORT, 'refused'); END")
        with self.assertRaises(sqlite3.DatabaseError):
            self.ingest()
        self.assertEqual(self.version(), "1")
        self.assertEqual(self.store.db.execute("SELECT count(*) FROM observations").fetchone(), (0,))
        with self.store.db:
            self.store.db.execute("DROP TRIGGER refuse")
        self.ingest()
        self.assertEqual(self.version(), "2")

    def test_19_two_reports_in_one_snapshot(self):
        """Fault: the cached events lose the Codex history on the second report."""
        self.rollout("parent", "p", [1000])
        self.rollout("fork", "f", [1000], forked="p")
        self.rollout("orphan", "g", [1000], forked="q")
        self.ingest()
        with self.store.read_snapshot():
            first, second = self.report(), self.report()
        self.assertEqual(first["coverage"], second["coverage"])
        self.assertIn("copied_codex_history", second["coverage"])  # Beside a fork whose parent is missing.
        self.assertEqual(self.codes(second), [("fork_parent_missing", 1)])

    def test_20_issue_lines_and_acknowledged_wording(self):
        """Fault: fixed line numbers, an issue that cannot be acknowledged, or wording that hides double counts."""
        for code, line, options in (("fork_parent_missing", 3, {"forked": "p"}),
                                    ("counter_base_missing", 7, {"first_last": 500})):
            with self.subTest(code=code):
                self.fresh()
                self.rollout("one", "f", [1000], padding=2, **options)
                self.ingest()
                self.assertEqual(self.codes(self.report()), [(code, line)])
                accepted = self.acknowledge(code, line)
                result = self.report(acknowledgments=accepted)
                self.assertNotEqual(result["status"], "partial")
                periods = series(self.store, Selection(START, START + 86400), "day", "UTC", acknowledgments=accepted)
                for text in (markdown(result), text_report(result, 200), markdown(periods), text_series(periods, 200)):
                    self.assertIn("unknown usage may be missing", " ".join(text.split()))
                    self.assertEqual("or counted more than once" in " ".join(text.split()), code == "fork_parent_missing")

    def test_21_two_registrations_count_once(self):
        """Fault: one file registered twice doubles the copied files and events."""
        self.rollout("parent", "p", [1000, 2000])
        self.rollout("fork", "f", [1000, 2000], forked="p")
        self.sources.append({**self.sources[1], "name": "again"})
        self.ingest()
        self.assertEqual(self.report()["coverage"]["copied_codex_history"],
                         {"files": 1, "events": 2, "input_tokens": 2000})

    def test_22_not_a_fork(self):
        """Fault: its own id as parent drops everything; a non-string id is taken as a parent."""
        for forked in ("f", 5):
            with self.subTest(forked=forked):
                self.fresh()
                self.rollout("one", "f", [1000, 2000], forked=forked)
                self.ingest()
                result = self.report()
                self.assertEqual((self.input(result), self.codes(result)), (2000, []))

    def test_23_fields_null_in_total_and_request(self):
        """Fault: a field unknown on both sides makes a continued file count from zero."""
        self.rollout("first", "s", [1000, 2000], reasoning=None)
        self.rollout("second", "s", [3000], first_last=1000, reasoning=None)
        self.ingest()
        result = self.report()
        self.assertEqual((self.input(result), self.codes(result)), (3000, []))


if __name__ == "__main__":
    unittest.main()
