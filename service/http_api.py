"""Small JSON HTTP API, intended for private deployment or local operation."""
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import logging
from urllib.parse import parse_qs, unquote, urlsplit

from .codec import MAX_BODY, decode, encode
from .errors import ServiceError

LOGGER = logging.getLogger(__name__)


class ApiServer(ThreadingHTTPServer):
    daemon_threads = True
    request_queue_size = 32

    def __init__(self, address, app):
        self.app = app
        super().__init__(address, Handler)


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.0"

    def setup(self):
        super().setup()
        self.connection.settimeout(8)

    def log_message(self, message, *args):
        LOGGER.info(message, *args)

    def log_request(self, code="-", size="-"):
        # Do not log query strings or bodies that may contain search terms.
        LOGGER.info("%s %s %s", self.command, urlsplit(self.path).path, code)

    def write_json(self, code, value):
        raw = encode(value).encode("utf-8")
        self.send_response(code, HTTPStatus(code).phrase)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(raw)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(raw)

    def handle_route(self, route):
        try:
            status, result = route()
        except ServiceError as exc:
            status, result = exc.status, exc.response()
        except TimeoutError:
            status, result = 408, ServiceError(408, "timeout", "Timed out reading request").response()
        except Exception:
            LOGGER.exception("Unhandled request")
            status = 500
            result = ServiceError(500, "internal_error", "Unexpected service failure").response()
        try:
            self.write_json(status, result)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def do_GET(self):
        self.handle_route(self.get_route)

    def do_POST(self):
        self.handle_route(self.post_route)

    def get_route(self):
        app = self.server.app
        target = urlsplit(self.path)
        if target.path == "/health":
            if not app.storage.ready():
                raise ServiceError(503, "not_ready", "Database did not respond")
            return 200, {"status": "ok", "journal": "wal"}
        if target.path == "/v1/actions":
            return 200, {"actions": sorted(app.actions)}
        if target.path == "/v1/audit":
            try:
                values = parse_qs(target.query, max_num_fields=4, keep_blank_values=True)
                if set(values) - {"limit"} or len(values.get("limit", [])) > 1:
                    raise ValueError("unexpected query")
                limit = int(values.get("limit", ["25"])[0])
                if not 1 <= limit <= 100:
                    raise ValueError("out of range")
            except ValueError as exc:
                raise ServiceError(400, "invalid_limit", "Use one limit between 1 and 100") from exc
            return 200, {"events": app.recent_actions(limit)}
        raise ServiceError(404, "not_found", "Unknown endpoint")

    def post_route(self):
        target = urlsplit(self.path)
        parts = target.path.split("/")
        if len(parts) != 4 or parts[1:3] != ["v1", "actions"] or not parts[3] or target.query:
            raise ServiceError(404, "not_found", "Unknown endpoint")
        if self.headers.get_content_type() != "application/json":
            raise ServiceError(415, "unsupported_media_type", "Use application/json")
        if self.headers.get("Transfer-Encoding"):
            raise ServiceError(400, "invalid_framing", "Use a fixed Content-Length")
        lengths = self.headers.get_all("Content-Length", [])
        if len(lengths) != 1 or not lengths[0].isascii() or not lengths[0].isdecimal():
            raise ServiceError(400, "invalid_length", "Supply one nonnegative Content-Length")
        if len(lengths[0]) > 8 or int(lengths[0]) > MAX_BODY:
            raise ServiceError(413, "payload_too_large", "JSON input exceeds 256 KiB")
        length = int(lengths[0])
        raw = self.rfile.read(length)
        if len(raw) != length:
            raise ServiceError(400, "incomplete_body", "Body did not match Content-Length")
        identifiers = self.headers.get_all("Idempotency-Key", [])
        if len(identifiers) > 1:
            raise ServiceError(400, "invalid_request_id", "Provide one Idempotency-Key")
        result, replayed = self.server.app.dispatch(
            unquote(parts[3]), decode(raw), identifiers[0] if identifiers else None,
        )
        return 200, {"result": result, "replayed": replayed}


def serve(app, host, port):
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s")
    with ApiServer((host, port), app) as server:
        LOGGER.info("Listening on %s:%s", *server.server_address)
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            LOGGER.info("Server stopped")
