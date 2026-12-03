import sqlite3
import unittest

from service.domain import workflow


JOURNEY = "north-pass"
VARIANT = "express-purchase"
MARKET = "north-district"
LAYER = "web-checkout"
SCOPE = {"journey": JOURNEY, "market": MARKET, "layer": LAYER}

class RailSupport(unittest.TestCase):
    def setUp(self):
        self.db = sqlite3.connect(":memory:")
        self.db.row_factory = sqlite3.Row
        self.db.execute("PRAGMA foreign_keys=ON")
        workflow.configure(self.db)
        self.call("create_journey", journey=JOURNEY, default_plan="standard",
                  markets=[MARKET, "east-district"])
        self.call("configure_seed", journey=JOURNEY, allocation_seed="commute-demo-seed-77")

    def tearDown(self):
        self.db.close()

    def call(self, action, **data):
        return workflow.ACTIONS[action](self.db, data)

    def revision(self, **extra):
        data = {
            "journey": JOURNEY, "experiment": "one-click", "revision": 1, "layer": LAYER,
            "slot_start": 0, "slot_end": 10000, "markets": [MARKET],
            "alternatives": [{"plan": VARIANT, "weight": 9999}, {"plan": "standard", "weight": 1}], "note": "pilot",
        }
        return self.call("write_experiment", **(data | extra))

    def activate(self, experiment="one-click", revision=1):
        return self.call("activate_experiment", journey=JOURNEY, experiment=experiment, revision=revision)

    def track(self, event, rider="anonymous-alpha", **extra):
        scoped = SCOPE | extra
        return self.call("route_event", event=event, rider_key=rider, **scoped)

    def health(self, seq, attempts=50, failed=0, p95=200, plan=VARIANT):
        return self.call("record_checkout_sample", journey=JOURNEY, plan=plan, sequence=seq,
                         attempts=attempts, failed=failed, p95_ms=p95)

    def live(self):
        self.revision()
        self.activate()
