"""Dispatch actions with request deduplication and transaction-safe audit events."""
from collections.abc import Callable, Mapping
import json
import re
import sqlite3

from .codec import encode, payload_hash
from .errors import ServiceError
from .storage import Storage

REQUEST_ID = re.compile(r"[A-Za-z0-9._:-]{1,128}\Z")
Action = Callable[[sqlite3.Connection, dict], dict]


class Application:
    def __init__(self, path, configure, actions: Mapping[str, Action], replay_actions=None):
        self.storage = Storage(path, configure)
        self.actions = dict(actions)
        self.replay_actions = set(self.actions if replay_actions is None else replay_actions)

    def dispatch(self, action, data, request_id=None):
        operation = self.actions.get(action)
        if operation is None:
            raise ServiceError(404, "unknown_action", f"No action named {action}")
        if request_id is not None and not REQUEST_ID.fullmatch(request_id):
            raise ServiceError(400, "invalid_request_id", "Use 1–128 identifier characters")
        if action not in self.replay_actions:
            request_id = None  # Recheck volatile state and permission changes.
        digest = payload_hash(data)
        with self.storage.connection() as db:
            try:
                with self.storage.transaction(db):
                    if request_id is not None:
                        previous = db.execute(
                            "SELECT action, digest, response FROM service_receipt WHERE request_id=?",
                            (request_id,),
                        ).fetchone()
                        if previous:
                            if (previous["action"], previous["digest"]) != (action, digest):
                                raise ServiceError(409, "request_conflict", "Request identifier was used for different input")
                            return json.loads(previous["response"]), True
                    result = operation(db, data)
                    if not isinstance(result, dict):
                        raise TypeError(f"Action {action} returned a non-object result")
                    serialized = encode(result)
                    db.execute("INSERT INTO service_audit(action,digest) VALUES(?,?)",
                               (action, digest))
                    if request_id is not None:
                        db.execute(
                            "INSERT INTO service_receipt(request_id,action,digest,response) VALUES(?,?,?,?)",
                            (request_id, action, digest, serialized),
                        )
                    return json.loads(serialized), False
            except (ValueError, KeyError, TypeError) as exc:
                raise ServiceError(422, "invalid_action_input", str(exc)) from exc
            except sqlite3.IntegrityError as exc:
                raise ServiceError(409, "state_conflict", "Input conflicts with stored state") from exc
            except sqlite3.OperationalError as exc:
                if getattr(exc, "sqlite_errorname", "") in {"SQLITE_BUSY", "SQLITE_LOCKED"}:
                    raise ServiceError(503, "database_busy", "State is busy. Retry the request.") from exc
                raise

    def recent_actions(self, limit=25):
        with self.storage.connection() as db:
            return [dict(row) for row in db.execute(
                "SELECT sequence, action, digest, created_at FROM service_audit "
                "ORDER BY sequence DESC LIMIT ?", (limit,),
            )]
