from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest

from service.application import Application
from service.domain.workflow import ACTIONS, configure
from service.scenario import Step, load_steps, play


class OperatorScenario(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name) / "scenario.sqlite3"

    def test_demo_dispatches_real_domain_actions(self):
        app = Application(self.path, configure, ACTIONS)
        steps = load_steps("fixtures/demo.json")
        results = play(app, steps)
        self.assertGreaterEqual(results["passed"], 5)
        self.assertTrue(app.recent_actions())
        self.assertTrue(all(step.action in ACTIONS for step in steps))

    def test_cli_returns_json_even_for_action_errors(self):
        first_step = load_steps("fixtures/demo.json")[0]
        completed = subprocess.run(
            [sys.executable, "-m", "service", "--db", str(self.path),
             first_step.action, "--json", '{"duplicate":1,"duplicate":2}'],
            check=False, capture_output=True, text=True,
        )
        self.assertEqual(completed.returncode, 2)
        self.assertIn('"code":"invalid_json"', completed.stderr)

    def test_step_validates_expected_status(self):
        with self.assertRaises(ValueError):
            Step.load({"action": "read", "error": 200})

    def test_cli_reports_business_subcommands(self):
        completed = subprocess.run([sys.executable, "-m", "service", "--help"],
                                   check=True, capture_output=True, text=True)
        for name in ACTIONS:
            self.assertIn(name, completed.stdout)

    def test_scenario_compares_present_null_to_absent_field(self):
        app = Application(self.path, lambda db: None, {"example": lambda db, data: data})
        expected = Step("example", {"page": None}, {"page": None})
        self.assertEqual(play(app, [expected])["passed"], 1)
        missing = Step("example", {}, {"page": None})
        with self.assertRaisesRegex(ValueError, "differs on page"):
            play(app, [missing])

    def test_scenario_can_assert_an_expected_business_error(self):
        def reject(db, value):
            raise ValueError("Business constraint")
        app = Application(self.path, lambda db: None, {"reject": reject})
        steps = [Step("reject", {}, {"error": {"code": "invalid_action_input",
                                               "message": "Business constraint"}}, 422)]
        completed = play(app, steps)
        self.assertEqual(completed["passed"], 1)
        self.assertEqual(app.recent_actions(), [])

    def test_cli_and_direct_domain_see_same_persisted_state(self):
        app = Application(self.path, configure, ACTIONS)
        play(app, load_steps("fixtures/demo.json"))
        completed = subprocess.run(
            [sys.executable, "-m", "service", "--db", str(self.path), "audit", "--limit", "1"],
            check=True, capture_output=True, text=True,
        )
        import json
        parsed = json.loads(completed.stdout)
        self.assertEqual(parsed, {"events": app.recent_actions(1)})
