"""Replay a documented operational sequence against installed domain actions."""
from dataclasses import dataclass
import json
from pathlib import Path

from .codec import payload_hash
from .errors import ServiceError


@dataclass(frozen=True)
class Step:
    action: str
    data: dict
    expect: dict
    error: int | None = None

    @classmethod
    def load(cls, value):
        if not isinstance(value, dict) or not isinstance(value.get("action"), str):
            raise ValueError("A scenario step needs an action")
        data = value.get("data", {})
        expect = value.get("expect", {})
        error = value.get("error")
        if not isinstance(data, dict) or not isinstance(expect, dict):
            raise ValueError("Scenario input and expectations must be objects")
        if error is not None and (type(error) is not int or not 400 <= error < 600):
            raise ValueError("Scenario error must be an HTTP error status")
        return cls(value["action"], data, expect, error)


def load_steps(path):
    path = Path(path)
    if path.stat().st_size > 1024 * 1024:
        raise ValueError("Scenario is too large")
    decoded = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(decoded, list) or not decoded:
        raise ValueError("Scenario must be a nonempty JSON array")
    return [Step.load(value) for value in decoded]


def play(app, steps, run_id=None):
    entries = []
    for number, step in enumerate(steps, 1):
        key = None
        if run_id:
            digest = payload_hash({"scenario": run_id, "step": number})
            key = f"demo:{digest}"
        try:
            result, replayed = app.dispatch(step.action, step.data, key)
        except ServiceError as exc:
            if exc.status != step.error:
                raise
            result, replayed = exc.response(), False
        else:
            if step.error is not None:
                raise ValueError(f"Step {number} should have rejected the request")
        differences = [field for field, value in step.expect.items()
                       if field not in result or result[field] != value]
        if differences:
            raise ValueError(f"Step {number} ({step.action}) differs on {', '.join(differences)}")
        entries.append({"step": number, "action": step.action, "result": result, "replayed": replayed})
    return {"steps": entries, "passed": len(entries)}
