"""Activity from the times of the records: what each response stores, and that today's figures do not see it."""
from contextlib import closing
from dataclasses import asdict, replace
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock
import json
import sqlite3
import tempfile
import threading
import time
import unittest

from test_grouped_storing import content
from test_schema_three import CODEX, POINT, earlier
from workflow_auditor.adapters import ingest, sleeps, waits
from workflow_auditor.model import OPTIONAL, Event, Tokens, merge_intervals, reconcile
from workflow_auditor.query import Selection, report
from workflow_auditor.store import ADDED, Store, pack, unpack

ZERO = datetime(2026, 12, 1, 10, tzinfo=timezone.utc).timestamp()  # Minute 0 of every case.
TESTS = "python3 -m unittest"


def stamp(minute):
    return datetime.fromtimestamp(ZERO + minute * 60, timezone.utc).isoformat()


class Log:
    """The invented records of one Claude agent. A call is (name, number, command)."""
    def __init__(self, agent=None, run="s"):
        self.agent, self.run, self.rows, self.n = agent, run, [], 0

    def add(self, at, kind, **row):
        self.rows.append({"sessionId": self.run, "cwd": "/x", **({"agentId": self.agent} if self.agent else {}),
                          "timestamp": stamp(at), "type": kind, **row})
        return self

    def user(self, at):
        return self.add(at, "user", message={"content": "x"})

    def say(self, at, *calls, same=False):
        self.n += not same
        content = [{"type": "tool_use", "id": f"{self.agent}{n}", "name": name, "input": {"command": command[0]} if command else {}}
                   for name, n, *command in calls] or [{"type": "text", "text": "x"}]
        return self.add(at, "assistant", message={"id": f"m{self.agent}{self.n}", "model": "claude-test", "content": content,
                                                  "usage": {"input_tokens": 1, "output_tokens": 1}})

    def result(self, at, n):
        return self.add(at, "user", message={"content": [{"type": "tool_result", "tool_use_id": f"{self.agent}{n}"}]})


def steady(agent, start, end):
    log = Log(agent).user(start)
    for at in range(start + 2, end, 2):
        log.say(at, ("Bash", at)).result(at, at)
    return log.say(end)


def waking():
    log = Log().user(0)
    for i in range(12):
        log.say(i * 5 + .1, ("Agent", i)).result(i * 5 + 5, i)
    return log.say(60.1)


def asked(command, minutes, name="Bash"):
    return Log().user(0).say(1, (name, 1, command)).result(1 + minutes, 1).say(2 + minutes)


CASES = {  # The logs, then the minutes active, waiting in the shell and unclear.
    "three agents of one hour each": ([steady(x, 0, 60) for x in "ABC"], (180, 0, 0)),
    "a parent that waits for two children": ([Log().user(0).say(1, ("Agent", 1), ("Agent", 2)).result(61, 1).result(61, 2).say(63),
                                              steady("A", 1, 61), steady("B", 1, 61)], (123, 0, 0)),
    "one request of 25 min": ([Log().user(0).say(25)], (25, 0, 0)),
    "one request of 90 min": ([Log().user(0).say(90)], (60, 0, 0)),
    "tests of 30 min": ([asked(TESTS, 30)], (12, 0, 20)),
    "a question answered after 3 h": ([asked("", 180, "AskUserQuestion")], (2, 0, 0)),
    "a parent that wakes every 5 min": ([waking()], (1.3, 0, 0)),
    "5 min idle": ([Log().user(0).say(1).user(6).say(7)], (2, 0, 0)),
    "tests behind, and a sleep until they end": ([Log().user(0).say(1, ("Bash", 1, TESTS + " > out &"), ("Bash", 2, "sleep 480; tail out"))
                                                  .result(1, 1).result(9, 2).say(10)], (2, 8, 0)),
    "a sleep of 25 min": ([asked("sleep 1500", 25)], (2, 25, 0)),
    "a sleep beside a real tool": ([Log().user(0).say(1, ("Bash", 1, "sleep 480"), ("Bash", 2, TESTS)).result(6, 2).result(9, 1).say(10)], (7, 3, 0)),
    "a sleep beside a tool over the limit": ([Log().user(0).say(1, ("Bash", 1, "sleep 960"), ("Bash", 2, TESTS)).result(17, 1).result(21, 2)], (11, 6, 4)),
    "the shell's own wait": ([asked(f"{TESTS} a & {TESTS} b & wait", 8)], (10, 0, 0)),
    "a tool without a result": ([Log().user(0).say(1, ("Bash", 1)).user(9).say(10)], (2, 0, 0)),
    "an answer with no length": ([Log().user(5).say(5)], (0, 0, 0)),
    "no input before it": ([Log().say(5).say(6, same=True)], (1, 0, 0)),
    "an input after its first block": ([Log().say(5).user(6).say(7, same=True)], (2, 0, 0)),
    "an input written before a block older than it": ([Log().user(6).say(5).say(7, same=True)], (2, 0, 0)),
    "no input since the last answer": ([Log().user(0).say(1).say(30)], (1, 0, 0)),
    "an older input written last": ([Log().user(0).say(1, ("Agent", 1)).result(61, 1).add(2, "attachment").say(62)], (2, 0, 0)),
    "an older block written last": ([Log().user(0).say(9).say(8, same=True)], (9, 0, 0)),
    "blocks out of order without an input": ([Log().say(8).say(5, same=True)], (3, 0, 0)),
    "a result written twice": ([Log().user(0).say(1, ("Bash", 1, TESTS)).result(3, 1).result(9, 1).say(10)], (4, 0, 0)),
    "two agents in one file": ([[Log("A").user(0).say(20), Log("B").user(19).say(21)]], (22, 0, 0)),
}


def item(at, kind, **payload):
    return {"timestamp": stamp(at), "type": "response_item", "payload": {"type": kind, **payload}}


def rollout(*rows):
    """A Codex file; a number among the rows is a counter written at that minute."""
    result, total = [{"type": "session_meta", "payload": {"id": "x"}}, {"type": "turn_context", "payload": {"model": "gpt-test"}}], 0
    for row in rows:
        if not isinstance(row, dict):
            total += 10
            row = {"timestamp": stamp(row), "type": "event_msg", "payload": {"type": "token_count", "info": {
                "total_token_usage": {"input_tokens": total, "output_tokens": total}}}}
        result.append(row)
    return result


ASKED, DONE = item(0, "message", role="user"), item(5, "message", role="assistant")


def called(name="exec_command", arguments="{}", kind="function", key="arguments", until=4):
    return item(1, f"{kind}_call", call_id="c", name=name, **{key: arguments}), item(until, f"{kind}_call_output", call_id="c")


class NativeCase(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.count = 0

    def read(self, files, kind="claude"):
        """Ingest invented files, given as rows by name, into a new database; its events in the order of their times."""
        self.count += 1
        self.db, logs = self.root / f"{self.count}.sqlite", self.root / f"logs{self.count}"
        for name, rows in files.items():
            (logs / name).parent.mkdir(parents=True, exist_ok=True)
            (logs / name).write_text("".join(json.dumps(row) + "\n" for row in rows))
        with closing(Store(self.db)) as store:
            store.db.execute("PRAGMA synchronous=OFF")  # A busy disk would take most of the time.
            ingest(store, {"sources": [{"name": "n", "kind": kind, "roots": [str(logs)], "repo": "r"}]})
            events, self.issues = store.events()
            self.issues = [i["code"] for i in self.issues + [i for s in store.sources() for i in s["issues"]]]
        return sorted(events, key=lambda e: (e.at is None, e.at))

    def times(self, event):
        """In minutes: from, to, asleep until, unclear until."""
        return tuple(None if t is None else round((t - ZERO) / 60, 6) for t in (
            event.activity_start, event.activity_end, event.shell_until, event.unclear_until))

    def codex(self, *rows):
        return [self.times(e) for e in self.read({"r.jsonl": rollout(*rows)}, "codex")]

    def report(self, **selection):
        with closing(Store(self.db, readonly=True)) as store:
            return json.dumps(report(store, Selection(group_by=("agent",), **selection)))


class ReadingTests(NativeCase):
    def test_the_cases_worked_by_hand(self):
        """Fault: idle time, a wait or a tool's rest counts as work, or each file, agent or order of the lines gives other hours."""
        for name, (files, expected) in CASES.items():
            with self.subTest(name):
                logs = [log if isinstance(log, list) else [log] for log in files]
                events = self.read({f"{'agent-' if log[0].agent else ''}{n}.jsonl": [row for one in log for row in one.rows] for n, log in enumerate(logs)})
                total = [0, 0, 0]
                for agent in {e.agent for e in events}:
                    active, shell, unclear = ([(e.activity_start, getattr(e, k) or e.activity_end) for e in events if e.agent == agent]
                                              for k in ("activity_end", "shell_until", "unclear_until"))
                    known = [0] + [sum(b - a for a, b in merge_intervals(rows)) / 60 for rows in (active, active + shell, active + shell + unclear)]
                    total = [t + b - a for t, a, b in zip(total, known, known[1:])]
                self.assertEqual(tuple(round(t, 6) for t in total), expected)
                self.assertEqual((self.issues, {e.activity_basis for e in events}), ([], {"native"}))

    def test_codex_writes_the_counter_before_or_after_the_results(self):
        """Fault: with one of the two orders a response takes the times of another, or loses its tool's."""
        first, result = called()
        for name, rows in {"until 0.130": (first, 1, result), "since 0.131": (first, result, 4)}.items():
            with self.subTest(name):
                self.assertEqual(self.codex(ASKED, item(.5, "reasoning"), *rows, DONE, 5), [(0, 4, None, None), (4, 5, None, None)])

    def test_a_codex_counter_or_turn_without_its_own_records(self):
        """Fault: a counter with no item takes an old response's times, or the time between two turns counts as work."""
        first, result = called()
        prompt, turn = item(300, "message", role="user"), {"type": "turn_context", "payload": {"model": "gpt-test"}}
        for name, rows, end in (("until 0.130", (first, 1, result), 4), ("since 0.131", (first, result, 4), 4), ("no tool", (DONE, 5), 5)):
            with self.subTest(name):
                self.assertEqual(self.codex(ASKED, *rows, prompt, 301), [(0, end, None, None), (None,) * 4])
                self.assertEqual(self.codex(ASKED, *rows, 6, 7), [(0, end, None, None), (None,) * 4, (None,) * 4])
        later = item(301, "message", role="assistant")
        self.assertEqual(self.codex(ASKED, DONE, 5, turn, later, 301), [(0, 5, None, None), (301, 301, None, None)])
        self.assertEqual(self.codex(ASKED, DONE, 5, prompt, turn, later, 301), [(0, 5, None, None), (300, 301, None, None)])
        self.assertEqual(self.codex(ASKED, DONE, turn, 301), [(None,) * 4])  # Cut off before its counter.

    def test_codex_waits(self):
        """Fault: a wait for a child or a person counts, or a command does not that runs in a cell, or that only names one."""
        whole, none, asleep = (0, 4, None, None), (0, 1, None, None), (0, 1, 4, None)
        for rows, expected in ((called(), whole), (called("wait_agent"), none), (called("wait", '{"ids":["a"]}'), none),
                               (called("wait", '{"cell_id":"3"}'), whole), (called("request_user_input"), none), (called("sleep"), none),
                               (called("exec_command", json.dumps({"cmd": "cd x\nsleep 180"})), asleep),
                               (called("exec_command", json.dumps({"cmd": "if x; then\n\tsleep 180\nfi"})), asleep),
                               (called("shell", json.dumps({"command": ["sleep", "180"]})), asleep),
                               (called("shell", json.dumps({"command": ["bash", "-lc", 'sleep "$N"']})), asleep),
                               (called(None, {"command": ["bash", "-lc", "sleep 180"]}, "local_shell", "action"), asleep),
                               (called("exec", "await tools.wait_agent({})", "custom_tool", "input"), asleep),
                               (called("apply_patch", "+sleep 180", "custom_tool", "input"), whole),
                               (called("exec_command", until=30), (0, 11, None, 30))):
            with self.subTest(rows[0]["payload"]):
                self.assertEqual(self.codex(ASKED, *rows, 40), [expected])

    def test_each_form_of_the_pattern(self):
        """Fault: a way to sleep or to poll counts as work, or work that only resembles one does not."""
        for command in ("sleep 5", "sleep .5", "x; sleep $N", "sleep ${N}", "sleep '5'", 'sleep "$N"', "until x; do sleep 9; done", "tail -f --pid=$P out",
                        "tail --pid 4 out", "gh run watch 7", "gh pr checks 7 --watch", "gh pr checks --watch", "inotifywait x", "a\\nsleep 5",
                        'sleep \\"$N\\"', "tools.wait_agent({})", "tools['wait_agent']({})", "tools.agents__wait_agent({})", "sleep infinity",
                        "gh -R o/r run watch 7", "gh --repo=o/r pr checks 7 --watch", "/bin/sleep 5", '["sleep","180"]', '[\\"sleep\\", \\"180\\"]'):
            self.assertTrue(sleeps(command), command)
        for command in ("", TESTS, "a & b & wait", "wait $!", "time.sleep(5)", "grep sleep \"notes\"", "asleep 5", "tail -5 out; kill --pid 4", "tail -f out",
                        "gh run list; watch x", "gh pr checks 7", "grep wait_agent x", "watch ls", "tool --sleep 5",
                        "x/no-sleep 3", "sleep infinitely", '["sleep","x"]'):
            self.assertFalse(sleeps(command), command)
        self.assertEqual([waits(n) for n in ("Task", "ExitPlanMode", "Bash", "wait")], [True, True, False, True])

    def test_a_long_line_takes_no_time(self):
        """Fault: a command of one long line takes seconds, or minutes (8.7 s for the first one)."""
        for text in ("tail x ", "gh pr checks ", "gh -R ", "gh -R=", "sleep ", "sleep\", ", "wait_agent'"):
            with self.subTest(text):
                start = time.process_time()
                self.assertFalse(sleeps(text * (416_000 // len(text)) + "watch"))
                self.assertLess(time.process_time() - start, 2)

    def test_no_command_is_stored(self):
        """Fault: a command, a tool's text or what matched in it gets into the database."""
        secret = "sleep 77123 # SECRETWORD"
        self.read({"s.jsonl": asked(secret, 20).rows})
        claude = self.db.read_bytes()
        self.codex(ASKED, *called("exec", secret, "custom_tool", "input", 20), 40)
        for data in (claude, self.db.read_bytes()):
            for text in (b"SECRETWORD", b"77123", b"sleep", b"Bash", b"exec_command", b"tool_use"):
                self.assertNotIn(text, data)

    def test_records_of_another_shape(self):
        """Fault: one becomes an issue it was not before, stops the file, or gives a response the times of another."""
        odd = [None, [], {}, 5, "x", [None, 5, {"type": "tool_result", "tool_use_id": []}, {"type": "tool_use", "id": {}, "name": [], "input": []}]]
        rows = [{"type": kind, "timestamp": at, "message": message} for kind in ("user", "attachment") for at in (None, 5, "x", stamp(0))
                for message in [*odd, *({"content": c} for c in odd)]]
        rows += [{"type": "assistant", "sessionId": "s", "timestamp": stamp(1), "message": {"id": "m", "usage": {}, "content": c}} for c in odd]
        self.assertEqual([self.times(e) for e in self.read({"s.jsonl": rows})], [(0, 1, None, None)])
        self.assertEqual(self.issues, [])
        lost = {**DONE, "timestamp": "x"}
        rows = [{**ASKED, "payload": p} for p in odd] + [item(0, "message", role=[]), item(1, "x_call", call_id=[], name={}, arguments=[]), 1, item(2, "reasoning"), lost, 3]
        self.assertEqual(self.codex(*rows), [(0, 2, None, None), (None,) * 4])  # The second keeps its block.
        self.assertEqual(self.issues, [])
        self.assertEqual([self.times(e) for e in self.read({"s.jsonl": [{**Log().say(1).rows[0], "timestamp": None}]})], [(None,) * 4])
        self.assertEqual(self.issues, [])


class CopyTests(NativeCase):
    def test_a_file_copied_in_the_middle_of_a_tool(self):
        """Fault: the copy is an attribution conflict, or its shorter times win by the name of a file or for being another run's."""
        whole = asked(TESTS, 8).rows
        for names in ("ab", "ba"):
            events = self.read(dict(zip((f"{n}.jsonl" for n in names), (whole, whole[:2]))))
            self.assertEqual(([self.times(e) for e in events], self.issues), ([(0, 9, None, None), (9, 10, None, None)], []))
        later = [{**row, "sessionId": "t"} for row in whole]
        events = self.read({"s.jsonl": whole[:2], "t.jsonl": later})  # t copied s and went on.
        self.assertEqual([(e.run, self.times(e)[:2]) for e in events], [("s", (0, 1)), ("t", (9, 10))])
        self.assertNotIn("attribution_conflict", self.issues)

    def test_native_times_choose_nothing_else(self):
        """Fault: which copy's tokens count depends on the times, or times of another kind stop being compared."""
        native = dict(activity_start=0.0, activity_end=9.0, activity_basis="native")
        a, b = replace(POINT, tokens=Tokens(10, 0, 0, 5)), replace(POINT, tokens=Tokens(5, 0, 0, 10))
        bare, codes = reconcile([a, b])
        self.assertEqual(reconcile([replace(a, **{**native, "activity_start": 5.0}), replace(b, **native)]), (replace(bare, **native), codes))
        slept = replace(a, **native, shell_until=20.0)
        self.assertEqual(reconcile([replace(b, tokens=a.tokens, **native, unclear_until=30.0), a, slept]), (slept, []))
        self.assertEqual(reconcile([a, replace(slept, run="t", at=2000.5, tokens=Tokens(20, 0, 0, 5))], True),  # Another run's times stay out.
                         (replace(a, tokens=Tokens(20, 0, 0, 5)), ["attribution_conflict"]))
        late = replace(a, activity_start=a.at + 1, activity_end=a.at + 9, activity_basis="native")
        self.assertEqual(reconcile([a, late]), (a, []))  # Nor times that begin after the event.
        undated = replace(a, time_kind="aggregate", at=None)
        self.assertEqual(reconcile([undated, replace(undated, **native)])[0], undated)
        own = replace(a, activity_start=0.0, activity_end=1.0, activity_basis="own")
        self.assertEqual(reconcile([own, a])[1], ["attribution_conflict"])
        self.assertEqual(reconcile([own, slept])[0], own)

    def test_lengths_and_order(self):
        """Fault: a reversed interval, or an empty one of another kind, is stored; or a native one without a length is refused."""
        native = replace(POINT, activity_start=5.0, activity_end=5.0, activity_basis="native")
        for change in (dict(activity_basis="own"), dict(activity_end=4.0), dict(shell_until=5.0), dict(unclear_until=float("inf")), dict(shell_until="9"),
                       dict(activity_start=None, activity_end=None, shell_until=9.0), dict(activity_basis="own", activity_end=6.0, shell_until=9.0)):
            with self.subTest(change), self.assertRaises(ValueError):
                replace(native, **change)
        huge = replace(CODEX, activity_start=1, activity_end=2**70, activity_basis="native", shell_until=2**71)  # SQLite would refuse it.
        self.assertEqual(pack("k", huge.data())[1][-3:], (None,) * 3)
        for event in (huge, native, replace(native, shell_until=9.0),
                      replace(native, unclear_until=8, shell_until=9, origin_keys=("k",), base_keys=("b",)), replace(POINT, activity_basis="native")):
            scope, columns = pack("k", event.data())
            again = unpack({("s", 0): {**POINT.data(), **json.loads(scope)}}, ("s", "k", 0, *columns))
            self.assertEqual(repr(Event.from_data(again)), repr(event))
            self.assertEqual(json.dumps(event.data()), json.dumps({k: v for k, v in asdict(event).items() if v not in (None, ()) or k not in OPTIONAL}))
        self.assertEqual(pack("k", replace(native, shell_until=9.0).data())[1][-4:], (None, 5.0, 5.0, 9.0))  # Nothing in `more`.


class ColumnTests(NativeCase):
    def fill(self):
        self.read({"s.jsonl": asked("sleep 9", 8).rows + asked(TESTS, 30).rows, "agent-A.jsonl": steady("A", 0, 30).rows})

    def before(self):
        """The database as it was before the columns: no native time in it."""
        with closing(sqlite3.connect(self.db)) as db, db:
            for name in ADDED:
                db.execute(f"ALTER TABLE observations DROP COLUMN {name}")
            db.execute("UPDATE observations SET more=NULL")

    def test_todays_figures_do_not_see_the_times(self):
        """Fault: a report changes before anybody chose the new hours; or reading an earlier database fails or changes it."""
        self.fill()
        choices = [dict(activity=a, since=s) for a in ("buckets", "observed") for s in (None, ZERO + 300)]
        now = [self.report(**c) for c in choices]
        self.before()
        old = self.db.read_bytes()
        self.assertEqual([self.report(**c) for c in choices], now)
        self.assertEqual(self.db.read_bytes(), old)

    def test_an_altered_database_is_like_a_new_one(self):
        """Fault: the columns are missing, or in another order, after an upgrade or a conversion."""
        self.fill()
        clean = content(self.db)
        with closing(Store(self.db)) as store:
            config = store.config()
        for name, change in (("altered", self.before), ("converted", lambda: (self.before(), earlier(self.db)))):
            with self.subTest(name):
                change()
                with closing(Store(self.db)) as store:
                    self.assertEqual(store._missing_columns(), [])
                    self.assertEqual({e.activity_basis for e in store.events()[0]}, {None})  # Old rows keep blocks.
                    ingest(store, config, full=True)
                self.assertEqual(content(self.db, order=False)["observations"], sorted(row[1:] for row in clean["observations"]))

    def test_two_processes_add_the_columns_at_once(self):
        """Fault: the second one stops with a duplicate column."""
        self.fill()
        self.before()
        look, ready, failed = Store._missing_columns, threading.Barrier(2, timeout=30), []

        def both(store):
            found = look(store)
            if not store.db.in_transaction:
                ready.wait()  # Both have seen that they are missing.
            return found

        def one():
            try:
                Store(self.db).close()
            except Exception as error:
                failed.append(error)
        with mock.patch.object(Store, "_missing_columns", both):
            threads = [threading.Thread(target=one) for _ in range(2)]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join()
        self.assertEqual(failed, [])
        with closing(sqlite3.connect(self.db)) as db:
            self.assertEqual([row[1] for row in db.execute("PRAGMA table_info(observations)")][-3:], list(ADDED))


if __name__ == "__main__":
    unittest.main()
