import copy
from collections import Counter
import json
from pathlib import Path
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from backend import Backend, credential_routing, scope_quota
from server import PolicyError


class ObserverIntegrationTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.snapshot = {"accounts": [
            {"id": "a", "enabled": True, "status": "ok", "stale": False, "as_of": "2026-10-26T12:00:00Z",
             "windows": {"five_hour": {"remaining_percent": 65, "resets_at": "2026-10-26T16:00:00Z"}}},
            {"id": "b", "enabled": True, "status": "ok", "stale": False, "as_of": "2026-10-26T12:00:00Z",
             "windows": {"five_hour": {"remaining_percent": 25, "resets_at": "2026-10-26T17:00:00Z"}}}],
            "checked_at": "2026-10-26T12:00:00Z", "query_status": "ok", "stale": False, "windows": {}}
        self.failures = set()
        self.quota_calls, self.quota_limit = Counter(), None
        fixture = self

        class Observer(BaseHTTPRequestHandler):
            def log_message(self, *_): pass

            def do_POST(self):
                if self.path != "/internal/quota" or self.headers.get("Authorization") != "Bearer fixture-management":
                    self.send_error(401)
                    return
                self.rfile.read(int(self.headers["Content-Length"]))
                failed = "/v1/quota" in fixture.failures
                body = json.dumps(fixture.snapshot if not failed else {"error": "private diagnostic"}).encode()
                self.send_response(503 if failed else 200)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def do_GET(self):
                key = self.headers.get("Authorization", "")
                if key not in ("Bearer fixture-a", "Bearer fixture-b"):
                    code, data = 401, {"error": "invalid fixture key"}
                elif self.path in fixture.failures:
                    code, data = 503, {"error": "private diagnostic must not escape"}
                elif self.path == "/v1/quota":
                    fixture.quota_calls[key] += 1
                    if fixture.quota_limit is not None and fixture.quota_calls[key] > fixture.quota_limit:
                        code, data = 429, {"error": "rate_limited"}
                    else:
                        code, data = 200, fixture.snapshot
                elif self.path == "/v1/usage?period=1h":
                    count = 2 if key.endswith("a") else 0
                    code, data = 200, {"totals": {"requests": count, "total_tokens": count * 123},
                                      "collector_status": "ok", "last_collected_at": "2026-10-26T12:00:00Z",
                                      "collection_started_at": "2026-10-25T12:00:00Z"}
                else:
                    code, data = 404, {}
                body = json.dumps(data).encode()
                self.send_response(code)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        self.observer = ThreadingHTTPServer(("127.0.0.1", 0), Observer)
        threading.Thread(target=self.observer.serve_forever, daemon=True).start()
        root = Path(self.temp.name)
        config = root / "observer.json"
        config.write_text(json.dumps({"cpa_base_url": "http://127.0.0.1:8317", "port": self.observer.server_port,
                                      "management_key": "fixture-management",
                                      "database": str(root / "unavailable-observer.sqlite"), "quota_poll_seconds": 300}))
        self.backend = Backend({"observer_config": str(config), "database": str(root / "control.sqlite"), "active": True})
        self.backend.client_keys = {"ca": "fixture-a", "cb": "fixture-b"}
        self.backend.updated = time.monotonic()
        self.backend.store.sync_inventory([{"id": "ca", "name": "A"}, {"id": "cb", "name": "B"}],
                                          [{"id": "a", "name": "A", "enabled": True}, {"id": "b", "name": "B", "enabled": True}])

    def tearDown(self):
        self.observer.shutdown()
        self.observer.server_close()
        self.temp.cleanup()

    def test_live_http_snapshot_without_observer_database_access(self):
        state = self.backend.state()
        self.assertEqual(state["accounts"][0]["windows"]["five_hour"]["remaining_percent"], 65)
        self.assertEqual(state["accounts"][0]["as_of"], self.snapshot["checked_at"])
        self.assertEqual(state["clients"][0]["usage"]["requests"], 2)
        self.assertEqual(state["clients"][1]["usage"]["requests"], 0)
        self.assertEqual(state["collection"]["collector_status"], "ok")
        self.assertFalse(Path(self.backend.c["database"]).exists())
        self.assertNotIn("fixture-a", json.dumps(state))

    def test_quota_failure_does_not_hide_independent_usage_or_disable_accounts(self):
        self.failures.add("/v1/quota")
        state = self.backend.state()
        self.assertEqual(state["quota"]["query_status"], "unavailable")
        self.assertTrue(state["accounts"][0]["enabled"])
        self.assertEqual(state["accounts"][0]["quota_reason"], "observer_unavailable")
        self.assertEqual(state["clients"][0]["usage"]["requests"], 2)
        self.assertEqual(state["collection"]["collector_status"], "ok")
        self.assertNotIn("private diagnostic", json.dumps(state))

    def test_upstream_quota_backoff_does_not_hide_independent_usage(self):
        self.snapshot['query_status'] = 'unavailable'
        self.snapshot['stale'] = True
        state = self.backend.state()
        self.assertEqual(state['quota']['query_status'], 'unavailable')
        self.assertEqual(state['clients'][0]['usage']['requests'], 2)
        self.assertEqual(state['collection']['collector_status'], 'ok')

    def test_live_routing_is_independent_from_stale_quota(self):
        self.snapshot["accounts"][0].update(stale=True, status="unavailable", reason="upstream_http_429",
                                           quota_auth_status="reauthorize", routing={"blocked": False})
        self.snapshot["accounts"][1].update(stale=True, status="unavailable", reason="upstream_http_429",
                                           quota_auth_status="reauthorize")
        self.backend.routing = {
            "a": credential_routing({"status": "error", "unavailable": True, "cooldowns": [],
                                      "status_message": "OAuth: invalid grant: private diagnostic"}),
            "b": credential_routing({"status": "active", "unavailable": False}),
        }
        a, b = self.backend.account_quota()["accounts"]
        self.assertEqual(a["routing"], {"status": "reauthorize", "blocked": True})
        self.assertEqual(a["quota_reason"], "upstream_http_429")
        self.assertEqual(a["quota_auth_status"], "reauthorize")
        self.assertEqual(a["windows"]["five_hour"]["remaining_percent"], 65)
        self.assertNotIn("private diagnostic", json.dumps(a))
        self.assertEqual(b["routing"], {"status": "available", "blocked": False})
        self.assertEqual(b["quota_auth_status"], "reauthorize")
        self.assertEqual(b["quota_reason"], "upstream_http_429")
        self.assertNotEqual(self.backend.quota({"a"})["accounts"][0]["routing"], a["routing"])
        scoped = self.backend.quota({"b"})
        self.assertEqual([account["id"] for account in scoped["accounts"]], ["b"])
        self.assertEqual(scoped["accounts"][0]["quota_auth_status"], "reauthorize")
        self.assertNotIn("routing", self.backend.store.snapshot()["accounts"][0])

    def test_inventory_routing_change_does_not_rewrite_policy(self):
        self.backend.c["hmac_secret"] = "test-identity"
        Path(self.backend.config["observer_config"]).write_text(json.dumps(self.backend.c))
        entry = {"name": "fixture.json", "provider": "claude", "auth_index": "fixture-index",
                 "disabled": False, "status": "active", "unavailable": False}
        identity = "account-" + self.backend.identity("account", entry["auth_index"])[:12]
        prefix = "acl-" + identity.removeprefix("account-")
        responses = {
            "/v8/management/config/access/api-keys": ["fixture-a"],
            "/v8/management/credentials": {"files": [entry]},
            "/v8/management/credentials/models?name=fixture.json": {"models": [{"id": prefix + "/model"}]},
        }
        self.backend.rpc = lambda path: responses[path]
        self.backend.refresh()
        before = self.backend.store.snapshot()
        self.assertEqual(self.backend.account_quota()["accounts"][0]["routing"]["status"], "available")
        entry.update(status="error", unavailable=True, status_message="invalid grant (retrying)")
        self.backend.refresh()
        self.assertEqual(self.backend.store.snapshot(), before)
        self.assertEqual(self.backend.account_quota()["accounts"][0]["routing"]["status"], "reauthorize")

    def test_usage_failure_is_not_zero_and_does_not_hide_quota(self):
        self.failures.add("/v1/usage?period=1h")
        state = self.backend.state()
        self.assertIsNone(state["clients"][0]["usage"]["requests"])
        self.assertEqual(state["collection"]["collector_status"], "unavailable")
        self.assertFalse(state["accounts"][0]["stale"])

    def test_public_quota_recalculates_aggregates_after_acl_filter(self):
        result = self.backend.quota({"a"})
        self.assertEqual(result["scope"], "shared_pool")
        self.assertEqual(result["visibility"], "authorized_accounts")
        self.assertEqual([a["id"] for a in result["accounts"]], ["a"])
        self.assertEqual(result["windows"]["five_hour"]["remaining_percent"], 65)
        self.assertEqual(result["windows"]["five_hour"]["min_remaining_percent"], 65)
        self.assertEqual(result["accounts_total"], 1)
        denied = self.backend.quota(set())
        self.assertEqual(denied["accounts"], [])
        self.assertEqual(denied["windows"], {})
        self.assertTrue(denied["stale"])

    def test_public_status_uses_only_authorized_accounts(self):
        snapshot = copy.deepcopy(self.snapshot)
        snapshot['query_status'] = 'partial'
        snapshot['accounts'][1].update(stale=True, status='unavailable')
        result = scope_quota(snapshot, {'a'})
        self.assertEqual(result['query_status'], 'ok')
        self.assertFalse(result['stale'])
        self.assertEqual(scope_quota(snapshot, {'b'})['query_status'], 'unavailable')
        self.assertEqual(scope_quota(snapshot, {'a', 'b'})['query_status'], 'partial')
        snapshot['query_status'] = 'error:collector'
        self.assertEqual(scope_quota(snapshot, {'a'})['query_status'], 'error:collector')

    def test_stale_and_unknown_values_do_not_become_fresh_aggregates(self):
        snapshot = copy.deepcopy(self.snapshot)
        snapshot["accounts"][0]["stale"] = True
        snapshot["accounts"][1]["windows"]["five_hour"]["remaining_percent"] = None
        result = scope_quota(snapshot, {"a", "b"})
        self.assertEqual(result["windows"]["five_hour"]["known_accounts"], 0)
        self.assertIsNone(result["windows"]["five_hour"]["min_remaining_percent"])
        self.assertTrue(result["stale"])
        self.assertEqual(self.snapshot["accounts"][1]["windows"]["five_hour"]["remaining_percent"], 25)

    def test_public_quota_uses_each_callers_rate_limit_and_keeps_acl(self):
        self.quota_limit = 60
        for _ in range(35):
            for key, account in (("fixture-a", "a"), ("fixture-b", "b")):
                result = self.backend.quota({account}, key=key)
                self.assertEqual([a["id"] for a in result["accounts"]], [account])
        for _ in range(25):
            self.backend.quota({"a"}, key="fixture-a")
        with self.assertRaises(PolicyError):
            self.backend.quota({"a"}, key="fixture-a")
        self.assertEqual(self.backend.quota({"b"}, key="fixture-b")["accounts_total"], 1)
        self.assertEqual(self.quota_calls, {"Bearer fixture-a": 61, "Bearer fixture-b": 36})

    def test_explicit_invalid_key_does_not_fall_back_to_another_key(self):
        for key in ("fixture-invalid", ""):
            with self.subTest(key=key), self.assertRaises(PolicyError):
                self.backend.quota({"a"}, key=key)
        self.assertEqual(self.quota_calls, {})


if __name__ == "__main__":
    unittest.main()
