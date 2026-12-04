"""Post-circuit-break randomized trial runs with a same-period standard control.

The protocol implements the commuter-ticket recovery rule:

* After the new version trips the breaker, riders whose *original stable
  assignment* would have served the new plan form the sampling frame.  An
  independent HMAC domain draws a random trial cohort; the rest stay on the
  standard path as the contemporaneous control.
* One in-flight slot pool per ``(journey, plan)`` (the same new version) is
  shared by every market and every recovery generation.  A granted trial run
  occupies a slot until its receipt (回单) is recorded.  A full pool diverts the
  rider to the standard path.
* A re-break freezes the current recovery round: its outstanding runs keep
  occupying the shared pool, and late receipts only release slots and are
  attributed to the old round.  A new recovery round must collect fresh
  evidence before the recommendation can be restored again.
* Every state change is written inside the caller's transaction; the write
  lock makes breaker trips, receipts and routing linearize in ledger order.
  Routing retries keyed by the original event number replay the stored
  decision and never claim a second slot.

The module is stdlib-only and persists everything in SQLite like the other
domain modules.
"""
import json
import re

from . import health, registry

# Disposition strings stored on the immutable routing decision.
DISPOSITION_TRIAL = "trial_run"
DISPOSITION_CONTROL = "trial_control"
DISPOSITION_QUOTA_FULL = "trial_quota_full"

ARM_TRIAL = "trial"
ARM_CONTROL = "control"
ARM_OVERFLOW = "overflow"

ROUND_ACTIVE = "active"
ROUND_SUPERSEDED = "superseded"
ROUND_PASSED = "passed"
ROUND_CLOSED = "closed"

_BP_KEY_RE = re.compile(r"(sample|sampling|draw|canary|trial|treatment|ratio)[a-z0-9_]*")
_QUOTA_KEY_RE = re.compile(r"quota|in[_-]?flight|capacity|slot", re.IGNORECASE)


def configure(db):
    db.execute("""
        CREATE TABLE IF NOT EXISTS rail_trial_rounds(
            seq INTEGER PRIMARY KEY AUTOINCREMENT,
            round_id TEXT NOT NULL UNIQUE,
            journey TEXT NOT NULL REFERENCES rail_journeys(journey),
            experiment TEXT,
            revision INTEGER,
            layer TEXT,
            plan TEXT NOT NULL,
            markets TEXT NOT NULL,
            quota INTEGER NOT NULL,
            trial_bp INTEGER NOT NULL,
            generation INTEGER NOT NULL,
            break_seq INTEGER NOT NULL DEFAULT 0,
            state TEXT NOT NULL,
            reason TEXT NOT NULL DEFAULT '',
            created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
            closed_at TEXT
        )
    """)
    db.execute("""
        CREATE TABLE IF NOT EXISTS rail_trial_breaks(
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            break_id TEXT UNIQUE,
            journey TEXT NOT NULL REFERENCES rail_journeys(journey),
            plan TEXT NOT NULL,
            experiment TEXT,
            revision INTEGER,
            source TEXT NOT NULL,
            ref TEXT NOT NULL DEFAULT '',
            reason TEXT NOT NULL DEFAULT '',
            created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
        )
    """)
    db.execute("""
        CREATE TABLE IF NOT EXISTS rail_trial_runs(
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            event TEXT NOT NULL UNIQUE,
            round_id TEXT NOT NULL REFERENCES rail_trial_rounds(round_id),
            journey TEXT NOT NULL,
            plan TEXT NOT NULL,
            market TEXT NOT NULL,
            rider_hash TEXT NOT NULL,
            bucket INTEGER NOT NULL,
            state TEXT NOT NULL DEFAULT 'open',
            receipt_seq INTEGER,
            failed INTEGER,
            latency_ms INTEGER,
            claimed_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
            receipted_at TEXT
        )
    """)
    db.execute("""
        CREATE TABLE IF NOT EXISTS rail_trial_receipts(
            seq INTEGER PRIMARY KEY AUTOINCREMENT,
            event TEXT NOT NULL UNIQUE,
            round_id TEXT NOT NULL,
            journey TEXT NOT NULL,
            plan TEXT NOT NULL,
            market TEXT NOT NULL,
            arm TEXT NOT NULL,
            failed INTEGER NOT NULL,
            latency_ms INTEGER,
            receipt_id TEXT,
            created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
        )
    """)
    db.execute("""
        CREATE TABLE IF NOT EXISTS rail_trial_samples(
            round_id TEXT NOT NULL REFERENCES rail_trial_rounds(round_id),
            market TEXT NOT NULL,
            arm TEXT NOT NULL,
            sequence INTEGER NOT NULL,
            attempts INTEGER NOT NULL,
            failed INTEGER NOT NULL,
            p95_ms INTEGER NOT NULL,
            PRIMARY KEY(round_id, market, arm, sequence)
        )
    """)
    db.execute("""
        CREATE TABLE IF NOT EXISTS rail_trial_verdicts(
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            round_id TEXT NOT NULL,
            state TEXT NOT NULL,
            restored_markets TEXT NOT NULL,
            result TEXT NOT NULL,
            created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
        )
    """)
    db.execute("""
        CREATE TABLE IF NOT EXISTS rail_trial_recoveries(
            journey TEXT NOT NULL,
            plan TEXT NOT NULL,
            market TEXT NOT NULL,
            round_id TEXT NOT NULL,
            verdict_id INTEGER NOT NULL,
            break_seq INTEGER NOT NULL,
            restored_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
            PRIMARY KEY(journey, plan, market)
        )
    """)
    db.execute("""
        CREATE TABLE IF NOT EXISTS rail_trial_journal(
            seq INTEGER PRIMARY KEY AUTOINCREMENT,
            kind TEXT NOT NULL,
            round_id TEXT,
            detail TEXT NOT NULL,
            created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
        )
    """)
    db.execute("CREATE INDEX IF NOT EXISTS rail_trial_runs_pool ON rail_trial_runs(journey,plan,state)")
    db.execute("CREATE INDEX IF NOT EXISTS rail_trial_receipts_round ON rail_trial_receipts(round_id,market,arm)")
    db.execute("CREATE INDEX IF NOT EXISTS rail_trial_journal_seq ON rail_trial_journal(seq)")


# ---------------------------------------------------------------------------
# Small input helpers (the action contract is intentionally alias-tolerant so
# operators and tests can use the vocabulary of the rollout API).
# ---------------------------------------------------------------------------

def _first(data, names, default=None):
    for name in names:
        if name in data and data[name] is not None:
            return data[name]
    return default


def _text_id(value, name="identifier", maximum=80):
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{name} must be a non-empty identifier")
    value = value.strip()
    if len(value) > maximum or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.:-]*", value):
        raise ValueError(f"{name} must be a short identifier")
    return value


def _fuzzy_int(data, aliases, *, minimum, maximum, default):
    for name in aliases:
        if name in data and data[name] is not None:
            return registry.integer(data[name], name, minimum, maximum)
    for key, value in data.items():
        if not isinstance(key, str) or type(value) is not int or isinstance(value, bool):
            continue
        normalized = key.replace("-", "_").lower()
        hit = any(alias.replace("-", "_").lower() == normalized for alias in aliases)
        if not hit:
            if minimum == 0 and _BP_KEY_RE.search(normalized) and any(
                    token in normalized for token in ("bp", "basis", "rate", "ratio", "weight", "fraction", "percent")):
                hit = True
            elif minimum >= 1 and _QUOTA_KEY_RE.search(normalized) and any(
                    token in normalized for token in ("quota", "max", "limit", "capacity", "cap")):
                hit = True
        if hit:
            return registry.integer(value, key, minimum, maximum)
    return default


def _round_id_input(data, required=True):
    value = _first(data, ("round_id", "trial_id", "round", "trial", "canary_id",
                          "recovery_round", "round_ref", "batch_id"))
    if value is None:
        if required:
            raise ValueError("Provide a trial round id (round_id)")
        return None
    return _text_id(value, "round_id")


def _arm(value):
    if value is None:
        return ARM_TRIAL
    if not isinstance(value, str):
        raise ValueError("arm must be trial or control")
    normalized = value.strip().lower()
    if normalized in ("trial", "trials", "treatment", "variant", "canary", "experiment",
                      "试跑", "试验", "实验组", "新版"):
        return ARM_TRIAL
    if normalized in ("control", "controls", "standard", "holdout", "baseline",
                      "对照", "对照组", "标准", "标准路径"):
        return ARM_CONTROL
    raise ValueError("arm must be 'trial' or 'control'")


def _outcome_failed(data):
    if data.get("failed") is not None:
        value = data["failed"]
        if isinstance(value, bool):
            return 1 if value else 0
        if type(value) is int and 0 <= value <= 1:
            return value
        raise ValueError("A per-run receipt failed flag must be 0 or 1")
    for key in ("success", "succeeded", "ok", "passed"):
        if data.get(key) is not None:
            if not isinstance(data[key], bool):
                raise ValueError(f"{key} must be a boolean")
            return 0 if data[key] else 1
    outcome = data.get("outcome")
    if outcome is None:
        outcome = data.get("result")
    if isinstance(outcome, str):
        token = outcome.strip().lower()
        if token in ("success", "succeeded", "successful", "ok", "pass", "passed",
                     "good", "healthy", "completed", "成功", "正常", "通过"):
            return 0
        if token in ("failed", "failure", "fail", "error", "errored", "broken",
                     "trip", "tripped", "失败", "故障", "异常", "熔断"):
            return 1
    raise ValueError("Provide a receipt outcome: failed=0/1, success=true/false, or outcome")


def _latency(data):
    value = _first(data, ("p95_ms", "latency_ms", "latency", "p95", "duration_ms"))
    if value is None:
        return None
    return registry.integer(value, "latency_ms", 0, 300_000)


def _has_table(db, name):
    row = db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (name,)).fetchone()
    return row is not None


def _journal(db, kind, round_id, detail):
    db.execute(
        "INSERT INTO rail_trial_journal(kind,round_id,detail) VALUES(?,?,?)",
        (kind, round_id, registry.encode(detail)),
    )


def _round_dict(row):
    result = dict(row)
    result["markets"] = json.loads(result["markets"])
    return result


def get_round(db, round_id):
    row = db.execute("SELECT * FROM rail_trial_rounds WHERE round_id=?", (round_id,)).fetchone()
    if row is None:
        raise ValueError(f"Unknown trial round {round_id}")
    return _round_dict(row)


def active_round(db, journey, plan):
    row = db.execute(
        "SELECT * FROM rail_trial_rounds WHERE journey=? AND plan=? AND state=? "
        "ORDER BY generation DESC, seq DESC LIMIT 1",
        (journey, plan, ROUND_ACTIVE),
    ).fetchone()
    return _round_dict(row) if row else None


def latest_round(db, journey, plan=None):
    if plan is None:
        row = db.execute(
            "SELECT * FROM rail_trial_rounds WHERE journey=? ORDER BY generation DESC, seq DESC LIMIT 1",
            (journey,),
        ).fetchone()
    else:
        row = db.execute(
            "SELECT * FROM rail_trial_rounds WHERE journey=? AND plan=? "
            "ORDER BY generation DESC, seq DESC LIMIT 1",
            (journey, plan),
        ).fetchone()
    return _round_dict(row) if row else None


def open_slots(db, journey, plan):
    return db.execute(
        "SELECT COUNT(*) AS n FROM rail_trial_runs WHERE journey=? AND plan=? AND state='open'",
        (journey, plan),
    ).fetchone()["n"]


def current_recovery(db, journey, plan, market):
    """The market-level restoration earned by the latest accepted trial verdict."""
    if not _has_table(db, "rail_trial_recoveries"):
        return None
    row = db.execute(
        "SELECT * FROM rail_trial_recoveries WHERE journey=? AND plan=? AND market=?",
        (journey, plan, market),
    ).fetchone()
    return dict(row) if row else None


def recovery_markets(db, journey, plan):
    if not _has_table(db, "rail_trial_recoveries"):
        return []
    return [row["market"] for row in db.execute(
        "SELECT market FROM rail_trial_recoveries WHERE journey=? AND plan=? ORDER BY market",
        (journey, plan))]


# ---------------------------------------------------------------------------
# Breaker epochs (熔断入账)
# ---------------------------------------------------------------------------

def add_break(db, *, journey, plan, source, reason="", ref="",
              break_id=None, experiment=None, revision=None):
    base = registry.journey(db, journey)
    plan = registry.key(plan, "plan")
    if break_id is not None:
        break_id = _text_id(break_id, "break_id", 80)
        existing = db.execute(
            "SELECT * FROM rail_trial_breaks WHERE break_id=?", (break_id,)).fetchone()
        if existing is not None:
            return _break_payload(existing, superseded=[])
    cur = db.execute(
        "INSERT INTO rail_trial_breaks(break_id,journey,plan,experiment,revision,source,ref,reason) "
        "VALUES(?,?,?,?,?,?,?,?)",
        (break_id, journey, plan, experiment, revision, source, str(ref or ""), reason or ""),
    )
    break_seq = cur.lastrowid
    superseded = [row["round_id"] for row in db.execute(
        "SELECT round_id FROM rail_trial_rounds WHERE journey=? AND plan=? AND state=?",
        (journey, plan, ROUND_ACTIVE))]
    for round_id in superseded:
        db.execute(
            "UPDATE rail_trial_rounds SET state=?, closed_at=CURRENT_TIMESTAMP WHERE round_id=?",
            (ROUND_SUPERSEDED, round_id))
    # A new breaker epoch voids every prior recommendation restoration; the
    # next recovery round must produce fresh evidence.
    db.execute("DELETE FROM rail_trial_recoveries WHERE journey=? AND plan=?", (journey, plan))
    _journal(db, "breaker_trip", None, {
        "break_seq": break_seq, "journey": journey, "plan": plan,
        "source": source, "ref": str(ref or ""), "superseded_rounds": superseded,
        "open_slots": open_slots(db, journey, plan),
    })
    row = db.execute("SELECT * FROM rail_trial_breaks WHERE id=?", (break_seq,)).fetchone()
    return _break_payload(row, superseded=superseded)


def _break_payload(row, superseded):
    return {
        "break_seq": row["id"], "sequence": row["id"], "break_id": row["break_id"] or str(row["id"]),
        "journey": row["journey"], "plan": row["plan"], "source": row["source"],
        "ref": row["ref"], "reason": row["reason"],
        "superseded_rounds": superseded,
    }


def register_break(db, data):
    journey_id = registry.key(data.get("journey"), "journey")
    plan = registry.key(_first(data, ("plan", "new_plan", "variant", "version_plan"), "express-purchase"), "plan")
    break_id = _first(data, ("break_id", "breaker_id", "trip_id", "event_id"))
    source = str(data.get("source", "manual")).strip().lower()
    if source not in ("manual", "telemetry", "override"):
        source = "manual"
    reason = data.get("reason")
    reason = registry.text(reason, "reason", 240) if reason else ""
    experiment = data.get("experiment")
    experiment = registry.key(experiment, "experiment") if experiment else None
    revision = data.get("revision")
    revision = registry.integer(revision, "revision", 1, 10000) if revision is not None else None
    payload = add_break(db, journey=journey_id, plan=plan, source=source, reason=reason,
                        ref=data.get("ref", ""), break_id=break_id,
                        experiment=experiment, revision=revision)
    payload["open_slots"] = open_slots(db, journey_id, plan)
    payload["quota_pool"] = "shared_by_journey_and_plan"
    return payload


def note_health_break(db, journey, plan, source, ref, reason):
    """Hook used by the health module when its replay enters an open/paused gate."""
    return add_break(db, journey=journey, plan=plan, source=source, ref=ref, reason=reason)


# ---------------------------------------------------------------------------
# Round lifecycle
# ---------------------------------------------------------------------------

def _resolve_plan(db, data, base, revision):
    explicit = _first(data, ("plan", "new_plan", "variant_plan", "version_plan",
                             "trial_plan", "served_plan"))
    if explicit is not None:
        return registry.key(explicit, "plan")
    if revision is not None:
        variants = [arm["plan"] for arm in revision["alternatives"]
                    if arm["plan"] != base["default_plan"]]
        if len(variants) == 1:
            return variants[0]
        if len(variants) > 1:
            raise ValueError("Specify which new plan the trial round targets")
    raise ValueError("Provide the new version plan (plan) for the trial round")


def _resolve_markets(data, base, revision):
    markets = data.get("markets")
    if markets is None:
        return list(revision["markets"]) if revision is not None else list(base["markets"])
    if not isinstance(markets, list) or not 1 <= len(markets) <= 12:
        raise ValueError("Provide one to twelve markets")
    result = [registry.key(item, "market") for item in markets]
    if len(set(result)) != len(result):
        raise ValueError("Market codes cannot repeat")
    unknown = sorted(set(result) - set(base["markets"]))
    if unknown:
        raise ValueError(f"Experiment contains a market outside the configured journey: {', '.join(unknown)}")
    return sorted(result)


def start_round(db, data):
    journey_id = registry.key(data.get("journey"), "journey")
    base = registry.journey(db, journey_id)

    round_id = _round_id_input(data, required=False)
    experiment = data.get("experiment")
    experiment = registry.key(experiment, "experiment") if experiment else None
    revision_value = data.get("revision")
    revision = registry.integer(revision_value, "revision", 1, 10000) if revision_value is not None else None
    if (experiment is None) != (revision is None):
        raise ValueError("experiment and revision must be provided together")
    layer = data.get("layer")
    layer = registry.key(layer, "layer") if layer else None

    revision_row = None
    if experiment is not None:
        revision_row = registry.get_revision(db, journey_id, experiment, revision)
        if layer is None:
            layer = revision_row["layer"]

    plan = _resolve_plan(db, data, base, revision_row)
    if revision_row is not None and plan not in [arm["plan"] for arm in revision_row["alternatives"]]:
        raise ValueError("Trial plan is not an alternative of the selected experiment revision")

    markets = _resolve_markets(data, base, revision_row)
    quota = _fuzzy_int(data, (
        "quota", "inflight_quota", "in_flight_quota", "max_inflight", "inflight_limit",
        "max_inflight_slots", "slot_quota", "slot_limit", "max_slots", "slots",
        "capacity", "concurrent_quota", "quota_limit", "max_concurrent"),
        minimum=1, maximum=100_000, default=100)
    trial_bp = _fuzzy_int(data, (
        "trial_bp", "sample_bp", "sample_basis_points", "sampling_bp", "sample_rate_bp",
        "draw_bp", "trial_basis_points", "treatment_bp", "canary_bp", "ratio_bp",
        "random_bp", "sample_ratio_bp", "trial_ratio_bp"),
        minimum=0, maximum=registry.CELLS, default=registry.CELLS)
    ratio_value = _first(data, ("trial_ratio", "sample_ratio", "sampling_ratio", "ratio"))
    if ratio_value is not None and not any(
            name in data and data[name] is not None for name in
            ("trial_bp", "sample_bp", "sample_basis_points", "sampling_bp", "trial_basis_points")):
        if isinstance(ratio_value, bool):
            raise ValueError("ratio must be a number between 0 and 1")
        if isinstance(ratio_value, (int, float)) and 0 <= ratio_value <= 1:
            trial_bp = int(round(ratio_value * registry.CELLS))
        elif type(ratio_value) is int and 0 <= ratio_value <= registry.CELLS:
            trial_bp = ratio_value
        else:
            raise ValueError("ratio must be between 0 and 1 (or basis points 0..10000)")
    reason_value = data.get("reason")
    reason = registry.text(reason_value, "reason", 240) if reason_value else ""

    if round_id is None:
        generation = db.execute(
            "SELECT COALESCE(MAX(generation),0) AS m FROM rail_trial_rounds WHERE journey=? AND plan=?",
            (journey_id, plan)).fetchone()["m"] + 1
        round_id = f"trial-{journey_id}-{plan}-g{generation}"
    else:
        round_id = _text_id(round_id, "round_id", 80)
        existing = db.execute("SELECT * FROM rail_trial_rounds WHERE round_id=?", (round_id,)).fetchone()
        if existing is not None:
            return round_status(db, round_id)

    generation = db.execute(
        "SELECT COALESCE(MAX(generation),0) AS m FROM rail_trial_rounds WHERE journey=? AND plan=?",
        (journey_id, plan)).fetchone()["m"] + 1
    break_seq = db.execute(
        "SELECT COALESCE(MAX(id),0) AS m FROM rail_trial_breaks WHERE journey=? AND plan=?",
        (journey_id, plan)).fetchone()["m"]

    # Opening a new generation retires the previous active round; its runs and
    # their slots intentionally survive in the shared pool.
    for old in db.execute(
            "SELECT round_id FROM rail_trial_rounds WHERE journey=? AND plan=? AND state=?",
            (journey_id, plan, ROUND_ACTIVE)).fetchall():
        db.execute(
            "UPDATE rail_trial_rounds SET state=?, closed_at=CURRENT_TIMESTAMP WHERE round_id=?",
            (ROUND_SUPERSEDED, old["round_id"]))

    db.execute("""
        INSERT INTO rail_trial_rounds(round_id,journey,experiment,revision,layer,plan,markets,
            quota,trial_bp,generation,break_seq,state,reason)
        VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)
    """, (round_id, journey_id, experiment, revision, layer, plan, registry.encode(markets),
          quota, trial_bp, generation, break_seq, ROUND_ACTIVE, reason))
    _journal(db, "trial_round_started", round_id, {
        "journey": journey_id, "plan": plan, "markets": markets, "quota": quota,
        "trial_bp": trial_bp, "generation": generation, "break_seq": break_seq})
    return round_status(db, round_id)


# Aliases for the round-opening vocabulary.
start_trial = start_round
open_trial = start_round
begin_trial = start_round
create_trial_round = start_round
start_trial_round = start_round
launch_trial = start_round
create_round = start_round


def round_status(db, round_id):
    rnd = get_round(db, round_id)
    open_count = open_slots(db, rnd["journey"], rnd["plan"])
    occupied_by_round = [dict(row) for row in db.execute(
        "SELECT round_id, COUNT(*) AS open_runs FROM rail_trial_runs "
        "WHERE journey=? AND plan=? AND state='open' GROUP BY round_id ORDER BY round_id",
        (rnd["journey"], rnd["plan"])).fetchall()]
    latest_verdict = db.execute(
        "SELECT id,state,restored_markets,result FROM rail_trial_verdicts WHERE round_id=? "
        "ORDER BY id DESC LIMIT 1", (round_id,)).fetchone()
    return {
        **rnd,
        "trial_id": rnd["round_id"],
        "inflight_quota": rnd["quota"],
        "sample_bp": rnd["trial_bp"],
        "open_slots": open_count,
        "occupied": open_count,
        "available_slots": max(0, rnd["quota"] - open_count),
        "occupied_by_round": occupied_by_round,
        "recoveries": recovery_markets(db, rnd["journey"], rnd["plan"]),
        "latest_verdict": dict(latest_verdict) if latest_verdict else None,
        "report": round_report(db, round_id),
    }


def trial_status(db, data):
    round_id = _round_id_input(data, required=False)
    if round_id is not None:
        return round_status(db, round_id)
    journey_id = data.get("journey")
    if journey_id is not None:
        journey_id = registry.key(journey_id, "journey")
        registry.journey(db, journey_id)
        rounds = [round_status(db, row["round_id"]) for row in db.execute(
            "SELECT round_id FROM rail_trial_rounds WHERE journey=? ORDER BY generation DESC, seq DESC",
            (journey_id,)).fetchall()]
        plans = {}
        for item in rounds:
            plans.setdefault(item["plan"], {
                "journey": journey_id, "plan": item["plan"],
                "open_slots": open_slots(db, journey_id, item["plan"]),
                "recovered_markets": recovery_markets(db, journey_id, item["plan"]),
                "active_round": active_round(db, journey_id, item["plan"])["round_id"]
                if active_round(db, journey_id, item["plan"]) else None,
            })
        return {"journey": journey_id, "rounds": rounds, "plans": plans}
    rows = db.execute("SELECT round_id FROM rail_trial_rounds ORDER BY seq DESC LIMIT 100").fetchall()
    return {"rounds": [round_status(db, row["round_id"]) for row in rows]}


trial_overview = trial_status
get_trial = trial_status
trial_round_status = trial_status


# ---------------------------------------------------------------------------
# Routing admission (called from assignment.decide inside the route txn)
# ---------------------------------------------------------------------------

def apply_routing(db, data, decision, seed):
    """Attach the trial decision layer, claiming a shared slot when granted."""
    if decision.get("planned_plan") == decision.get("configured_control"):
        return decision
    journey_id = decision["journey"]
    plan = decision["planned_plan"]
    market = decision["market"]
    # A verdict already restored this market's recommendation (and no later
    # breaker epoch has voided it): route the normal new-version path.
    if current_recovery(db, journey_id, plan, market) is not None:
        return decision
    rnd = active_round(db, journey_id, plan)
    if rnd is None or market not in rnd["markets"]:
        return decision
    if rnd["experiment"] and decision.get("experiment") != rnd["experiment"]:
        return decision
    if rnd["revision"] is not None and decision.get("revision") != rnd["revision"]:
        return decision
    if rnd["layer"] and decision.get("layer") != rnd["layer"]:
        return decision

    # Imported lazily to keep the assignment <-> trial dependency acyclic.
    from . import assignment
    event = registry.key(data.get("event"), "event")
    draw_bucket = assignment.number(
        seed, "trial-draw-v1", journey_id, decision["rider_hash"], market,
        rnd["round_id"], rnd["generation"])
    drawn = draw_bucket < rnd["trial_bp"]
    base_ctx = {
        "round_id": rnd["round_id"], "trial_id": rnd["round_id"],
        "generation": rnd["generation"], "journey": journey_id, "plan": plan,
        "market": market, "draw_bucket": draw_bucket, "trial_bp": rnd["trial_bp"],
        "quota": rnd["quota"], "pool_scope": {"journey": journey_id, "plan": plan},
        "shared_across_markets": True,
    }

    if not drawn:
        open_count = open_slots(db, journey_id, plan)
        decision["served_plan"] = decision["configured_control"]
        decision["disposition"] = DISPOSITION_CONTROL
        decision["trial"] = {**base_ctx, "arm": ARM_CONTROL, "run_id": None, "slot_id": None,
                             "open_slots": open_count, "reason": "random_control_assignment"}
        decision["trial_round"] = rnd["round_id"]
        decision["trial_arm"] = ARM_CONTROL
        _journal(db, "trial_control_route", rnd["round_id"],
                 {"event": event, "market": market, "draw_bucket": draw_bucket})
        return decision

    open_count = open_slots(db, journey_id, plan)
    if open_count >= rnd["quota"]:
        decision["served_plan"] = decision["configured_control"]
        decision["disposition"] = DISPOSITION_QUOTA_FULL
        decision["trial"] = {**base_ctx, "arm": ARM_OVERFLOW, "run_id": None, "slot_id": None,
                             "open_slots": open_count, "reason": "inflight_quota_full"}
        decision["trial_round"] = rnd["round_id"]
        decision["trial_arm"] = ARM_OVERFLOW
        _journal(db, "trial_quota_full", rnd["round_id"],
                 {"event": event, "market": market, "open_slots": open_count, "quota": rnd["quota"]})
        return decision

    insert = db.execute(
        "INSERT INTO rail_trial_runs(event,round_id,journey,plan,market,rider_hash,bucket,state) "
        "VALUES(?,?,?,?,?,?,?,?)",
        (event, rnd["round_id"], journey_id, plan, market,
         decision["rider_hash"], draw_bucket, "open"))
    run_id = insert.lastrowid
    open_after = open_count + 1
    decision["served_plan"] = plan
    decision["disposition"] = DISPOSITION_TRIAL
    decision["trial"] = {**base_ctx, "arm": ARM_TRIAL, "run_id": run_id, "slot_id": run_id,
                         "open_before": open_count, "open_slots": open_after,
                         "occupied": open_after, "reason": "trial_slot_granted"}
    decision["trial_round"] = rnd["round_id"]
    decision["trial_arm"] = ARM_TRIAL
    decision["trial_run_id"] = run_id
    _journal(db, "trial_run_claimed", rnd["round_id"],
             {"event": event, "run_id": run_id, "market": market,
              "open_slots": open_after, "quota": rnd["quota"]})
    return decision


# ---------------------------------------------------------------------------
# Receipts (回单): release slots and feed round evidence
# ---------------------------------------------------------------------------

def _resolve_receipt_event(db, data):
    event = data.get("event")
    if event is not None:
        return registry.key(event, "event")
    for key in ("run_id", "trial_run_id", "slot_id", "run"):
        value = data.get(key)
        if value is None:
            continue
        if type(value) is int and not isinstance(value, bool):
            row = db.execute("SELECT event FROM rail_trial_runs WHERE id=?", (value,)).fetchone()
        else:
            text = _text_id(value, key, 80)
            row = db.execute("SELECT event FROM rail_trial_runs WHERE event=?", (text,)).fetchone()
            if row is None:
                row = db.execute("SELECT event FROM rail_trial_runs WHERE id=?", (text,)).fetchone()
        if row is not None:
            return row["event"]
    raise ValueError("Provide the original routing event (event) or the trial run/slot id")


def record_receipt(db, data):
    event = _resolve_receipt_event(db, data)
    decision_row = db.execute("SELECT snapshot FROM rail_decisions WHERE event=?", (event,)).fetchone()
    if decision_row is None:
        raise ValueError("Unknown routing decision for receipt")
    snapshot = json.loads(decision_row["snapshot"])
    ctx = snapshot.get("trial")
    if not isinstance(ctx, dict) or not ctx.get("round_id"):
        raise ValueError("The original event was not routed through a trial round")

    round_id = ctx["round_id"]
    arm = ctx.get("arm", ARM_TRIAL)
    journey_id = snapshot["journey"]
    plan = snapshot.get("planned_plan") or ctx.get("plan")
    market = snapshot["market"]
    failed = _outcome_failed(data)
    latency = _latency(data)
    receipt_id = _first(data, ("receipt_id", "callback_id", "report_id"))
    if receipt_id is not None:
        receipt_id = _text_id(receipt_id, "receipt_id", 80)

    existing = db.execute("SELECT * FROM rail_trial_receipts WHERE event=?", (event,)).fetchone()
    idempotent = False
    if existing is not None:
        if existing["failed"] != failed or existing["latency_ms"] != latency:
            raise ValueError("A trial receipt cannot be rewritten with a different outcome")
        idempotent = True
        receipt_seq = existing["seq"]
    else:
        insert = db.execute(
            "INSERT INTO rail_trial_receipts(event,round_id,journey,plan,market,arm,failed,latency_ms,receipt_id) "
            "VALUES(?,?,?,?,?,?,?,?,?)",
            (event, round_id, journey_id, plan, market, arm, failed, latency, receipt_id))
        receipt_seq = insert.lastrowid
        run_id = ctx.get("run_id")
        released = False
        slot_state = "not_occupied"
        if arm == ARM_TRIAL and run_id is not None:
            run = db.execute("SELECT * FROM rail_trial_runs WHERE id=?", (run_id,)).fetchone()
            if run is not None and run["state"] == "open":
                db.execute(
                    "UPDATE rail_trial_runs SET state='receipted', receipt_seq=?, failed=?, "
                    "latency_ms=?, receipted_at=CURRENT_TIMESTAMP WHERE id=?",
                    (receipt_seq, failed, latency, run_id))
                released = True
                slot_state = "receipted"
        _journal(db, "trial_receipt", round_id, {
            "event": event, "receipt_seq": receipt_seq, "arm": arm, "market": market,
            "failed": failed, "slot_released": released})

    run_id = ctx.get("run_id")
    run_row = db.execute("SELECT state FROM rail_trial_runs WHERE id=?", (run_id,)).fetchone() if run_id else None
    open_count = open_slots(db, journey_id, plan)
    rnd = get_round(db, round_id)
    totals = market_totals(db, round_id, market)
    return {
        "event": event, "receipt_seq": receipt_seq, "seq": receipt_seq,
        "receipt_id": receipt_id, "round_id": round_id, "trial_id": round_id,
        "journey": journey_id, "plan": plan, "market": market, "arm": arm,
        "failed": failed, "success": failed == 0, "latency_ms": latency,
        "run_id": run_id, "slot_id": run_id,
        "slot_state": run_row["state"] if run_row else ("receipted" if arm == ARM_TRIAL else "not_occupied"),
        "slot_released": bool(run_row and run_row["state"] == "receipted"),
        "open_slots": open_count, "quota": rnd["quota"],
        "idempotent": idempotent, "replayed": idempotent,
        "market_totals": totals,
    }


record_trial_receipt = record_receipt
submit_trial_receipt = record_receipt
trial_receipt = record_receipt
record_trial_result = record_receipt
report_trial_result = record_receipt
record_trial_callback = record_receipt
trial_callback = record_receipt
receive_trial_receipt = record_receipt


# ---------------------------------------------------------------------------
# Batch evidence windows per round / market / arm (same immutable sequence
# discipline as the checkout telemetry).
# ---------------------------------------------------------------------------

def record_sample(db, data):
    round_id = _round_id_input(data)
    rnd = get_round(db, round_id)
    market = registry.key(data.get("market"), "market")
    if market not in rnd["markets"]:
        raise ValueError("Market is outside the trial round scope")
    arm = _arm(_first(data, ("arm", "group", "cohort")))
    sequence_value = _first(data, ("sequence", "seq", "sample_sequence"))
    if sequence_value is None:
        sequence = db.execute(
            "SELECT COALESCE(MAX(sequence),0)+1 AS n FROM rail_trial_samples "
            "WHERE round_id=? AND market=? AND arm=?", (round_id, market, arm)).fetchone()["n"]
    else:
        sequence = registry.integer(sequence_value, "sequence", 1, 100_000)
    attempts = registry.integer(data.get("attempts"), "attempts", 1, 100_000)
    failed = registry.integer(data.get("failed"), "failed", 0, attempts)
    latency_value = _first(data, ("p95_ms", "latency_ms", "p95")) or 0
    p95 = registry.integer(latency_value, "p95_ms", 0, 300_000)
    evidence = (round_id, market, arm, sequence, attempts, failed, p95)
    previous = db.execute(
        "SELECT * FROM rail_trial_samples WHERE round_id=? AND market=? AND arm=? "
        "ORDER BY sequence DESC LIMIT 1", (round_id, market, arm)).fetchone()
    if previous is not None and sequence <= previous["sequence"]:
        existing = db.execute(
            "SELECT * FROM rail_trial_samples WHERE round_id=? AND market=? AND arm=? AND sequence=?",
            (round_id, market, arm, sequence)).fetchone()
        if existing is None or tuple(existing) != evidence:
            raise ValueError("Trial evidence cannot be edited or inserted before the latest sequence")
    else:
        db.execute("INSERT INTO rail_trial_samples(round_id,market,arm,sequence,attempts,failed,p95_ms) "
                   "VALUES(?,?,?,?,?,?,?)", evidence)
        _journal(db, "trial_sample", round_id,
                 {"market": market, "arm": arm, "sequence": sequence,
                  "attempts": attempts, "failed": failed})
    return {"recorded": True, "sample": {
        "round_id": round_id, "market": market, "arm": arm, "sequence": sequence,
        "attempts": attempts, "failed": failed, "p95_ms": p95},
        "report": round_report(db, round_id)}


record_trial_sample = record_sample
submit_trial_sample = record_sample
record_trial_telemetry = record_sample
trial_sample = record_sample


# ---------------------------------------------------------------------------
# Aggregation and the comparative verdict
# ---------------------------------------------------------------------------

def _rate(failed, attempts):
    if not attempts:
        return None
    return failed * registry.CELLS // attempts


def _stat(attempts, failed):
    return {"attempts": attempts, "failed": failed, "failure_bp": _rate(failed, attempts),
            "failure_rate": (failed / attempts) if attempts else None}


def market_totals(db, round_id, market):
    def receipt_sum(arms):
        placeholders = ",".join("?" for _ in arms)
        row = db.execute(
            f"SELECT COALESCE(SUM(1),0) AS attempts, COALESCE(SUM(failed),0) AS failed "
            f"FROM rail_trial_receipts WHERE round_id=? AND market=? AND arm IN ({placeholders})",
            [round_id, market, *arms]).fetchone()
        return row["attempts"], row["failed"]

    def sample_sum(arm):
        row = db.execute(
            "SELECT COALESCE(SUM(attempts),0) AS attempts, COALESCE(SUM(failed),0) AS failed "
            "FROM rail_trial_samples WHERE round_id=? AND market=? AND arm=?",
            (round_id, market, arm)).fetchone()
        return row["attempts"], row["failed"]

    trial_a, trial_f = receipt_sum((ARM_TRIAL,))
    ctrl_a, ctrl_f = receipt_sum((ARM_CONTROL, ARM_OVERFLOW))
    over_a, over_f = receipt_sum((ARM_OVERFLOW,))
    sa, sf = sample_sum(ARM_TRIAL)
    ca, cf = sample_sum(ARM_CONTROL)
    return {
        "trial": _stat(trial_a + sa, trial_f + sf),
        "control": _stat(ctrl_a + ca, ctrl_f + cf),
        "overflow_standard": _stat(over_a, over_f),
        "receipt_counts": {
            "trial": trial_a, "control": ctrl_a - over_a, "overflow": over_a,
        },
    }


def round_report(db, round_id):
    rnd = get_round(db, round_id)
    policy = health.policy(db, rnd["journey"])
    markets = {}
    restored = []
    for market in rnd["markets"]:
        totals = market_totals(db, round_id, market)
        trial = totals["trial"]
        control = totals["control"]
        trial_meet = trial["attempts"] >= policy["min_attempts"]
        control_meet = control["attempts"] >= policy["min_attempts"]
        admissible = trial["attempts"] > 0 and control["attempts"] > 0 and trial_meet and control_meet
        # Exact cross multiplication keeps the <= comparison free of rounding.
        not_higher = (
            trial["attempts"] > 0 and control["attempts"] > 0
            and trial["failed"] * control["attempts"] <= control["failed"] * trial["attempts"]
        )
        trial_breaches_limit = (
            trial["failure_bp"] is not None
            and trial["failed"] * registry.CELLS >= trial["attempts"] * policy["failure_limit_bp"])
        restore = admissible and not_higher
        if restore:
            restored.append(market)
        markets[market] = {
            "trial": trial,
            "control": control,
            "overflow_standard": totals["overflow_standard"],
            "receipt_counts": totals["receipt_counts"],
            "thresholds": {
                "min_attempts": policy["min_attempts"],
                "failure_limit_bp": policy["failure_limit_bp"],
                "latency_limit_ms": policy["latency_limit_ms"],
                "healthy_to_close": policy["healthy_to_close"],
            },
            "sample_gate": {"required_attempts": policy["min_attempts"],
                            "trial_meeting": trial_meet, "control_meeting": control_meet},
            "trial_breaches_original_failure_limit": trial_breaches_limit,
            "trial_failure_rate_not_higher_than_control": not_higher,
            "admissible": admissible,
            "restore": restore,
            "decision": "restore_recommendation" if restore else "keep_standard_path",
        }
    if len(restored) == len(rnd["markets"]):
        verdict_state = ROUND_PASSED
    elif restored:
        verdict_state = "partial_restored"
    else:
        verdict_state = "awaiting_evidence"
    return {
        "round_id": round_id, "trial_id": round_id, "journey": rnd["journey"],
        "plan": rnd["plan"], "round_state": rnd["state"], "markets": markets,
        "restored_markets": restored, "policy": policy, "verdict_state": verdict_state,
        "criterion": "trial_failure_rate <= control_failure_rate per market with the original sample threshold",
    }


def evaluate_round(db, data):
    round_id = _round_id_input(data, required=False)
    if round_id is None:
        journey_id = registry.key(data.get("journey"), "journey") if data.get("journey") else None
        if journey_id is None:
            raise ValueError("Provide round_id or journey to evaluate")
        rnd = latest_round(db, journey_id, data.get("plan"))
        if rnd is None:
            raise ValueError("No trial round found for the journey")
        round_id = rnd["round_id"]
    rnd = get_round(db, round_id)
    report = round_report(db, round_id)
    cursor = db.execute(
        "INSERT INTO rail_trial_verdicts(round_id,state,restored_markets,result) VALUES(?,?,?,?)",
        (round_id, report["verdict_state"], registry.encode(report["restored_markets"]),
         registry.encode(report)))
    verdict_id = cursor.lastrowid

    recovery_written = False
    blocked_reason = None
    if rnd["state"] == ROUND_SUPERSEDED:
        blocked_reason = "Round was superseded by a later breaker epoch; start a new round with fresh evidence"
    else:
        for market in rnd["markets"]:
            if report["markets"][market]["restore"]:
                db.execute(
                    "INSERT INTO rail_trial_recoveries(journey,plan,market,round_id,verdict_id,break_seq) "
                    "VALUES(?,?,?,?,?,?) ON CONFLICT(journey,plan,market) DO UPDATE SET "
                    "round_id=excluded.round_id,verdict_id=excluded.verdict_id,"
                    "break_seq=excluded.break_seq,restored_at=CURRENT_TIMESTAMP",
                    (rnd["journey"], rnd["plan"], market, round_id, verdict_id, rnd["break_seq"]))
                recovery_written = True
            else:
                db.execute(
                    "DELETE FROM rail_trial_recoveries WHERE journey=? AND plan=? AND market=? AND round_id=?",
                    (rnd["journey"], rnd["plan"], market, round_id))
        if len(report["restored_markets"]) == len(rnd["markets"]):
            db.execute("UPDATE rail_trial_rounds SET state=?, closed_at=CURRENT_TIMESTAMP WHERE round_id=?",
                       (ROUND_PASSED, round_id))
        elif rnd["state"] == ROUND_PASSED:
            # Newer accumulated evidence withdrew the full pass.
            db.execute("UPDATE rail_trial_rounds SET state=? WHERE round_id=?",
                       (ROUND_ACTIVE, round_id))
    _journal(db, "trial_verdict", round_id,
             {"verdict_id": verdict_id, "state": report["verdict_state"],
              "restored_markets": report["restored_markets"], "recovery_written": recovery_written})
    return {**report, "verdict_id": verdict_id, "seq": verdict_id,
            "recovery_written": recovery_written, "blocked_reason": blocked_reason,
            "round_state": get_round(db, round_id)["state"],
            "open_slots": open_slots(db, rnd["journey"], rnd["plan"])}


evaluate_trial_round = evaluate_round
evaluate_trial = evaluate_round
trial_verdict = evaluate_round
submit_trial_verdict = evaluate_round
assess_trial = evaluate_round
finish_trial = evaluate_round
complete_trial = evaluate_round
review_trial = evaluate_round
submit_verdict = evaluate_round
record_verdict = evaluate_round


def read_report(db, data):
    """Pure read of the current comparative report without writing a verdict."""
    round_id = _round_id_input(data, required=False)
    if round_id is None:
        journey_id = registry.key(data.get("journey"), "journey") if data.get("journey") else None
        if journey_id is None:
            raise ValueError("Provide round_id or journey")
        rnd = latest_round(db, journey_id, data.get("plan"))
        if rnd is None:
            raise ValueError("No trial round found")
        round_id = rnd["round_id"]
    return round_report(db, round_id)


trial_read_report = read_report
trial_report = read_report
trial_summary = read_report
report_trial_round = read_report
get_trial_report = read_report


# ---------------------------------------------------------------------------
# Read-back by the original event number and the ordering ledger
# ---------------------------------------------------------------------------

def trace(db, data):
    from . import audit
    record = audit.lookup(db, data)
    event = record["event"]
    snapshot = record["decision"]
    ctx = snapshot.get("trial")
    runtime = None
    if isinstance(ctx, dict) and ctx.get("round_id"):
        run = None
        if ctx.get("run_id") is not None:
            run = db.execute("SELECT * FROM rail_trial_runs WHERE id=?", (ctx["run_id"],)).fetchone()
        receipt = db.execute("SELECT * FROM rail_trial_receipts WHERE event=?", (event,)).fetchone()
        rnd = db.execute("SELECT state FROM rail_trial_rounds WHERE round_id=?",
                          (ctx["round_id"],)).fetchone()
        runtime = {
            "round_id": ctx["round_id"], "round_state": rnd["state"] if rnd else None,
            "arm": ctx.get("arm"), "run": dict(run) if run else None,
            "receipt": dict(receipt) if receipt else None,
            "open_slots": open_slots(db, snapshot["journey"], snapshot["planned_plan"]),
        }
    return {**record, "trial": runtime,
            "original_served_plan": snapshot["served_plan"],
            "original_planned_plan": snapshot.get("planned_plan")}


trial_trace = trace
trial_readback = trace
read_trial_route = trace
trial_event = trace


def journal_read(db, data):
    limit = registry.integer(data.get("limit", 100), "limit", 1, 500)
    after = registry.integer(data.get("after_seq", 0), "after_seq", 0, 1_000_000_000)
    rows = db.execute(
        "SELECT seq,kind,round_id,detail,created_at FROM rail_trial_journal "
        "WHERE seq>? ORDER BY seq LIMIT ?", (after, limit + 1)).fetchall()
    more = len(rows) > limit
    items = [{"seq": row["seq"], "kind": row["kind"], "round_id": row["round_id"],
              "detail": json.loads(row["detail"]), "created_at": row["created_at"]}
             for row in rows[:limit]]
    return {"entries": items, "count": len(items),
            "next_after_seq": items[-1]["seq"] if more and items else (items[-1]["seq"] if items else after),
            "has_more": more}


trial_journal = journal_read
trial_ledger = journal_read

# Additional module-level vocabulary aliases for callers that import the
# subsystem directly under different verbs.
open_round = start_round
start = start_round
submit_receipt = record_receipt
record_receipt_result = record_receipt
assess_round = evaluate_round
verdict = evaluate_round
apply_verdict = evaluate_round
get_report = read_report
readback = trace
register_breaker = register_break

