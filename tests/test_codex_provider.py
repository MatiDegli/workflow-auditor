from pathlib import Path
from unittest import mock
import json
import tempfile
import unittest

from test_codex_zst import FakeZstd
from workflow_auditor import adapters
from workflow_auditor.query import Selection, report
from workflow_auditor.store import Store

GLM = "zai-coding/glm-5.3"
BOOK = {"as_of": "2026-10-22", "source": "synthetic test rates",
        "models": {"gpt-test": {"unit": "OpenAI_credits_list_estimate", "tiers": [{"input": 1, "read": .1, "output": 2}]}}}


def meta(provider="openai", sid="s", **more):
    return {"type": "session_meta", "payload": {"id": sid, **({"model_provider": provider} if provider else {}), **more}}


def turn(model):
    return {"type": "turn_context", "payload": {"model": model}}


def settings(provider, thread="s"):
    """The record Codex writes when a thread starts, resumes with other settings or changes them."""
    return {"type": "event_msg", "payload": {"type": "thread_settings_applied", **({"thread_id": thread} if thread else {}),
                                             "thread_settings": {"model": "any", "model_provider_id": provider}}}


def used(total, last=None):
    counts = [{"input_tokens": n, "cached_input_tokens": 0, "cache_write_input_tokens": 0, "output_tokens": 0,
               "reasoning_output_tokens": 0} for n in (total, last)]
    return {"type": "event_msg", "timestamp": f"2026-10-20T10:{total // 100:02d}:00Z", "payload": {"type": "token_count", "info": {
        "total_token_usage": counts[0], **({"last_token_usage": counts[1]} if last else {})}}}


def before(model, source, recorded=None):
    """adapters.provider as it was: neither the turn's prefix nor its records."""
    return CURRENT(model, {**source, "kind": "before"}, recorded)


CURRENT = adapters.provider


class CodexProviderTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.logs = self.root / "logs"
        self.logs.mkdir()
        self.source = {"name": "codex", "kind": "codex", "roots": [str(self.logs)], "repo": "r"}
        self.store = Store(self.root / "db.sqlite")
        self.addCleanup(self.store.close)

    def write(self, *rows, name="r"):
        path = self.logs / f"{name}.jsonl"
        path.write_text("".join(json.dumps(row) + "\n" for row in rows))
        return path

    def parsed(self, *rows, **source):
        result = adapters.parse(self.write(*rows), {**self.source, **source}, {})
        self.assertEqual(result.issues, [])
        self.assertEqual({e.provider for e in result.events}, {p["result"]["provider"] for p in result.receipt["attribution"]})
        return result.events

    def providers(self, *rows, **source):
        return [e.provider for e in self.parsed(*rows, **source)]

    def ingest(self):
        adapters.ingest(self.store, {"sources": [self.source], "prices": BOOK})

    def inputs(self, **selection):
        result = report(self.store, Selection(group_by=("provider",), **selection))
        return result, {g["group"]["provider"]: g["known_token_subtotals"]["input_total"] for g in result["groups"]}

    def test_01_change_and_back(self):
        """Fault: every turn takes the session's provider, or a change outlives the turn that went back."""
        self.assertEqual(self.providers(meta(), turn("gpt-test"), used(100), turn(GLM), used(200), turn("gpt-test"), used(300)),
                         ["openai", "z.ai", "openai"])
        self.assertEqual(self.providers(meta(), turn("gpt-test"), used(100), settings("zai-coding"), turn("glm-5.3"), used(200),
                                        settings("openai"), turn("gpt-test"), used(300)), ["openai", "z.ai", "openai"])

    def test_02_prefix_alone(self):
        """Fault: a known prefix needs a record, or an unknown one, or a bare name, is taken for a provider."""
        for model, expected in ((GLM, "z.ai"), ("zai-coding/other", "z.ai"), ("zai/other", "unknown"), ("acme/other", "unknown"), ("zai", "unknown")):
            self.assertEqual(self.providers(meta(None), turn(model), used(100)), [expected], model)
        for model in ("glm-5.3", "acme/glm-5.3", "zai-coding"):  # As before: the session's.
            self.assertEqual(self.providers(meta(), turn(model), used(100)), ["openai"], model)

    def test_03_record_alone(self):
        """Fault: the record is read only before turn_context (Codex also writes it after), or a malformed one counts."""
        self.assertEqual(self.providers(meta(), turn("m"), settings("acme"), used(100)), ["acme"])
        for bad in (None, "", 5, ["acme"]):
            self.assertEqual(self.providers(meta(), settings(bad), turn("m"), used(100)), ["openai"], bad)
        row = settings("acme")
        row["payload"]["thread_settings"] = "acme"
        self.assertEqual(self.providers(meta(), row, turn("m"), used(100)), ["openai"])

    def test_04_conflict(self):
        """Fault: a GLM turn behind an endpoint recorded as openai reads as openai; a gateway's own model name
        beats the gateway; the registration loses."""
        event, = self.parsed(meta(), settings("openai"), turn(GLM), used(100))
        self.assertEqual((event.provider, event.provider_basis), ("z.ai", "model_prefix"))
        self.assertEqual(self.providers(meta("gateway"), turn("zai/glm-5.3"), used(100)), ["gateway"])
        self.assertEqual(self.providers(meta("zai"), settings("openai"), turn("gpt-test"), used(100)), ["openai"])
        self.assertEqual(self.providers(meta(), settings("acme"), turn(GLM), used(100), provider="fixed"), ["fixed"])

    def test_05_no_change_keeps_every_byte(self):
        """Fault: a record or prefix naming the provider already known changes the stored basis or receipt."""
        for session, model, record in (("openai", "gpt-test", "openai"), (None, "gpt-test", "openai"),
                                       ("zai", GLM, "zai-coding"), (None, GLM, "zai")):
            plain, full = (adapters.parse(self.write(meta(session), row, turn(model), used(100)), self.source, {})
                           for row in ({"type": "other"}, settings(record)))
            self.assertEqual(plain.events, full.events)
            self.assertEqual(plain.receipt["attribution"], full.receipt["attribution"])
            self.assertNotEqual(plain.events[0].provider_basis, "model_prefix")

    def test_06_records_of_another_thread(self):
        """Fault: a fork's own turns take the parent's provider from a copied record that names no thread."""
        for more in ({"forked_from_id": "p"}, {}):
            rows = [meta("openai", **more), meta("acme", "p"), settings("acme", None), turn("m"), used(100)]
            self.assertEqual(self.providers(*rows), ["openai"], more)
        self.assertEqual(self.providers(meta(forked_from_id="p"), settings("acme", None), turn("m"), used(100)), ["openai"])
        self.assertEqual(self.providers(meta(), settings("acme", None), turn("m"), used(100)), ["acme"])
        self.assertEqual(self.providers(meta(forked_from_id="p"), settings("acme", "p"), turn("m"), used(100),
                                        settings("openai"), turn("m"), used(200)), ["acme", "openai"])

    def test_07_resumed_session_and_copies(self):
        """Fault: a resumed file or a fork counts twice, or as a conflict, once its provider differs."""
        self.write(meta(), turn("gpt-test"), used(100), used(200), name="first")
        self.write(meta(), settings("zai-coding"), turn("glm-5.3"), used(300, last=100), name="second")
        self.write(meta("zai-coding", "f", forked_from_id="s"), turn("gpt-test"), used(100), used(200),
                   settings("zai-coding", "f"), turn("glm-5.3"), used(250), name="fork")
        self.ingest()
        result, inputs = self.inputs()
        self.assertEqual(result["coverage"]["conflicts"], [])
        self.assertEqual(inputs, {"openai": 200, "z.ai": 150})
        self.assertEqual(result["coverage"]["copied_codex_history"]["events"], 2)

    def test_08_reports_follow(self):
        """Fault: --provider, groups or the unpriced list keep the session's provider, or GLM gets credits."""
        self.write(meta(), turn("gpt-test"), used(100), turn(GLM), used(300))
        self.ingest()
        result, inputs = self.inputs()
        self.assertEqual(inputs, {"openai": 100, "z.ai": 200})
        self.assertEqual([(u["provider"], u["model"], u["unpriced_events"]) for u in result["coverage"]["unpriced_models"]],
                         [("z.ai", GLM, 1)])
        self.assertEqual(self.inputs(providers=("z.ai",))[1], {"z.ai": 200})
        openai = self.inputs(providers=("openai",))[0]["summary"]
        self.assertEqual((openai["events"], openai["unpriced_events"]), (1, 0))

    def test_09_compressed(self):
        """Fault: a compressed rollout keeps the session's provider."""
        path = self.write(meta(), turn(GLM), used(100), settings("acme"), turn("m"), used(200))
        path.with_name("r.jsonl.zst").write_bytes(FakeZstd.compress(path.read_bytes()))
        path.unlink()
        with mock.patch.object(adapters, "zstd_module", lambda: FakeZstd):
            self.ingest()
        self.assertEqual(self.inputs()[1], {"z.ai": 100, "acme": 100})

    def old_database(self, *rows):
        """What the version before stored: settings records unread and the session's provider."""
        self.write(*(({**row, "type": "unread"} if row["payload"].get("type") == "thread_settings_applied" else row) for row in rows))
        with mock.patch.object(adapters, "provider", before):
            self.ingest()
        self.assertEqual(self.inputs()[1], {"openai": 300})
        self.write(*rows)

    def keys(self):
        return self.store.db.execute("SELECT event_key FROM observations ORDER BY event_key").fetchall()

    def test_10_ingest_over_an_old_database(self):
        """Fault: old rows stay beside the new ones, count twice or keep the wrong provider."""
        self.old_database(meta(), turn("gpt-test"), used(100), turn(GLM), used(200), settings("acme"), turn("m"), used(300))
        keys = self.keys()
        self.ingest()
        result, inputs = self.inputs()
        self.assertEqual(inputs, {"openai": 100, "z.ai": 100, "acme": 100})
        self.assertEqual((result["coverage"]["conflicts"], self.keys()), ([], keys))
        self.assertNotEqual(result["status"], "partial")

    def test_11_rotated_log_of_an_old_database(self):
        """Fault: a deleted log's wrong provider passes as verified, or an unaffected one is held too."""
        for rows, status, mismatches in (((turn(GLM), used(300)), "partial", 1),
                                         ((turn("gpt-test"), used(300)), "ready", 0)):
            self.old_database(meta(), *rows)
            (self.logs / "r.jsonl").unlink()
            self.ingest()
            result, inputs = self.inputs()
            self.assertEqual(inputs, {"openai": 300})
            self.assertEqual((result["status"], result["coverage"]["rotated_sources"]["attribution_mismatches"]), (status, mismatches))


if __name__ == "__main__":
    unittest.main()
