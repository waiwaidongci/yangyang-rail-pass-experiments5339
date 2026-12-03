from service.domain import registry
from tests._rail_support import MARKET, VARIANT, JOURNEY, RailSupport


class RailRegistry(RailSupport):
    def test_registry_idempotent_journey(self):
        repeated = self.call("create_journey", journey=JOURNEY, default_plan="standard",
                             markets=["east-district", MARKET])
        self.assertEqual(repeated["markets"], ["east-district", MARKET])

    def test_registry_rejects_journey_rewrite(self):
        with self.assertRaises(ValueError):
            self.call("create_journey", journey=JOURNEY, default_plan="new-style", markets=[MARKET])

    def test_registry_market_outside_journey(self):
        with self.assertRaises(ValueError):
            self.revision(markets=["remote-region"])

    def test_registry_weights_sum_and_control(self):
        for arms in ([{"plan": "other", "weight": 5000}, {"plan": VARIANT, "weight": 5000}],
                     [{"plan": "standard", "weight": 5000}, {"plan": VARIANT, "weight": 3000}]):
            with self.subTest(arms=arms), self.assertRaises(ValueError):
                self.revision(alternatives=arms)

    def test_registry_overlap_rejected(self):
        self.live()
        self.revision(experiment="second", slot_start=19)
        with self.assertRaisesRegex(ValueError, "Overlapping"):
            self.activate("second")

    def test_registry_touching_edges_can_activate(self):
        self.revision(slot_end=4000)
        self.revision(experiment="second", slot_start=4000)
        self.activate()
        self.activate("second")
        self.assertEqual(len(registry.active(self.db, JOURNEY)), 2)

    def test_registry_nonoverlapping_markets_can_share_buckets(self):
        self.live()
        self.revision(experiment="east-only", markets=["east-district"])
        self.activate("east-only")
        self.assertEqual(len(registry.active(self.db, JOURNEY)), 2)

    def test_registry_revision_cannot_move_backwards(self):
        self.live()
        self.revision(revision=2)
        self.activate(revision=2)
        with self.assertRaises(ValueError):
            self.activate()

    def test_registry_immutable_revision(self):
        self.revision()
        with self.assertRaises(ValueError):
            self.revision(note="new note")
