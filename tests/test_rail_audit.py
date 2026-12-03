from service.domain import audit
from tests._rail_support import SCOPE, RailSupport


class RailAudit(RailSupport):
    def test_audit_event_replay_is_pinned(self):
        first = self.track("event-one")
        self.live()
        self.assertEqual(first, self.track("event-one"))

    def test_audit_reused_event_with_new_rider_fails(self):
        self.track("event-one")
        with self.assertRaises(ValueError):
            self.track("event-one", rider="second-rider")

    def test_audit_chain_mutation_is_detected(self):
        self.track("event-one")
        self.track("event-two")
        self.db.execute("UPDATE rail_decisions SET snapshot='{}' WHERE event='event-two'")
        self.assertEqual(audit.verify(self.db, {})["break_sequence"], 2)

    def test_audit_pagination_has_no_duplicate(self):
        self.track("event-one")
        self.track("event-two")
        first = audit.export(self.db, SCOPE | {"limit": 1})
        second = audit.export(self.db, SCOPE | {"limit": 1, "after_sequence": first["next_after_sequence"]})
        self.assertEqual([first["items"][0]["event"], second["items"][0]["event"]], ["event-one", "event-two"])

    def test_audit_phase_fallback_ratio(self):
        self.live()
        self.track("pre-breaker")
        self.health(1, failed=12)
        self.track("post-breaker")
        split = audit.compare_phases(self.db, SCOPE | {"pivot_sequence": 2})
        self.assertEqual(split["from"]["fallback_basis_points"], 10000)
        self.assertEqual(split["before"]["fallback_basis_points"], 0)
