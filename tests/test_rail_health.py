from service.domain import health
from tests._rail_support import JOURNEY, VARIANT, RailSupport


class RailHealth(RailSupport):
    def test_health_small_sample_unknown(self):
        self.health(1, attempts=10, failed=10)
        self.assertEqual(health.lookup(self.db, JOURNEY, VARIANT)["state"], "unknown")

    def test_health_exceeded_rate_opens(self):
        self.assertEqual(self.health(1, failed=4)["state"], "open")

    def test_health_equal_latency_opens(self):
        self.assertEqual(self.health(1, p95=1200)["state"], "open")

    def test_health_recovery_needs_consecutive_evidence(self):
        self.health(1, failed=5)
        self.assertEqual(self.health(2)["recovery_streak"], 1)
        self.health(3, attempts=4)
        self.assertEqual(self.health(4)["state"], "open")
        self.assertEqual(self.health(5)["state"], "closed")

    def test_health_replayed_seq_is_idempotent(self):
        first = self.health(1)
        self.assertEqual(first, self.health(1))
        with self.assertRaises(ValueError):
            self.health(1, failed=2)

    def test_health_stale_unknown_evidence_rejects(self):
        self.health(3)
        with self.assertRaises(ValueError):
            self.health(2)

    def test_health_override_does_not_touch_control(self):
        with self.assertRaises(ValueError):
            health.change_override(self.db, {"journey": JOURNEY, "plan": "standard", "mode": "pause", "reason": "tests"})
