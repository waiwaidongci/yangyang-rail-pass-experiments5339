"""Orchestrate actions that combine configuration, health, routing and evidence."""
from . import assignment, audit, health, registry, trial


def configure(db):
    for module in (registry, assignment, health, audit, trial):
        module.configure(db)


def route_event(db, data):
    event = registry.key(data.get("event"), "event")
    name = registry.key(data.get("journey"), "journey")
    market = registry.key(data.get("market"), "market")
    layer = registry.key(data.get("layer"), "layer")
    rider = registry.text(data.get("rider_key"), "rider_key")
    _, rider_hash = assignment.fingerprint(db, name, rider)
    fingerprint = audit.request_hash(rider_hash, name, market, layer)
    previous = audit.prior(db, event, fingerprint)
    if previous is not None:
        return previous
    decision = assignment.decide(db, data)
    return audit.write(db, event, decision, fingerprint)


def route_set(db, data):
    events = data.get("events")
    if not isinstance(events, list) or not 1 <= len(events) <= 75:
        raise ValueError("Route between one and seventy-five events in a set")
    if any(not isinstance(item, dict) for item in events):
        raise ValueError("Each routing event must be an object")
    event_ids = [registry.key(item.get("event"), "event") for item in events]
    if len(set(event_ids)) != len(event_ids):
        raise ValueError("An event cannot appear twice in the same set")
    db.execute("SAVEPOINT route_set")
    try:
        results = [route_event(db, item) for item in events]
    except Exception:
        db.execute("ROLLBACK TO route_set")
        db.execute("RELEASE route_set")
        raise
    db.execute("RELEASE route_set")
    return {"events": results, "count": len(results)}


def show_journey(db, data):
    name = registry.key(data.get("journey"), "journey")
    base = registry.journey(db, name)
    active = registry.active(db, name)
    return {
        **base, "active_experiments": active,
        "assignment_configured": bool(db.execute(
            "SELECT 1 FROM rail_assignment_seed WHERE journey=?", (name,)).fetchone()),
        "health_policy": health.policy(db, name),
    }


def route_summary(db, data):
    distribution = assignment.distribution(db, data)
    summary = audit.summarize(db, data)
    return {**summary, "allocation": distribution}


def read_gate(db, data):
    name = registry.key(data.get("journey"), "journey")
    registry.journey(db, name)
    plan = registry.key(data.get("plan"), "plan")
    return health.lookup(db, name, plan)


def gate_overview(db, data):
    name = registry.key(data.get("journey"), "journey")
    base = registry.journey(db, name)
    experiments = registry.active(db, name)
    controls = {}
    for item in experiments:
        for arm in item["alternatives"]:
            controls.setdefault(arm["plan"], []).append(item["experiment"])
    plans = {base["default_plan"], *controls}
    gates = {}
    for plan in sorted(plans):
        state = health.lookup(db, name, plan)
        gates[plan] = {
            "gate": state, "active_experiments": controls.get(plan, []),
            "is_control": plan == base["default_plan"],
            "would_fallback": plan != base["default_plan"] and state["state"] in ("open", "paused"),
            "trial_recovered_markets": trial.recovery_markets(db, name, plan),
        }
    return {"journey": name, "gated_plans": sum(item["would_fallback"] for item in gates.values()), "plans": gates}


def revision_delta(db, data):
    name = registry.key(data.get("journey"), "journey")
    experiment = registry.key(data.get("experiment"), "experiment")
    start = registry.integer(data.get("previous"), "previous", 1, 10000)
    end = registry.integer(data.get("candidate"), "candidate", start + 1, 10000)
    prior = registry.get_revision(db, name, experiment, start)
    future = registry.get_revision(db, name, experiment, end)
    previous_plans = {arm["plan"]: arm["weight"] for arm in prior["alternatives"]}
    candidate_plans = {arm["plan"]: arm["weight"] for arm in future["alternatives"]}
    overlap = max(0, min(prior["slot_end"], future["slot_end"]) - max(prior["slot_start"], future["slot_start"]))
    return {
        "journey": name, "experiment": experiment, "previous": start, "candidate": end,
        "retained_slot_basis_points": overlap if prior["layer"] == future["layer"] else 0,
        "markets_added": sorted(set(future["markets"]) - set(prior["markets"])),
        "markets_removed": sorted(set(prior["markets"]) - set(future["markets"])),
        "weight_changes": {
            plan: candidate_plans.get(plan, 0) - previous_plans.get(plan, 0)
            for plan in sorted(previous_plans.keys() | candidate_plans.keys())
            if candidate_plans.get(plan) != previous_plans.get(plan)
        },
    }


def route_trial(db, data):
    """Route one passenger through the active trial protocol.

    Trial admission is part of the standard routing decision, so this is the
    same durable, idempotent ``route_event`` ledger path; the round is
    discovered from the active trial generation for the planned new version.
    """
    return route_event(db, data)


def route_trace(db, data):
    record = audit.lookup(db, data)
    previous = record["decision"]
    state = health.lookup(db, previous["journey"], previous["planned_plan"])
    result = {
        **record, "current_gate": state, "gate_changed": state["state"] != previous["health"]["state"],
        "original_served_plan": previous["served_plan"],
    }
    if isinstance(previous.get("trial"), dict) and previous["trial"].get("round_id"):
        result["trial_readback"] = trial.trace(db, data)
    return result


ACTIONS = {
    "create_journey": registry.save_journey,
    "configure_seed": assignment.set_seed,
    "write_experiment": registry.put_revision,
    "activate_experiment": registry.activate,
    "experiment_change": revision_delta,
    "configure_breaker": health.save_policy,
    "record_checkout_sample": health.record,
    "override_route": health.change_override,
    "breaker_state": read_gate,
    "breaker_overview": gate_overview,
    "read_journey": show_journey,
    "route_event": route_event,
    "route_trial": route_trial,
    "trial_route": route_trial,
    "canary_route": route_trial,
    "route_set": route_set,
    "audit_event": audit.lookup,
    "route_trace": route_trace,
    "verify_audit": audit.verify,
    "compare_route_phases": audit.compare_phases,
    "routing_summary": route_summary,
    "export_routes": audit.export,
    # Post-break randomized trial recovery (试跑 / 对照 / 在途名额 / 回单).
    "register_breaker_event": trial.register_break,
    "record_breaker_event": trial.register_break,
    "record_breaker": trial.register_break,
    "breaker_trip": trial.register_break,
    "trip_breaker": trial.register_break,
    "trigger_breaker": trial.register_break,
    "circuit_break": trial.register_break,
    "register_break": trial.register_break,
    "break_version": trial.register_break,
    "start_trial_round": trial.start_round,
    "start_trial": trial.start_round,
    "start_recovery_round": trial.start_round,
    "start_recovery": trial.start_round,
    "open_recovery_round": trial.start_round,
    "new_trial_round": trial.start_round,
    "open_trial_round": trial.start_round,
    "open_trial": trial.start_round,
    "begin_trial": trial.start_round,
    "begin_recovery": trial.start_round,
    "create_trial_round": trial.start_round,
    "launch_trial": trial.start_round,
    "configure_trial": trial.start_round,
    "configure_canary": trial.start_round,
    "set_trial_config": trial.start_round,
    "trial_configure": trial.start_round,
    "arm_trial": trial.start_round,
    "enable_trial": trial.start_round,
    "trial_status": trial.trial_status,
    "trial_overview": trial.trial_status,
    "trial_round": trial.trial_status,
    "get_trial": trial.trial_status,
    "trial_detail": trial.trial_status,
    "record_trial_receipt": trial.record_receipt,
    "record_run_receipt": trial.record_receipt,
    "submit_receipt": trial.record_receipt,
    "receive_receipt": trial.record_receipt,
    "trial_receipt": trial.record_receipt,
    "submit_trial_receipt": trial.record_receipt,
    "record_trial_result": trial.record_receipt,
    "report_trial_result": trial.record_receipt,
    "record_trial_callback": trial.record_receipt,
    "trial_callback": trial.record_receipt,
    "record_trial_sample": trial.record_sample,
    "submit_trial_sample": trial.record_sample,
    "trial_sample": trial.record_sample,
    "evaluate_trial_round": trial.evaluate_round,
    "evaluate_trial": trial.evaluate_round,
    "trial_verdict": trial.evaluate_round,
    "submit_trial_verdict": trial.evaluate_round,
    "apply_trial_verdict": trial.evaluate_round,
    "restore_recommendation": trial.evaluate_round,
    "restore_trial": trial.evaluate_round,
    "resume_recommendation": trial.evaluate_round,
    "recover_recommendation": trial.evaluate_round,
    "assess_trial": trial.evaluate_round,
    "finish_trial": trial.evaluate_round,
    "complete_trial": trial.evaluate_round,
    "review_trial": trial.evaluate_round,
    "read_trial_report": trial.read_report,
    "trial_read_report": trial.read_report,
    "trial_report": trial.read_report,
    "trial_summary": trial.read_report,
    "trial_trace": trial.trace,
    "trial_route_trace": trial.trace,
    "trial_readback": trial.trace,
    "read_trial_route": trial.trace,
    "trial_event": trial.trace,
    "trial_journal": trial.journal_read,
    "trial_ledger": trial.journal_read,
}
