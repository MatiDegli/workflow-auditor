"""Stored events are columns; a database of an earlier version, with a JSON payload for each, is converted once."""
from contextlib import closing, nullcontext, redirect_stderr
from dataclasses import replace
from unittest import mock
import io
import json
import os
import sqlite3
import subprocess
import sys
import unittest

from test_grouped_storing import GroupedCase, content
from workflow_auditor import cli
from workflow_auditor.model import Event, Tokens
from workflow_auditor.query import Selection, report
from workflow_auditor.store import COLUMNS, COUNTS, USUAL, Store, pack, unpack

POINT = Event("k", "claude_code", "anthropic", "fixture", "m", "r", "s1", "s1:main", None, "lead", "fixture",
              Tokens(10, 2, 1, 5, None, 0, 1), "point", at=1000.5, speed="standard", geo="global")
CODEX = replace(POINT, client="codex", unit="counter_delta")
SOURCES = {  # One of each kind of row.
    "claude": [POINT, replace(POINT, run="s2"), replace(POINT, key="k:x"), replace(POINT, key="none", at=None), replace(POINT, key="whole", at=1000),
               replace(POINT, key="spent", activity_start=1.0, activity_end=2.5, activity_basis="own", cli_usd="0.10"),
               replace(POINT, key="huge", tokens=Tokens(2**70, 0, 0, None))],
    "claude2": [replace(POINT, speed="fast")],
    "codex": [replace(CODEX, key="base", base_keys=("x", "y")), replace(CODEX, key="one", origin_keys=("k1",)),
              replace(CODEX, key="two", origin_keys=("k1", "\u00e9")), replace(CODEX, key="odd", origin_keys=("\ud800",), base_keys=("\ud800",)),
              *(replace(CODEX, key=f"o{n}", origin_keys=tuple(f"k{i}" for i in range(n)), repo=f"r{n % 2}") for n in range(2, 5))],
    "glm_report": [replace(POINT, key="sum", time_kind="aggregate", at=None, start=1.0, end=9.0, agent=None)],
}
PAYLOAD = json.dumps(POINT.data())  # As the earlier version wrote it.
SCRIPT = """if 1:
    import os, sys
    from workflow_auditor import store
    connect, moment = store.sqlite3.connect, sys.argv[2]
    def traced(*args, **options):
        db = connect(*args, **options)
        db.execute("PRAGMA cache_size=2")  # So that the file itself is half changed.
        db.set_trace_callback(lambda text: os._exit(9) if text.startswith(moment) else None)
        return db
    store.sqlite3.connect = traced
    store.Store(sys.argv[1])
"""


def earlier(path, change=lambda payload: payload):
    """Rewrite a database in the layout of the earlier version, its payloads through `change`."""
    with closing(Store(path)) as store:
        scopes = store._scopes()
        rows = [(rowid, *row[:2], change(json.dumps(unpack(scopes, row))))
                for rowid, *row in store.db.execute(f"SELECT rowid,{COLUMNS} FROM observations")]
    with closing(sqlite3.connect(path)) as db, db:
        db.executescript("""
            DROP TABLE observations; DROP TABLE scopes;
            CREATE TABLE observations (
              source_id TEXT NOT NULL REFERENCES sources(id) ON DELETE CASCADE,
              event_key TEXT NOT NULL, payload TEXT NOT NULL,
              PRIMARY KEY(source_id,event_key));
            CREATE INDEX event_lookup ON observations(event_key);
            UPDATE metadata SET value='2' WHERE key='schema_version';""")
        db.executemany("INSERT INTO observations(rowid,source_id,event_key,payload) VALUES (?,?,?,?)", rows)


class LayoutCase(GroupedCase):
    def setUp(self):
        super().setUp()
        self.said = []

    def fill(self, **roles):
        with closing(Store(self.db)) as store:
            store.put_config({"sources": [{"name": k, "kind": k.rstrip("2")} for k in SOURCES]}, {"state": "complete"})
            for name, events in SOURCES.items():
                store.replace_source(name, name, f"/{name}", "d" * 64, events, {"kind": name.rstrip("2")}, roles.get(name) != "corroborating",
                                     [(1.0, "codex", 300, 5.0, 9, None)])

    def convert(self):
        Store(self.db, say=self.said.append).close()

    def report(self):
        with closing(Store(self.db, readonly=True)) as store:
            return json.dumps(report(store, Selection()))

    def raw(self):
        with closing(sqlite3.connect(self.db)) as db:
            return dict(db.execute("SELECT event_key,more FROM observations WHERE scope IS NULL"))


class StoredTests(LayoutCase):
    def test_every_field_comes_back(self):
        """Fault: a field of the event has no place in the layout and is lost."""
        other = dict(at=7, start=0.0, end=0.0, activity_start=0.0, activity_end=0.0, origin_keys=["a"], base_keys=["b"],
                     tokens=dict(zip(COUNTS, range(7))))
        for field in Event.__dataclass_fields__:
            data = {**POINT.data(), field: other.get(field, "other")}
            scope, columns = pack("k", data)
            again = unpack({("s", 0): {**USUAL, **json.loads(scope)}}, ("s", "k", 0, *columns))
            self.assertEqual(json.dumps(again), json.dumps(data), field)

    def test_events_are_read_as_they_were_stored(self):
        """Fault: a column rounds, truncates or changes the type of what it holds."""
        self.fill()
        with closing(Store(self.db, readonly=True)) as store:
            scopes = store._scopes()
            read = [Event.from_data(unpack(scopes, row)) for row in store.db.execute(f"SELECT {COLUMNS} FROM observations ORDER BY rowid")]
        self.assertEqual(list(map(repr, read)), [repr(e) for events in SOURCES.values() for e in events])

    def test_the_files_of_a_response_kept_once_per_run(self):
        """Fault: a conflict names only the files that hold the response under its own key, or those of a key that begins alike."""
        self.fill()
        with closing(Store(self.db, readonly=True)) as store:
            self.assertEqual([i["sources"] for i in store.events()[1] if i["code"] == "speed_geo_mismatch"], [["/claude", "/claude2"]])
            self.assertEqual(store._paths("k:s1", {"claude": "/claude"}), [])

    def test_only_inactive_registrations_are_counted(self):
        """Fault: every report counts the rows of every file."""
        self.fill()
        with closing(Store(self.db)) as store:
            asked = []
            store.db.set_trace_callback(asked.append)
            self.assertEqual(store.inactive_registrations(), [])
            self.assertFalse([text for text in asked if "observations" in text])
            store.db.set_trace_callback(None)
            store.put_config({"sources": [{"name": "claude"}]})
            self.assertEqual([(r["registration"], r["observations"]) for r in store.inactive_registrations()],
                             [("claude2", 1), ("codex", 7), ("glm_report", 1)])


class LaterVersionTests(LayoutCase):
    def test_a_field_of_a_later_version(self):
        """Fault: a later version stored a field more without a new schema, and every command stops with a bare TypeError."""
        changes = {"paused_until": "UPDATE observations SET more='{\"paused_until\": 5.0}' WHERE event_key='o2'",
                   "queue": "UPDATE scopes SET data=json_set(data,'$.queue','fast') WHERE source_id='codex'",
                   "cache_audio": "UPDATE observations SET more=json_set(more,'$.tokens.cache_audio',1) WHERE event_key='huge'"}
        for field, change in changes.items():
            self.db.unlink(missing_ok=True)
            self.fill()
            with closing(sqlite3.connect(self.db)) as db, db:
                self.assertGreater(db.execute(change).rowcount, 0)
            for command in ("report", "runs", "context", "categories"):
                with self.subTest(field, command=command), redirect_stderr(io.StringIO()) as err:
                    self.assertEqual(cli.main([command, "--db", str(self.db)]), 2)
                    self.assertEqual(json.loads(err.getvalue()), {"error": "ValueError", "message": (
                        f"A newer version of workflow-auditor wrote to this database, or a row is damaged (field {field}): upgrade to read it: {self.db}")})

    def test_a_damaged_row_is_not_taken_for_a_later_version(self):
        """Fault: any row that cannot be read asks for an upgrade that would not help."""
        self.fill()
        with closing(sqlite3.connect(self.db)) as db, db:
            db.execute("UPDATE observations SET more='{\"tokens\": null}' WHERE event_key='huge'")
        with closing(Store(self.db, readonly=True)) as store, self.assertRaises(TypeError):
            store.events()


class ConversionTests(LayoutCase):
    def test_a_converted_database_is_one_of_this_version(self):
        """Fault: a row changes in the conversion, another table does, or a later version is needed to see it."""
        self.fill()
        clean, figures = content(self.db), self.report()
        earlier(self.db)
        old = self.db.read_bytes()
        with self.assertRaisesRegex(ValueError, "earlier version .* run ingest once"):
            Store(self.db, readonly=True)
        self.assertEqual(self.db.read_bytes(), old)
        self.convert()
        self.assertEqual((content(self.db), self.report(), len(self.said)), (clean, figures, 1))
        self.assertIn("Converting the database", self.said[0])
        with closing(Store(self.db)) as store:  # Another process that waited for the conversion does not repeat it.
            store._convert(self.db, self.said.append)
            self.assertEqual((store.db.execute("PRAGMA freelist_count").fetchone(), len(self.said)), ((0,), 1))

    def test_files_stay_skipped(self):
        """Fault: the conversion loses what tells that a file did not change, and all are read again."""
        self.settled(True)
        for name in "ab":
            self.write(name, "one", "two")
        self.ingest()
        clean = content(self.db)
        earlier(self.db)
        self.convert()
        self.assertEqual(content(self.db), clean)
        self.assertEqual(self.ingest()["unchanged_files"], 2)

    def test_a_payload_without_the_later_fields_is_converted(self):
        """Fault: rows of the first versions stay as payloads for ever, or get a value they never had."""
        def first(payload):
            data = json.loads(payload)
            for name in ("speed", "geo", "unit"):
                data.pop(name)
            del data["tokens"]["write_1h"]
            return json.dumps(data)
        self.fill()
        earlier(self.db, first)
        with closing(sqlite3.connect(self.db)) as db:
            expected = [repr(Event.from_data(json.loads(p))) for p, in db.execute("SELECT payload FROM observations ORDER BY rowid")]
        self.convert()
        self.assertEqual(self.raw(), {})
        with closing(Store(self.db)) as store:
            scopes = store._scopes()
            self.assertEqual([repr(Event.from_data(unpack(scopes, r))) for r in store.db.execute(f"SELECT {COLUMNS} FROM observations ORDER BY rowid")], expected)

    def test_a_payload_that_cannot_be_converted_stops_only_who_reads_it(self):
        """Fault: one bad row stops every ingest and report for good, or becomes good without a word."""
        same = {"true": PAYLOAD.replace('"cache_write": 1', '"cache_write": true'), "zero": PAYLOAD.replace("1000.5", "-0.0"),
                "far": PAYLOAD.replace("1000.5", str(2**70)),
                "float": PAYLOAD.replace('"input_total": 10', '"input_total": 10.0')}  # Columns and `more` give them back.
        raw = {"cut": PAYLOAD[:40], "list": "[]", "unknown": PAYLOAD[:-1] + ', "later": 1}', "nan": PAYLOAD.replace("1000.5", "NaN"),
               "run": PAYLOAD.replace('"run": "s1", ', ""), "empty": PAYLOAD[:-1] + ', "origin_keys": []}'}
        for how in ("retired", "corroborating", "primary"):
            self.db = self.root / how
            self.fill(claude2="corroborating" if how == "corroborating" else "primary")
            with closing(sqlite3.connect(self.db)) as db, db:
                db.execute("UPDATE sources SET status='retired' WHERE id='claude2' AND ?", (how == "retired",))
            figures = self.report()
            earlier(self.db)
            old = self.db.read_bytes()
            for name, payload in {**same, **raw}.items():
                with self.subTest(name, how=how):
                    self.db.write_bytes(old)
                    self.said.clear()
                    with closing(sqlite3.connect(self.db)) as db, db:
                        db.execute("UPDATE observations SET payload=? WHERE source_id='claude2'", (payload,))
                    self.convert()
                    self.assertEqual((self.raw(), len(self.said)), ({"k": payload}, 2) if name in raw else ({}, 1))
                    if how != "primary":
                        self.assertEqual(self.report(), figures)
                        continue
                    with nullcontext() if name in ("zero", "far", "empty") else self.assertRaises((KeyError, TypeError, ValueError)):
                        self.report()

    def test_rows_of_every_chunk(self):
        """Fault: only the first rows are converted and the table of the others is dropped."""
        self.fill()
        clean = content(self.db)
        earlier(self.db)
        old = content(self.db)
        with mock.patch("workflow_auditor.store.CHUNK", 3):
            real = Store._convert_rows
            with mock.patch.object(Store, "_convert_rows", lambda store: (real(store), store.db.execute("DELETE FROM observations WHERE rowid=9"))[0]):
                with self.assertRaisesRegex(ValueError, "would lose events, so nothing was changed"):
                    self.convert()
            self.assertEqual(content(self.db), old)
            self.convert()
        self.assertEqual(content(self.db), clean)

    def test_beside_a_reader(self):
        """Fault: a report that is still reading makes each step of the conversion wait."""
        self.fill()
        earlier(self.db)
        connect = sqlite3.connect
        with closing(connect(self.db)) as reader:
            reader.execute("BEGIN")
            reader.execute("SELECT count(*) FROM observations").fetchone()
            with mock.patch("workflow_auditor.store.sqlite3.connect", lambda *a, **k: connect(*a, **{**k, "timeout": 0})):
                with self.assertRaisesRegex(ValueError, "locked by another process"):
                    self.convert()
        self.assertEqual(self.said, [])

    def test_no_room(self):
        """Fault: a full disk leaves the database half converted, or a failed VACUUM refuses a good one."""
        self.fill()
        earlier(self.db)
        old, connect = content(self.db), sqlite3.connect

        class Full(sqlite3.Connection):
            def execute(self, sql, *args):
                if sql == "VACUUM":
                    raise sqlite3.OperationalError("database or disk is full")
                return super().execute(sql, *args)

        def small(*args, **options):
            db = connect(*args, **options)
            db.execute(f"PRAGMA max_page_count={os.path.getsize(self.db) // 4096}")
            return db
        with mock.patch("workflow_auditor.store.sqlite3.connect", small), self.assertRaisesRegex(ValueError, "No room .* nothing was changed"):
            self.convert()
        self.assertEqual((content(self.db), list(self.root.glob("*-journal"))), (old, []))
        with mock.patch("workflow_auditor.store.sqlite3.connect", lambda *a, **k: connect(*a, **k, factory=Full)):
            self.convert()
        self.assertRegex(self.said[-1], "is converted, but .*full")
        self.report()

    def test_killed_at_any_moment_it_starts_again(self):
        """Fault: a conversion that was cut leaves a database that is neither, or that no later run completes."""
        self.fill()
        clean, figures = content(self.db), self.report()
        for moment in ("INSERT INTO scopes", "INSERT INTO observations", "DROP TABLE payloads", "UPDATE metadata", "COMMIT", "VACUUM"):
            with self.subTest(moment):
                earlier(self.db)
                killed = subprocess.run([sys.executable, "-c", SCRIPT, str(self.db), moment], capture_output=True)
                self.assertEqual((killed.returncode, killed.stderr), (9, b""))
                if moment != "VACUUM":
                    with self.assertRaisesRegex(ValueError, "interrupted transaction; run ingest|earlier version"):
                        Store(self.db, readonly=True)
                self.convert()
                self.assertEqual((content(self.db), self.report()), (clean, figures))

    def test_ingest_says_that_it_converts(self):
        """Fault: the first run after an upgrade is silent for a minute."""
        self.fill()
        earlier(self.db)
        with mock.patch.object(cli, "say", self.said.append):
            cli.import_logs(self.db, self.config)
        self.assertIn("Converting the database", self.said[0])


if __name__ == "__main__":
    unittest.main()
