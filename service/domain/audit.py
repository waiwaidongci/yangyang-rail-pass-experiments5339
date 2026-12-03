"""Decision snapshots, idempotency, aggregate route counters and bounded exports."""
from collections import Counter
from hashlib import sha256
import json
from .registry import encode, integer, key


def configure(db):
    db.execute("""
        CREATE TABLE IF NOT EXISTS rail_decisions(
            seq INTEGER PRIMARY KEY AUTOINCREMENT, event TEXT NOT NULL UNIQUE,
            journey TEXT NOT NULL, market TEXT NOT NULL, layer TEXT NOT NULL,
            request_fingerprint TEXT NOT NULL, disposition TEXT NOT NULL,
            snapshot TEXT NOT NULL, previous_hash TEXT NOT NULL, event_hash TEXT NOT NULL
        )
    """)
    db.execute("CREATE INDEX IF NOT EXISTS rail_decisions_scope ON rail_decisions(journey,market,layer,seq)")


def request_hash(rider_hash, journey, market, layer):
    return sha256(encode((rider_hash, journey, market, layer)).encode()).hexdigest()


def event_hash(event, request_fingerprint, snapshot, previous):
    return sha256(encode((event, request_fingerprint, snapshot, previous)).encode()).hexdigest()


def details(row):
    return {
        "event": row["event"], "sequence": row["seq"], "event_hash": row["event_hash"],
        "previous_hash": row["previous_hash"], "decision": json.loads(row["snapshot"]),
    }


def prior(db, event, fingerprint):
    row = db.execute("SELECT * FROM rail_decisions WHERE event=?", (event,)).fetchone()
    if row is None:
        return None
    if row["request_fingerprint"] != fingerprint:
        raise ValueError("An event identifier already belongs to a different routing request")
    return details(row)


def write(db, event, decision, fingerprint):
    previous = db.execute("SELECT event_hash FROM rail_decisions ORDER BY seq DESC LIMIT 1").fetchone()
    previous_hash = previous["event_hash"] if previous else "0" * 64
    snapshot = encode(decision)
    digest = event_hash(event, fingerprint, snapshot, previous_hash)
    insert = db.execute("""
        INSERT INTO rail_decisions(event,journey,market,layer,request_fingerprint,disposition,
            snapshot,previous_hash,event_hash) VALUES(?,?,?,?,?,?,?,?,?)
    """, (
        event, decision["journey"], decision["market"], decision["layer"], fingerprint,
        decision["disposition"], snapshot, previous_hash, digest,
    ))
    return {
        "event": event, "sequence": insert.lastrowid, "event_hash": digest,
        "previous_hash": previous_hash, "decision": decision,
    }


def lookup(db, data):
    event = key(data.get("event"), "event")
    row = db.execute("SELECT * FROM rail_decisions WHERE event=?", (event,)).fetchone()
    if row is None:
        raise ValueError("Unknown routing decision")
    return details(row)


def verify(db, data):
    start = integer(data.get("start", 0), "start", 0, 1_000_000_000)
    maximum = integer(data.get("limit", 100), "limit", 1, 1000)
    predecessor = db.execute("""
        SELECT event_hash FROM rail_decisions WHERE seq<=? ORDER BY seq DESC LIMIT 1
    """, (start,)).fetchone()
    previous = predecessor["event_hash"] if predecessor else "0" * 64
    rows = db.execute("SELECT * FROM rail_decisions WHERE seq>? ORDER BY seq LIMIT ?", (start, maximum))
    count, last = 0, start
    for row in rows:
        expected = event_hash(row["event"], row["request_fingerprint"], row["snapshot"], previous)
        if row["previous_hash"] != previous or row["event_hash"] != expected:
            return {"valid": False, "checked": count, "last_sequence": last, "break_sequence": row["seq"]}
        last = row["seq"]
        previous = row["event_hash"]
        count += 1
    return {"valid": True, "checked": count, "last_sequence": last, "break_sequence": None}


def scope(data):
    return (
        key(data.get("journey"), "journey"), key(data.get("market"), "market"),
        key(data.get("layer"), "layer"),
    )


def summarize(db, data):
    journey, market, layer = scope(data)
    reasons, plans, revisions = Counter(), Counter(), Counter()
    for row in db.execute("""
        SELECT disposition,snapshot FROM rail_decisions WHERE journey=? AND market=? AND layer=? ORDER BY seq
    """, (journey, market, layer)):
        snapshot = json.loads(row["snapshot"])
        reasons[row["disposition"]] += 1
        plans[snapshot["served_plan"]] += 1
        if snapshot["experiment"] is not None:
            revisions[f"{snapshot['experiment']}@{snapshot['revision']}"] += 1
    return {
        "journey": journey, "market": market, "layer": layer, "route_count": sum(reasons.values()),
        "dispositions": dict(sorted(reasons.items())), "served_plans": dict(sorted(plans.items())),
        "experiments": dict(sorted(revisions.items())),
    }


def export(db, data):
    journey, market, layer = scope(data)
    size = integer(data.get("limit", 25), "limit", 1, 100)
    start = integer(data.get("after_sequence", 0), "after_sequence", 0, 1_000_000_000)
    result = db.execute("""
        SELECT * FROM rail_decisions WHERE journey=? AND market=? AND layer=? AND seq>?
        ORDER BY seq LIMIT ?
    """, (journey, market, layer, start, size + 1)).fetchall()
    write_more = len(result) > size
    items = [details(row) for row in result[:size]]
    return {
        "journey": journey, "market": market, "layer": layer, "items": items,
        "next_after_sequence": items[-1]["sequence"] if write_more else None,
    }


def compare_phases(db, data):
    journey, market, layer = scope(data)
    pivot = integer(data.get("pivot_sequence"), "pivot_sequence", 1, 1_000_000_000)
    phases = {"before": Counter(), "from": Counter()}
    rows = db.execute("""
        SELECT seq,disposition,COUNT(*) AS actions
        FROM rail_decisions WHERE journey=? AND market=? AND layer=?
        GROUP BY seq < ?,disposition
    """, (journey, market, layer, pivot))
    for row in rows:
        label = "before" if row["seq"] < pivot else "from"
        phases[label][row["disposition"]] = row["actions"]
    result = {}
    for label, counts in phases.items():
        count = sum(counts.values())
        result[label] = {"routes": count, "breaker_fallbacks": counts["breaker_fallback"],
                         "fallback_basis_points": counts["breaker_fallback"] * 10000 // count if count else None}
    return {"journey": journey, "market": market, "layer": layer, "pivot_sequence": pivot, **result}
