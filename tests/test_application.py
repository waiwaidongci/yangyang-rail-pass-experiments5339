from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from service.application import Application
from service.errors import ServiceError


def configure(db):
    db.execute("CREATE TABLE IF NOT EXISTS measurements(label TEXT PRIMARY KEY, count INTEGER)")


def record(db, data):
    name = data["label"]
    db.execute(
        "INSERT INTO measurements VALUES(?,1) ON CONFLICT(label) DO UPDATE SET count=count+1",
        (name,),
    )
    if data.get("reject"):
        raise ValueError("Measurement rejected")
    count, = db.execute("SELECT count FROM measurements WHERE label=?", (name,)).fetchone()
    return {"count": count}


class TransactionContracts(unittest.TestCase):
    def setUp(self):
        self.directory = TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.path = Path(self.directory.name) / "db.sqlite"
        self.app = Application(self.path, configure, {"record": record})

    def test_state_survives_application_restart(self):
        self.assertEqual(self.app.dispatch("record", {"label": "north"})[0]["count"], 1)
        restarted = Application(self.path, configure, {"record": record})
        self.assertEqual(restarted.dispatch("record", {"label": "north"})[0]["count"], 2)

    def test_parallel_retry_applies_once(self):
        with ThreadPoolExecutor(max_workers=6) as pool:
            results = list(pool.map(lambda _: self.app.dispatch("record", {"label": "north"}, "R1"),
                                    range(10)))
        self.assertEqual(sum(not replayed for _, replayed in results), 1)
        self.assertEqual({result["count"] for result, _ in results}, {1})

    def test_payload_conflict(self):
        self.app.dispatch("record", {"label": "north"}, "R1")
        with self.assertRaises(ServiceError) as caught:
            self.app.dispatch("record", {"label": "south"}, "R1")
        self.assertEqual(caught.exception.status, 409)

    def test_partial_update_and_audit_roll_back(self):
        with self.assertRaises(ServiceError):
            self.app.dispatch("record", {"label": "north", "reject": True}, "R1")
        self.assertEqual(self.app.recent_actions(), [])
        self.assertEqual(self.app.dispatch("record", {"label": "north"}, "R1")[0]["count"], 1)

    def test_audit_does_not_store_input(self):
        self.app.dispatch("record", {"label": "sensitive"}, "R1")
        event, = self.app.recent_actions()
        self.assertNotIn("sensitive", str(event))
        self.assertEqual(len(event["digest"]), 64)

    def test_wal_and_foreign_keys(self):
        self.assertTrue(self.app.storage.ready())
        with self.app.storage.connection() as db:
            self.assertEqual(db.execute("PRAGMA foreign_keys").fetchone()[0], 1)

    def test_volatile_action_reads_new_state_with_old_idempotency_key(self):
        def count(db, _):
            row = db.execute("SELECT coalesce(sum(count),0) FROM measurements").fetchone()
            return {"total": row[0]}

        app = Application(self.path, configure, {"record": record, "count": count},
                          replay_actions={"record"})
        first, reused = app.dispatch("count", {}, "visible-results")
        app.dispatch("record", {"label": "north"}, "write-once")
        second, reused_again = app.dispatch("count", {}, "visible-results")
        self.assertEqual((first, second), ({"total": 0}, {"total": 1}))
        self.assertFalse(reused)
        self.assertFalse(reused_again)
        with app.storage.connection() as db:
            cached = [row["action"] for row in db.execute("SELECT action FROM service_receipt")]
        self.assertEqual(cached, ["record"])

    def test_commit_records_ordered_audit_for_known_actions_only(self):
        self.app.dispatch("record", {"label": "north"})
        with self.assertRaises(ServiceError) as unknown:
            self.app.dispatch("other", {})
        with self.assertRaises(ServiceError) as invalid:
            self.app.dispatch("record", {"label": "north"}, "invalid id\n")
        self.app.dispatch("record", {"label": "south"})
        self.assertEqual(unknown.exception.status, 404)
        self.assertEqual(invalid.exception.status, 400)
        recent = self.app.recent_actions(1)
        self.assertEqual(len(recent), 1)
        self.assertEqual(recent[0]["sequence"], 2)
        self.assertTrue(recent[0]["created_at"])

    def test_sqlite_constraint_failure_does_not_write_receipt(self):
        def bad(db, data):
            db.execute("INSERT INTO measurements VALUES(?,1)", (data["label"],))
            db.execute("INSERT INTO measurements VALUES(?,2)", (data["label"],))
            return {"touched": 2}

        self.app.actions["bad"] = bad
        self.app.replay_actions.add("bad")
        with self.assertRaises(ServiceError) as failed:
            self.app.dispatch("bad", {"label": "north"}, "issue")
        self.assertEqual(failed.exception.status, 409)
        with self.app.storage.connection() as db:
            self.assertEqual(db.execute("SELECT count(*) FROM measurements").fetchone()[0], 0)
            self.assertEqual(db.execute("SELECT count(*) FROM service_receipt").fetchone()[0], 0)
        self.assertEqual(self.app.recent_actions(), [])

    def test_reader_keeps_snapshot_while_another_connection_commits(self):
        self.app.dispatch("record", {"label": "first"})
        with self.app.storage.connection() as reader:
            reader.execute("BEGIN")
            before = reader.execute("SELECT count(*) FROM measurements").fetchone()[0]
            self.app.dispatch("record", {"label": "second"})
            still = reader.execute("SELECT count(*) FROM measurements").fetchone()[0]
            reader.commit()
            updated = reader.execute("SELECT count(*) FROM measurements").fetchone()[0]
        self.assertEqual([before, still, updated], [1, 1, 2])
