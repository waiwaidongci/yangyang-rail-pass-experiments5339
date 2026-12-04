"""Event-led checkout-path breakers with explicit healthy recovery evidence."""
from .registry import integer, journey, key, text


def configure(db):
    db.execute("""
        CREATE TABLE IF NOT EXISTS rail_health_policy(
            journey TEXT PRIMARY KEY REFERENCES rail_journeys(journey),
            min_attempts INTEGER NOT NULL, failure_limit_bp INTEGER NOT NULL,
            latency_limit_ms INTEGER NOT NULL, healthy_to_close INTEGER NOT NULL
        )
    """)
    db.execute("""
        CREATE TABLE IF NOT EXISTS rail_health_evidence(
            journey TEXT NOT NULL REFERENCES rail_journeys(journey), plan TEXT NOT NULL,
            sequence INTEGER NOT NULL, attempts INTEGER NOT NULL, failed INTEGER NOT NULL,
            p95_ms INTEGER NOT NULL, PRIMARY KEY(journey,plan,sequence)
        )
    """)
    db.execute("""
        CREATE TABLE IF NOT EXISTS rail_health_overrides(
            journey TEXT NOT NULL REFERENCES rail_journeys(journey), plan TEXT NOT NULL,
            reason TEXT NOT NULL, PRIMARY KEY(journey,plan)
        )
    """)


def policy(db, journey_id):
    row = db.execute("SELECT * FROM rail_health_policy WHERE journey=?", (journey_id,)).fetchone()
    if row is None:
        return {"min_attempts": 20, "failure_limit_bp": 800, "latency_limit_ms": 1200, "healthy_to_close": 2}
    return {name: row[name] for name in ("min_attempts", "failure_limit_bp", "latency_limit_ms",
                                        "healthy_to_close")}


def save_policy(db, data):
    journey_id = key(data.get("journey"), "journey")
    journey(db, journey_id)
    values = {
        "min_attempts": integer(data.get("min_attempts"), "min_attempts", 5, 500),
        "failure_limit_bp": integer(data.get("failure_limit_bp"), "failure_limit_bp", 1, 9000),
        "latency_limit_ms": integer(data.get("latency_limit_ms"), "latency_limit_ms", 20, 60000),
        "healthy_to_close": integer(data.get("healthy_to_close"), "healthy_to_close", 1, 10),
    }
    previous = db.execute("SELECT 1 FROM rail_health_evidence WHERE journey=? LIMIT 1", (journey_id,)).fetchone()
    if previous and values != policy(db, journey_id):
        raise ValueError("Breaker policy is fixed once historical evidence exists")
    db.execute("""
        INSERT INTO rail_health_policy VALUES(?,?,?,?,?) ON CONFLICT(journey) DO UPDATE SET
        min_attempts=excluded.min_attempts,failure_limit_bp=excluded.failure_limit_bp,
        latency_limit_ms=excluded.latency_limit_ms,healthy_to_close=excluded.healthy_to_close
    """, (journey_id, *values.values()))
    return {"journey": journey_id, "policy": values}


def lookup(db, journey_id, plan):
    configured = policy(db, journey_id)
    previous = db.execute("""
        SELECT sequence,attempts,failed,p95_ms FROM rail_health_evidence
        WHERE journey=? AND plan=? ORDER BY sequence
    """, (journey_id, plan))
    opened, healthy_streak, examined = False, 0, 0
    history_state = "unknown"
    last_seq = None
    failure_bp = None
    for sample in previous:
        last_seq = sample["sequence"]
        if sample["attempts"] < configured["min_attempts"]:
            if opened:
                healthy_streak = 0
            continue
        examined += 1
        failure_bp = sample["failed"] * 10000 // sample["attempts"]
        failed = (sample["failed"] * 10000 >= sample["attempts"] * configured["failure_limit_bp"]
                  or sample["p95_ms"] >= configured["latency_limit_ms"])
        if failed:
            opened, healthy_streak, history_state = True, 0, "open"
        elif opened:
            healthy_streak += 1
            if healthy_streak >= configured["healthy_to_close"]:
                opened, history_state = False, "closed"
        else:
            history_state = "closed"
    override = db.execute("""
        SELECT reason FROM rail_health_overrides WHERE journey=? AND plan=?
    """, (journey_id, plan)).fetchone()
    return {
        "journey": journey_id, "plan": plan, "state": "paused" if override else history_state,
        "telemetry_state": history_state, "override_reason": override["reason"] if override else None,
        "latest_sequence": last_seq, "evaluated_samples": examined,
        "recovery_streak": healthy_streak, "last_known_failure_bp": failure_bp,
    }


def record(db, data):
    journey_id = key(data.get("journey"), "journey")
    journey(db, journey_id)
    plan = key(data.get("plan"), "plan")
    sequence = integer(data.get("sequence"), "sequence", 1, 100000)
    attempts = integer(data.get("attempts"), "attempts", 1, 100000)
    failed = integer(data.get("failed"), "failed", 0, attempts)
    latency = integer(data.get("p95_ms"), "p95_ms", 0, 300000)
    evidence = (journey_id, plan, sequence, attempts, failed, latency)
    previous = db.execute("""
        SELECT * FROM rail_health_evidence WHERE journey=? AND plan=? ORDER BY sequence DESC LIMIT 1
    """, evidence[:2]).fetchone()
    if previous and sequence <= previous["sequence"]:
        existing = db.execute("""
            SELECT * FROM rail_health_evidence WHERE journey=? AND plan=? AND sequence=?
        """, evidence[:3]).fetchone()
        if existing is None or tuple(existing) != evidence:
            raise ValueError("Telemetry cannot be edited or inserted before the latest sample")
    else:
        before = lookup(db, journey_id, plan)
        db.execute("INSERT INTO rail_health_evidence VALUES(?,?,?,?,?,?)", evidence)
        after = lookup(db, journey_id, plan)
        if after["state"] in ("open", "paused") and before["state"] not in ("open", "paused"):
            from . import trial
            trial.note_health_break(
                db, journey_id, plan, source="telemetry", ref=f"sample-{sequence}",
                reason=f"Checkout sample sequence {sequence} tripped the health gate")
    return lookup(db, journey_id, plan)


def change_override(db, data):
    journey_id = key(data.get("journey"), "journey")
    base = journey(db, journey_id)
    plan = key(data.get("plan"), "plan")
    mode = data.get("mode")
    if mode not in ("pause", "clear"):
        raise ValueError("Manual breaker mode must be pause or clear")
    if plan == base["default_plan"]:
        raise ValueError("The control route cannot be paused by an experiment override")
    before = lookup(db, journey_id, plan)
    if mode == "pause":
        reason = text(data.get("reason"), "reason", 200)
        db.execute("""
            INSERT INTO rail_health_overrides VALUES(?,?,?) ON CONFLICT(journey,plan)
            DO UPDATE SET reason=excluded.reason
        """, (journey_id, plan, reason))
        after = lookup(db, journey_id, plan)
        if after["state"] == "paused" and before["state"] != "paused":
            from . import trial
            trial.note_health_break(
                db, journey_id, plan, source="override", ref="manual-override",
                reason=f"Manual breaker pause: {reason}")
    else:
        db.execute("DELETE FROM rail_health_overrides WHERE journey=? AND plan=?", (journey_id, plan))
    return lookup(db, journey_id, plan)
