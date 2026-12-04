"""Tests for the post-break randomized trial recovery protocol.

Covers the operator rules in the task statement:
random sampling from the original new-version cohort with a same-period
standard control, per-market original health thresholds, comparative
restore, one shared in-flight quota across markets, slot persistence across
re-breaks, late receipts, fresh evidence per recovery round, ledger order
under concurrency, retry de-duplication and read-back by the original event.
"""
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import sqlite3
import tempfile
import threading
import unittest

from service.application import Application
from service.domain import assignment, trial, workflow
from service.errors import ServiceError
from tests._rail_support import JOURNEY, LAYER, MARKET, VARIANT, RailSupport

EAST = "east-district"
SCOPE = {"journey": JOURNEY, "market": MARKET, "layer": LAYER}


class TrialProtocol(RailSupport):
    def setUp(self):
        super().setUp()
        self.revision(markets=[MARKET, EAST])
        self.activate()
        self.call("configure_breaker", journey=JOURNEY, min_attempts=5,
                  failure_limit_bp=800, latency_limit_ms=1200, healthy_to_close=2)

    def start(self, round_id="r1", **extra):
        data = {"journey": JOURNEY, "round_id": round_id, "plan": VARIANT,
                "quota": 10, "trial_bp": 10000}
        return self.call("start_trial_round", **(data | extra))

    def route(self, event, rider=None, market=MARKET, **extra):
        data = {"journey": JOURNEY, "market": market, "layer": LAYER,
                "event": event, "rider_key": rider or f"rider-{event}"}
        return self.call("route_event", **(data | extra))

    def receipt(self, event, failed=0, **extra):
        return self.call("record_trial_receipt", event=event, failed=failed, **extra)

    def sample(self, round_id, market, arm, seq, attempts, failed, p95=200):
        return self.call("record_trial_sample", round_id=round_id, market=market, arm=arm,
                         sequence=seq, attempts=attempts, failed=failed, p95_ms=p95)

    def break_again(self, reason="second break"):
        return self.call("register_breaker_event", journey=JOURNEY, plan=VARIANT, reason=reason)

    def runs(self):
        return self.db.execute("SELECT * FROM rail_trial_runs ORDER BY id").fetchall()

    def open_count(self):
        return trial.open_slots(self.db, JOURNEY, VARIANT)

    # -- sampling frame and random draw -------------------------------------

    def test_only_original_new_version_passengers_enter_trial(self):
        self.health(1, failed=10)  # trips the original gate
        self.start(trial_bp=0)     # every drawn-frame rider lands in control
        result = self.route("ctrl-one", rider="frame-rider")["decision"]
        self.assertEqual(result["planned_plan"], VARIANT)
        self.assertEqual(result["served_plan"], "standard")
        self.assertEqual(result["disposition"], "trial_control")
        self.assertEqual(result["trial"]["arm"], "control")
        self.assertEqual(self.open_count(), 0)

        # A rider outside the experiment layer is not part of the frame.
        outside = self.route("outside-layer", rider="kiosk-rider", layer="kiosk-checkout")["decision"]
        self.assertEqual(outside["disposition"], "holdout")
        self.assertNotIn("trial", outside)

    def test_random_draw_uses_independent_domain_and_is_stable(self):
        self.health(1, failed=10)
        self.start("draw-round", trial_bp=5000)
        _, rider_hash = assignment.fingerprint(self.db, JOURNEY, "draw-rider")
        expected = assignment.number(
            assignment.fingerprint(self.db, JOURNEY, "draw-rider")[0],
            "trial-draw-v1", JOURNEY, rider_hash, MARKET, "draw-round", 1)
        decision = self.route("draw-event", rider="draw-rider")["decision"]
        self.assertEqual(decision["trial"]["draw_bucket"], expected)
        self.assertEqual(decision["trial"]["arm"],
                         "trial" if expected < 5000 else "control")
        # The bucket is a deterministic HMAC cell in [0, 10000).
        self.assertTrue(0 <= expected < 10000)

    def test_sampling_fraction_partitions_cohort(self):
        self.health(1, failed=10)
        self.start("split", trial_bp=5000, quota=100)
        arms = set()
        for index in range(60):
            decision = self.route(f"split-{index}", rider=f"split-rider-{index}")["decision"]
            arms.add(decision["trial"]["arm"])
        # Independent hash draw yields both randomized cohorts over 60 riders.
        self.assertEqual(arms, {"trial", "control"})

    # -- shared cross-market quota ------------------------------------------

    def test_quota_is_shared_across_markets_and_overflow_uses_standard(self):
        self.health(1, failed=10)
        self.start("pool", quota=2, trial_bp=10000)
        north = self.route("pool-n", rider="pool-north")["decision"]
        east = self.route("pool-e", rider="pool-east", market=EAST)["decision"]
        overflow_n = self.route("pool-n2", rider="pool-north-2")["decision"]
        overflow_e = self.route("pool-e2", rider="pool-east-2", market=EAST)["decision"]

        self.assertEqual((north["disposition"], north["served_plan"]),
                         ("trial_run", VARIANT))
        self.assertEqual((east["disposition"], east["served_plan"]),
                         ("trial_run", VARIANT))
        self.assertEqual((overflow_n["disposition"], overflow_n["served_plan"]),
                         ("trial_quota_full", "standard"))
        self.assertEqual((overflow_e["disposition"], overflow_e["served_plan"]),
                         ("trial_quota_full", "standard"))
        self.assertEqual(overflow_n["trial"]["open_slots"], 2)
        self.assertEqual(self.open_count(), 2)
        markets = sorted(row["market"] for row in self.runs())
        self.assertEqual(markets, [EAST, MARKET])
        status = self.call("trial_status", round_id="pool")
        self.assertEqual(status["occupied_by_round"], [{"round_id": "pool", "open_runs": 2}])
        self.assertEqual(status["available_slots"], 0)

    def test_receipt_releases_slot_and_duplicate_receipt_is_idempotent(self):
        self.health(1, failed=10)
        self.start("recv", quota=2)
        self.route("run-a", rider="ra")
        self.route("run-b", rider="rb")
        self.assertEqual(self.open_count(), 2)

        ack = self.receipt("run-a", failed=0, p95_ms=120)
        self.assertTrue(ack["slot_released"])
        self.assertEqual(ack["slot_state"], "receipted")
        self.assertEqual(ack["open_slots"], 1)
        again = self.receipt("run-a", failed=0, p95_ms=120)
        self.assertTrue(again["idempotent"])
        self.assertEqual(self.open_count(), 1)

        with self.assertRaises(ValueError):
            self.receipt("run-a", failed=1)
        with self.assertRaises(ValueError):
            self.receipt("ghost-event", failed=0)

        # The freed slot admits a new trial run.
        reused = self.route("run-c", rider="rc")["decision"]
        self.assertEqual(reused["disposition"], "trial_run")
        self.assertEqual(self.open_count(), 2)
        self.receipt("run-b", failed=1)
        self.receipt("run-c", failed=0)
        self.assertEqual(self.open_count(), 0)

    # -- comparative verdict and per-market restoration --------------------

    def test_verdict_restores_only_markets_where_trial_is_not_worse(self):
        self.health(1, failed=10)  # gate open before the recovery round
        self.start("verdict-r1", quota=100, trial_bp=0)
        # North: trial 1000bp vs control 2000bp -> pass (equality-free strict).
        self.sample("verdict-r1", MARKET, "trial", 1, 10, 1)
        self.sample("verdict-r1", MARKET, "control", 1, 10, 2)
        # East: trial 4000bp vs control 1000bp -> fail.
        self.sample("verdict-r1", EAST, "trial", 1, 10, 4)
        self.sample("verdict-r1", EAST, "control", 1, 10, 1)

        verdict = self.call("evaluate_trial_round", round_id="verdict-r1")
        self.assertEqual(verdict["restored_markets"], [MARKET])
        self.assertTrue(verdict["markets"][MARKET]["restore"])
        self.assertFalse(verdict["markets"][EAST]["restore"])
        self.assertEqual(verdict["markets"][MARKET]["decision"], "restore_recommendation")
        self.assertEqual(verdict["round_state"], "active")  # east still open

        # Restored market routes the normal new path despite the raw gate.
        north = self.route("after-pass-n", rider="after-north")["decision"]
        self.assertEqual(north["served_plan"], VARIANT)
        self.assertEqual(north["disposition"], "experiment_variant")
        self.assertEqual(north["trial_recovery"]["round_id"], "verdict-r1")
        # The non-restored market stays inside the trial control protocol.
        east = self.route("after-pass-e", rider="after-east", market=EAST)["decision"]
        self.assertEqual(east["served_plan"], "standard")
        self.assertEqual(east["disposition"], "trial_control")

        overview = self.call("breaker_overview", journey=JOURNEY)
        self.assertEqual(overview["plans"][VARIANT]["trial_recovered_markets"], [MARKET])

        # A fresh breaker epoch voids the restoration.
        break_payload = self.break_again()
        self.assertEqual(break_payload["superseded_rounds"], ["verdict-r1"])
        self.assertEqual(trial.recovery_markets(self.db, JOURNEY, VARIANT), [])
        fallen = self.route("after-rebreak", rider="after-rebreak")["decision"]
        self.assertEqual(fallen["served_plan"], "standard")
        self.assertEqual(fallen["disposition"], "breaker_fallback")

    def test_equal_failure_rates_pass_and_sample_threshold_is_enforced(self):
        self.call("create_journey", journey="other-pass", default_plan="standard", markets=[MARKET])
        self.call("configure_seed", journey="other-pass", allocation_seed="other-seed-123456")
        self.call("write_experiment", journey="other-pass", experiment="one-click", revision=1,
                  layer=LAYER, slot_start=0, slot_end=10000, markets=[MARKET],
                  alternatives=[{"plan": VARIANT, "weight": 9999}, {"plan": "standard", "weight": 1}],
                  note="other")
        self.call("activate_experiment", journey="other-pass", experiment="one-click", revision=1)
        self.call("configure_breaker", journey="other-pass", min_attempts=5,
                  failure_limit_bp=800, latency_limit_ms=1200, healthy_to_close=2)
        self.call("start_trial_round", journey="other-pass", round_id="eq", plan=VARIANT,
                  quota=10, trial_bp=0)
        # Exactly equal rates: 2/10 == 1/5, both at/above min_attempts=5.
        self.call("record_trial_sample", journey="other-pass", round_id="eq", market=MARKET,
                  arm="trial", sequence=1, attempts=10, failed=2, p95_ms=200)
        self.call("record_trial_sample", journey="other-pass", round_id="eq", market=MARKET,
                  arm="control", sequence=1, attempts=5, failed=1, p95_ms=200)
        verdict = self.call("evaluate_trial_round", journey="other-pass", round_id="eq")
        self.assertTrue(verdict["markets"][MARKET]["trial_failure_rate_not_higher_than_control"])
        self.assertTrue(verdict["markets"][MARKET]["restore"])
        self.assertEqual(verdict["restored_markets"], [MARKET])
        self.assertEqual(verdict["round_state"], "passed")

        # Below the original minimum sample threshold the comparison cannot restore.
        self.call("start_trial_round", journey="other-pass", round_id="thin", plan=VARIANT,
                  quota=10, trial_bp=0)
        self.call("record_trial_sample", journey="other-pass", round_id="thin", market=MARKET,
                  arm="trial", sequence=1, attempts=2, failed=0, p95_ms=200)
        self.call("record_trial_sample", journey="other-pass", round_id="thin", market=MARKET,
                  arm="control", sequence=1, attempts=2, failed=1, p95_ms=200)
        thin = self.call("evaluate_trial_round", journey="other-pass", round_id="thin")
        self.assertFalse(thin["markets"][MARKET]["admissible"])
        self.assertFalse(thin["markets"][MARKET]["restore"])
        self.assertFalse(thin["recovery_written"])

    # -- re-break: old slots persist, late receipts are old-round evidence --

    def test_rebreak_keeps_old_slots_and_new_round_needs_fresh_evidence(self):
        self.health(1, failed=10)
        self.start("r1", quota=3, trial_bp=10000)
        self.route("old-n1", rider="old-north-1")
        self.route("old-e1", rider="old-east-1", market=EAST)
        self.route("old-n2", rider="old-north-2")
        self.receipt("old-n1", failed=0)  # one early receipt frees a slot
        self.assertEqual(self.open_count(), 2)

        self.break_again()  # re-break while old runs are outstanding
        status_r1 = self.call("trial_status", round_id="r1")
        self.assertEqual(status_r1["state"], "superseded")
        self.assertEqual(status_r1["open_slots"], 2)  # old runs still occupy the pool

        self.start("r2", quota=3, trial_bp=10000)
        status_r2 = self.call("trial_status", round_id="r2")
        self.assertEqual(status_r2["open_slots"], 2)
        self.assertEqual(status_r2["occupied_by_round"],
                         [{"round_id": "r1", "open_runs": 2}])

        # Only one of the three shared slots remains for the new generation.
        new_run = self.route("new-n1", rider="new-north-1")["decision"]
        self.assertEqual(new_run["disposition"], "trial_run")
        self.assertEqual(new_run["trial"]["round_id"], "r2")
        full = self.route("new-e1", rider="new-east-1", market=EAST)["decision"]
        self.assertEqual(full["disposition"], "trial_quota_full")
        self.assertEqual(self.open_count(), 3)

        # Late receipts for old runs only release slots and stay on the old round.
        late_e = self.receipt("old-e1", failed=1)
        self.assertEqual(late_e["round_id"], "r1")
        self.assertTrue(late_e["slot_released"])
        self.assertEqual(self.open_count(), 2)
        self.receipt("old-n2", failed=0)
        self.assertEqual(self.open_count(), 1)

        r2_report = self.call("read_trial_report", round_id="r2")
        self.assertEqual(r2_report["markets"][MARKET]["trial"]["attempts"], 0)
        r1_report = self.call("read_trial_report", round_id="r1")
        self.assertEqual(r1_report["markets"][MARKET]["trial"]["attempts"], 2)  # old-n1, old-n2
        self.assertEqual(r1_report["markets"][EAST]["trial"]["attempts"], 1)

        # The superseded round cannot earn the new restoration.
        stale_verdict = self.call("evaluate_trial_round", round_id="r1")
        self.assertFalse(stale_verdict["recovery_written"])
        self.assertIsNotNone(stale_verdict["blocked_reason"])

        # Retrying the original event replays the snapshot and adds no slot.
        retry = self.route("new-n1", rider="new-north-1")
        original = self.call("audit_event", event="new-n1")
        self.assertEqual(retry["sequence"], original["sequence"])
        self.assertEqual(len([r for r in self.runs() if r["event"] == "new-n1"]), 1)
        trace = self.call("trial_trace", event="new-n1")
        self.assertEqual(trace["original_served_plan"], VARIANT)
        self.assertEqual(trace["trial"]["arm"], "trial")

        # Fresh evidence for r2 restores both markets.
        for market in (MARKET, EAST):
            self.sample("r2", market, "trial", 1, 5, 0)
            self.sample("r2", market, "control", 1, 5, 2)
        verdict = self.call("evaluate_trial_round", round_id="r2")
        self.assertEqual(sorted(verdict["restored_markets"]), sorted([MARKET, EAST]))
        self.assertEqual(verdict["round_state"], "passed")
        self.assertEqual(trial.recovery_markets(self.db, JOURNEY, VARIANT), [EAST, MARKET])

    def test_late_receipt_after_new_round_does_not_freeze_new_quota(self):
        self.health(1, failed=10)
        self.start("a", quota=1)
        self.route("keep-open", rider="keeper")
        self.break_again()
        self.start("b", quota=1)
        # The old outstanding run occupies the single shared slot.
        blocked = self.route("fresh-blocked", rider="fresh")["decision"]
        self.assertEqual(blocked["disposition"], "trial_quota_full")
        # Its late receipt frees the shared slot; the new round can now admit.
        self.receipt("keep-open", failed=0)
        admitted = self.route("fresh-now", rider="fresh-2")["decision"]
        self.assertEqual(admitted["disposition"], "trial_run")
        self.assertEqual(admitted["trial"]["round_id"], "b")

    # -- input contracts and aliases ---------------------------------------

    def test_round_idempotent_and_aliases_share_handler(self):
        self.health(1, failed=10)
        first = self.call("start_trial", journey=JOURNEY, trial_id="alias-round",
                          plan=VARIANT, inflight_quota=3, sample_basis_points=2500)
        self.assertEqual(first["round_id"], "alias-round")
        self.assertEqual(first["quota"], 3)
        self.assertEqual(first["trial_bp"], 2500)
        again = self.call("open_trial", journey=JOURNEY, round_id="alias-round",
                          plan=VARIANT, quota=99)
        self.assertEqual(again["round_id"], "alias-round")
        self.assertEqual(again["quota"], 3)  # original immutable config returned

    def test_receipt_accepts_boolean_and_chinese_outcomes(self):
        self.health(1, failed=10)
        self.start("outcomes", quota=5)
        self.route("ok-event", rider="ok")
        self.route("bad-event", rider="bad")
        ok = self.call("record_trial_result", event="ok-event", success=True)
        self.assertEqual(ok["failed"], 0)
        bad = self.call("trial_receipt", event="bad-event", outcome="失败")
        self.assertEqual(bad["failed"], 1)
        self.assertEqual(self.open_count(), 0)

    def test_journal_records_ledger_order(self):
        self.health(1, failed=10)
        self.start("journal-r")
        self.route("j1", rider="j1")
        self.receipt("j1", failed=0)
        entries = self.call("trial_journal", limit=50)["entries"]
        kinds = [entry["kind"] for entry in entries]
        self.assertIn("breaker_trip", kinds)
        self.assertIn("trial_round_started", kinds)
        self.assertIn("trial_run_claimed", kinds)
        self.assertIn("trial_receipt", kinds)
        seqs = [entry["seq"] for entry in entries]
        self.assertEqual(seqs, sorted(seqs))

    def test_report_action_is_read_only_and_route_trial_alias_works(self):
        self.health(1, failed=10)
        self.start("read-r", quota=5)
        # The noun-style report action computes the same report without writing
        # a verdict or recovery.
        report = self.call("trial_report", round_id="read-r")
        self.assertNotIn("verdict_id", report)
        self.assertEqual(report["restored_markets"], [])
        self.assertEqual(self.db.execute(
            "SELECT COUNT(*) AS c FROM rail_trial_verdicts").fetchone()["c"], 0)
        # The dedicated trial routing entry is the same ledger path.
        reply = self.call("route_trial", journey=JOURNEY, market=MARKET, layer=LAYER,
                          event="alias-route", rider_key="alias-rider")
        self.assertEqual(reply["decision"]["disposition"], "trial_run")
        self.assertEqual(reply["decision"]["trial"]["round_id"], "read-r")
        # A second read still writes nothing.
        self.call("trial_summary", round_id="read-r")
        self.assertEqual(self.db.execute(
            "SELECT COUNT(*) AS c FROM rail_trial_verdicts").fetchone()["c"], 0)

    def test_optional_sample_sequence_and_float_ratio(self):
        self.health(1, failed=10)
        started = self.call("start_trial_round", journey=JOURNEY, round_id="tolerant",
                            plan=VARIANT, quota=10, ratio=0.25)
        self.assertEqual(started["trial_bp"], 2500)
        # Batch evidence without an explicit sequence gets an append sequence.
        first = self.call("record_trial_sample", round_id="tolerant", market=MARKET,
                          arm="trial", attempts=5, failed=1)
        second = self.call("record_trial_sample", round_id="tolerant", market=MARKET,
                           arm="control", attempts=5, failed=2, seq=1)
        self.assertEqual(first["sample"]["sequence"], 1)
        self.assertEqual(second["sample"]["sequence"], 1)


class TrialConcurrencyAndDurability(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.path = Path(self.directory.name) / "trial.sqlite3"
        self.app = Application(self.path, workflow.configure, workflow.ACTIONS, ())
        self.app.dispatch("create_journey", {"journey": JOURNEY, "default_plan": "standard",
                                             "markets": [MARKET, EAST]})
        self.app.dispatch("configure_seed", {"journey": JOURNEY, "allocation_seed": "commute-demo-seed-77"})
        self.app.dispatch("write_experiment", {
            "journey": JOURNEY, "experiment": "one-click", "revision": 1, "layer": LAYER,
            "slot_start": 0, "slot_end": 10000, "markets": [MARKET, EAST],
            "alternatives": [{"plan": VARIANT, "weight": 9999}, {"plan": "standard", "weight": 1}],
            "note": "trial concurrency"})
        self.app.dispatch("activate_experiment", {"journey": JOURNEY, "experiment": "one-click", "revision": 1})
        self.app.dispatch("configure_breaker", {"journey": JOURNEY, "min_attempts": 5,
                                                 "failure_limit_bp": 800, "latency_limit_ms": 1200,
                                                 "healthy_to_close": 2})
        self.app.dispatch("record_checkout_sample", {"journey": JOURNEY, "plan": VARIANT,
                                                     "sequence": 1, "attempts": 50, "failed": 10,
                                                     "p95_ms": 300})
        self.app.dispatch("start_trial_round", {"journey": JOURNEY, "round_id": "race-r1",
                                                "plan": VARIANT, "quota": 4, "trial_bp": 10000})
        # Two outstanding old runs for the race waves.
        self.app.dispatch("route_event", {"journey": JOURNEY, "market": MARKET, "layer": LAYER,
                                           "event": "race-a", "rider_key": "race-a-rider"})
        self.app.dispatch("route_event", {"journey": JOURNEY, "market": EAST, "layer": LAYER,
                                           "event": "race-b", "rider_key": "race-b-rider"})

    def dispatch(self, action, data):
        return self.app.dispatch(action, data)

    def test_concurrent_break_receipt_and_routes_keep_slot_invariants(self):
        barrier = threading.Barrier(3)

        def break_now():
            barrier.wait(timeout=10)
            return self.dispatch("register_breaker_event",
                                  {"journey": JOURNEY, "plan": VARIANT, "reason": "concurrent re-break"})

        def receipt_now():
            barrier.wait(timeout=10)
            return self.dispatch("record_trial_receipt", {"event": "race-a", "failed": 0})

        def route_now(event, rider):
            barrier.wait(timeout=10)
            return self.dispatch("route_event", {"journey": JOURNEY, "market": MARKET, "layer": LAYER,
                                                  "event": event, "rider_key": rider})

        with ThreadPoolExecutor(max_workers=3) as pool:
            futures = [pool.submit(break_now), pool.submit(receipt_now),
                       pool.submit(route_now, "race-c", "race-c-rider")]
            results = [future.result(timeout=30) for future in futures]
        self.assertEqual(len(results), 3)

        # New generation with a fresh shared quota; race-b remains outstanding
        # unless/until its late receipt lands.
        self.dispatch("start_trial_round", {"journey": JOURNEY, "round_id": "race-r2",
                                             "plan": VARIANT, "quota": 3, "trial_bp": 10000})
        barrier2 = threading.Barrier(4)

        def wave2_receipt():
            barrier2.wait(timeout=10)
            return self.dispatch("record_trial_receipt", {"event": "race-b", "failed": 1})

        def wave2_route(event, rider, market=MARKET):
            barrier2.wait(timeout=10)
            return self.dispatch("route_event", {"journey": JOURNEY, "market": market, "layer": LAYER,
                                                 "event": event, "rider_key": rider})

        with ThreadPoolExecutor(max_workers=4) as pool:
            futures = [pool.submit(wave2_receipt),
                       pool.submit(wave2_route, "race-x", "race-x-rider"),
                       pool.submit(wave2_route, "race-y", "race-y-rider", EAST),
                       pool.submit(wave2_route, "race-z", "race-z-rider")]
            for future in futures:
                future.result(timeout=30)

        with self.app.storage.connection() as db:
            self.assertTrue(workflow.audit.verify(db, {})["valid"])
            # The committed ledger never lets the shared open count exceed the
            # newest round quota that admissions enforce against the pool.
            open_count = trial.open_slots(db, JOURNEY, VARIANT)
            self.assertLessEqual(open_count, 3)
            # Every open run has exactly one row and no receipt.
            open_rows = db.execute(
                "SELECT event FROM rail_trial_runs WHERE state='open'").fetchall()
            for row in open_rows:
                self.assertIsNone(db.execute(
                    "SELECT 1 FROM rail_trial_receipts WHERE event=?", (row["event"],)).fetchone())
            # Receipts are unique per original event.
            dup = db.execute(
                "SELECT event, COUNT(*) c FROM rail_trial_receipts GROUP BY event HAVING c>1").fetchall()
            self.assertEqual(dup, [])
            journal = trial.journal_read(db, {"limit": 500})["entries"]
            self.assertEqual(journal, sorted(journal, key=lambda item: item["seq"]))
            # Read-back by original number always reports the stored path.
            for event in ("race-a", "race-b", "race-c", "race-x", "race-y", "race-z"):
                traced = trial.trace(db, {"event": event})
                self.assertEqual(traced["original_served_plan"],
                                 traced["decision"]["served_plan"])

    def test_same_event_retry_under_concurrency_claims_one_slot(self):
        barrier = threading.Barrier(8)

        def retry():
            barrier.wait(timeout=10)
            return self.dispatch("route_event", {"journey": JOURNEY, "market": MARKET, "layer": LAYER,
                                                  "event": "same-event", "rider_key": "same-rider"})[0]

        with ThreadPoolExecutor(max_workers=8) as pool:
            results = list(pool.map(lambda _: retry(), range(8)))
        # The setUp seed routes race-a/race-b own sequences 1 and 2; every
        # concurrent retry of the same original event replays sequence 3.
        sequences = {item["sequence"] for item in results}
        self.assertEqual(sequences, {3})
        with self.app.storage.connection() as db:
            self.assertEqual(db.execute(
                "SELECT COUNT(*) AS c FROM rail_decisions WHERE event='same-event'").fetchone()["c"], 1)
            self.assertEqual(db.execute(
                "SELECT COUNT(*) AS c FROM rail_trial_runs WHERE event='same-event'").fetchone()["c"], 1)
            self.assertTrue(workflow.audit.verify(db, {})["valid"])

    def test_state_survives_restart(self):
        self.dispatch("route_event", {"journey": JOURNEY, "market": MARKET, "layer": LAYER,
                                      "event": "persist-a", "rider_key": "persist-a"})
        self.dispatch("record_trial_receipt", {"event": "race-a", "failed": 0})
        self.dispatch("record_trial_sample", {"round_id": "race-r1", "market": MARKET, "arm": "trial",
                                               "sequence": 1, "attempts": 5, "failed": 0, "p95_ms": 100})
        self.dispatch("record_trial_sample", {"round_id": "race-r1", "market": MARKET, "arm": "control",
                                               "sequence": 1, "attempts": 5, "failed": 2, "p95_ms": 100})
        verdict = self.dispatch("evaluate_trial_round", {"round_id": "race-r1"})[0]
        self.assertIn(MARKET, verdict["restored_markets"])

        reopened = Application(self.path, workflow.configure, workflow.ACTIONS, ())
        status = reopened.dispatch("trial_status", {"round_id": "race-r1"})[0]
        # race-b and persist-a are both still awaiting receipts.
        self.assertEqual(status["open_slots"], 2)
        self.assertEqual(status["recoveries"], [MARKET])
        traced = reopened.dispatch("trial_trace", {"event": "persist-a"})[0]
        self.assertEqual(traced["original_served_plan"], VARIANT)
        route = reopened.dispatch("route_event", {"journey": JOURNEY, "market": MARKET, "layer": LAYER,
                                                   "event": "post-restart-route",
                                                   "rider_key": "post-restart"})[0]
        self.assertEqual(route["decision"]["served_plan"], VARIANT)


class TrialHttpContract(unittest.TestCase):
    def test_new_actions_are_served_over_http(self):
        import json
        from http.client import HTTPConnection
        from threading import Thread
        from service.http_api import ApiServer

        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        app = Application(Path(directory.name) / "http.sqlite3", workflow.configure, workflow.ACTIONS)
        server = ApiServer(("127.0.0.1", 0), app)
        worker = Thread(target=server.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True)
        worker.start()
        self.addCleanup(worker.join, 2)
        self.addCleanup(server.shutdown)
        self.addCleanup(server.server_close)
        host, port = server.server_address

        def post(action, body):
            conn = HTTPConnection(host, port, timeout=5)
            self.addCleanup(conn.close)
            raw = json.dumps(body).encode()
            conn.request("POST", f"/v1/actions/{action}", raw,
                         {"Content-Type": "application/json", "Content-Length": str(len(raw))})
            response = conn.getresponse()
            return response.status, json.loads(response.read())

        post("create_journey", {"journey": JOURNEY, "default_plan": "standard",
                                "markets": [MARKET]})
        post("configure_seed", {"journey": JOURNEY, "allocation_seed": "http-seed-123456"})
        post("write_experiment", {"journey": JOURNEY, "experiment": "one-click", "revision": 1,
                                  "layer": LAYER, "slot_start": 0, "slot_end": 10000,
                                  "markets": [MARKET],
                                  "alternatives": [{"plan": VARIANT, "weight": 9999},
                                                   {"plan": "standard", "weight": 1}], "note": "http"})
        post("activate_experiment", {"journey": JOURNEY, "experiment": "one-click", "revision": 1})
        post("configure_breaker", {"journey": JOURNEY, "min_attempts": 5, "failure_limit_bp": 800,
                                    "latency_limit_ms": 1200, "healthy_to_close": 2})
        code, listed = None, None
        conn = HTTPConnection(host, port, timeout=5)
        conn.request("GET", "/v1/actions")
        response = conn.getresponse()
        listed = json.loads(response.read())["actions"]
        conn.close()
        self.assertIn("start_trial_round", listed)
        self.assertIn("record_trial_receipt", listed)
        self.assertIn("evaluate_trial_round", listed)

        status, body = post("start_trial_round", {"journey": JOURNEY, "round_id": "http-r",
                                                   "plan": VARIANT, "quota": 1, "trial_bp": 10000})
        self.assertEqual(status, 200, body)
        self.assertEqual(body["result"]["round_id"], "http-r")
        status, body = post("route_event", {"journey": JOURNEY, "market": MARKET, "layer": LAYER,
                                             "event": "http-e1", "rider_key": "http-rider"})
        self.assertEqual(status, 200, body)
        self.assertEqual(body["result"]["decision"]["disposition"], "trial_run")
        status, body = post("record_trial_receipt", {"event": "http-e1", "failed": 0})
        self.assertEqual(status, 200, body)
        self.assertTrue(body["result"]["slot_released"])


class TrialDemoFixture(unittest.TestCase):
    def test_trial_demo_fixture_plays_against_real_sqlite(self):
        from service.scenario import load_steps, play

        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        app = Application(Path(directory.name) / "trial-demo.sqlite3",
                          workflow.configure, workflow.ACTIONS)
        steps = load_steps(Path(__file__).parents[1] / "fixtures" / "trial-demo.json")
        result = play(app, steps)
        self.assertEqual(result["passed"], len(steps))
        self.assertTrue(all(step.action in workflow.ACTIONS for step in steps))


if __name__ == "__main__":
    unittest.main()
