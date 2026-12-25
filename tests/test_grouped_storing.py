"""An ingest stores files in groups: the content must be that of storing each one as it is read."""
from contextlib import closing, nullcontext
from pathlib import Path
from unittest import mock
import json
import os
import random
import re
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest

from workflow_auditor import adapters, cli
from workflow_auditor.store import Store

DAY = "2026-10-20T00:00:"
SCRIPT = """if 1:
    import json, os, sys
    from workflow_auditor import adapters, store
    adapters.SETTLED_NS = 10**18  # Nothing is skipped.
    db, config, die, at, store.GROUP_ROWS = sys.argv[1], json.loads(sys.argv[2]), sys.argv[3], int(sys.argv[4]), int(sys.argv[5])
    s, seen, parse = store.Store(db), [], adapters.parse
    def count(*args):
        seen.append(args)
        if len(seen) == at:
            os._exit(9)
    if die == 'reading':
        adapters.parse = lambda *args: count() or parse(*args)
    elif die == 'writing':
        s.db.set_trace_callback(lambda text: count() if text.startswith('INSERT INTO observations') else None)
    adapters.ingest(s, config)
"""


def content(path, order=True):
    """Every table, column and row; `order` includes the rowids, which tell the order of the writes."""
    with closing(sqlite3.connect(path)) as db:
        assert db.execute("PRAGMA integrity_check").fetchone() == ("ok",)
        tables = [name for name, in db.execute("SELECT name FROM sqlite_master WHERE type='table' ORDER BY name")]
        return {t: sorted(db.execute(f"SELECT {'rowid,' if order and t not in ('scopes', 'quota') else ''}* FROM {t}").fetchall()) for t in tables}


def comparable(path):
    """The content without what tells a file that was read from one that was not."""
    tables = content(path, order=False)
    tables["sources"] = [(*row[:5], json.dumps({k: v for k, v in json.loads(row[5]).items() if k != "read"})) for row in tables["sources"]]
    metadata = dict(tables["metadata"])
    state = json.loads(metadata["import_state"])
    if "imported_files" in state:
        state["imported_files"] += state.pop("unchanged_files", 0)
    tables["metadata"] = {**metadata, "import_state": state}
    return tables


def one_at_a_time():
    """The reference: each file in its own transaction, each folder looked at for every row."""
    return mock.patch.multiple(Store, grouped=lambda self: nullcontext(), flush=lambda self, due=False: None), \
        mock.patch.object(adapters, "cache", lambda f: f)


class GroupedCase(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.logs, self.db = self.root / "logs", self.root / "a.sqlite"
        self.logs.mkdir()
        self.config = {"sources": [{"name": "n", "kind": "normalized", "roots": [str(self.logs)]}]}
        self.skipped = 0
        self.settled(False)  # Nothing is skipped, however slow the machine.

    def settled(self, on):
        """Whether files just written may be skipped. Not 0 for yes: the clock of a virtual machine can step back."""
        patch = mock.patch.object(adapters, "SETTLED_NS", -10**18 if on else 10**18)
        patch.start()
        self.addCleanup(patch.stop)

    def write(self, name, *keys, **extra):
        rows = [dict(key=k, client="c", provider="p", provider_basis="b", model="m", repo="r", run=name, agent=None, parent=None,
                     role="lead", role_basis="b", tokens=dict(input_total=1, cache_read=0, cache_write=0, output_total=1),
                     time_kind="point", at=DAY + "00Z", **extra) for k in keys or [name]]
        path = self.logs / f"{name}.jsonl"
        path.write_text("".join(json.dumps(r) + "\n" for r in rows))
        return path

    def ingest(self, db=None, rows=20_000, seconds=60, full=False, **patches):
        store = Store(db or self.db)
        store.db.execute("PRAGMA synchronous=OFF")  # A busy disk would take most of the time of these tests.
        try:
            with mock.patch.multiple("workflow_auditor.store", GROUP_ROWS=rows, GROUP_SECONDS=seconds), \
                    mock.patch.multiple(adapters, **patches) if patches else nullcontext():
                receipt = adapters.ingest(store, json.loads(json.dumps(self.config)), full=full)
                self.skipped += receipt.get("unchanged_files", 0)
                return receipt
        finally:
            store.close()

    def reference(self, name="reference.sqlite", **patches):
        writes, looks = one_at_a_time()
        with writes, looks:
            self.ingest(self.root / name, **patches)
        return self.root / name

    def stop_at(self, name, error=KeyboardInterrupt, step="parse"):
        def stopped(path, *args, real=getattr(adapters, step)):
            if path.stem == name:
                raise error
            return real(path, *args)
        return stopped

    def paths(self):
        with closing(sqlite3.connect(self.db)) as db:
            return [Path(p).stem for p, in db.execute("SELECT path FROM sources WHERE path<>'' ORDER BY path")]


class RandomHistoryTests(GroupedCase):
    def test_grouped_and_one_at_a_time_store_the_same_content(self):
        """Fault: a group changes a value, an order, a failure or a retirement, or loses a file at a stop."""
        for seed in (20261224, random.randrange(10**6)):
            with self.subTest(seed=seed):
                self.history(random.Random(seed), self.root / str(seed), self.reference)

    def test_skipping_and_reading_everything_store_the_same_content(self):
        """Fault: a change that is not noticed, or a file not read that a full read would store otherwise."""
        self.settled(True)
        for seed in (20261224, 7, random.randrange(10**6)):
            with self.subTest(seed=seed):
                self.history(random.Random(seed), self.root / str(seed), lambda name, **patches: self.ingest(
                    self.root / name, full=True, **patches), comparable)
        self.assertGreater(self.skipped, 100)  # Else it proved nothing.

    def history(self, R, top, reference, view=content):
        claude, codex, self.logs = top / "claude", top / "codex", top / "normal"
        homes = [top / "w" / str(i) for i in range(3)]
        trees = [top / "w" / "t0", top / "w" / "t1", homes[0] / "t2"]  # Linked worktrees; the last inside a repository.
        folders = [*homes, *trees, trees[0] / "sub", homes[1] / "sub"]
        for folder in (claude, codex, self.logs, *(h / ".git" for h in homes)):
            folder.mkdir(parents=True)
        self.config = {"repo_aliases": {}, "type_roles": {}, "sources": [
            {"name": "c", "kind": "claude", "roots": [str(claude)]}, {"name": "x", "kind": "codex", "roots": [str(codex)]},
            {"name": "n", "kind": "normalized", "roots": [str(self.logs)]},
            {"name": "again", "kind": "normalized", "roots": [str(self.logs)], "accounting_role": "corroborating"}]}
        made, saved = [0], {}

        def link(tree):
            tree.mkdir(parents=True, exist_ok=True)
            (tree / ".git").write_text(f"gitdir: {R.choice(homes)}/.git/worktrees/{tree.name}\n")
        for tree in trees:
            link(tree)

        def turn(name):
            return {"type": "assistant", "sessionId": R.choice([name, "shared", "\ud800"]), "cwd": R.choice([*map(str, folders), [], None, 7]),
                    "timestamp": f"{DAY}{R.randint(10, 59)}Z", "message": {"id": f"m{R.randint(0, 9)}", "model": "claude-a", "usage": {
                        "input_tokens": R.randint(1, 9), "output_tokens": 1}}}

        def add():
            made[0] += 1
            name, kind = f"f{made[0]:02}", R.choice("cxn")
            if kind == "n":
                return self.write(name, *R.sample(["k1", "k2", "k3", "\ud800", name], 2))
            if kind == "c":
                rows = [turn(name) for _ in range(R.randint(1, 5))]
            else:
                rows = [{"type": "session_meta", "payload": {"id": name, "cwd": str(R.choice(folders)), "forked_from_id": R.choice([None, "f01", "f02"])}},
                        *({"type": "event_msg", "timestamp": f"{DAY}{10 + i}Z", "payload": {"type": "token_count", "rate_limits": {
                            "limit_id": R.choice(["codex", "ODD", None]), "primary": {"used_percent": R.randint(1, 9), "window_minutes": 300, "resets_at": 1}},
                            "info": {"total_token_usage": {"input_tokens": 10 * i, "output_tokens": i}}}} for i in range(1, R.randint(2, 5)))]
            ({"c": claude, "x": codex}[kind] / f"{name}.jsonl").write_text("".join(json.dumps(r) + "\n" for r in rows))

        def change():
            what, files = R.choice("add add grow break delete delete restore git alias exclude hide same sidecar type role folder folder link rename".split()), sorted(top.glob("[cn]*/*.jsonl"))
            path, source = R.choice(files), R.choice(self.config["sources"])
            saved.setdefault(path, path.read_bytes())
            if what == "add":
                add()
            elif what == "grow":
                path.write_bytes(path.read_bytes() * 2 + b"{not json\n")
            elif what == "break":
                path.write_bytes(b"\xff" + path.read_bytes())
            elif what == "delete" and len(files) > 3:
                path.unlink()
            elif what == "restore":
                path = R.choice(sorted(saved))
                path.write_bytes(saved[path])
            elif what == "git":
                git = R.choice(homes) / ".git"
                git.rmdir() if git.exists() else git.mkdir(parents=True)
            elif what == "folder":
                folder = R.choice(folders)
                shutil.rmtree(folder) if folder.exists() else folder.mkdir(parents=True)
            elif what == "link":
                link(R.choice(trees))
            elif what == "rename":  # The files of the other name stay, and their memory.
                source["name"] = source["name"].removesuffix("-2") + R.choice(["", "-2"])
            elif what == "alias":
                self.config["repo_aliases"] = R.choice([{}, {str(homes[0]): "alias"}, {str(trees[1]): "tree"}])
            elif what == "exclude":
                source["exclude"] = R.choice([[], ["*1.jsonl"], ["*"]])
            elif what == "same":  # Its size and modification time say nothing.
                times = path.stat().st_atime_ns, path.stat().st_mtime_ns
                path.write_bytes(re.sub(rb'(input_t[a-z]+": )\d', rb"\g<1>%d" % R.randint(1, 9), path.read_bytes()))
                os.utime(path, ns=times)
            elif what == "sidecar":
                (claude / f"{path.stem}.meta.json").write_text(json.dumps({"agentType": R.choice(["odd", "scout"])}))
            elif what == "type":
                self.config["type_roles"] = R.choice([{}, {"odd": "scribe"}])
            elif what == "role":
                source["accounting_role"] = R.choice(["primary", "corroborating"])
            elif what == "hide":
                source["roots"] = [source["roots"][0].removesuffix("-gone") + R.choice(["", "-gone"])]
        for _ in range(12):
            add()
        for step in range(12):
            stopped = R.choice([None, None, *(p.stem for p in top.glob("[cn]*/*.jsonl"))])
            rows = R.choice([1, 4, 9, 20_000])
            for patches in ([{"readable_forms": self.stop_at(stopped, step="readable_forms")}] if stopped else []) + [{}]:
                for run in (lambda: reference(f"{top.name}-one", **patches), lambda: self.ingest(self.root / f"{top.name}-group", rows, **patches)):
                    try:
                        run()
                    except KeyboardInterrupt:
                        self.assertTrue(patches)
                if patches and view is comparable:
                    continue  # A stopped run leaves what it did not reach as it was.
                self.assertEqual(view(self.root / f"{top.name}-one"), view(self.root / f"{top.name}-group"), f"step {step}, {patches}")
            time.sleep(0.01)  # So that a change of the same size moves the change time, whose clock can be coarse.
            for _ in range(R.randint(1, 4)):
                change()


class GroupTests(GroupedCase):
    def test_a_group_ends_by_rows_or_by_time_and_holds_no_lock_while_it_waits(self):
        """Fault: a commit per file again, a group without end, or a write lock held while files are read."""
        for i in range(6):
            self.write(f"f{i}")
        for rows, seconds, expected in ((20_000, 60, [0] * 6), (4, 60, [0, 0, 2, 2, 4, 4]), (20_000, 0, [0, 1, 2, 3, 4, 5])):
            seen, db = [], self.root / f"{rows}-{seconds}.sqlite"

            def parse(path, *args, real=adapters.parse):
                with closing(sqlite3.connect(db, timeout=0)) as other, other:
                    other.execute("UPDATE metadata SET value=value")  # Refused if the ingest held the lock.
                    seen.append(other.execute("SELECT count(*) FROM sources").fetchone()[0])
                return real(path, *args)
            self.ingest(db, rows, seconds, parse=parse)
            self.assertEqual(seen, expected)

    def test_ctrl_c_in_a_group_keeps_the_files_read_before_it(self):
        """Fault: what waited in memory is lost, or a file is half stored."""
        for name in "abcd":
            self.write(name, "one", name)
        with self.assertRaises(KeyboardInterrupt):
            self.ingest(parse=self.stop_at("c"))
        self.assertEqual(self.paths(), ["a", "b"])
        self.assertEqual(len(content(self.db)["observations"]), 4)
        self.ingest()
        self.assertEqual(content(self.db, order=False), content(self.reference(), order=False))

    def test_ctrl_c_during_the_commit_does_not_store_the_group_twice(self):
        """Fault: a failed file gets its issue twice, because the group is stored again on the way out."""
        self.write("a").write_bytes(b"\xff\n")

        class Late(sqlite3.Connection):
            def commit(self):
                super().commit()
                raise KeyboardInterrupt
        connect = sqlite3.connect
        with mock.patch("workflow_auditor.store.sqlite3.connect", lambda *a, **k: connect(*a, **k, factory=Late)), \
                self.assertRaises(KeyboardInterrupt):
            self.ingest(parse=self.stop_at("a", ValueError))
        with closing(Store(self.db, readonly=True)) as store:
            self.assertEqual([s["issues"] for s in store.sources()], [[{"code": "source_import_failed:ValueError"}]])

    def test_ctrl_c_while_a_group_is_written_stores_it_whole_on_the_way_out(self):
        """Fault: no rollback, or the group thrown away with the transaction."""
        for name in "abc":
            self.write(name)
        class Stopped(sqlite3.Connection):
            left = 1
            def executemany(self, *args):
                super().executemany(*args)
                if self.left:
                    self.left = 0
                    raise KeyboardInterrupt
        connect = sqlite3.connect
        with mock.patch("workflow_auditor.store.sqlite3.connect", lambda *a, **k: connect(*a, **k, factory=Stopped)):
            with self.assertRaises(KeyboardInterrupt) as raised:
                self.ingest()
        self.assertEqual((self.paths(), getattr(raised.exception, "__notes__", [])), (["a", "b", "c"], []))

    def test_a_failed_file_is_stored_under_the_configuration_it_failed_with(self):
        """Fault: the configuration read when the group is stored, after another ingest put its own."""
        with closing(Store(self.db)) as store, closing(Store(self.db)) as other:
            store.put_config(self.config)
            with store.grouped():
                store.failed_source("id", "n", "a.jsonl", "source_import_failed:ValueError")
                other.put_config({"sources": []})
        self.assertEqual(self.paths(), ["a"])

    def test_a_failure_to_store_is_raised_and_hides_no_earlier_error(self):
        """Fault: files lost in silence, or Ctrl-C reported as a database error."""
        for name in "ab":
            self.write(name)
        connect = sqlite3.connect
        for stop, error, said in ((None, sqlite3.OperationalError, "x."),
                                  ("b", KeyboardInterrupt, "x. The files read last could not be stored: database is locked")):
            with self.subTest(error=error.__name__), closing(sqlite3.connect(self.db)) as other:
                def parse(path, *args, real=self.stop_at(stop)):
                    if not other.in_transaction:
                        other.execute("BEGIN IMMEDIATE")
                    return real(path, *args)
                with mock.patch("workflow_auditor.store.sqlite3.connect", lambda *a, **k: connect(*a, **k, timeout=0)), \
                        self.assertRaises(error) as raised:
                    self.ingest(parse=parse)
                self.assertEqual(cli.with_notes("x.", raised.exception), said)
            self.assertEqual(self.paths(), [])
        with closing(sqlite3.connect(self.db)) as other, other:
            other.execute("CREATE TRIGGER refuse BEFORE INSERT ON observations WHEN NEW.event_key='b' BEGIN SELECT RAISE(ABORT, 'refused'); END")
        with self.assertRaisesRegex(sqlite3.DatabaseError, "refused"):
            self.ingest()
        self.assertEqual(self.paths(), [])  # Not half of the group, nor a file without its rows.

    def test_a_file_sqlite_cannot_store_fails_alone(self):
        """Fault: a lone surrogate found while the group is stored takes its neighbours, at every run."""
        for name, key in (("a", "a"), ("b", "\ud800"), ("c", "c")):
            self.write(name, key)
        receipt = self.ingest()
        self.assertEqual((receipt["imported_files"], receipt["unavailable_sources"]), (2, 1))
        with closing(Store(self.db, readonly=True)) as store:
            self.assertEqual([(s["status"], [i["code"] for i in s["issues"]]) for s in sorted(store.sources(), key=lambda s: s["path"])],
                             [("imported", []), ("unavailable", ["source_import_failed:UnicodeEncodeError"]), ("imported", [])])
        self.assertEqual(content(self.db), content(self.reference()))

    def test_two_registrations_of_one_path_keep_a_row_each(self):
        """Fault: a path seen under two names is stored once, or its failure is written over the other's row."""
        path = self.write("a", "one", "two")
        self.config["sources"].append({**self.config["sources"][0], "name": "m", "accounting_role": "corroborating"})
        for change in (lambda: None, lambda: path.write_bytes(b"\xff"), path.unlink):
            change()
            self.ingest()
            self.assertEqual(content(self.db), content(self.reference()))
            self.assertEqual(len(content(self.db)["sources"]), 2)

    def test_absent_files_are_judged_in_one_transaction(self):
        """Fault: one commit for each file that went away, or half of them judged after an error."""
        paths = [self.write(name) for name in "abcd"]
        self.ingest()
        for path in paths[1:]:
            path.unlink()
        commits, finish = [], Store.finish_registration

        def traced(store, *args):
            store.db.set_trace_callback(lambda text: commits.append(text) if text == "COMMIT" else None)
            finish(store, *args)
            store.db.set_trace_callback(None)
        with mock.patch("workflow_auditor.retention.snapshot_problem", side_effect=[None, RuntimeError]), self.assertRaises(RuntimeError):
            self.ingest()
        self.assertEqual({r[5] for r in content(self.db)["sources"]}, {"imported"})
        with mock.patch.object(Store, "finish_registration", traced):
            self.ingest()
        self.assertEqual(len(commits), 1)
        self.assertEqual(sorted(r[5] for r in content(self.db)["sources"]), ["imported", "rotated", "rotated", "rotated"])

    def test_a_working_folder_is_looked_at_once_per_ingest(self):
        """Fault: a look for every row again, or an answer that outlives its ingest."""
        home = self.root / "home"
        home.mkdir()
        self.config = {"sources": [{"name": "c", "kind": "claude", "roots": [str(self.logs)]}]}
        for name in "ab":
            rows = [{"type": "assistant", "sessionId": name, "cwd": cwd, "timestamp": DAY + "00Z", "message": {
                "id": f"{name}{i}", "model": "claude-a", "usage": {"input_tokens": 1, "output_tokens": 1}}}
                for i, cwd in enumerate([str(home), str(home), []])]  # An empty list was no folder, and no error.
            (self.logs / f"{name}.jsonl").write_text("".join(json.dumps(r) + "\n" for r in rows))
        for repo in ("unattributed", adapters.path_key(str(home))):
            with mock.patch.object(adapters, "repo_fallback", side_effect=adapters.repo_fallback) as look:
                self.ingest()
            self.assertEqual([c.args[0] for c in look.call_args_list if c.args[0]], [str(home)])
            with closing(sqlite3.connect(self.db)) as db:
                repos = [r for r, in db.execute("SELECT json_extract(data,'$.repo') FROM observations JOIN scopes USING(source_id) WHERE n=scope")]
            self.assertEqual(sorted(repos), sorted([repo] * 4 + ["unattributed"] * 2))
            (home / ".git").mkdir(exist_ok=True)


class ProcessTests(GroupedCase):
    def start(self, die="never", at=0, rows=20_000):
        return subprocess.Popen([sys.executable, "-c", SCRIPT, str(self.db), json.dumps(self.config), die, str(at), str(rows)],
                                cwd=Path(__file__).parents[1], stderr=subprocess.PIPE)

    def test_a_kill_in_a_group_leaves_whole_files_and_the_next_run_completes_them(self):
        """Fault: a broken database, a file without its rows, or a run after a kill unlike a clean one."""
        for i in range(8):
            self.write(f"f{i}", "shared", f"k{i}")
        clean = content(self.reference(), order=False)
        for die, at, kept in (("reading", 6, 4), ("writing", 7, 2)):  # Groups of two files, two rows and one each.
            with self.subTest(die=die):
                self.db = self.root / f"{die}.sqlite"
                killed = self.start(die, at, rows=6)
                self.assertEqual((killed.communicate()[1], killed.returncode), (b"", 9))
                self.assertEqual(self.paths(), [f"f{i}" for i in range(kept)])
                self.assertEqual(len(content(self.db)["observations"]), 2 * kept)
                self.ingest()
                self.assertEqual(content(self.db, order=False), clean)

    def test_two_ingests_at_once_end_as_one(self):
        """Fault: one refuses the other for a lock held too long, or their groups mix the rows of a file."""
        for i in range(60):
            self.write(f"f{i:02}", *(f"k{j}" for j in range(i, i + 5)))
        Store(self.db).close()
        for run in [self.start(rows=r) for r in (7, 50)]:
            self.assertEqual((run.communicate()[1], run.returncode), (b"", 0))
        self.assertEqual(content(self.db, order=False), content(self.reference(), order=False))


if __name__ == "__main__":
    unittest.main()
