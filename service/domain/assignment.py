"""Stable, exclusive allocations that can be explained from a version snapshot."""
import hmac

from . import health, registry


def configure(db):
    db.execute("""
        CREATE TABLE IF NOT EXISTS rail_assignment_seed(
            journey TEXT PRIMARY KEY REFERENCES rail_journeys(journey), salt TEXT NOT NULL
        )
    """)
    db.execute("""
        CREATE TABLE IF NOT EXISTS rail_allocations(
            journey TEXT NOT NULL REFERENCES rail_journeys(journey),
            rider_hash TEXT NOT NULL, market TEXT NOT NULL, layer TEXT NOT NULL,
            bucket INTEGER NOT NULL, bucket_algo TEXT NOT NULL,
            PRIMARY KEY(journey,rider_hash,market,layer)
        )
    """)


def set_seed(db, data):
    name = registry.key(data.get("journey"), "journey")
    registry.journey(db, name)
    salt = registry.text(data.get("allocation_seed"), "allocation_seed", 160)
    if len(salt) < 12:
        raise ValueError("Provide a seed with at least twelve characters")
    previous = db.execute("SELECT salt FROM rail_assignment_seed WHERE journey=?", (name,)).fetchone()
    if previous and previous["salt"] != salt:
        raise ValueError("Assignment seed is immutable for a live journey")
    db.execute("INSERT OR IGNORE INTO rail_assignment_seed VALUES(?,?)", (name, salt))
    return {"journey": name, "configured": True, **bucket_method()}


def fingerprint(db, journey_id, rider):
    salt_row = db.execute("SELECT salt FROM rail_assignment_seed WHERE journey=?", (journey_id,)).fetchone()
    if salt_row is None:
        raise ValueError("Configure an assignment seed before routing")
    seed = salt_row["salt"].encode("utf-8")
    token = hmac.digest(seed, registry.encode(["journey-rider", journey_id, rider]).encode(), "sha256").hex()
    return seed, token


def bucket_method():
    return {"algorithm": "hmac-sha256-64-v1", "basis_points": registry.CELLS}


def number(seed, *scope):
    value = hmac.digest(seed, registry.encode(scope).encode("utf-8"), "sha256")
    fraction = int.from_bytes(value[:8], byteorder="big")
    return (fraction * registry.CELLS) >> 64


def slot(db, journey_id, rider_hash, market, layer, seed):
    calculated = number(seed, "layer-slot-v1", journey_id, rider_hash, market, layer)
    db.execute("""
        INSERT OR IGNORE INTO rail_allocations VALUES (?,?,?,?,?,?)
    """, (journey_id, rider_hash, market, layer, calculated, "hmac-sha256-64-v1"))
    return db.execute("""
        SELECT bucket FROM rail_allocations WHERE journey=? AND rider_hash=? AND market=? AND layer=?
    """, (journey_id, rider_hash, market, layer)).fetchone()["bucket"]


def arm_choice(alternatives, bucket):
    limit = 0
    for alternative in alternatives:
        limit += alternative["weight"]
        if bucket < limit:
            return alternative["plan"]
    raise ValueError("Invalid alternative weights")


def decide(db, data):
    journey_id = registry.key(data.get("journey"), "journey")
    base = registry.journey(db, journey_id)
    market = registry.key(data.get("market"), "market")
    rider = registry.text(data.get("rider_key"), "rider_key")
    layer = registry.key(data.get("layer"), "layer")
    if market not in base["markets"]:
        raise ValueError("Unsupported commuter market")
    seed, rider_hash = fingerprint(db, journey_id, rider)
    layer_slot = slot(db, journey_id, rider_hash, market, layer, seed)
    available = registry.active(db, journey_id)
    matching = [
        item for item in available
        if item["layer"] == layer and market in item["markets"]
        and item["slot_start"] <= layer_slot < item["slot_end"]
    ]
    if len(matching) > 1:
        raise ValueError("Active allocation invariant violated")
    chosen = matching[0] if matching else None
    default = base["default_plan"]
    planned = default
    arm_bucket = None
    if chosen:
        arm_bucket = number(seed, "arm-v1", journey_id, rider_hash, market, chosen["experiment"])
        planned = arm_choice(chosen["alternatives"], arm_bucket)
    gate = health.lookup(db, journey_id, planned)
    recovery = None
    if planned != default and gate["state"] in ("open", "paused"):
        from . import trial
        recovery = trial.current_recovery(db, journey_id, planned, market)
    if planned != default and gate["state"] in ("open", "paused") and recovery is None:
        served, disposition = default, "breaker_fallback"
    elif chosen is None:
        served, disposition = default, "holdout"
    elif planned == default:
        served, disposition = default, "experiment_control"
    else:
        served, disposition = planned, "experiment_variant"
    decision = {
        "journey": journey_id, "market": market, "layer": layer, "rider_hash": rider_hash,
        "layer_bucket": layer_slot, "arm_bucket": arm_bucket,
        "experiment": chosen["experiment"] if chosen else None,
        "revision": chosen["revision"] if chosen else None,
        "configured_control": default, "planned_plan": planned, "served_plan": served,
        "disposition": disposition, "health": gate,
        "allocation_window": [chosen["slot_start"], chosen["slot_end"]] if chosen else None,
        "weights": chosen["alternatives"] if chosen else [],
        "trial_recovery": recovery,
    }
    # Post-break randomized trial protocol: may replace the breaker fallback
    # with a capped trial run, a randomized control or quota overflow.
    from . import trial
    return trial.apply_routing(db, data, decision, seed)


def distribution(db, data):
    journey_id = registry.key(data.get("journey"), "journey")
    base = registry.journey(db, journey_id)
    market = registry.key(data.get("market"), "market")
    layer = registry.key(data.get("layer"), "layer")
    if market not in base["markets"]:
        raise ValueError("Unsupported commuter market")
    allocation_ranges = [
        item for item in registry.active(db, journey_id)
        if item["layer"] == layer and market in item["markets"]
    ]
    allocated = sum(item["slot_end"] - item["slot_start"] for item in allocation_ranges)
    samples = db.execute("""
        SELECT COUNT(*) FROM rail_allocations WHERE journey=? AND market=? AND layer=?
    """, (journey_id, market, layer)).fetchone()[0]
    return {
        "journey": journey_id, "market": market, "layer": layer, "allocated_basis_points": allocated,
        "holdout_basis_points": registry.CELLS - allocated, "distinct_riders_seen": samples,
        "slots": [{"experiment": row["experiment"], "revision": row["revision"],
                   "range": [row["slot_start"], row["slot_end"]]} for row in allocation_ranges],
    }

