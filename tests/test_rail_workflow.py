import json
from pathlib import Path
import sqlite3

from service.domain import workflow
from tests._rail_support import MARKET, SCOPE, VARIANT, JOURNEY, RailSupport


class RailWorkflow(RailSupport):
    def test_workflow_fallback_and_recovery(self):
        self.live()
        self.health(1, failed=10)
        down = self.track("during-fallback")["decision"]
        self.health(2)
        self.health(3)
        up = self.track("after-recovery")["decision"]
        self.assertEqual((down["planned_plan"], down["served_plan"]), (VARIANT, "standard"))
        self.assertEqual(up["served_plan"], VARIANT)
        self.assertEqual(down["layer_bucket"], up["layer_bucket"])

    def test_workflow_route_set_rolls_back(self):
        self.live()
        events = [{"rider_key": "alpha", "event": "first-route", **SCOPE},
                  {"rider_key": "beta", "event": "second-route", **(SCOPE | {"market": "nowhere"})}]
        with self.assertRaises(ValueError):
            self.call("route_set", events=events)
        self.assertEqual(self.call("routing_summary", **SCOPE)["route_count"], 0)

    def test_workflow_trace_retains_original_gate(self):
        self.live()
        original = self.track("event-one")
        self.health(1, failed=18)
        traced = self.call("route_trace", event="event-one")
        self.assertTrue(traced["gate_changed"])
        self.assertEqual(traced["decision"], original["decision"])

    def test_workflow_gate_overview(self):
        self.live()
        self.health(1, failed=7)
        result = self.call("breaker_overview", journey=JOURNEY)
        self.assertEqual(result["gated_plans"], 1)
        self.assertTrue(result["plans"]["standard"]["is_control"])

    def test_workflow_revision_weight_delta(self):
        self.live()
        self.revision(revision=2, slot_end=8000,
                      alternatives=[{"plan": VARIANT, "weight": 8500}, {"plan": "standard", "weight": 1500}])
        delta = self.call("experiment_change", journey=JOURNEY, experiment="one-click", previous=1, candidate=2)
        self.assertEqual(delta["retained_slot_basis_points"], 8000)
        self.assertEqual(sum(delta["weight_changes"].values()), 0)

    def test_configure_can_run_twice(self):
        workflow.configure(self.db)
        self.assertEqual(self.call("read_journey", journey=JOURNEY)["markets"], ["east-district", MARKET])

    def test_demo_sequence(self):
        db = sqlite3.connect(":memory:")
        db.row_factory = sqlite3.Row
        with db:
            workflow.configure(db)
            steps = json.loads((Path(__file__).parents[1] / "fixtures/demo.json").read_text())
            for step in steps:
                reply = workflow.ACTIONS[step["action"]](db, step["data"])
                self.assertEqual({key: reply.get(key) for key in step["expect"]}, step["expect"], step["action"])
        db.close()
