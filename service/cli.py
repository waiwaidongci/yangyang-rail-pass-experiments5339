"""Operator CLI. Each business action is also an explicit subcommand."""
import argparse
import os
from pathlib import Path
import sys

from .application import Application
from .codec import MAX_BODY, decode, encode
from .domain import workflow
from .errors import ServiceError
from .http_api import serve
from .scenario import load_steps, play


def parser_for(actions):
    parser = argparse.ArgumentParser(description="Search service operator")
    parser.add_argument("--db", default=os.getenv("SEARCH_DB", "state/service.sqlite3"),
                        help="SQLite database path")
    sub = parser.add_subparsers(dest="command", required=True)
    server = sub.add_parser("serve", help="Run the HTTP API")
    server.add_argument("--host", default=os.getenv("SEARCH_HOST", "127.0.0.1"))
    server.add_argument("--port", type=int, default=int(os.getenv("SEARCH_PORT", "8080")))
    sub.add_parser("actions", help="List supported business actions")
    audit = sub.add_parser("audit", help="Read recent committed actions")
    audit.add_argument("--limit", type=int, choices=range(1, 101), default=25, metavar="1..100")
    demo = sub.add_parser("demo", help="Run and verify the provided operational scenario")
    demo.add_argument("--scenario", type=Path, default=Path("fixtures/demo.json"))
    demo.add_argument("--run-id", help="Reuse this value for idempotent retries")
    reserved = {"serve", "actions", "audit", "demo", "call"}
    for name in ("call", *sorted(actions)):
        if name in actions and name in reserved:
            raise ValueError(f"Reserved action name: {name}")
        command = sub.add_parser(name)
        if name == "call":
            command.add_argument("action", choices=sorted(actions))
        source = command.add_mutually_exclusive_group()
        source.add_argument("--json", help="JSON object, for short inputs")
        source.add_argument("--input", help="JSON file or - to read standard input")
        command.add_argument("--request-id", help="Idempotency identifier")
    return parser


def input_data(args):
    if args.input == "-":
        content = sys.stdin.buffer.read(MAX_BODY + 1)
    elif args.input:
        with open(args.input, "rb") as file:
            content = file.read(MAX_BODY + 1)
    elif args.json is not None:
        content = args.json.encode("utf-8")
    else:
        content = b"{}"
    return decode(content)


def main(argv=None):
    args = parser_for(workflow.ACTIONS).parse_args(argv)
    try:
        if args.command == "actions":
            result = {"actions": sorted(workflow.ACTIONS)}
        else:
            app = Application(args.db, workflow.configure, workflow.ACTIONS,
                              getattr(workflow, "REPLAY_ACTIONS", ()))
            match args.command:
                case "serve":
                    serve(app, args.host, args.port)
                    return 0
                case "audit":
                    result = {"events": app.recent_actions(args.limit)}
                case "demo":
                    result = play(app, load_steps(args.scenario), args.run_id)
                case _:
                    action = args.action if args.command == "call" else args.command
                    body, replayed = app.dispatch(action, input_data(args), args.request_id)
                    result = {"result": body, "replayed": replayed}
        print(encode(result))
        return 0
    except ServiceError as exc:
        print(encode(exc.response()), file=sys.stderr)
        return 2
    except (OSError, ValueError) as exc:
        print(encode({"error": {"code": "operation_failed", "message": str(exc)}}),
              file=sys.stderr)
        return 2
