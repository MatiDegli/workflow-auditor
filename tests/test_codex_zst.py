from datetime import datetime, timezone
from pathlib import Path
from unittest import mock
import hashlib, io, json, os, sys, tempfile, unittest

from workflow_auditor import adapters
from workflow_auditor.acknowledgments import SCHEMA, parse_acknowledgments
from workflow_auditor.cli import markdown
from workflow_auditor.present import text_compare, text_report, text_series
from workflow_auditor.query import Selection, compare_periods, report, series
from workflow_auditor.store import Store

START = 1792490400
REAL = adapters.zstd_module()
NOTE = "Compressed Codex rollouts not read"


class FakeZstd:
    """Magic, length, scrambled content, checksum; fails while streaming, as zstd does: EOFError or ZstdError."""
    ZstdError = type("ZstdError", (Exception,), {})

    @staticmethod
    def compress(data):
        return b"FZ" + len(data).to_bytes(4, "big") + bytes(b ^ 0x80 for b in data) + hashlib.sha256(data).digest()

    @classmethod
    def open(cls, path, mode):
        raw = Path(path).read_bytes()
        size = int.from_bytes(raw[2:6], "big")
        data = bytes(b ^ 0x80 for b in raw[6:6 + size])

        class Stream(io.BytesIO):
            def __iter__(self):
                yield from io.BytesIO(data)
                if len(raw) < 6 + size + 32:
                    raise EOFError("truncated")
                if raw[:2] != b"FZ" or raw[6 + size:] != hashlib.sha256(data).digest():
                    raise cls.ZstdError("damaged")
        return Stream()


def rollout(sid, totals, forked=None, extra=""):
    rows = [{"type": "session_meta", "payload": {"id": sid, **({"forked_from_id": forked} if forked else {})}}, {"type": "turn_context", "payload": {"model": "gpt-test"}}]
    for index, (previous, total) in enumerate(zip([0, *totals], totals)):
        usage = [{"input_tokens": n, "cached_input_tokens": 0, "output_tokens": 1 + index, "reasoning_output_tokens": 0} for n in (total, total - previous)]
        rows.append({"type": "event_msg", "timestamp": datetime.fromtimestamp(START + index, timezone.utc).isoformat(),
                     "payload": {"type": "token_count", "info": {"total_token_usage": usage[0], "last_token_usage": usage[1]}}})
    return ("".join(json.dumps(row) + "\n" for row in rows) + extra).encode()


class CodexZstTests(unittest.TestCase):
    zstd = FakeZstd

    def setUp(self):
        self.module = self.zstd
        patch = mock.patch.object(adapters, "zstd_module", lambda: self.module)
        patch.start()
        self.addCleanup(patch.stop)
        self.fresh()

    def fresh(self, **source):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.module = self.zstd
        self.logs = Path(tmp.name).resolve() / "logs"
        self.logs.mkdir()
        self.source = {"name": "codex", "kind": "codex", "roots": [str(self.logs)], **source}
        self.database()

    def database(self):  # A new empty one over the same logs.
        self.store = Store(Path(tempfile.mkdtemp(dir=self.logs.parent)) / "db.sqlite")
        self.addCleanup(self.store.close)

    def compress(self, data):  # Checksum on, unlike Codex: flipping its last byte is damage that is always seen.
        return self.zstd.compress(data, **({} if self.zstd is FakeZstd else {"options": {REAL.CompressionParameter.checksum_flag: 1}}))

    def plain(self, name, data, mtime=START):
        path = self.logs / f"{name}.jsonl"
        path.write_bytes(data)
        os.utime(path, (mtime, mtime))
        return path

    def packed(self, name, data, mtime=START, raw=False):
        path = self.logs / f"{name}.jsonl.zst"
        path.write_bytes(data if raw else self.compress(data))
        os.utime(path, (mtime, mtime))
        return path

    def ingest(self): return adapters.ingest(self.store, {"sources": [self.source]})
    def report(self): return report(self.store, Selection())
    def input(self): return self.report()["summary"]["known_token_subtotals"]["input_total"]
    def rows(self): return {Path(s["path"]).name: s for s in self.store.sources()}
    def codes(self): return [(i["code"], i.get("files")) for i in self.report()["coverage"]["source_issues"]]
    def observations(self): return self.store.db.execute("SELECT * FROM observations ORDER BY source_id,event_key").fetchall()

    def acknowledgment(self, **entry): return parse_acknowledgments(json.dumps({"schema": SCHEMA, "acknowledgments": [entry]}).encode())

    def figures(self):
        rows = [{k: v for k, v in s.items() if k not in ("bytes", "read")} for s in self.store.sources()]  # Of the physical file.
        return rows, self.observations(), json.dumps(self.report()), markdown(self.report())

    def test_01_compressing_changes_nothing(self):
        """Fault: rows, digest or report differ between the two forms of one rollout."""
        data = rollout("a", [100, 300], extra="not json\n")
        path = self.plain("a", data)
        self.ingest()
        before = self.figures()
        path.unlink()
        self.packed("a", data)
        self.database()
        self.ingest()
        self.assertEqual(self.figures(), before)
        self.assertEqual(self.rows()["a.jsonl"]["sha256"], hashlib.sha256(data).hexdigest())

    def test_02_compressed_after_ingest(self):
        """Fault: a second source, a rotation, or an acknowledgment lost."""
        data = rollout("a", [100], extra="not json\n")
        path = self.plain("a", data)
        self.ingest()
        (row,) = self.store.sources()
        accepted = self.acknowledgment(**{k: row[k] for k in ("registration", "path", "sha256")}, code="invalid_json", line=4)
        path.unlink()
        self.packed("a", data)
        self.ingest()
        self.assertEqual([(s["id"], s["status"]) for s in self.store.sources(include_retired=True)], [(row["id"], "imported")])
        self.assertEqual(report(self.store, Selection(), acknowledgments=accepted)["coverage"]["acknowledgments"]["entries"]["matched"], 1)

    def test_03_both_forms(self):
        """Fault: the older form is read, or both, or times are compared in whole seconds."""
        for order, plain, packed, expected in (("plain newer", 9, 0, 100), ("tie", 0, 0, 100), ("zst newer", 0, 9, 200),
                                               ("zst newer by less than 1 s", 0, .5, 200), ("plain newer by less", .5, 0, 100)):
            with self.subTest(order):
                self.fresh()
                self.plain("a", rollout("a", [100]), START + plain)
                self.packed("a", rollout("a", [200]), START + packed)
                self.ingest()
                self.assertEqual((self.input(), list(self.rows()), len(self.observations())), (expected, ["a.jsonl"], 1))

    def test_04_broken_compressed_files(self):
        """Fault: ingest aborts, the snapshot is lost, or a good plain file is ignored."""
        whole = self.compress(rollout("a", [500]))
        for kind, raw, error in (("truncated", whole[:-5], "EOFError"), ("empty", b"", "EOFError"), ("damaged", whole[:-1] + bytes([whole[-1] ^ 1]), self.zstd.ZstdError.__name__)):
            with self.subTest(kind, beside="nothing"):
                self.fresh()
                self.packed("a", rollout("a", [100]))
                self.ingest()
                kept = self.observations()
                self.packed("a", raw, raw=True)
                self.packed("b", rollout("b", [7]))
                self.ingest()
                self.assertEqual(self.rows()["a.jsonl"]["status"], "unavailable")
                self.assertEqual(self.codes(), [("source_import_failed:" + error, None)])
                self.assertEqual((self.input(), [o for o in self.observations() if o in kept]), (107, kept))
            with self.subTest(kind, beside="plain"):
                self.fresh()
                self.plain("a", rollout("a", [100]))
                self.packed("a", raw, START + 9, raw=True)
                self.ingest()
                self.assertEqual((self.input(), self.codes(), self.report()["status"]), (100, [("compressed_form_unreadable", None)], "partial"))
                self.packed("a", rollout("a", [100, 300]), START + 9)
                self.ingest()
                self.assertEqual((self.input(), self.codes(), self.report()["status"] != "partial"), (300, [], True))

    def test_05_never_captured_without_zstd(self):
        """Fault: silence, one entry per file, a second cause beside it, a stale or lasting placeholder."""
        def state():
            receipt = self.ingest()
            return self.codes(), receipt.get("zstd_unavailable_files"), receipt["unavailable_sources"]
        def unread(n): return [("zstd_unavailable", n)], n, 1
        empty = ([("no_matching_files", None)], None, 1)
        self.module = None
        self.assertEqual(state(), empty)
        a, b = self.packed("a", rollout("a", [100])), self.packed("b", rollout("b", [200]))
        for _ in range(2):  # Also beside the earlier `no_matching_files`, and never appended twice.
            self.assertEqual(state(), unread(2))
        self.assertEqual(self.report()["status"], "partial")
        with self.assertRaises(ValueError):  # Not acknowledgeable.
            self.acknowledgment(registration="codex", path="x", sha256="0" * 64, code="zstd_unavailable", line=1)
        b.unlink()
        self.assertEqual(state(), unread(1))
        a.unlink()
        self.assertEqual(state(), empty)
        self.packed("a", rollout("a", [100]))
        self.assertEqual(state(), unread(1))
        self.module = self.zstd
        self.assertEqual(state(), ([], None, 0))
        self.assertEqual(self.input(), 100)
        with self.subTest("the root goes"):
            self.fresh()
            self.module = None
            path = self.packed("a", rollout("a", [100]))
            self.ingest()
            path.unlink()
            self.logs.rmdir()
            self.assertEqual(state(), ([("registered_root_missing", None)], None, 1))

    def test_06_captured_then_no_zstd(self):
        """Fault: partial instead of rotated, or figures that move as zstd comes and goes."""
        for root in ("directory", "file"):
            with self.subTest(root):
                self.fresh()
                path = self.packed("a", rollout("a", [100]))
                if root == "file":
                    self.source["roots"] = [str(path)]
                seen = []
                for module in (self.zstd, None, self.zstd, None):
                    self.module = module
                    receipt = self.ingest()
                    self.assertNotIn("zstd_unavailable_files", receipt)
                    seen.append((self.rows()["a.jsonl"]["status"], self.input(), self.report()["status"] != "partial", self.codes()))
                self.assertEqual(seen, [(status, 100, True, []) for status in ("imported", "rotated") * 2])
                path.unlink()  # A deleted file root rotates too, whichever form it was registered as.
                self.ingest()
                self.assertEqual((self.rows()["a.jsonl"]["status"], self.input(), self.codes()), ("rotated", 100, []))

    def test_07_exclusions(self):
        """Fault: `*.zst` loses plain files or retires captured figures; a logical name leaves one form."""
        for module in (self.zstd, None):
            with self.subTest(zstd=module is not None):
                self.fresh(exclude=["*.zst"])
                self.module = module
                self.plain("plain", rollout("p", [1]))
                self.plain("pair", rollout("q", [10]))
                self.packed("pair", rollout("q", [20]), START + 9)
                self.packed("only", rollout("o", [100]))
                self.ingest()
                self.assertEqual((sorted(self.rows()), self.input(), self.codes()), (["pair.jsonl", "plain.jsonl"], 11, []))
        self.fresh()
        self.packed("only", rollout("o", [100]))
        self.ingest()
        self.source["exclude"] = ["*.zst"]
        self.ingest()
        self.assertEqual((self.rows()["only.jsonl"]["status"], self.input()), ("rotated", 100))
        self.plain("pair", rollout("q", [10]))
        self.packed("pair", rollout("q", [20]), START + 9)
        self.source["exclude"] = ["pair.jsonl"]
        self.ingest()
        self.assertEqual(sorted(self.rows()), ["only.jsonl"])

    def test_08_patterns(self):
        """Fault: compressed bytes parsed as JSON, a form missed, or a pattern that cannot take `.zst`."""
        for pattern in ("**/*", "**/rollout-*", "**/*.zst", "*.jsonl"):
            with self.subTest(pattern):
                self.fresh(pattern=pattern)
                self.plain("rollout-p", rollout("p", [1]))
                self.packed("rollout-p", rollout("p", [1]))
                self.packed("rollout-z", rollout("z", [10]))
                self.ingest()
                self.assertEqual((sorted(self.rows()), self.codes()), (["rollout-p.jsonl", "rollout-z.jsonl"], []))
                self.assertEqual([len(s["matching_roots"]) for s in self.store.sources()], [1, 1])
        with self.subTest("trailing **"):
            self.fresh(pattern="**")
            self.packed("a", rollout("a", [10]))
            self.ingest()
            self.assertIn(self.codes(), ([], [("no_matching_files", None)]))  # Files from Python 3.13.
        for name, source in (("x.log.zst", {"pattern": "*.log"}), ("a.jsonl.zst", {"kind": "claude"})):
            with self.subTest("never read", name=name):
                self.fresh(**source)
                (self.logs / name).write_bytes(self.compress(rollout("a", [10])))
                self.ingest()
                self.assertEqual(self.codes(), [("no_matching_files", None)])

    def test_09_require_present_and_missing_module(self):
        """Fault: a deletion excused, or a Python 3.14 built without zstd that fails."""
        self.fresh(rotation_policy="require_present")
        self.packed("a", rollout("a", [100]))
        self.ingest()
        self.module = None
        self.ingest()
        self.assertEqual((self.rows()["a.jsonl"]["status"], self.codes()),  # The files are there: not an empty folder.
                         ("unavailable", [("source_disappeared_after_snapshot", None)]))
        with self.subTest("present after a failed import: not an empty folder"):
            self.fresh()
            self.packed("a", rollout("a", [100]))
            self.ingest()
            self.packed("a", b"", raw=True)
            self.ingest()
            self.module = None
            self.ingest()
            self.assertEqual(self.codes(), [("source_import_failed:EOFError", None)])
        mock.patch.stopall()
        self.fresh()
        self.packed("a", rollout("a", [100]))
        with mock.patch.dict(sys.modules, {"compression.zstd": None}):
            self.assertIsNone(adapters.zstd_module())
            self.assertEqual(adapters.decompression_errors(), (EOFError,))
            self.assertEqual(self.ingest()["zstd_unavailable_files"], 1)

    def test_10_replaced_between_discovery_and_reading(self):
        """Fault: the form chosen at discovery, or the check made on another file than the one read."""
        data = rollout("a", [100])
        path = self.plain("a", data)
        discover = adapters.discover

        def compress_after(source):
            found = discover(source)
            path.unlink()
            self.packed("a", data)
            return found
        with mock.patch.object(adapters, "discover", compress_after):
            self.ingest()
        self.assertEqual((self.input(), self.codes()), (100, []))
        parse = adapters.parse

        def grow_after(physical, *args):
            parsed = parse(physical, *args)
            physical.write_bytes(physical.read_bytes() + b"\n")
            return parsed
        for beside in ("nothing", "a damaged newer .zst"):
            with self.subTest(beside), mock.patch.object(adapters, "parse", grow_after):
                self.fresh()
                if beside == "nothing":
                    self.packed("a", data)
                else:
                    self.plain("a", data)
                    self.packed("a", b"", START + 9, raw=True)
                self.ingest()
                self.assertEqual(self.codes(), [("source_import_failed:ValueError", None)])

    def test_11_forks_across_forms(self):
        """Fault: a fork and its parent in different forms stop resolving."""
        for parent, child in ((self.packed, self.plain), (self.plain, self.packed)):
            with self.subTest(parent=parent.__name__):
                self.fresh()
                parent("parent", rollout("p", [1000, 2000]))
                child("fork", rollout("f", [1000, 2000, 2500], forked="p"))
                self.ingest()
                self.assertEqual((self.input(), self.codes()), (2500, []))

    def test_12_said_in_words(self):
        """Fault: the count is missing from a report or the receipt, or said when there is nothing to say."""
        def texts():
            window = Selection(since=START - 3600, until=START + 3600)
            periods = series(self.store, window, "day", "UTC")
            both = compare_periods(self.store, window, window)
            return [markdown(self.report()), text_report(self.report(), 200), markdown(periods), text_series(periods, 200), markdown(both), text_compare(both, 200)]
        self.module = None
        self.packed("a", rollout("a", [100]))
        self.packed("b", rollout("b", [100]))
        self.assertEqual(self.ingest()["zstd_unavailable_files"], 2)
        for text in texts():
            said = " ".join(text.split())
            self.assertIn(NOTE + " (no zstd): 2 files; ingest with Python 3.14, or exclude *.zst", said)
        self.module = self.zstd
        self.assertNotIn("zstd_unavailable_files", self.ingest())
        for text in texts():
            self.assertNotIn(NOTE, text)

    def test_13_pattern_naming_only_the_compressed_form(self):
        """Fault: a deleted rollout is retired, and its usage goes, instead of rotating."""
        for pattern, module in (("**/*.jsonl.zst", self.zstd), ("**/*.zst", self.zstd), ("**/*.zst", None)):
            with self.subTest(pattern, zstd=module is not None):
                self.fresh(pattern=pattern)
                path = self.packed("a", rollout("a", [100]))
                self.packed("b", rollout("b", [7]))
                self.ingest()
                path.unlink()
                self.module = module
                self.ingest()
                self.assertEqual((self.rows()["a.jsonl"]["status"], self.input(), self.codes()), ("rotated", 107, []))

    def test_14_rows_of_the_earlier_version(self):
        """Fault: a `.jsonl.zst` once imported as raw bytes keeps the report partial for good."""
        for pattern in ("**/*", "rollout-*"):
            with self.subTest(pattern):
                self.fresh(pattern=pattern)
                self.packed("rollout-a", rollout("a", [100]))
                self.module = None
                with mock.patch.object(adapters, "logical_path", str):  # As the earlier version named and read it.
                    self.ingest()
                self.assertIn(("invalid_json", None), self.codes())
                self.module = self.zstd
                self.ingest()
                self.assertEqual((list(self.rows()), self.input(), self.codes()), (["rollout-a.jsonl"], 100, []))

    def test_15_other_kinds(self):
        """Fault: `.zst` stripped or preferred outside Codex, merging or replacing sources."""
        self.fresh(kind="router")
        row = json.dumps({"requestId": "r", "model": "gpt-test", "inputTokens": 1}) + "\n"
        paths = [self.logs / "x.jsonl", self.logs / "x.jsonl.zst"]
        for index, path in enumerate(paths): path.write_text(row.replace('"r"', f'"r{index}"'))
        for roots in (paths, paths[:1]):
            self.source.update(roots=[str(p) for p in roots], accounting_role="primary")
            self.ingest()
        self.assertEqual(([s["path"] for s in self.store.sources()], self.input(), self.codes()), ([str(paths[0])], 1, []))
        self.fresh(kind="claude")
        self.plain("a", b"{}\n")
        self.packed("a", b"{}\n", START + 9)
        self.ingest()
        self.assertEqual((list(self.rows()), self.codes()), (["a.jsonl"], []))

    def test_16_two_registrations_without_zstd(self):
        """Fault: the receipt's total is one registration's, or a corroborating placeholder counts as primary."""
        self.module = None
        self.packed("a", rollout("a", [100]))
        second = {**self.source, "name": "second", "accounting_role": "corroborating"}
        receipt = adapters.ingest(self.store, {"sources": [self.source, second]})
        self.assertEqual(receipt["zstd_unavailable_files"], 2)
        self.assertEqual({s["registration"]: s["primary"] for s in self.store.sources()}, {"codex": True, "second": False})
        self.assertIn(NOTE + " (no zstd): 1 file;", markdown(self.report()))

    def test_17_directory_with_the_logical_name(self):
        """Fault: a directory `X.jsonl` taken for the plain form of `X.jsonl.zst`."""
        for module, expected in ((self.zstd, (100, [])), (None, (0, [("zstd_unavailable", 1)]))):
            with self.subTest(zstd=module is not None):
                self.fresh()
                self.module = module
                (self.logs / "a.jsonl").mkdir()
                self.packed("a", rollout("a", [100]))
                self.ingest()
                self.assertEqual((self.input(), self.codes()), expected)


@unittest.skipUnless(REAL, "compression.zstd needs Python 3.14")
class RealZstdTests(CodexZstTests):
    zstd = REAL
