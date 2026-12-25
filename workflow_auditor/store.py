from __future__ import annotations

from collections import Counter, defaultdict
from contextlib import closing, contextmanager
from dataclasses import MISSING
from pathlib import Path
from typing import Callable, NamedTuple
import hashlib
import json
import math
import os
import sqlite3
import time

from .model import INFORMATIONAL, OPTIONAL, Event, Tokens, reconcile


TABLES = {"metadata", "sources", "observations"}
GROUP_SECONDS, GROUP_ROWS = 1.0, 20_000  # Of files read and not yet stored, inside grouped().
CHUNK = 5000  # Rows converted and read back at a time.
SCHEMA = "3"  # 1 and 2 kept each event as one JSON payload; 2 told that some had Codex copy keys.
# A stored event is a row of columns; `scope`, the number in its file of the values that many events share;
# and `more`, a JSON object with what neither holds, almost always NULL. With a NULL `scope`, `more` is the
# whole payload of an earlier version that _convert() could not turn into columns.
LAYOUT = ("""
        CREATE TABLE IF NOT EXISTS scopes (
          source_id TEXT NOT NULL REFERENCES sources(id) ON DELETE CASCADE,
          n INTEGER NOT NULL, data TEXT NOT NULL,
          PRIMARY KEY(source_id,n)) WITHOUT ROWID""", """
        CREATE TABLE IF NOT EXISTS observations (
          source_id TEXT NOT NULL REFERENCES sources(id) ON DELETE CASCADE,
          event_key TEXT NOT NULL, scope INTEGER,
          at,  -- No type: an integer stays one.
          input_total INTEGER, cache_read INTEGER, cache_write INTEGER, output_total INTEGER, reasoning INTEGER,
          write_5m INTEGER, write_1h INTEGER, origin TEXT, origin2 TEXT, more TEXT,
          active_from, active_to, shell_to,  -- Last, where _add_columns() puts them.
          PRIMARY KEY(source_id,event_key))""", """
        CREATE INDEX IF NOT EXISTS event_lookup ON observations(event_key)""")
COUNTS = tuple(Tokens.__dataclass_fields__)
ADDED = ("active_from", "active_to", "shell_to")  # Native activity; a database of this schema may not have them yet.
COLUMNS = ",".join(("source_id,event_key,scope,at", *COUNTS, "origin,origin2,more", *ADDED))
STORE_ROW = f"INSERT INTO observations({COLUMNS}) VALUES ({','.join('?' * (COLUMNS.count(',') + 1))})"
COPY_KEYS = set(OPTIONAL)  # Absent when empty, as in Event.data(): the copy keys, and the times after the activity.
SCOPE = ("client", "provider", "provider_basis", "model", "repo", "run", "agent", "parent", "role", "role_basis",
         "speed", "geo", "unit")
# The other fields in their order, each with its usual value: a new one needs nothing here, `more` holds it.
USUAL = {**{name: None if field.default is MISSING else field.default for name, field in Event.__dataclass_fields__.items()
            if name not in COPY_KEYS}, "time_kind": "point"}
UNUSUAL = {name: usual for name, usual in USUAL.items() if name not in (*SCOPE, "key", "at", "tokens")}


class Unread(NamedTuple):
    """What a report still needs of the events it only counts: their number by these fields, named as in Event."""
    repo: str
    provider: str
    role: str
    model: str
    agent: str | None
    parent: str | None


def plain_time(value: object) -> bool:
    """A column gives it back as it is."""
    return value is None or type(value) is float and math.isfinite(value) or type(value) is int and abs(value) < 2**63


def pack(event_key: str, data: dict) -> tuple[str, tuple]:
    """The scope and the columns, from `at`, of an event's data()."""
    more = {name: data[name] for name, usual in UNUSUAL.items() if data[name] != usual}
    if data["key"] != event_key:
        more["key"] = data["key"]
    at, counts, origins = data["at"], [data["tokens"][name] for name in COUNTS], data.get("origin_keys", ())
    if not plain_time(at):
        more["at"], at = at, None
    if not all(n is None or type(n) is int and abs(n) < 2**63 for n in counts):  # What SQLite can hold.
        more["tokens"], counts = data["tokens"], [None] * len(COUNTS)
    if len(origins) > 2 or not all(key.isascii() for key in origins):  # A lone surrogate is safe in JSON alone.
        more["origin_keys"], origins = origins, ()
    more.update({name: data[name] for name in OPTIONAL if name in data and name != "origin_keys"})
    native = data["activity_start"], data["activity_end"], data.get("shell_until")
    if data["activity_basis"] == "native" and None not in native[:2] and all(map(plain_time, native)):
        for name in ("activity_start", "activity_end", "activity_basis", "shell_until"):
            more.pop(name, None)
    else:
        native = None, None, None
    return (json.dumps({name: data[name] for name in SCOPE}),
            (at, *counts, *origins, *[None] * (2 - len(origins)), json.dumps(more, allow_nan=False) if more else None, *native))


def unpack(scopes: dict[tuple[str, int], dict], row: tuple) -> dict:
    """The data() that pack() was given, its keys in the same order, from a whole row of observations."""
    source_id, event_key, scope, at, *counts, origin, origin2, more, active_from, active_to, shell_to = row
    if scope is None:
        return json.loads(more)
    data = {**scopes[source_id, scope], "key": event_key, "at": at, "tokens": dict(zip(COUNTS, counts))}
    if origin is not None:
        data["origin_keys"] = [origin] if origin2 is None else [origin, origin2]
    if more is not None:
        data.update(json.loads(more))
    if active_from is not None:
        data.update(activity_start=active_from, activity_end=active_to, activity_basis="native")
        if shell_to is not None:
            data["shell_until"] = shell_to
    return data


def later_fields(data: dict) -> list[str]:
    """What a stored event holds that this version does not know: a later one can add a field without a new schema."""
    counts = data["tokens"] if isinstance(data.get("tokens"), dict) else {}
    return sorted({*data} - {*Event.__dataclass_fields__} | {*counts} - {*COUNTS})


class Store:
    def __init__(self, path: str | Path, readonly: bool = False, say: Callable[[str], None] = lambda text: None):
        """Readers open an existing auditor database read-only; writers create a missing one but never
        adopt an existing file without the auditor schema. A writer converts a database of an earlier
        version, which takes a while: `say` is told."""
        self._snapshot_active = False
        self._snapshot_events = None
        self._widened: dict[str, list[dict]] = {}  # By source, its issues as events() widened them.
        self._group: list | None = None  # Inside grouped(), the writes that wait for flush().
        self.codex_history: dict = {"issues": [], "coverage": {}}  # Filled by events(), as `rest`.
        self.rest: Counter[Unread] = Counter()
        self.path = path = Path(path)
        existing = path.exists()
        if readonly and not existing:
            raise ValueError(f"Database does not exist; ingest first: {path}")
        if existing and not path.is_file():
            raise ValueError(f"Database path is not a file: {path}")
        try:
            self.db = sqlite3.connect(path.resolve().as_uri() + "?mode=ro" if readonly else path, uri=readonly)
        except sqlite3.Error as exc:
            raise ValueError(f"Cannot open database: {path}") from exc
        try:
            if existing:
                objects = self.db.execute("SELECT type, name FROM sqlite_master").fetchall()
                tables = {name for kind, name in objects if kind == "table"}
                version = self.db.execute("SELECT value FROM metadata WHERE key='schema_version'").fetchone() if TABLES <= tables else None
                # A writer takes a file that holds nothing: a creation that never committed leaves one.
                if version is None and (objects or readonly):
                    raise ValueError(f"Not a workflow-auditor database: {path}")
                if version is not None and version[0] not in ("1", "2", SCHEMA):
                    if str(version[0]).isdecimal() and int(version[0]) > int(SCHEMA):
                        raise ValueError(f"A newer version of workflow-auditor wrote this database (schema "
                                         f"{version[0]}): upgrade to read it: {path}")
                    raise ValueError("Unsupported database schema")
                if version is not None and version[0] != SCHEMA:
                    if readonly:
                        raise ValueError("An earlier version of workflow-auditor wrote this database: run ingest once "
                                         "to convert it. It is one way: copy the file first if you may go back to "
                                         f"that version: {path}")
                    self._convert(path, say)
            if not readonly:
                self._initialize()
        except sqlite3.OperationalError as exc:  # Before DatabaseError, its base class.
            self.db.close()
            name = getattr(exc, "sqlite_errorname", "")
            if name == "SQLITE_READONLY_ROLLBACK":
                raise ValueError(f"Database has an interrupted transaction; run ingest to recover it: {path}") from exc
            if name in ("SQLITE_BUSY", "SQLITE_LOCKED"):
                raise ValueError(f"Database is locked by another process; retry when it finishes: {path}") from exc
            raise ValueError(f"Cannot open database ({exc}): {path}") from exc
        except sqlite3.DatabaseError as exc:
            self.db.close()
            raise ValueError(f"Not an SQLite database: {path}") from exc
        except BaseException:  # Ctrl-C too: closing rolls an unfinished creation back.
            self.db.close()
            raise

    def _initialize(self) -> None:
        self.db.execute("PRAGMA foreign_keys=ON")
        # One transaction: the database is made whole or not at all.
        self.db.executescript("""
        BEGIN IMMEDIATE;
        CREATE TABLE IF NOT EXISTS metadata (key TEXT PRIMARY KEY, value TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS sources (
          id TEXT PRIMARY KEY, registration TEXT NOT NULL, path TEXT NOT NULL,
          sha256 TEXT, status TEXT NOT NULL, detail TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS quota (
          source_id TEXT NOT NULL REFERENCES sources(id) ON DELETE CASCADE,
          n INTEGER NOT NULL, at REAL NOT NULL, limit_id TEXT, minutes INTEGER NOT NULL,
          used REAL NOT NULL, resets_at INTEGER NOT NULL, balance TEXT,
          PRIMARY KEY(source_id,n)) WITHOUT ROWID;
        """ + ";".join(LAYOUT) + f""";
        INSERT OR IGNORE INTO metadata VALUES ('schema_version','{SCHEMA}');
        COMMIT;
        """)
        self._add_columns()

    def _missing_columns(self) -> list[str]:
        have = {row[1] for row in self.db.execute("PRAGMA table_info(observations)")}
        return [name for name in ADDED if name not in have]

    def _add_columns(self) -> None:
        """No row is rewritten. Looked at again under the lock: another process may have added them."""
        if self._missing_columns():
            self.db.execute("BEGIN IMMEDIATE")
            for name in self._missing_columns():
                self.db.execute(f"ALTER TABLE observations ADD COLUMN {name}")
            self.db.commit()

    def _columns(self) -> str:
        """COLUMNS as this database can give them: reading never adds one."""
        missing = self._missing_columns()
        return ",".join(f"NULL AS {name}" if name in missing else name for name in COLUMNS.split(","))

    def _convert(self, path: Path, say: Callable[[str], None]) -> None:
        """From JSON payloads to columns, in one transaction: stopped at any moment, nothing changed. Each
        row is read back and must give its payload byte for byte; one that does not stays as it was."""
        db, size = self.db, os.path.getsize(path)
        try:
            db.execute("PRAGMA secure_delete=OFF")  # On in some builds: the journal would hold the whole old table.
            db.execute("BEGIN EXCLUSIVE")  # Beside a reader it would wait at every step, not once.
            if db.execute("SELECT value FROM metadata WHERE key='schema_version'").fetchone()[0] == SCHEMA:
                db.rollback()  # Another process converted it while this one waited.
                return
            say(f"Converting the database ({size / 1e6:,.0f} MB) to this version's smaller layout, once. It can take "
                "some minutes; earlier versions will not read it.")
            db.execute("ALTER TABLE observations RENAME TO payloads")
            db.execute("DROP INDEX IF EXISTS event_lookup")
            for statement in LAYOUT[:-1]:
                db.execute(statement)
            kept = self._convert_rows()
            if db.execute("SELECT (SELECT count(*) FROM payloads)<>(SELECT count(*) FROM observations)").fetchone()[0]:
                raise ValueError(f"The conversion would lose events, so nothing was changed: {path}")
            db.execute("DROP TABLE payloads")
            db.execute(LAYOUT[-1])
            db.execute("UPDATE metadata SET value=? WHERE key='schema_version'", (SCHEMA,))
            db.commit()
        except sqlite3.OperationalError as exc:
            if getattr(exc, "sqlite_errorname", "") != "SQLITE_FULL":
                raise
            db.rollback()
            db.execute("SELECT 1 FROM metadata").fetchone()  # What a full disk left half undone is undone here, not by the next reader.
            raise ValueError(f"No room to convert the database, so nothing was changed: it needs about {size * .6 / 1e6:,.0f} MB "
                             f"free beside it, and some in the temporary folder: {path}") from exc
        if kept:
            say(f"{kept:,} stored events could not be converted and stay as they were.")
        try:
            db.execute("VACUUM")
        except sqlite3.OperationalError as exc:
            say(f"The database is converted, but the disk space it no longer needs stays in its file, for later use ({exc}).")

    def _convert_rows(self) -> int:
        """Returns how many stay as they were."""
        db, kept = self.db, 0
        numbers: dict[str, dict[str, int]] = defaultdict(dict)  # Per source, its scopes, numbered as replace_source() does.
        scopes: dict[tuple[str, int], dict] = {}
        with closing(db.execute("SELECT rowid,source_id,event_key,CAST(payload AS BLOB) FROM payloads ORDER BY rowid")) as payloads:
            while chunk := payloads.fetchmany(CHUNK):
                texts, rows = {}, []
                for rowid, source_id, event_key, payload in chunk:
                    try:
                        text = payload.decode()
                        data = json.loads(text)
                        if data.keys() - COPY_KEYS != USUAL.keys() or tuple(data["tokens"]) != COUNTS:
                            data = Event.from_data(data).data()  # Written before the event had all these fields.
                            text = json.dumps(data)
                        scope, columns = pack(event_key, data)
                    except Exception:  # Whatever is wrong with it, the reports that read it will say, as before.
                        continue
                    n = numbers[source_id].setdefault(scope, len(numbers[source_id]))
                    if (source_id, n) not in scopes:
                        db.execute("INSERT INTO scopes VALUES (?,?,?)", (source_id, n, scope))
                        scopes.update(self._scopes("WHERE source_id=? AND n=?", source_id, n))
                    texts[rowid] = text
                    rows.append((rowid, source_id, event_key, n, *columns))
                db.executemany(STORE_ROW.replace("(source_id", "(rowid,source_id").replace("(?", "(?,?"), rows)
                wrong = [rowid for rowid, *row in db.execute(f"SELECT rowid,{COLUMNS} FROM observations WHERE rowid>=?", (chunk[0][0],))
                         if json.dumps(unpack(scopes, row)) != texts[rowid]]
                db.executemany("DELETE FROM observations WHERE rowid=?", [(rowid,) for rowid in wrong])
                whole = [(rowid,) for rowid, *_ in chunk if rowid not in texts] + [(rowid,) for rowid in wrong]
                db.executemany("INSERT INTO observations(rowid,source_id,event_key,more) "
                               "SELECT rowid,source_id,event_key,payload FROM payloads WHERE rowid=?", whole)
                kept += len(whole)
        return kept

    def _scopes(self, where: str = "", *values) -> dict[tuple[str, int], dict]:
        return {(source_id, n): {**USUAL, **json.loads(data)}
                for source_id, n, data in self.db.execute("SELECT source_id,n,data FROM scopes " + where, values)}

    def close(self) -> None:
        self.db.close()

    @contextmanager
    def read_snapshot(self):
        """All report reads see one committed SQLite version, including import state."""
        owned = not self.db.in_transaction
        if owned:
            self.db.execute("BEGIN")
            self._snapshot_active = True
            self._snapshot_events = None
        try:
            yield
        finally:
            if owned:
                self.db.rollback()
                self._snapshot_active = False
                self._snapshot_events = None

    def put_config(self, config: dict, import_state: dict | None = None) -> None:
        # Persist only the accounting configuration, never unrelated environment/auth fields.
        source_fields = {"name", "kind", "roots", "pattern", "exclude", "repo", "provider", "role",
                         "agent", "accounting_role", "exclude_agents", "since", "until", "rotation_policy"}
        config = {k: config[k] for k in ("sources", "repo_aliases", "agent_roles", "type_roles", "prices") if k in config}
        config["sources"] = [{k: v for k, v in s.items() if k in source_fields} for s in config.get("sources", [])]
        with self.db:
            self.db.execute("INSERT OR REPLACE INTO metadata VALUES ('config',?)", (json.dumps(config),))
            if import_state is not None:
                self.db.execute("INSERT OR REPLACE INTO metadata VALUES ('import_state',?)", (json.dumps(import_state),))

    def config(self) -> dict:
        row = self.db.execute("SELECT value FROM metadata WHERE key='config'").fetchone()
        return json.loads(row[0]) if row else {}

    def set_import_state(self, state: str, details: dict | None = None) -> None:
        with self.db:
            self.db.execute("INSERT OR REPLACE INTO metadata VALUES ('import_state',?)",
                            (json.dumps({"state": state, **(details or {})}),))

    def import_state(self) -> dict:
        row = self.db.execute("SELECT value FROM metadata WHERE key='import_state'").fetchone()
        return json.loads(row[0]) if row else {"state": "unverified"}

    @contextmanager
    def grouped(self):
        """Inside, replace_source() and failed_source() keep their writes in memory until flush(), so that
        many files share one commit: do not read back what they store. What is left is stored on the way
        out, after Ctrl-C or an error too, unless SQLite just refused; if that fails, the first error
        stays, with a note."""
        self._group, self._rows, self._since = [], 0, time.monotonic()
        try:
            yield
            self.flush()
        except sqlite3.Error:
            raise
        except BaseException as stopped:
            try:
                self.flush()
            except Exception as exc:
                stopped.add_note(f"The files read last could not be stored: {exc}")
            raise
        finally:
            self._group = None

    def flush(self, due: bool = False) -> None:
        """Store the group in one transaction, in order; with `due`, only once it is old or large enough."""
        if due and self._rows < GROUP_ROWS and time.monotonic() - self._since < GROUP_SECONDS:
            return
        if self._group:
            written = False
            try:
                self.db.execute("BEGIN IMMEDIATE")
                for write in self._group:
                    write()
                written = True
                self.db.commit()
            except BaseException as exc:
                if self.db.in_transaction:
                    self.db.rollback()
                elif written and not isinstance(exc, sqlite3.Error):
                    self._group = []  # Ctrl-C while the commit went through: not to be stored twice.
                raise
        self._group, self._rows, self._since = [], 0, time.monotonic()

    def _store(self, rows: int, write: Callable[[], None], *texts: str) -> None:
        """Everything about one file: written now in its own transaction, or with its group."""
        for text in texts:
            text.encode()  # SQLite refuses a lone surrogate: found here, it is this file's error alone.
        if self._group is None:
            with self.db:
                write()
        else:
            self._group.append(write)
            self._rows += rows

    def replace_source(self, source_id: str, registration: str, path: str, digest: str,
                       events: list[Event], detail: dict, primary: bool = True,
                       quota: list[tuple] | tuple = ()) -> None:
        # Replacement and all its observations commit atomically. No raw text is stored.
        # A Claude response seen under several runs in one file is stored once per run (event_key
        # "key:run"): only events() sees every source and so ranks runs by their own activity.
        claude = detail.get("kind") == "claude"
        local: dict[tuple[str, str], list[Event]] = defaultdict(list)
        for event in events:
            local[(event.key, event.run if claude else "")].append(event)
        runs = Counter(key for key, _ in local)
        observations = []
        scopes: dict[str, int] = {}
        for (key, run), values in local.items():
            event, issues = reconcile(values, claude)
            for code in issues:
                where = {"sources": [path]} if code == "speed_geo_mismatch" else {}
                detail.setdefault("notes" if code in INFORMATIONAL else "issues", []).append({"code": code, "event": key, **where})
            event_key = key if runs[key] == 1 else f"{key}:{run}"
            scope, columns = pack(event_key, event.data())
            observations.append((source_id, event_key, scopes.setdefault(scope, len(scopes)), *columns))
        detail["primary"] = primary
        detail["observations"] = len(observations)
        if "receipt" in detail:
            detail["receipt"]["observations"] = len(observations)
            from .retention import receipt_matches
            config = self.config()
            source = next(s for s in config["sources"] if s["name"] == registration)
            detail["provenance_valid"], detail["provenance_reason"] = receipt_matches(
                {**detail, "sha256": digest}, source, config)
        row = (source_id, registration, path, digest, "imported", json.dumps(detail))
        readings = [(source_id, n, *reading) for n, reading in enumerate(quota)]

        def write() -> None:
            self.db.execute("INSERT OR REPLACE INTO sources VALUES (?,?,?,?,?,?)", row)
            self.db.executemany("INSERT INTO scopes VALUES (?,?,?)", [(source_id, n, scope) for scope, n in scopes.items()])
            self.db.executemany(STORE_ROW, observations)
            self.db.executemany("INSERT INTO quota VALUES (?,?,?,?,?,?,?,?)", readings)
        self._store(1 + len(observations) + len(readings), write, registration, path, *(row[1] for row in observations))

    def replay_receipts(self, source: dict, config: dict) -> None:
        from .retention import receipt_matches
        rows = self.db.execute("SELECT id,sha256,detail FROM sources WHERE registration=?", (source["name"],)).fetchall()
        with self.db:
            for sid, digest, raw in rows:
                detail = json.loads(raw)
                if "receipt" in detail:
                    judged = receipt_matches({**detail, "sha256": digest}, source, config)
                    if judged != (detail.get("provenance_valid"), detail.get("provenance_reason")):
                        detail["provenance_valid"], detail["provenance_reason"] = judged
                        # Not over a row that another ingest stored meanwhile: its `read` would tell of other content.
                        self.db.execute("UPDATE sources SET detail=? WHERE id=? AND detail=?", (json.dumps(detail), sid, raw))

    def keep_sources(self, source: dict, kept: dict[str, tuple[list, dict]], known: dict[str, dict], primary: bool) -> None:
        """Refresh what the rows of files not read again say of the registration. `kept` has the roots that
        match each file now and its Folders.marks(), and `known` the rows as they were read: one stored
        meanwhile by another ingest stays."""
        from .retention import membership_settings, receipt_roots
        roots, settings, changes = receipt_roots(source), membership_settings(source), []
        for source_id, (matching, folders) in kept.items():
            detail = {k: v for k, v in known[source_id].items() if k not in ("id", "registration", "path", "sha256", "status")}
            now = {**detail, "primary": primary, "matching_roots": matching, "membership_settings": settings,
                   "receipt": {**detail["receipt"], "roots": roots}, "folders": folders}
            if now != detail:
                changes.append((json.dumps(now), source_id, json.dumps(detail)))
        with self.db:
            self.db.executemany("UPDATE sources SET detail=? WHERE id=? AND detail=?", changes)

    def file_content(self, source_id: str) -> str:
        """A digest of what is stored of a file, without `read` nor what keep_sources() refreshes."""
        digest, status, raw = self.db.execute("SELECT sha256,status,detail FROM sources WHERE id=?", (source_id,)).fetchone()
        detail = json.loads(raw)
        detail["receipt"].pop("roots")
        content = hashlib.sha256(json.dumps([digest, status, {k: v for k, v in detail.items() if k not in (
            "read", "folders", "primary", "matching_roots", "membership_settings")}]).encode())
        for table, order in (("scopes", "n"), ("observations", "event_key"), ("quota", "n")):
            for row in self.db.execute(f"SELECT * FROM {table} WHERE source_id=? ORDER BY {order}", (source_id,)):
                content.update(json.dumps(row).encode())
        return content.hexdigest()

    def failed_source(self, source_id: str, registration: str, path: str, code: str, primary: bool | None = None) -> None:
        # Keep the previous receipt and observations; explicitly mark them stale. The accounting role
        # comes from the registration when known, else from the previous receipt.
        judged = bool(path) and code.startswith("source_import_failed:")
        config = self.config() if judged else {}  # Now: another ingest may put its own before the group is stored.

        def write() -> None:  # Reads the previous row in the transaction that replaces it.
            row = self.db.execute("SELECT detail,status,sha256 FROM sources WHERE id=?", (source_id,)).fetchone()
            detail = json.loads(row[0]) if row else {}
            status = "retired" if row and row[1] == "retired" and row[2] is not None else "unavailable"
            issues = detail.setdefault("collection_issues" if status == "retired" else "issues", [])
            placeholder_code = code in ("registered_root_missing", "registered_root_unreadable", "no_matching_files")
            if (status != "retired" and not placeholder_code) or not any(i.get("code") == code for i in issues):
                issues.append({"code": code})
            if primary is not None:
                detail["primary"] = primary
            if judged and (not row or row[2] is None):
                from .retention import membership_settings
                source = next(s for s in config["sources"] if s["name"] == registration)
                detail["membership_settings"] = membership_settings(source)
            self.db.execute("INSERT INTO sources VALUES (?,?,?,?,?,?) ON CONFLICT(id) DO UPDATE SET status=excluded.status,detail=excluded.detail",
                            (source_id, registration, path, None, status, json.dumps(detail)))
        self._store(1, write, registration, path)

    def sources(self, include_retired: bool = False, widened: bool = False) -> list[dict]:
        # widened: with the windows the last events() widened. A report asks for them; what is stored never has them.
        active = {s["name"] for s in self.config().get("sources", [])}
        return [{"id": r[0], "registration": r[1], "path": r[2], "sha256": r[3],
                 "status": r[4], **json.loads(r[5]),
                 **({"issues": self._widened[r[0]]} if widened and r[0] in self._widened else {})}
                for r in self.db.execute("SELECT id,registration,path,sha256,status,detail FROM sources ORDER BY id")
                if (not active or r[1] in active) and (include_retired or r[4] != "retired")]

    def former_sources(self) -> list[dict]:
        """The captured files of registrations that were renamed or removed."""
        active = {s["name"] for s in self.config().get("sources", [])}
        return [{**json.loads(detail), "id": sid, "path": path, "sha256": digest} for sid, path, digest, detail in self.db.execute(
            "SELECT id,path,sha256,detail FROM sources WHERE sha256 IS NOT NULL AND registration NOT IN "
            f"({','.join('?' * len(active))}) ORDER BY id", sorted(active))]

    def inactive_registrations(self) -> list[dict]:
        active = {s["name"] for s in self.config().get("sources", [])}
        captured = self.db.execute("SELECT registration,count(*) FROM sources WHERE sha256 IS NOT NULL "
                                   "GROUP BY registration ORDER BY registration").fetchall()
        return [{"registration": name, "captured_files": files, "observations": self.db.execute(
                    "SELECT count(*) FROM sources s JOIN observations o ON o.source_id=s.id "
                    "WHERE s.registration=? AND s.sha256 IS NOT NULL", (name,)).fetchone()[0]}
                for name, files in captured if name not in active]

    def retire_empty(self, registration: str) -> None:
        with self.db:
            self.db.execute("UPDATE sources SET status='retired' WHERE registration=? AND path='' AND sha256 IS NULL", (registration,))

    def set_unread(self, source_id: str, registration: str, files: int, primary: bool) -> None:
        """Rewrite or retire the one row counting a registration's rollouts that need zstd to be read."""
        with self.db:
            if files:
                detail = {"issues": [{"code": "zstd_unavailable", "files": files}], "primary": primary}
                self.db.execute("INSERT OR REPLACE INTO sources VALUES (?,?,'',NULL,'unavailable',?)",
                                (source_id, registration, json.dumps(detail)))
            else:
                self.db.execute("UPDATE sources SET status='retired' WHERE id=?", (source_id,))

    def finish_registration(self, source: dict, seen: set[str], primary: bool, roots: list[dict], failed_imports: set[str] = frozenset()) -> None:
        from .retention import lexical, membership, exclusion_proven, snapshot_problem, captured_file, parent_directory_present
        changes = []  # One transaction, at the end: no row's decision reads another's.
        for row in self.sources(include_retired=True):
            if row["registration"] != source["name"] or row["id"] in seen:
                continue
            sid, path, status = row["id"], row.get("real_path", row["path"]), row["status"]
            if source["kind"] == "codex" and path.endswith(".jsonl.zst"):
                # An earlier version's import of raw compressed bytes; the logical path replaces it.
                changes.append(("UPDATE sources SET status='retired' WHERE id=?", (sid,)))
                continue
            detail = {k: v for k, v in row.items() if k not in ("id", "registration", "path", "sha256", "status")}
            if row["sha256"] is None:
                detail["primary"] = primary
                if not path:
                    pass  # The final empty-registration decision owns this sentinel.
                elif any(i.get("code", "").startswith("registered_root_") for i in detail.get("issues", [])):
                    key = lexical(path, source["kind"])
                    if (not any(r["identity"] == key for r in roots)
                            or any(r["identity"] == key and r["health"] == "healthy" for r in roots)):
                        status = "retired"
                else:
                    status = "unavailable" if membership(path, source, roots)[0] or not exclusion_proven(path, source, roots, [], detail) else "retired"
            else:
                if status == "retired" and "membership_exclusion" not in detail:
                    continue
                receipt = detail.get("receipt")
                previous = detail.get("matching_roots") or (receipt.get("roots", []) if isinstance(receipt, dict) else [])
                previous = previous if isinstance(previous, list) else []
                previous = [r for r in previous if isinstance(r, dict)
                            and all(isinstance(r.get(k), str) for k in ("identity", "resolved", "type"))]
                matched, reason = membership(path, source, roots, previous)
                if not matched and exclusion_proven(path, source, roots, previous, detail):
                    tag = detail.setdefault("membership_exclusion", {"prior_status": status})
                    tag.update(reason=reason)
                    tag.pop("restore_refused", None)
                    status = "retired"
                else:
                    if status == "retired":
                        count = self.db.execute("SELECT count(*) FROM observations WHERE source_id=?", (sid,)).fetchone()[0]
                        refused = "invalid_receipt" if not detail.get("provenance_valid") else "count_mismatch" if count != detail.get("observations") else None
                        if refused:
                            detail["membership_exclusion"].update(reason="selected" if matched else "membership_unverifiable", restore_refused=refused)
                            changes.append(("UPDATE sources SET detail=? WHERE id=?", (json.dumps(detail), sid)))
                            continue
                        detail.pop("membership_exclusion")
                    if matched:
                        detail["matching_roots"] = matched
                    detail["primary"] = primary
                    # A failed last import stays stale until replace_source succeeds.
                    if any(i.get("code", "").startswith("source_import_failed:")
                           for i in detail.get("issues", []) + detail.get("collection_issues", [])):
                        failed_imports = failed_imports | {sid}
                    code = "source_disappeared_after_snapshot"
                    if not matched:
                        code = "membership_unverifiable"
                    elif not any(r["health"] == "healthy" or r["health"] == "missing"
                                 and parent_directory_present(r) and captured_file(r, row) for r in matched):
                        code = "registered_root_unavailable"
                    else:
                        try:
                            Path(path).stat()
                            code = "source_omitted_by_discovery"
                        except FileNotFoundError:
                            pass
                        except OSError:
                            code = "known_path_stat_failed"
                    if sid not in failed_imports:
                        detail["collection_issues"] = [{"code": code}]
                    status = "unavailable"
                    count = self.db.execute("SELECT count(*) FROM observations WHERE source_id=?", (sid,)).fetchone()[0]
                    problem = snapshot_problem(row, source, self.config(), count)
                    if (code == "source_disappeared_after_snapshot" and sid not in failed_imports
                            and source.get("rotation_policy", "retain") == "retain"
                            and problem not in ("invalid_receipt", "count_mismatch")):
                        status = "rotated"
                        detail["retention"] = {"reason": code}
                        detail["collection_issues"] = []
            changes.append(("UPDATE sources SET status=?,detail=? WHERE id=?", (status, json.dumps(detail), sid)))
        with self.db:
            for change in changes:
                self.db.execute(*change)

    def _named_by_folder(self, key: str, kinds: dict[str, str]) -> bool:
        """All that hold the event are Codex rollouts, or logs that recorded one same folder, and no registration states
        their repository: two that state different ones, or that recorded different folders, do conflict."""
        stated = {s["name"] for s in self.config().get("sources", []) if s.get("repo")}
        rows = [row for row in self.db.execute("SELECT s.id,s.registration,s.detail FROM observations o JOIN sources s ON s.id=o.source_id "
                                               "WHERE o.event_key=?", (key,)) if row[0] in kinds]
        if any(name in stated for _, name, _ in rows):
            return False
        if all(kinds[sid] == "codex" for sid, _, _ in rows):
            return True
        folders = set()
        for _, _, detail in rows:
            pairs = json.loads(detail).get("receipt", {}).get("attribution") or [{}]  # A normalized row names no folder.
            folders.update(pair.get("inputs", {}).get("cwd") for pair in pairs)
        return len(folders) == 1 and None not in folders

    def _paths(self, key: str, paths: dict[str, str]) -> list[str]:
        # The primary source files of one response, stored under event_key "key" or "key:run".
        rows = self.db.execute("SELECT source_id,event_key,more FROM observations WHERE event_key=? OR (event_key>? AND event_key<?)",
                               (key, key + ":", key + ";"))
        return sorted({paths[s] for s, stored, more in rows if s in paths and json.loads(more or "{}").get("key", stored) == key})

    def _together(self, scopes: dict[tuple[str, int], dict], kinds: dict) -> tuple[set, set] | tuple[None, None]:
        """The keys that several rows can hold and the agents with several parents: such rows are read with any
        dates, since each can change what the others give. Files that no report counts (not in `kinds`) add some, which only
        reads more. None and None when a row is still the payload of an earlier version: what it holds is not known unread."""
        keys = {key for key, in self.db.execute("SELECT event_key FROM observations GROUP BY event_key HAVING count(*)>1")}
        for source_id, scope, more in self.db.execute("SELECT source_id,scope,more FROM observations WHERE more IS NOT NULL"):
            if source_id not in kinds:
                continue
            if scope is None:
                return None, None
            keys.add(dict(json.loads(more)).get("key"))  # Stored under "key:run"; another file can hold it under "key".
        parents: dict[str, set] = defaultdict(set)
        for data in scopes.values():
            parents[data["agent"]].add(data["parent"])
        return keys, {agent for agent, found in parents.items() if agent and len(found) > 1}

    def events(self, since: float | None = None, until: float | None = None) -> tuple[list[Event], list[dict]]:
        """Every event and issue. With dates, an event outside them is only counted, in `rest`, when a report can say
        no more of it: a point with a known time, alone under its key, whose agent has one parent and
        whose native times are outside too. Its row still
        tells what it means for the others: copies, forks, the dates of issues. It is not validated."""
        dates = since, until
        if self._snapshot_active and self._snapshot_events is not None and self._snapshot_events[0] == dates:
            return self._snapshot_events[1]
        # Issues include informational codes (model.INFORMATIONAL), also those noted at import.
        primary = [s for s in self.sources() if s.get("primary", True)]
        kinds = {s["id"]: s.get("kind") for s in primary}
        paths = {s["id"]: s["path"] for s in primary}
        grouped: dict[str, list[Event]] = defaultdict(list)
        claude: dict[str, bool] = {}  # Copy rules apply only when every observation is from a Claude transcript.
        held: dict[str, set[str]] = defaultdict(set)  # Per run, the Claude responses it holds.
        # Codex counters copied from another rollout. Every primary key is collected before any row
        # is skipped, so a fork of a fork resolves against its immediate parent.
        lineage = {s["id"]: s["codex_copy"] for s in primary if s.get("kind") == "codex" and "codex_copy" in s}
        observed = {key for source_id, key in self.db.execute("SELECT source_id,event_key FROM observations")
                    if source_id in kinds} if lineage else set()
        parents = {c["parent"] for c in lineage.values() if "parent" in c}
        seen_parents: set[str] = set()
        copies: dict[str, int] = {}  # Skipped event key -> input tokens.
        copy_files, continued, unbased = set(), set(), {}  # unbased: source -> time of its starting row.
        runs: dict[str, set[str]] = defaultdict(set)  # Per source, the runs of its rows.
        spans: dict[str, dict[str, list[float]]] = defaultdict(dict)  # Per run and source, its first and last row.
        copied_until: dict[str, list[float | None]] = defaultdict(list)  # Per fork file, its copied counters' times.
        times: dict[str, float | None] = {}  # Per Claude response, its owner time, as first() gives it.
        scopes = self._scopes()
        low, high = -math.inf if since is None else since, math.inf if until is None else until
        shared_keys, tangled = self._together(scopes, kinds) if dates != (None, None) else (None, None)
        current, active, places, counted = None, False, {}, []  # places: of the current source, by scope; counted: of all.
        copied_alone, copied_input = 0, 0  # The copies whose events are only counted: not in `copies`, for memory.
        for row in self.db.execute(f"SELECT {self._columns()} FROM observations ORDER BY source_id,event_key"):
            source_id = row[0]
            if source_id != current:
                current, active, places = source_id, source_id in kinds, {}
            if active:
                key, at = row[1], row[3]
                # Its native times do not touch the dates either: a report that uses them must have the event.
                if (shared_keys is not None and row[13] is None and at is not None and not low <= at < high and key not in shared_keys
                        and (row[14] is None or row[14] >= high or (row[15] if row[16] is None else row[16]) <= low)):
                    if row[2] not in places:
                        data = scopes[source_id, row[2]]
                        run = data["run"]
                        runs[source_id].add(run)
                        if run in parents:
                            seen_parents.add(run)
                        # Its count, its fields, and what its rows add to: the span and responses of the run, the copies' times.
                        places[row[2]] = None if data["agent"] in tangled else [
                            0, Unread(*(data[name] for name in Unread._fields)), spans[run].setdefault(source_id, [at, at]),
                            held[run] if kinds[source_id] == "claude" else None,
                            copied_until[source_id] if lineage and kinds[source_id] == "codex" else None]
                        counted.append(places[row[2]])
                    if place := places[row[2]]:
                        _, _, span, responses, copy_times = place
                        if at < span[0]:
                            span[0] = at
                        elif at > span[1]:
                            span[1] = at
                        if responses is not None:
                            responses.add(key)
                            times[key] = at
                        elif row[11] is not None and copy_times is not None:
                            copy_times.append(at)
                            if row[11] in observed or row[12] in observed:
                                copied_alone, copied_input = copied_alone + 1, copied_input + (row[4] or 0)
                                copy_files.add(paths[source_id])
                                continue
                        place[0] += 1
                        continue
                data = unpack(scopes, row)
                if parents and data["run"] in parents:  # Under any kind, as for the keys.
                    seen_parents.add(data["run"])
                runs[source_id].add(data["run"])
                if data.get("at") is not None:
                    span = spans[data["run"]].setdefault(source_id, [data["at"], data["at"]])
                    span[:] = min(span[0], data["at"]), max(span[1], data["at"])
                if lineage and kinds[source_id] == "codex":
                    if "origin_keys" in data:
                        copied_until[source_id].append(data.get("at"))
                    if "origin_keys" in data and not observed.isdisjoint(data["origin_keys"]):
                        copies[data["key"]] = data["tokens"]["input_total"] or 0
                        copy_files.add(paths[source_id])
                        continue
                    if "base_keys" in data:
                        seen = observed.intersection(data["base_keys"])
                        if seen == {data["key"]}:  # A zero request: its base is its own total, so another file must hold it.
                            seen = {s for (s,) in self.db.execute("SELECT source_id FROM observations WHERE event_key=?", (data["key"],))
                                    if s in kinds and paths[s] != paths[source_id]}
                        if seen:
                            continued.add(source_id)
                        else:
                            unbased[source_id] = data.get("at")
                try:
                    event = Event.from_data(data)
                except TypeError as exc:
                    if fields := later_fields(data):
                        raise ValueError(f"A newer version of workflow-auditor wrote to this database, or a row is damaged (field {', '.join(fields)}): "
                                         f"upgrade to read it: {self.path}") from exc
                    raise
                grouped[event.key].append(event)
                claude[event.key] = claude.get(event.key, True) and kinds[source_id] == "claude"
                if kinds[source_id] == "claude":
                    held[event.run].add(event.key)
        self.rest = Counter()  # Set, like codex_history, with every computation.
        for place in counted:
            if place and place[0]:
                self.rest[place[1]] += place[0]
        contains: dict[tuple[str, str], bool] = {}
        owns: dict[tuple[str, frozenset[str]], float | None] = {}

        def first(key: str) -> float | None:  # A response's owner time: its earliest observation.
            if key not in times:
                times[key] = min((e.at for e in grouped[key] if e.at is not None), default=None)
            return times[key]

        def copied(run: str, other: str) -> bool:
            # run holds all of other and more, and adds nothing before other's latest response: run
            # copied other and continued. An earlier extra makes other a tail copy of run instead.
            # Asked only for runs tied on one copied response; each pair of runs is compared once.
            if (run, other) not in contains:
                mine, theirs, result = held[run], held[other], False
                if theirs < mine:  # Untimed responses decide nothing.
                    shared, added = [first(k) for k in theirs], [first(k) for k in mine - theirs]
                    result = None not in shared + added and min(added) >= max(shared)
                contains[run, other] = result
            return contains[run, other]

        def own_start(run: str, rivals: frozenset[str]) -> float | None:
            # run's earliest timed Claude response that no rival still contending for a response holds.
            # Asked only when several runs contend; each run and rival set is computed once.
            if (run, rivals) not in owns:
                mine = (first(k) for k in held[run] if not any(k in held[o] for o in rivals))
                owns[run, rivals] = min((t for t in mine if t is not None), default=None)
            return owns[run, rivals]
        events, issues = [], [note for s in primary for note in s.get("notes", [])]
        for key, values in grouped.items():
            event, conflicts = reconcile(values, claude[key], own_start, copied, lambda: self._named_by_folder(key, kinds))
            events.append(event)
            issues.extend({"code": code, "event": key, **({"sources": self._paths(key, paths)} if code == "speed_geo_mismatch" else {})}
                          for code in conflicts)
        def until(times: list[float | None]) -> dict:  # Open before; no window when a time is unknown.
            return {"when": [None, max(times)]} if times and None not in times else {}

        missing = [(sid, {"code": "fork_parent_missing", "line": c["meta_line"], **until(copied_until[sid])})
                   for sid, c in lineage.items() if "parent" in c and c["parent"] not in seen_parents]
        missing += [(sid, {"code": "counter_base_missing", "line": lineage[sid]["base_line"], **until([unbased[sid]])})
                    for sid in sorted(unbased)]
        # A loss in one file can move another file's event, beyond the window its own records give.
        forks: dict[str, set[str]] = defaultdict(set)  # Per run, the runs of the files forked from it.
        for sid, c in lineage.items():
            if "parent" in c:
                forks[c["parent"]] |= runs[sid]
        shared: dict[str, tuple[float, float] | None] = {}  # Per Claude source, the span of its runs' responses that other runs hold too.

        def shared_span(source_id: str) -> tuple[float, float] | None:
            if source_id not in shared:
                times = [e.at for k in set().union(*(held[r] for r in runs[source_id])) if len({e.run for e in grouped.get(k, ())}) > 1
                         for e in grouped[k] if e.at is not None]
                shared[source_id] = (min(times), max(times)) if times else None
            return shared[source_id]

        def widen(source_id: str, issue: dict) -> dict:
            if "when" not in issue:
                return issue
            low, high = issue["when"]
            named = runs.get(source_id) or {r for r in [lineage.get(source_id, {}).get("run")] if r}
            if not named:  # A file that names no run: any other file may hold the same one.
                low, high = low if kinds[source_id] == "codex" else None, None
            elif kinds[source_id] == "codex":
                # What this file lost, another file of the run or a fork of it counts at its own time.
                others = [span for r in named if spans[r].keys() - {source_id} for span in spans[r].values()]
                if low is not None:  # Equal totals of one run merge into the earliest.
                    low = min([low, *(first for first, _ in others)])
                if high is not None:
                    high = max([high, *(last for r in named for s, (_, last) in spans[r].items() if s != source_id),
                                *(last for r in named for fork in forks[r] for _, last in spans[fork].values())])
            elif span := shared_span(source_id):  # Which run owns a shared response can change.
                low = None if low is None else min(low, span[0])
                high = None if high is None else max(high, span[1])
            return {**issue, "when": [low, high]}

        self._widened = {s["id"]: [widen(s["id"], i) for i in s["issues"]] for s in primary
                         if any("when" in i for i in s.get("issues", []))}
        missing = [(sid, widen(sid, issue)) for sid, issue in missing]
        coverage = {}
        if copies or copied_alone:
            coverage["copied_codex_history"] = {"files": len(copy_files), "events": len(copies) + copied_alone,
                                                "input_tokens": sum(copies.values()) + copied_input}
        if continued:
            coverage["continued_codex_sessions"] = {"files": len({paths[s] for s in continued})}
        # Set with every computation, so it always matches the events returned beside it.
        self.codex_history = {"issues": [(sid, paths[sid], issue) for sid, issue in missing], "coverage": coverage}
        if self._snapshot_active:
            self._snapshot_events = dates, (events, issues)
        return events, issues
