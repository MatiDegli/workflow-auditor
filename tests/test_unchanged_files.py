"""What makes an ingest read a file again. The random histories are in test_grouped_storing.py."""
from contextlib import closing
from pathlib import Path
from unittest import mock
import ast
import json
import os
import shutil
import sqlite3
import time

from test_codex_zst import FakeZstd, rollout
from test_grouped_storing import DAY, GroupedCase, comparable
from workflow_auditor import adapters, retention
from workflow_auditor.store import Store

PACKAGE = Path(adapters.__file__).parent


class UnchangedCase(GroupedCase):
    def setUp(self):
        super().setUp()
        self.settled(True)
        self.source = self.config["sources"][0]

    def counts(self, **options):
        receipt = self.ingest(**options)
        return receipt["imported_files"], receipt.get("unchanged_files", 0)

    def step(self, **patches):
        """The counts of an ingest, whose content must be that of one that reads everything."""
        self.ingest(self.root / "full.sqlite", full=True, **patches)
        counts = self.counts(**patches)
        self.assertEqual(comparable(self.db), comparable(self.root / "full.sqlite"))
        return counts

    def claude(self, name="a", cwd=None):
        self.source["kind"] = "claude"
        (self.logs / f"{name}.jsonl").write_text(json.dumps({
            "type": "assistant", "sessionId": name, "cwd": cwd, "timestamp": DAY + "00Z",
            "message": {"id": name, "model": "claude-a", "usage": {"input_tokens": 1, "output_tokens": 1}}}) + "\n")

    def codex(self):
        """A plain rollout beside a newer and longer compressed one."""
        self.source["kind"] = "codex"
        for name, totals, at in (("a.jsonl", [100], 1), ("a.jsonl.zst", [100, 300], 2)):
            data = rollout("a", totals)
            (self.logs / name).write_bytes(FakeZstd.compress(data) if at == 2 else data)
            os.utime(self.logs / name, (at, at))


class ReadAgainTests(UnchangedCase):
    def test_the_hashed_modules_are_all_that_the_parser_uses(self):
        """Fault: a new module changes what is stored, and files already stored keep the old figures."""
        reached, pending = set(), ["adapters"]
        while pending:
            name = pending.pop()
            if name in reached:
                continue
            reached.add(name)
            for node in ast.walk(ast.parse((PACKAGE / f"{name}.py").read_text(encoding="utf-8"))):
                if isinstance(node, ast.ImportFrom) and (node.level or (node.module or "").startswith("workflow_auditor")):
                    module = (node.module or "").removeprefix("workflow_auditor").strip(".")
                    pending += [module] if module else [alias.name for alias in node.names]
                elif isinstance(node, ast.Import):
                    self.assertFalse([a.name for a in node.names if a.name.startswith("workflow_auditor")])
        self.assertEqual({f"{name}.py" for name in reached}, set(adapters.READ_BY))

    def test_any_edit_of_the_parser_reads_everything(self):
        """Fault: a corrected parser leaves the figures of the old one in the files it does not read."""
        self.write("a")
        self.assertEqual([self.counts(), self.counts()], [(1, 0), (0, 1)])
        copy = self.root / "package"
        shutil.copytree(PACKAGE, copy, ignore=shutil.ignore_patterns("__pycache__"))
        with mock.patch.object(adapters, "__file__", str(copy / "adapters.py")):
            self.assertEqual(adapters.code_digest(), adapters.CODE)
            for name in adapters.READ_BY:
                with open(copy / name, "ab") as module:
                    module.write(b"\n")
                self.assertEqual([self.counts(CODE=adapters.code_digest()) for _ in range(2)], [(1, 0), (0, 1)], name)
            (copy / "model.py").unlink()
            self.assertEqual([self.counts(CODE=adapters.code_digest()) for _ in range(2)], [(1, 0)] * 2)  # Never by guess.

    def test_a_setting_that_no_receipt_covers(self):
        """Fault: excluding a compressed form, or gaining zstd, keeps the figures of the other form."""
        self.codex()
        zstd = {"zstd_module": lambda: FakeZstd}
        self.assertEqual([self.step(**zstd), self.step(**zstd)], [(1, 0), (0, 1)])
        self.source["exclude"] = ["*.zst"]
        self.assertEqual([self.step(**zstd), self.step(**zstd)], [(1, 0), (0, 1)])
        self.source["exclude"] = []
        self.assertEqual([self.step(zstd_module=lambda: None) for _ in range(2)], [(1, 0), (0, 1)])
        self.assertEqual(self.step(**zstd), (1, 0))
        for settings in (self.source, self.config):
            settings["a_later_setting"] = 1
            self.assertEqual([self.step(**zstd), self.step(**zstd)], [(1, 0), (0, 1)])
        self.assertEqual(self.step(**zstd, sys=mock.Mock(version_info=(3, 99, 0))), (1, 0))

    def test_any_change_of_a_file(self):
        """Fault: a rewrite that keeps size and modification time, a new sidecar, a compressed form that grew
        or a file whose last reading failed keeps the old figures."""
        def rewritten(path, data):
            times = path.stat().st_atime_ns, path.stat().st_mtime_ns
            time.sleep(0.01)
            path.write_bytes(data)
            os.utime(path, ns=times)
        path = self.write("a", "one")
        self.step()
        rewritten(path, path.read_bytes().replace(b'"one"', b'"two"'))
        self.assertEqual([self.step(), self.step()], [(1, 0), (0, 1)])
        for db in (self.db, self.root / "full.sqlite"):
            self.ingest(db, full=True, parse=self.stop_at("a", OSError))
        self.assertEqual([self.step(), self.step()], [(1, 0), (0, 1)])
        path.unlink()
        self.claude()
        self.step()
        (self.logs / "a.meta.json").write_text('{"agentType": "scout"}')
        self.assertEqual([self.step(), self.step()], [(1, 0), (0, 1)])
        (self.logs / "a.jsonl").unlink()
        self.codex()
        zstd = {"zstd_module": lambda: FakeZstd}
        self.step(**zstd)
        rewritten(self.logs / "a.jsonl.zst", FakeZstd.compress(rollout("a", [100, 300, 700])))
        self.assertEqual([self.step(**zstd), self.step(**zstd)], [(1, 0), (0, 1)])

    def test_folders_that_swap_names(self):
        """Fault: files alike in size and times, whose folders swap names, keep the figures of each other."""
        top = self.logs
        for turn in range(50):  # Until the clock gives both files the same change time.
            shutil.rmtree(top)
            files = []
            for name in "ab":
                self.logs = top / name
                self.logs.mkdir(parents=True)
                files.append(self.write("f", name))
            for path in files:
                os.utime(path, (1, 1))
            if len({path.stat().st_ctime_ns for path in files}) == 1:
                break
        else:
            self.skipTest("No two files had the same change time")
        self.assertEqual([self.step(), self.step()], [(2, 0), (0, 2)])
        for old, new in ("at", "ba", "tb"):
            (top / old).rename(top / new)
        self.assertEqual([self.step(), self.step()], [(2, 0), (0, 2)])

    def test_a_compressed_form_that_failed_once(self):
        """Fault: figures read from the older form stay after the newer one can be read."""
        self.codex()
        broken = mock.Mock(open=mock.Mock(side_effect=OSError), ZstdError=FakeZstd.ZstdError)
        self.step(zstd_module=lambda: broken)
        self.assertEqual([self.step(zstd_module=lambda: FakeZstd) for _ in range(2)], [(1, 0), (0, 1)])

    def test_any_doubt_reads(self):
        """Fault: a file is skipped on a receipt that cannot be replayed, times that can hide a change, a
        sidecar that cannot be looked at, or a working folder that cannot be."""
        self.claude(cwd="/w")
        self.assertEqual([self.step(), self.step()], [(1, 0), (0, 1)])
        with closing(sqlite3.connect(self.db)) as db, db:
            db.execute("UPDATE sources SET detail=json_set(detail,'$.receipt.replayable',json('false'))")
        self.assertEqual([self.counts(), self.counts()], [(1, 0), (0, 1)])
        for error in (PermissionError, ValueError):
            with mock.patch.object(adapters, "parse", side_effect=AssertionError("read")), self.assertRaisesRegex(AssertionError, "read"):
                self.ingest(repo_fallback=mock.Mock(side_effect=error))
        self.settled(False)
        self.assertEqual([self.counts(), self.counts()], [(1, 0)] * 2)
        self.settled(True)
        (self.logs / "a.meta.json").symlink_to("a.meta.json")
        self.assertEqual([self.counts(), self.counts()], [(1, 0)] * 2)


class KeptRowTests(UnchangedCase):
    def test_a_kept_row_follows_the_registration(self):
        """Fault: the role, the roots or the pattern of the last full read stay in a file that is not read."""
        self.logs = self.logs / "sub"
        self.logs.mkdir()
        self.write("a")
        self.step()
        for change in ({"accounting_role": "corroborating"}, {"roots": [str(self.logs)]}, {"pattern": "a*"},
                       {"roots": [str(self.logs), str(self.logs / "a.jsonl")]}, {"rotation_policy": "require_present"}):
            self.source.update(change)
            self.assertEqual(self.step(), (0, 1), change)

    def other(self, **settings):
        """Another ingest at the same time, under other settings."""
        config, self.config = self.config, {"sources": [{**self.source, **settings}]}
        self.ingest(full=True)
        self.config = config

    def test_a_row_stored_meanwhile_by_another_ingest_stays(self):
        """Fault: an older detail over the newer rows of another configuration, which is then skipped for good."""
        self.claude()
        self.step()
        keep, judge = Store.keep_sources, retention.receipt_matches

        def late_keep(*args):
            with mock.patch.object(Store, "keep_sources", keep):
                self.other(repo="other")
            keep(*args)

        def late_judge(*args):
            with mock.patch.object(retention, "receipt_matches", judge):
                self.other(repo="other")
            return judge(*args)
        self.source["accounting_role"] = "corroborating"
        with mock.patch.object(Store, "keep_sources", late_keep):
            self.assertEqual(self.counts(), (0, 1))
        self.assertEqual(self.step(), (1, 0))
        with closing(Store(self.db)) as store, mock.patch.object(retention, "receipt_matches", late_judge):
            store.replay_receipts({**self.source, "repo": "third"}, self.config)  # And stopped there.
        self.assertEqual(self.step(), (1, 0))


class FullTests(UnchangedCase):
    def unnoticed(self, **patches):
        receipt = self.ingest(full=True, **patches)
        self.assertEqual(receipt["imported_files"] + receipt["unavailable_sources"], 2)
        return receipt.get("unnoticed_changes")

    def test_a_full_read_counts_what_a_skip_would_have_missed(self):
        """Fault: a wrong skip is never learned of, or a change that any ingest notices raises the alarm."""
        path = self.write("a", "one", "two")
        self.write("b")
        self.ingest()
        self.assertIsNone(self.unnoticed())
        self.source["accounting_role"] = "corroborating"
        self.assertIsNone(self.unnoticed())
        for change in ("UPDATE scopes SET data=replace(data,'\"repo\": \"r\"','\"repo\": \"x\"') WHERE source_id=(SELECT source_id FROM observations WHERE event_key='two')",
                       "UPDATE observations SET output_total=2 WHERE event_key='two'",
                       "UPDATE sources SET sha256=replace(sha256,'a','b'),detail=replace(detail,json_extract(detail,'$.receipt.sha256'),"
                       "replace(json_extract(detail,'$.receipt.sha256'),'a','b')) WHERE path LIKE '%a.jsonl'"):
            with closing(sqlite3.connect(self.db)) as db, db:
                db.execute(change)
            self.assertEqual([self.unnoticed(), self.unnoticed()], [1, None], change)
        self.assertIsNone(self.unnoticed(parse=self.stop_at("a", OSError)))  # It has its own issue.
        self.ingest()

        def grown(file, *args, real=adapters.parse):
            if file == path:
                time.sleep(0.01)
                self.write("a", "one", "two", "three")
            return real(file, *args)
        self.assertIsNone(self.unnoticed(parse=grown))  # It changed after it was looked at.
