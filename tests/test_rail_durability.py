from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Barrier
from unittest import TestCase

from service.application import Application
from service.domain import audit, health, workflow
from service.errors import ServiceError
from tests._rail_support import JOURNEY, LAYER, MARKET, SCOPE, VARIANT


class DurabilityTests(TestCase):
    def setUp(self):
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.path = Path(temporary.name) / "rail.sqlite3"
        self.reopen()
        self.call("create_journey", journey=JOURNEY, default_plan="standard", markets=[MARKET])
        self.call("configure_seed", journey=JOURNEY, allocation_seed="commute-demo-seed-77")
        self.call("write_experiment", journey=JOURNEY, experiment="one-click", revision=1, layer=LAYER,
                  slot_start=0, slot_end=10000, markets=[MARKET], note="pilot",
                  alternatives=[{"plan": VARIANT, "weight": 9999}, {"plan": "standard", "weight": 1}])
        self.call("activate_experiment", journey=JOURNEY, experiment="one-click", revision=1)

    def reopen(self):
        self.app = Application(self.path, workflow.configure, workflow.ACTIONS, getattr(workflow, "REPLAY_ACTIONS", ()))

    def call(self, name, *, request_id=None, **data):
        return self.app.dispatch(name, data, request_id)[0]

    def route(self, name):
        return self.call("route_event", event=name, rider_key="anonymous-alpha", **SCOPE)

    def sample(self, seq, failed=0):
        return self.call("record_checkout_sample", journey=JOURNEY, plan=VARIANT, sequence=seq,
                         attempts=50, failed=failed, p95_ms=300)

    def test_restart_pins_old_fallback_without_blocking_recovery(self):
        original = self.route("before-outage")
        self.assertEqual(original["decision"]["served_plan"], VARIANT)
        self.sample(1, failed=10)
        self.reopen()
        paused = self.route("during-outage")
        self.assertEqual(paused["decision"]["served_plan"], "standard")
        self.assertEqual(paused["decision"]["disposition"], "breaker_fallback")
        self.sample(2)
        self.reopen()
        with self.app.storage.connection() as db:
            self.assertEqual(health.lookup(db, JOURNEY, VARIANT)["recovery_streak"], 1)
            self.assertTrue(audit.verify(db, {})["valid"])
        self.sample(3)
        recovered = self.route("after-outage")
        self.assertEqual(recovered["decision"]["served_plan"], VARIANT)
        self.assertEqual(self.route("during-outage"), paused)

    def test_concurrent_decisions_share_one_contiguous_chain(self):
        gate = Barrier(2)
        def issue(event):
            gate.wait(timeout=10)
            return self.route(event)
        with ThreadPoolExecutor(max_workers=2) as pool:
            first, second = sorted(pool.map(issue, ("concurrent-one", "concurrent-two")), key=lambda item: item["sequence"])
        self.assertEqual((first["sequence"], second["sequence"]), (1, 2))
        self.assertEqual(second["previous_hash"], first["event_hash"])
        with self.app.storage.connection() as db:
            self.assertEqual(audit.verify(db, {"limit": 2})["checked"], 2)

    def test_partial_workset_failure_preserves_no_audit_or_route(self):
        events = [
            {**SCOPE, "event": "valid-event", "rider_key": "anonymous-alpha"},
            {**SCOPE, "event": "invalid-event", "rider_key": None},
        ]
        before = self.app.recent_actions()
        with self.assertRaises(ServiceError) as rejected:
            self.call("route_set", events=events)
        self.assertEqual(rejected.exception.status, 422)
        self.assertEqual(self.app.recent_actions(), before)
        self.reopen()
        self.assertEqual(self.call("routing_summary", **SCOPE)["route_count"], 0)
        self.assertEqual(self.route("valid-event")["sequence"], 1)

    def test_manual_override_is_removed_without_rewriting_telemetry(self):
        self.sample(1, failed=8)
        self.call("override_route", journey=JOURNEY, plan=VARIANT, mode="pause", reason="Manual checkout review")
        self.reopen()
        gate = self.call("breaker_state", journey=JOURNEY, plan=VARIANT)
        self.assertEqual((gate["state"], gate["telemetry_state"]), ("paused", "open"))
        replacement = self.call("override_route", journey=JOURNEY, plan=VARIANT, mode="clear")
        self.assertEqual(replacement["state"], "open")
        self.assertEqual(replacement["latest_sequence"], 1)
