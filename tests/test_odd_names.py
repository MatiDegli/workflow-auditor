"""Names that are not UTF-8: of log files and folders, and inside a log."""
from contextlib import closing
from pathlib import Path
import io
import json
import os
import tempfile
import unittest
from unittest import mock

from workflow_auditor.adapters import ingest
from workflow_auditor.cli import main
from workflow_auditor.retention import printable
from workflow_auditor.store import Store


def row(response: str, session: str = "s", cwd: str | None = None) -> str:
    return json.dumps({"type": "assistant", "timestamp": "2030-01-01T00:00:00Z", "sessionId": session, "cwd": cwd,
                       "message": {"id": response, "model": "claude-x", "usage": {"input_tokens": 1, "output_tokens": 1}}}) + "\n"


class Case(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.logs, self.db = self.root / "logs", self.root / "db"
        self.logs.mkdir()
        self.config = {"sources": [{"name": "c", "kind": "claude", "roots": [str(self.logs)]}]}

    def read(self, **options):
        with closing(Store(self.db)) as store:
            receipt = ingest(store, self.config, **options)
            return receipt, {s["path"].removeprefix(f"{self.root}/"): s for s in store.sources()}


class OddFileNames(Case):
    def odd(self, name: bytes) -> Path:
        try:
            path = self.logs / os.fsdecode(name)
            path.parent.mkdir(exist_ok=True)
            path.touch()
        except (OSError, UnicodeError) as exc:
            self.skipTest(f"this system cannot make a name that is not UTF-8: {exc}")
        return path

    def test_odd_files_and_folders_are_read_once_under_names_that_stay_apart(self):
        # Fault: one such name stopped the whole ingest; or two of them would share one printed name.
        (self.logs / "good.jsonl").write_text(row("1"))
        self.odd(b"\xff.jsonl").write_text(row("2"))
        self.odd(b"%FF\xfe.jsonl").write_text(row("3"))
        self.odd(b"d\xff/a.jsonl").write_text(row("4"))
        names = {"logs/good.jsonl", "logs/%FF.jsonl", "logs/%25FF%FE.jsonl", "logs/d%FF/a.jsonl"}
        receipt, sources = self.read()
        self.assertEqual((receipt["imported_files"], receipt["unavailable_sources"]), (4, 0))
        self.assertEqual(set(sources), names)
        with mock.patch("workflow_auditor.adapters.SETTLED_NS", -10**12):  # The files are new.
            self.read()
            receipt, sources = self.read()
        self.assertEqual((receipt["imported_files"], receipt["unchanged_files"]), (0, 4))
        receipt, again = self.read(full=True)
        self.assertEqual((receipt["imported_files"], [s["id"] for s in again.values()]), (4, [s["id"] for s in sources.values()]))

    def test_a_removed_odd_file_is_rotated(self):
        # Fault: the stored name is not the file's, and its history would pass for excluded or unverifiable.
        for name in (b"\xff.jsonl", b"d\xff/a.jsonl"):
            self.odd(name).write_text(row(str(name)))
        alone = self.odd(b"../alone\xff.jsonl")  # Also a file that is a root of its own.
        alone.write_text(row("alone"))
        self.config["sources"].append({"name": "file", "kind": "claude", "roots": [str(alone)]})
        self.read()
        for path in (self.logs / os.fsdecode(b"\xff.jsonl"), self.logs / os.fsdecode(b"d\xff/a.jsonl"), alone):
            path.unlink()
        _, sources = self.read()
        self.assertEqual([s["status"] for s in sources.values()], ["rotated"] * len(sources))
        self.assertEqual(len(sources), 3)

    def test_an_odd_file_that_is_out_of_reach_or_excluded_is_judged_by_its_real_name(self):
        # Fault: the printed name was looked for: a shut folder's file passed for rotated, and an excluded one still counted.
        (self.logs / "good.jsonl").write_text(row("0"))
        self.odd(b"d\xff/a.jsonl").write_text(row("1"))
        self.odd(b"x\xff.jsonl").write_text(row("2"))
        self.read()
        folder = self.logs / os.fsdecode(b"d\xff")
        folder.chmod(0)
        self.addCleanup(folder.chmod, 0o700)
        if os.access(folder, os.R_OK):
            self.skipTest("this user can read any folder")
        self.config["sources"][0]["exclude"] = ["x?.jsonl"]
        _, sources = self.read()
        self.assertEqual({name: s["status"] for name, s in sources.items()}, {"logs/good.jsonl": "imported", "logs/d%FF/a.jsonl": "unavailable"})

    def test_an_odd_root_or_file_that_cannot_be_read_is_an_issue_not_the_end(self):
        # Fault: the failure itself was stored under a name that the database refuses.
        self.odd(b"\xff.jsonl").chmod(0)
        if os.access(self.logs / os.fsdecode(b"\xff.jsonl"), os.R_OK):
            self.skipTest("this user can read any file")
        self.config["sources"][0]["roots"].append(str(self.logs / os.fsdecode(b"gone\xfe")))
        receipt, sources = self.read()
        self.assertEqual((receipt["unavailable_sources"], set(sources)), (2, {"logs/%FF.jsonl", "logs/gone%FE"}))

    def test_a_surrogate_that_stands_for_no_byte_keeps_its_number(self):
        # Fault: two of them would print as the same byte. Windows makes such names.
        self.assertEqual([printable(x) for x in ("a\ud800%", "a\udcff", "a%")], ["a%uD800%25", "a%FF", "a%"])


class OddNamesInALog(Case):
    def test_every_format_prints_a_name_with_a_lone_surrogate(self):
        # Fault: the ingest passed, and then a report grouped by such a name failed with UnicodeEncodeError.
        (self.logs / "a.jsonl").write_text(row("1", "s\ud800", "/nowhere/\ud800"))
        self.read()
        for form in ("json", "markdown", "text"):
            with self.subTest(form):
                raw = io.BytesIO()
                out = io.TextIOWrapper(raw, encoding="utf-8")
                with mock.patch("sys.stdout", out), mock.patch("sys.stderr", io.StringIO()):
                    self.assertEqual(main(["report", "--db", str(self.db), "--group-by", "agent", "--format", form]), 0)
                out.flush()
                self.assertIn(b"ud800", raw.getvalue())
                if form == "json":
                    self.assertIn("claude:s\ud800:main", json.dumps(json.loads(raw.getvalue()), ensure_ascii=False))


if __name__ == "__main__":
    unittest.main()
