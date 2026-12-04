"""Compatibility alias module for the trial/canary rollout subsystem."""
from .trial import *  # noqa: F401,F403
from .trial import (  # noqa: F401
    ARM_CONTROL,
    ARM_OVERFLOW,
    ARM_TRIAL,
    DISPOSITION_CONTROL,
    DISPOSITION_QUOTA_FULL,
    DISPOSITION_TRIAL,
    ROUND_ACTIVE,
    ROUND_PASSED,
    ROUND_SUPERSEDED,
    active_round,
    add_break,
    apply_routing,
    configure,
    current_recovery,
    evaluate_round,
    evaluate_trial_round,
    get_round,
    journal_read,
    note_health_break,
    open_slots,
    read_report,
    record_receipt,
    record_sample,
    register_break,
    round_report,
    round_status,
    start_round,
    start_trial,
    start_trial_round,
    trace,
    trial_status,
)

start_canary = start_round
open_canary = start_round
record_canary_receipt = record_receipt
evaluate_canary = evaluate_round
canary_status = trial_status
canary_trace = trace
