import json

from service.domain import assignment
from tests._rail_support import SCOPE, VARIANT, JOURNEY, RailSupport


class RailAssignment(RailSupport):
    def test_assignment_stable_by_rider_and_layer(self):
        self.live()
        first = self.track("event-one")["decision"]
        second = self.track("event-two")["decision"]
        self.assertEqual(first, second)
        self.assertEqual(self.call("routing_summary", **SCOPE)["allocation"]["distinct_riders_seen"], 1)

    def test_assignment_domains_have_independent_buckets(self):
        self.live()
        first = self.track("event-one")["decision"]
        second = self.track("event-two", layer="kiosk-checkout")["decision"]
        self.assertNotEqual(first["layer_bucket"], second["layer_bucket"])

    def test_assignment_audit_has_no_raw_rider(self):
        self.live()
        result = self.track("event-one", rider="raw-pseudonym-only")
        self.assertNotIn("raw-pseudonym-only", json.dumps(result))
        self.assertEqual(len(result["decision"]["rider_hash"]), 64)

    def test_assignment_holdout(self):
        self.assertEqual(self.track("event-one")["decision"]["disposition"], "holdout")

    def test_assignment_bucket_boundary(self):
        arms = [{"plan": "standard", "weight": 6500}, {"plan": VARIANT, "weight": 3500}]
        self.assertEqual(assignment.arm_choice(arms, 6499), "standard")
        self.assertEqual(assignment.arm_choice(arms, 6500), VARIANT)

    def test_assignment_unsupported_market(self):
        with self.assertRaises(ValueError):
            self.track("event-one", market="unsupported")

    def test_assignment_seed_cannot_change(self):
        with self.assertRaises(ValueError):
            self.call("configure_seed", journey=JOURNEY, allocation_seed="different-seed-99")
