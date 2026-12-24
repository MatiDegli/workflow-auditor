"""What is stored of the limits that Codex writes in its rollouts, and what keeps or drops it."""
from contextlib import closing
from unittest import mock
import json
import sqlite3
import time

from test_unchanged_files import UnchangedCase
from workflow_auditor import adapters
from workflow_auditor.query import Selection, report
from workflow_auditor.quota_readings import QuotaReadings
from workflow_auditor.store import Store

START, RESETS, WEEK = 1_790_000_000, 1_790_400_000, 10080
ODD = "-".join(("sk", "proj", "A1b2C3d4E5f6G7h8I9j0"))  # Looks like a key.


def window(used, minutes=WEEK, resets=RESETS):
    return {"used_percent": used, "window_minutes": minutes, "resets_at": resets}


def limits(used, balance=None, resets=RESETS, **changes):
    return {"limit_id": "codex", "primary": window(used, resets=resets), "secondary": None,
            "credits": {"has_credits": True, "unlimited": False, "balance": balance}, "plan_type": "pro", **changes}


def kept(*readings):
    """What is kept of `(seconds, rate_limits)`: seconds, percentage and balance."""
    quota = QuotaReadings()
    for line, (second, found) in enumerate(readings, 1):
        quota.add(line, START + second, {"rate_limits": found})
    return [(at - START, used, balance) for at, _, _, used, _, balance in quota.rows()]


class KeptTests(UnchangedCase):
    def test_a_change_and_the_last_one(self):
        """Fault: every reading of a long session is stored, or the age of the last one is lost."""
        self.assertEqual(kept(*((second, limits(5 + second // 40)) for second in range(100))),
                         [(0, 5, None), (40, 6, None), (61, 6, None), (80, 7, None), (99, 7, None)])

    def test_the_jitter_of_the_reset(self):
        """Fault: a reset that moves some seconds keeps every reading, or a new window hides in it."""
        jitter = [(100 + i, limits(5, resets=RESETS + i % 7)) for i in range(50)]
        self.assertEqual(kept(*jitter), [(100, 5, None), (149, 5, None)])
        drift = [(100 + i, limits(0, resets=RESETS + 100 * i)) for i in range(16)]
        self.assertEqual([at for at, *_ in kept(*drift)], [100, 106, 107, 113, 114, 115])

    def test_the_last_reading_before_a_reset_or_a_fall(self):
        """Fault: a window that closed looks last seen when its percentage last moved, days before."""
        weeks = [(at, limits(40)) for at in range(0, 90000, 3600)] + [(90100, limits(1, resets=RESETS + 604800))]
        self.assertEqual([at for at, *_ in kept(*weeks)], [0, 3600, 86400, 90100])
        self.assertEqual([at for at, *_ in kept(*((at, limits(5 if at < 900 else 3)) for at in range(0, 1000, 100)))], [0, 100, 800, 900])

    def test_a_balance_alone(self):
        """Fault: each request paid with credits keeps a reading, or a top-up is lost or misplaced."""
        spent = [(100 + i, limits(100, str(5000 - i))) for i in range(1300)]
        self.assertEqual(kept(*spent), [(at, 100, str(5100 - at)) for at in (100, 161, 761, 1361, 1399)])
        self.assertEqual(kept((100, limits(100, "9.5")), (101, limits(100, "9.1")), (102, limits(100)), (103, limits(100, "10.2")),
                              (104, limits(100, 10)), (105, limits(100, 10))),
                         [(100, 100, "9.5"), (101, 100, "9.1"), (103, 100, "10.2"), (105, 100, "10")])
        self.assertEqual(kept(*((at, limits(100, b)) for at, b in ((0, "9"), (99, "9"), (900, None), (1800, "9")))), [(0, 100, "9"), (99, 100, "9"), (1800, 100, "9")])

    def test_each_window_and_limit_on_its_own(self):
        """Fault: two limits, or two windows of one line or of one place, are taken for changes of one."""
        turns = [limits(5, secondary=window(1)), limits(7, limit_id="codex_other"), limits(9, primary=window(9, 300))]
        self.assertEqual(len(kept(*((100 + i, turns[i % 3]) for i in range(40)))), 8)

    def test_a_forks_own_reading_after_the_copied_ones(self):
        """Fault: a fork's copied readings are dropped when read, and with them its own of the same value."""
        self.assertEqual([at for at, *_ in kept(*((at, limits(5)) for at in (0, 1, 70, 80, 90)))], [0, 70, 90])


class StoredTests(UnchangedCase):
    def setUp(self):
        super().setUp()
        self.source["kind"] = "codex"

    def rollout(self, *payloads, name="a"):
        rows = [{"type": "session_meta", "payload": {"id": name}}, *(
            {"type": "event_msg", "timestamp": f"2026-10-20T00:{i:02}:00Z", "payload": {"type": "token_count", **p}} for i, p in enumerate(payloads))]
        (self.logs / f"{name}.jsonl").write_text("".join(json.dumps(r) + "\n" for r in rows))

    def counter(self, total, **payload):
        return {"info": {"total_token_usage": {"input_tokens": total, "output_tokens": 1}}, **payload}

    def stored(self, columns="used"):
        with closing(sqlite3.connect(self.db)) as db:
            return [row if "," in columns else row[0] for row in db.execute(f"SELECT {columns} FROM quota ORDER BY source_id,n")]

    def accounting(self, db):
        with closing(Store(db, readonly=True)) as store:
            tables = [store.db.execute(f"SELECT * FROM {t} ORDER BY 1,2").fetchall() for t in ("sources", "observations")]
            return json.dumps([report(store, Selection()), [[c for c in row if c is not None] for table in tables for row in table]])

    def test_readings_without_a_new_counter(self):
        """Fault: the reading beside a repeated, missing or null counter is lost, or one under `info`."""
        nested = self.counter(20)
        nested.update(rate_limits=ODD)
        nested["info"]["rate_limits"] = limits(9)
        self.rollout(self.counter(10, rate_limits=limits(5, "0")), self.counter(10, rate_limits=limits(6)), {"rate_limits": limits(7)},
                     {"info": None, "rate_limits": limits(8)}, nested)
        self.ingest()
        self.assertEqual(self.stored(), [5, 6, 7, 8, 9])
        self.assertEqual(self.stored("limit_id,minutes,resets_at,balance")[:2], [("codex", WEEK, RESETS, "0"), ("codex", WEEK, RESETS, None)])

    def test_odd_shapes(self):
        """Fault: an odd reading is stored, becomes an issue, changes a figure, or takes a good one with it; a
        secret-looking value reaches the database."""
        numbers = (None, True, "5", ODD, [5], {}, -1, 1e999, float("nan"), 10**30)
        windows = [None, 5, ODD, [], {}, *({**window(5), k: v} for k in window(5) for v in numbers)]
        names = (5, True, [], {}, "", ODD, ODD.lower(), "sk_a1b2c3d4e5f6", "Codex", "codex weekly", "codex\n", "a" * 30, "\ud800")
        bad = [5, ODD, [], *({"primary": w} for w in windows), *(limits(5, limit_id=n) for n in names)]
        odd_credits = [limits(6, limit_id=None, credits=c) for c in (None, 5, ODD, [], *({"balance": b} for b in (
            None, True, ODD, "nan", "1_0", "1e5", "٣", "5\n", "9" * 40, [], {}, float("inf"))))]
        for odd in (*bad, *odd_credits):
            with self.subTest(odd=repr(odd)[:80]):
                self.rollout(self.counter(10, rate_limits=limits(1)), self.counter(20, rate_limits=odd), self.counter(30, rate_limits=limits(3)))
                self.ingest(full=True)
                self.assertEqual(self.stored("used,balance"), [(1, None), *([(6, None)] if odd in odd_credits else []), (3, None)])
                with mock.patch.object(QuotaReadings, "add", side_effect=ValueError):
                    self.ingest(self.root / "without.sqlite", full=True)
                self.assertEqual(self.accounting(self.db), self.accounting(self.root / "without.sqlite"))
                self.assertNotIn("invalid_accounting_record", self.accounting(self.db))
                self.assertNotIn(ODD.encode()[8:], self.db.read_bytes())
        self.rollout(self.counter(10, rate_limits=limits(4, primary=window(2, 300), secondary=window("4"))))
        self.ingest(full=True)
        self.assertEqual(self.stored(), [2])

    def test_a_file_that_fails_rotates_or_is_not_read_keeps_them(self):
        """Fault: a failure, a rotation or a skip loses the readings, or a new reading adds to the old ones."""
        self.rollout(self.counter(10, rate_limits=limits(5)), self.counter(20, rate_limits=limits(6)))
        self.ingest()
        self.ingest(full=True, parse=self.stop_at("a", OSError))
        self.assertEqual(self.stored(), [5, 6])
        self.assertEqual([self.step(), self.step(), self.stored()], [(1, 0), (0, 1), [5, 6]])
        time.sleep(0.01)  # So that a rewrite of the same size moves the change time.
        self.rollout(self.counter(10, rate_limits=limits(5)), self.counter(20, rate_limits=limits(7)))
        self.assertEqual([self.step(), self.stored()], [(1, 0), [5, 7]])
        (self.logs / "a.jsonl").unlink()
        self.rollout(self.counter(10), name="b")
        self.step()
        self.assertEqual(self.stored(), [5, 7])
        self.source["exclude"] = ["*a.jsonl"]
        self.step()
        self.assertEqual(self.stored(), [5, 7])

    def test_databases_of_the_version_before(self):
        """Fault: a database without the table stays without readings, or an earlier version that stores a file
        again leaves the readings of its old content."""
        self.rollout(self.counter(10, rate_limits=limits(5)))
        self.ingest(CODE="before")
        with closing(sqlite3.connect(self.db)) as db:
            db.execute("DROP TABLE quota")
        self.assertEqual([self.counts(), self.stored(), self.counts()], [(1, 0), [5], (0, 1)])
        with closing(Store(self.db)) as store, store.db:  # All that the earlier one runs over a file it reads.
            store.db.execute("INSERT OR REPLACE INTO sources SELECT * FROM sources")
        self.assertEqual(self.stored(), [])

    def test_a_full_read_tells_of_lost_readings(self):
        """Fault: `ingest --full` calls the same a file whose stored readings are not what it holds."""
        self.rollout(self.counter(10, rate_limits=limits(5)))
        self.ingest()
        self.assertNotIn("unnoticed_changes", self.ingest(full=True))
        with closing(sqlite3.connect(self.db)) as db, db:
            db.execute("UPDATE quota SET used=6")
        self.assertEqual(self.ingest(full=True)["unnoticed_changes"], 1)
