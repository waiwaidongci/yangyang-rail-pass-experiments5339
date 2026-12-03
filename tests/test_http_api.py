from http.client import HTTPConnection
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Thread
import unittest

from service.application import Application
from service.http_api import ApiServer


class ApiContracts(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        directory = TemporaryDirectory()
        cls.addClassCleanup(directory.cleanup)
        app = Application(Path(directory.name) / "api.sqlite", lambda db: None,
                          {"query": lambda db, data: {"input": data}})
        cls.api = ApiServer(("127.0.0.1", 0), app)
        cls.addClassCleanup(cls.api.server_close)
        worker = Thread(target=cls.api.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True)
        worker.start()
        cls.addClassCleanup(worker.join, 2)
        cls.addClassCleanup(cls.api.shutdown)

    def request(self, method, path, body=None, headers=None):
        conn = HTTPConnection(*self.api.server_address, timeout=3)
        self.addCleanup(conn.close)
        conn.request(method, path, body, headers or {})
        response = conn.getresponse()
        self.assertEqual(response.getheader("Cache-Control"), "no-store")
        return response.status, json.loads(response.read())

    def test_health(self):
        self.assertEqual(self.request("GET", "/health"), (200, {"status": "ok", "journal": "wal"}))

    def test_action_discovery(self):
        self.assertEqual(self.request("GET", "/v1/actions"), (200, {"actions": ["query"]}))

    def test_unknown_action(self):
        code, body = self.request("POST", "/v1/actions/missing", b"{}",
                                  {"Content-Type": "application/json"})
        self.assertEqual((code, body["error"]["code"]), (404, "unknown_action"))

    def test_missing_content_type(self):
        self.assertEqual(self.request("POST", "/v1/actions/query", b"{}")[0], 415)

    def test_audit_validation(self):
        for query in ("limit=0", "limit=1&limit=2", "size=5"):
            self.assertEqual(self.request("GET", "/v1/audit?" + query)[0], 400)

    def test_idempotency_over_http(self):
        headers = {"Content-Type": "application/json", "Idempotency-Key": "http-query"}
        first = self.request("POST", "/v1/actions/query", b'{"term":"lantern"}', headers)
        replay = self.request("POST", "/v1/actions/query", b'{"term":"lantern"}', headers)
        conflict = self.request("POST", "/v1/actions/query", b'{"term":"chair"}', headers)
        self.assertEqual(first, (200, {"result": {"input": {"term": "lantern"}}, "replayed": False}))
        self.assertEqual(replay, (200, {**first[1], "replayed": True}))
        self.assertEqual(conflict[0], 409)

    def test_declared_oversize_is_rejected_without_waiting_for_body(self):
        response = self.request("POST", "/v1/actions/query", b"",
                                {"Content-Type": "application/json", "Content-Length": "300000"})
        self.assertEqual(response[0], 413)
        self.assertEqual(response[1]["error"]["code"], "payload_too_large")

    def test_chunked_framing_is_rejected(self):
        response = self.request("POST", "/v1/actions/query", b"{}",
                                {"Content-Type": "application/json", "Content-Length": "2",
                                 "Transfer-Encoding": "chunked"})
        self.assertEqual(response[0], 400)
        self.assertEqual(response[1]["error"]["code"], "invalid_framing")

    def test_bad_json_does_not_produce_audit_event(self):
        before = self.request("GET", "/v1/audit")[1]["events"]
        response = self.request("POST", "/v1/actions/query", b'{"unclosed":',
                                {"Content-Type": "application/json"})
        after = self.request("GET", "/v1/audit")[1]["events"]
        self.assertEqual(response[0], 400)
        self.assertEqual(response[1]["error"]["code"], "invalid_json")
        self.assertEqual(before, after)

    def test_health_probe_reads_standard_contract(self):
        from service.probe import check

        endpoint = "http://{}:{}/health".format(*self.api.server_address)
        self.assertEqual(check(endpoint), {"status": "ok", "journal": "wal"})

    def test_post_with_query_does_not_run_action(self):
        response = self.request("POST", "/v1/actions/query?kind=private", b"{}",
                                {"Content-Type": "application/json"})
        self.assertEqual(response[0], 404)
        self.assertEqual(response[1]["error"]["code"], "not_found")
