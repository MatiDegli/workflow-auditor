"""When an issue could have changed a figure: `when` on source issues. All fixtures are synthetic."""
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock
import json, os, tempfile, unittest

from workflow_auditor import adapters
from workflow_auditor.adapters import date_issues, ingest, parse
from workflow_auditor.query import Selection, report
from workflow_auditor.store import Store

T = 1792490400  # Every time below is T plus seconds.
MTIME = T + 100000
M = 600


def iso(seconds):
    return datetime.fromtimestamp(T + seconds, timezone.utc).isoformat()


def meta(sid="s", forked=None, at=0):
    return {"type": "session_meta", "timestamp": iso(at),
            "payload": {"id": sid, **({"forked_from_id": forked} if forked else {})}}


def context(at, model="gpt-test"):
    return {"type": "turn_context", "timestamp": iso(at), "payload": {"model": model}}


def counter(at, total, last=None):
    usage = lambda n: {"input_tokens": n, "cached_input_tokens": 0, "output_tokens": n // 10,
                       "reasoning_output_tokens": 0}
    info = {"total_token_usage": usage(total), **({} if last is None else {"last_token_usage": usage(last)})}
    return {"type": "event_msg", "timestamp": iso(at), "payload": {"type": "token_count", "info": info}}


def empty(at, **payload):
    return {"type": "event_msg", "timestamp": iso(at),
            "payload": {"type": "token_count", "info": None, "rate_limits": {}, **payload}}


def item(at, kind="message", role="assistant"):
    return {"type": "response_item", "timestamp": iso(at), "payload": {"type": kind, "role": role}}


def response(mid, at, sid="c", output=5):
    return {"type": "assistant", "timestamp": iso(at), "sessionId": sid, "requestId": "req-" + mid,
            "message": {"id": mid, "model": "claude-test", "usage": {
                "input_tokens": 10, "cache_creation_input_tokens": 0, "cache_read_input_tokens": 0,
                "output_tokens": output}}}


def tool_result(at, sid="c"):
    return {"type": "user", "timestamp": iso(at), "sessionId": sid, "message": {"content": []}}


def window(low, high):
    return [None if low is None else T + low, None if high is None else T + high]


class DateIssuesTests(unittest.TestCase):
    def date(self, line, stamps, yields, contexts=None, meta_line=None, modified=10000):
        issues = [{"code": "x", "line": line}]
        date_issues(issues, {k: v if v is None or isinstance(v, str) else iso(v) for k, v in stamps.items()},
                    yields, contexts, meta_line, T + modified)
        return issues[0]["when"]

    def test_a_parsed_record_reaches_to_the_next_event(self):
        self.assertEqual(self.date(2, {1: 0, 2: 100, 3: 200, 4: 300}, [1, 3, 4]), window(100 - M, 200 + M))

    def test_a_line_without_a_time_is_bounded_by_its_neighbours(self):
        self.assertEqual(self.date(2, {1: 0, 3: 200, 4: 300}, [1, 4]), window(0 - M, 300 + M))
        self.assertEqual(self.date(1, {2: 200}, [2]), window(None, 200 + M))

    def test_no_next_event_means_the_end_of_the_file(self):
        self.assertEqual(self.date(2, {1: 0, 2: 100, 3: 200}, [1]), window(100 - M, 10000 + M))
        self.assertEqual(self.date(2, {1: 0, 2: 100, 3: 20000}, [1]), window(100 - M, 20000 + M))
        self.assertEqual(self.date(2, {1: 0}, [1]), window(0 - M, 10000 + M))

    def test_time_going_backwards_widens(self):
        # Before the line: a later time. After it: an earlier one.
        self.assertEqual(self.date(2, {1: 900, 3: 100}, [1, 3]), window(100 - M, 900 + M))
        self.assertEqual(self.date(1, {1: 500, 2: 900, 3: 100}, [3]), window(100 - M, 900 + M))
        # Without a time of its own, also an earlier one past the next event.
        self.assertEqual(self.date(2, {1: 500, 3: 600, 4: 100}, [1, 3, 4]), window(100 - M, 600 + M))

    def test_an_unusable_time_is_no_time(self):
        for bad in ("yesterday", "2026-10-20T10:00:00", None):
            with self.subTest(bad):
                self.assertEqual(self.date(2, {1: 0, 2: bad, 3: 200}, [1, 3]), window(-M, 200 + M))
        self.assertEqual(self.date(1, {1: 0, 2: "never"}, [2]), window(-M, 10000 + M))

    def test_codex_reaches_past_the_next_turn_context(self):
        stamps = {1: 0, 2: 10, 3: 20, 4: 30, 5: 40, 6: 50}
        self.assertEqual(self.date(3, stamps, [4, 6], [2, 5], 1), window(20, 50))
        self.assertEqual(self.date(3, {**stamps, 3: None}, [4, 6], [2, 5], 1), window(10 - M, 50 + M))

    def test_codex_without_turn_context_reaches_the_end_and_before_the_session_meta_stays_open(self):
        stamps = {1: 0, 2: 10, 3: 20, 4: 30}
        self.assertEqual(self.date(3, stamps, [4], [2], 1), window(20 - M, 10000 + M))
        for meta_line in (None, 4):
            with self.subTest(meta_line=meta_line):
                self.assertEqual(self.date(2, stamps, [4], [3], meta_line), window(10 - M, None))

    def test_issues_without_a_line_stay_undated(self):
        issues = [{"code": "x"}]
        date_issues(issues, {1: iso(0)}, [1], None, None, T)
        self.assertEqual(issues, [{"code": "x"}])


class Logs(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()

    def write(self, name, rows, mtime=MTIME):
        path = self.root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("".join((r if isinstance(r, str) else json.dumps(r)) + "\n" for r in rows))
        os.utime(path, (mtime, mtime))
        return path

    def dated(self, kind, rows):
        result = parse(self.write("one.jsonl", rows), {"kind": kind, "repo": "repo"}, {})
        return [(i["code"], i["line"], i.get("when")) for i in result.issues]

    def store(self, kind, folder="."):
        store = Store(Path(tempfile.mkdtemp(dir=self.root)) / "db.sqlite")
        self.addCleanup(store.close)
        ingest(store, {"sources": [{"name": kind, "kind": kind, "roots": [str(self.root / folder)], "repo": "repo"}]})
        return store

    @staticmethod
    def read(store):
        """Events by key, and every issue's code, file and window, as a report sees them."""
        with store.read_snapshot():
            events = {e.key: e for e in store.events()[0]}
            issues = [(i["code"], Path(s["path"]).name, i.get("line"), i.get("when"))
                      for s in store.sources(widened=True) for i in s.get("issues", [])]
            issues += [(i["code"], Path(p).name, i["line"], i.get("when")) for _, p, i in store.codex_history["issues"]]
        return events, issues


class ParseTests(Logs):
    def test_codex_issues_are_dated(self):
        rows = [meta(), context(1), counter(2, 100), counter(3, 50), counter(4, 90), context(5), counter(6, 120), "{bad"]
        self.assertEqual(self.dated("codex", rows), [
            ("counter_reset_unresolved", 4, window(3, 6)),
            ("invalid_json", 8, window(None, MTIME - T + M))])  # After a reset, an earlier total can change.

    def test_claude_issues_have_a_margin(self):
        bad = response("m2", 20)
        bad["message"]["usage"]["output_tokens"] = -1
        anonymous = response("m3", 30)
        del anonymous["message"]["id"], anonymous["requestId"]
        stream = {**response("m4", 40), "session_id": "c"}
        del stream["timestamp"]
        rows = [response("m1", 10), bad, anonymous, stream, "[1]", response("m5", 50)]
        self.assertEqual(self.dated("claude", rows), [
            ("invalid_accounting_record", 2, window(20 - M, 50 + M)),
            ("missing_response_identity", 3, window(30 - M, 50 + M)),
            ("stream_requires_claude_stream_adapter", 4, window(30 - M, 50 + M)),
            ("json_record_not_object", 5, window(30 - M, 50 + M))])

    def test_other_kinds_are_not_dated(self):
        self.assertEqual(self.dated("normalized", ["{bad"]), [("invalid_json", 1, None)])

    def missing(self, *rows):
        return [line for code, line, _ in self.dated("codex", [meta(), context(1), *rows])
                if code == "missing_counter_identity"]

    def test_info_null_is_no_issue_before_any_model_output(self):
        inputs = [item(2, role=r) for r in ("user", "system", "developer")]
        self.assertEqual(self.missing(*inputs, empty(3)), [])

    def test_info_null_after_output_needs_a_later_counter(self):
        for output in (item(2), item(2, "reasoning", None), item(2, "function_call_output", None)):
            with self.subTest(output["payload"]["type"]):
                self.assertEqual(self.missing(output, empty(3)), [4])
                self.assertEqual(self.missing(counter(2, 10), output, empty(3)), [5])
                self.assertEqual(self.missing(output, empty(3), counter(4, 100)), [])
        self.assertEqual(self.missing(counter(2, 100), item(3), empty(4), counter(5, 100)), [])

    def test_info_null_is_not_excused_by_a_counter_after_a_reset(self):
        rows = (counter(2, 100), item(3), empty(4), counter(5, 50), counter(6, 80))
        self.assertEqual(self.missing(*rows), [5])

    def test_other_missing_counters_stay_issues(self):
        without_limits = empty(2, rate_limits=None)
        without_info = empty(2)
        del without_info["payload"]["info"]
        for name, row in (("no rate_limits", without_limits), ("no info key", without_info),
                          ("info without total", empty(2, info={}))):
            with self.subTest(name):
                self.assertEqual(self.missing(row, counter(3, 100)), [3])

    def test_parsing_events_are_unchanged_by_dating(self):
        rows = [meta(), context(1), counter(2, 100), "{bad", counter(3, 200)]
        source = {"kind": "codex", "repo": "repo"}
        hurt = parse(self.write("a.jsonl", rows), source, {}).events
        whole = parse(self.write("b.jsonl", [r for r in rows if r != "{bad"]), source, {}).events
        self.assertEqual(hurt, whole)


class NewerCompressedTests(Logs):
    def codes(self, plain_at, packed_at, module=None, **source):
        self.write("logs/a.jsonl", [meta(), context(1), counter(2, 100)], plain_at)
        self.write("logs/a.jsonl.zst", ["packed"], packed_at)
        with mock.patch.object(adapters, "zstd_module", lambda: module):
            store = Store(Path(tempfile.mkdtemp(dir=self.root)) / "db.sqlite")
            self.addCleanup(store.close)
            ingest(store, {"sources": [{"name": "c", "kind": "codex", "roots": [str(self.root / "logs")], **source}]})
        return store

    def test_a_newer_compressed_form_without_zstd_is_an_undated_issue(self):
        store = self.codes(T, T + 1)
        self.assertEqual(self.read(store)[1], [("newer_compressed_form_unread", "a.jsonl", None, None)])
        result = report(store, Selection())
        self.assertEqual((result["status"], result["summary"]["events"]), ("partial", 1))

    def test_an_older_or_excluded_compressed_form_is_not(self):
        for name, args, source in (("older", (T + 1, T), {}), ("tie", (T, T), {}),
                                   ("excluded", (T, T + 1), {"exclude": ["*.zst"]})):
            with self.subTest(name):
                self.assertEqual(self.read(self.codes(*args, **source))[1], [])


class StoreTests(Logs):
    def test_fork_parent_missing_covers_the_copied_counters(self):
        self.write("child.jsonl", [meta("child", "gone"), context(1), counter(5, 100), counter(9, 200), counter(30, 300)])
        issues = self.read(self.store("codex"))[1]
        self.assertEqual(issues, [("fork_parent_missing", "child.jsonl", 1, window(None, 30))])

    def test_counter_base_missing_covers_what_came_before(self):
        self.write("later.jsonl", [meta(), context(1), counter(5, 500, last=100), counter(9, 600, last=100)])
        issues = self.read(self.store("codex"))[1]
        self.assertEqual(issues, [("counter_base_missing", "later.jsonl", 3, window(None, 5))])

    def test_an_untimed_row_leaves_the_issue_undated(self):
        row = counter(5, 500, last=100)
        del row["timestamp"]
        self.write("later.jsonl", [meta(), context(1), row])
        self.assertEqual(self.read(self.store("codex"))[1][0][3], None)

    def test_a_loss_in_a_forks_parent_reaches_the_forks_last_row(self):
        self.write("parent.jsonl", [meta("p"), context(1), counter(2, 100), "{bad", counter(4, 300)])
        self.write("child.jsonl", [meta("child", "p"), context(10), counter(5000, 200), counter(200000, 400)])
        store = self.store("codex")
        self.assertEqual(self.read(store)[1], [("invalid_json", "parent.jsonl", 4, window(2 - M, 200000))])
        self.assertEqual(report(store, Selection())["status"], "partial")
        store.events()  # The widening is computed, not stored, and only a report asks for it.
        stored = [i["when"] for s in store.sources() for i in s["issues"]]
        self.assertEqual(stored, [window(2 - M, MTIME - T + M)])
        self.assertEqual(report(store, Selection())["coverage"]["source_issues"][0]["when"], window(2 - M, 200000))
        self.write("again.jsonl", [meta("child"), context(10), counter(5000, 200), counter(300000, 500)])
        self.assertEqual(self.read(self.store("codex"))[1][0][3], window(2 - M, 300000))  # The fork's run, in any file.

    def test_a_parent_file_without_rows_reaches_the_forks_last_row(self):
        self.write("lost.jsonl", [meta("p"), context(1), "{bad"])
        self.write("parent.jsonl", [meta("p"), context(1), counter(2, 100)])
        self.write("child.jsonl", [meta("child", "p"), context(10), counter(50, 100), counter(200000, 400)])
        self.assertEqual(self.read(self.store("codex"))[1][0][3], window(1 - M, 200000))

    def test_a_loss_before_the_session_meta_is_open_ended(self):
        """A fork's file repeats its parent's session_meta: without its own, it reads as the parent's."""
        self.write("p.jsonl", [meta("p"), context(1), counter(2, 100)])
        self.write("c.jsonl", ["{bad", meta("p"), context(10), counter(10, 100), counter(11, 200)])
        self.write("g.jsonl", [meta("g", "c"), context(90000), counter(90000, 100), counter(90001, 200), counter(90002, 300)])
        self.assertIn(("invalid_json", "c.jsonl", 1, [None, None]), self.read(self.store("codex"))[1])

    def test_without_forks_a_codex_window_keeps_its_end(self):
        self.write("a.jsonl", [meta(), context(1), counter(2, 100), "{bad", context(3), counter(4, 300)])
        self.assertEqual(self.read(self.store("codex"))[1][0][3], window(2 - M, 4 + M))

    def test_another_file_of_the_run_extends_a_codex_window(self):
        rows = [meta(), context(1), counter(2, 100), "{bad", context(3), counter(4, 300), counter(2000, 400)]
        self.write("a.jsonl", rows)
        self.assertEqual(self.read(self.store("codex"))[1][0][3], window(2 - M, 4 + M))
        self.write("b.jsonl", [meta(), context(1), counter(2, 100), counter(9000, 200), counter(9001, 300)])
        self.assertEqual(self.read(self.store("codex"))[1][0][3], window(2 - M, 9001))

    def test_another_file_of_the_run_extends_a_codex_window_backwards(self):
        """Equal totals of one run merge into the earliest, with the larger use."""
        self.write("a.jsonl", [meta(), context(1), counter(2, 100), counter(3, 200), counter(4, 300)])
        self.write("b.jsonl", [meta(), context(20000), counter(20001, 100), "{bad", counter(20003, 300), counter(20004, 400)])
        store = self.store("codex")
        self.assertEqual(self.read(store)[1][0][3][0], T + 2)
        self.assertEqual(report(store, Selection(until=T + 1000))["status"], "partial")

    def test_a_loss_after_a_reset_can_change_an_earlier_total(self):
        rows = [meta(), context(1), counter(2, 100), counter(3, 200), counter(5000, 50), counter(5001, 90), "{bad", counter(5003, 120)]
        self.write("a.jsonl", rows)
        self.assertEqual([i[3] for i in self.read(self.store("codex"))[1]], [window(5000 - M, MTIME - T + M), window(None, MTIME - T + M)])
        self.write("a.jsonl", [*rows[:5], counter(5001, 200)])  # The total of 200 again: one key, at 3.
        self.assertEqual([i[3][0] for i in self.read(self.store("codex"))[1]], [None])

    def test_a_malformed_session_meta_does_not_fail_the_import(self):
        for payload in ("text", ["id"]):
            with self.subTest(payload=payload):
                self.write("a.jsonl", [{**meta(), "payload": payload}, context(1), counter(2, 100), "{bad"])
                store = self.store("codex")
                self.assertEqual({s["status"] for s in store.sources()}, {"imported"})

    def test_a_file_without_rows_may_hold_any_run(self):
        self.write("codex/lost.jsonl", [meta(), context(1), "{bad", context(3)])
        self.write("codex/other.jsonl", [meta("other"), context(1), counter(900000, 100)])
        self.assertEqual(self.read(self.store("codex", "codex"))[1][0][3], window(1 - M, MTIME - T + M))
        self.write("codex/kept.jsonl", [meta(), context(1), counter(200000, 100)])  # Codex still names its run.
        self.assertEqual(self.read(self.store("codex", "codex"))[1][0][3], window(1 - M, 200000))
        self.write("codex/lost.jsonl", [context(1), "{bad", context(3)])
        self.assertEqual(self.read(self.store("codex", "codex"))[1][0][3], window(1 - M, None))
        self.write("claude/lost.jsonl", [tool_result(1), "{bad"])
        self.assertEqual(self.read(self.store("claude", "claude"))[1][0][3], [None, None])

    def test_a_subagent_file_is_widened_over_what_its_run_shares(self):
        """Its own responses are not shared, but losing one can change who owns those of the main file."""
        self.write("s1.jsonl", [response("m1", 5000), response("m2", 9000)])
        self.write("s2.jsonl", [response("m1", 5000, "d"), response("m2", 9000, "d")])
        self.write("sub.jsonl", [response("a1", 10), "{bad", response("a2", 20)])
        self.assertEqual(self.read(self.store("claude"))[1][0][3], window(10 - M, 9000))

    def test_a_claude_file_sharing_responses_is_widened_over_them(self):
        shared = [response("m1", 0), response("m2", 100)]
        self.write("s1.jsonl", shared)
        self.write("s2.jsonl", [response("m1", 0, "d"), response("m2", 100, "d"), response("m3", 5000, "d"), "{bad",
                                response("m4", 5100, "d")])
        self.write("s3.jsonl", [response("n1", 9000, "e"), "{bad", response("n2", 9100, "e")])
        issues = sorted(self.read(self.store("claude"))[1])
        self.assertEqual(issues, [("invalid_json", "s2.jsonl", 4, window(0, 5100 + M)),
                                  ("invalid_json", "s3.jsonl", 2, window(9000 - M, 9100 + M))])

    def test_the_widening_reaches_the_last_shared_response(self):
        """Losing a record can change which run owns a response shared long after it."""
        self.write("s1.jsonl", [response("m1", 1000), "{bad", response("x", 1100), response("m2", 5000)])
        self.write("s2.jsonl", [response("m1", 1000, "d"), response("m2", 5000, "d")])
        self.assertEqual(self.read(self.store("claude"))[1][0][3], window(1000 - M, 5000))


class SoundnessTests(Logs):
    """Hide one line at a time; every event that changed, at its old and new time, lies in a window."""

    FIELDS = ("tokens", "at", "repo", "model", "run", "agent", "parent")

    def damage(self, row):
        row = json.loads(json.dumps(row))  # A record that keeps its time but cannot be accounted.
        if row["type"] == "assistant":
            row["message"]["usage"]["output_tokens"] = -1
        elif row["type"] == "event_msg" and row["payload"].get("info"):
            row["payload"]["info"]["total_token_usage"]["input_tokens"] = -1
        else:
            return None
        return row

    def check(self, kind, files, unbounded=()):
        for name, rows in files.items():
            self.write("logs/" + name, rows)
        before, known = self.read(self.store(kind, "logs"))
        changes = 0
        for name, rows in files.items():
            for index, row in enumerate(rows):
                unreadable = None if (name, index + 1) in unbounded else "{hidden"
                for hidden in filter(None, (unreadable, self.damage(row))):
                    with self.subTest(file=name, line=index + 1, parsed=hidden != "{hidden"):
                        self.write("logs/" + name, [*rows[:index], hidden, *rows[index + 1:]])
                        after, issues = self.read(self.store(kind, "logs"))
                        windows = [w for *_, w in [i for i in issues if i not in known]]
                        for key in before.keys() | after.keys():
                            old, new = before.get(key), after.get(key)
                            if old and new and all(getattr(old, f) == getattr(new, f) for f in self.FIELDS):
                                continue
                            changes += 1
                            for event in filter(None, (old, new)):
                                self.assertTrue(any(w is None or (w[0] is None or w[0] <= event.at)
                                                    and (w[1] is None or event.at <= w[1]) for w in windows),
                                                (event.at - T, windows))
                    self.write("logs/" + name, rows)
        self.assertGreater(changes, 0)

    def test_codex_with_a_fork(self):
        parent = [meta("p"), context(1000), item(1500), counter(2000, 100, 100), counter(3000, 300, 200),
                  context(9000, "gpt-other"), counter(10000, 600, 300), context(20000), counter(21000, 700, 100)]
        child = [meta("child", "p"), meta("p"), context(30000), counter(30001, 100, 100), counter(30002, 300, 200),
                 context(40000), counter(41000, 900, 600), counter(50000, 1000, 100)]
        self.check("codex", {"parent.jsonl": parent, "child.jsonl": child})

    def test_claude_resumed_session(self):
        """The only new response of a resumed session, and a last block after a tool result."""
        original = [response("m1", 1000), response("m2", 2000, output=3), tool_result(2100),
                    response("m2", 2200, output=50)]
        resumed = [response("m1", 1000, "d"), response("m2", 2000, "d", 3), tool_result(2100, "d"),
                   response("m2", 2200, "d", 50), response("m3", 9000, "d"), tool_result(9100, "d")]
        self.check("claude", {"c.jsonl": original, "d.jsonl": resumed})

    def test_codex_late_counter_and_continued_session(self):
        first = [meta(), context(1000), counter(9000, 100, 100), counter(2000, 300, 200), counter(12000, 500, 200)]
        later = [meta(), context(20000), counter(21000, 900, 400), counter(22000, 1000, 100)]
        # Line 4 is stamped before both its neighbours: once unreadable, nothing in the file gives that
        # time, so no claim is made for it in that form. Read but unaccountable, its own time does.
        self.check("codex", {"a.jsonl": first, "b.jsonl": later}, unbounded={("a.jsonl", 4)})


if __name__ == "__main__":
    unittest.main()
