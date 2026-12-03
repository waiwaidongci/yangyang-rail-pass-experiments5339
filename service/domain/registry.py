"""Versioned commuter purchase journeys and mutually exclusive experiments."""
import json
import re


KEY = re.compile(r"[a-z][a-z0-9_-]{1,39}\Z")
CELLS = 10_000


def key(value, name):
    if not isinstance(value, str) or not KEY.fullmatch(value):
        raise ValueError(f"{name} must be a short lowercase identifier")
    return value


def text(value, name, maximum=100):
    if not isinstance(value, str) or not value.strip() or len(value.strip()) > maximum:
        raise ValueError(f"{name} must have 1 to {maximum} characters")
    return value.strip()


def integer(value, name, minimum, maximum):
    if type(value) is not int or not minimum <= value <= maximum:
        raise ValueError(f"{name} must be an integer between {minimum} and {maximum}")
    return value


def encode(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def configure(db):
    db.execute("""
        CREATE TABLE IF NOT EXISTS rail_journeys(
            journey TEXT PRIMARY KEY, default_plan TEXT NOT NULL, markets TEXT NOT NULL
        )
    """)
    db.execute("""
        CREATE TABLE IF NOT EXISTS rail_experiments(
            journey TEXT NOT NULL REFERENCES rail_journeys(journey),
            experiment TEXT NOT NULL, revision INTEGER NOT NULL, layer TEXT NOT NULL,
            slot_start INTEGER NOT NULL, slot_end INTEGER NOT NULL, markets TEXT NOT NULL,
            alternatives TEXT NOT NULL, note TEXT NOT NULL,
            PRIMARY KEY(journey, experiment, revision)
        )
    """)
    db.execute("""
        CREATE TABLE IF NOT EXISTS rail_active(
            journey TEXT NOT NULL, experiment TEXT NOT NULL, revision INTEGER NOT NULL,
            PRIMARY KEY(journey, experiment),
            FOREIGN KEY(journey,experiment,revision)
                REFERENCES rail_experiments(journey,experiment,revision)
        )
    """)


def journey(db, journey_id):
    row = db.execute("SELECT * FROM rail_journeys WHERE journey=?", (journey_id,)).fetchone()
    if row is None:
        raise ValueError("Unknown commuter journey")
    return {**dict(row), "markets": json.loads(row["markets"])}


def market_list(value):
    if not isinstance(value, list) or not 1 <= len(value) <= 12:
        raise ValueError("Provide one to twelve markets")
    result = [key(item, "market") for item in value]
    if len(set(result)) != len(result):
        raise ValueError("Market codes cannot repeat")
    return sorted(result)


def save_journey(db, data):
    name = key(data.get("journey"), "journey")
    default = key(data.get("default_plan"), "default_plan")
    markets = market_list(data.get("markets"))
    current = db.execute("SELECT * FROM rail_journeys WHERE journey=?", (name,)).fetchone()
    if current and (current["default_plan"] != default or json.loads(current["markets"]) != markets):
        raise ValueError("Journey configuration is immutable; create another journey code")
    db.execute("INSERT OR IGNORE INTO rail_journeys VALUES(?,?,?)", (name, default, encode(markets)))
    return journey(db, name)


def alternative_list(value, default):
    if not isinstance(value, list) or not 2 <= len(value) <= 8:
        raise ValueError("Provide two to eight alternatives")
    plans = set()
    result = []
    for item in value:
        if not isinstance(item, dict):
            raise ValueError("Each alternative requires a plan and weight")
        plan = key(item.get("plan"), "alternative plan")
        if plan in plans:
            raise ValueError("Alternative plans must be unique")
        plans.add(plan)
        result.append({"plan": plan, "weight": integer(item.get("weight"), "weight", 1, CELLS)})
    if default not in plans or sum(item["weight"] for item in result) != CELLS:
        raise ValueError("Alternatives must include control and add up to exactly 10000 basis points")
    return result


def put_revision(db, data):
    journey_id = key(data.get("journey"), "journey")
    base = journey(db, journey_id)
    experiment = key(data.get("experiment"), "experiment")
    revision = integer(data.get("revision"), "revision", 1, 10000)
    layer = key(data.get("layer"), "layer")
    start = integer(data.get("slot_start"), "slot_start", 0, CELLS - 1)
    end = integer(data.get("slot_end"), "slot_end", start + 1, CELLS)
    markets = market_list(data.get("markets"))
    if not set(markets) <= set(base["markets"]):
        raise ValueError("Experiment contains a market outside the configured journey")
    arms = alternative_list(data.get("alternatives"), base["default_plan"])
    note = text(data.get("note"), "note", 240)
    args = (journey_id, experiment, revision, layer, start, end, encode(markets), encode(arms), note)
    existing = db.execute("""
        SELECT * FROM rail_experiments WHERE journey=? AND experiment=? AND revision=?
    """, args[:3]).fetchone()
    if existing and tuple(existing) != args:
        raise ValueError("An existing revision cannot be rewritten")
    db.execute("INSERT OR IGNORE INTO rail_experiments VALUES(?,?,?,?,?,?,?,?,?)", args)
    return get_revision(db, journey_id, experiment, revision)


def unpack(row):
    return {**dict(row), **{name: json.loads(row[name]) for name in ("markets", "alternatives")}}


def get_revision(db, journey_id, experiment, revision):
    row = db.execute("""
        SELECT * FROM rail_experiments WHERE journey=? AND experiment=? AND revision=?
    """, (journey_id, experiment, revision)).fetchone()
    if row is None:
        raise ValueError("Unknown experiment revision")
    return unpack(row)


def active(db, journey_id):
    rows = db.execute("""
        SELECT e.* FROM rail_active a JOIN rail_experiments e USING(journey, experiment, revision)
        WHERE a.journey=? ORDER BY e.layer,e.slot_start,e.experiment
    """, (journey_id,))
    return [unpack(row) for row in rows]


def activate(db, data):
    journey_id = key(data.get("journey"), "journey")
    name = key(data.get("experiment"), "experiment")
    revision = integer(data.get("revision"), "revision", 1, 10000)
    candidate = get_revision(db, journey_id, name, revision)
    current = active(db, journey_id)
    for other in current:
        if other["experiment"] == name:
            if revision < other["revision"]:
                raise ValueError("An active experiment can only advance")
            if other["layer"] != candidate["layer"]:
                raise ValueError("An active experiment cannot move to a different layer")
            continue
        same_audience = (candidate["layer"] == other["layer"]
                         and set(candidate["markets"]).intersection(other["markets"]))
        overlap = max(candidate["slot_start"], other["slot_start"]) < min(candidate["slot_end"], other["slot_end"])
        if same_audience and overlap:
            raise ValueError(f"Overlapping allocation in layer {candidate['layer']}")
    db.execute("""
        INSERT INTO rail_active VALUES(?,?,?) ON CONFLICT(journey,experiment)
        DO UPDATE SET revision=excluded.revision
    """, (journey_id, name, revision))
    return {"journey": journey_id, "experiment": name, "revision": revision, "state": "active"}
